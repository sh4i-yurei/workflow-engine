"""Contract tests for applying a language server's proposed rename.

``main()`` runs in this process, so coverage and mutation see it. Only the cases about running the
file as a program start it. Every case uses real files in a temporary folder, with ``HOME`` set to
it. Edits marked "real" are what the language servers answered. Cases that replace ``os.replace``,
``os.chmod`` or ``os.fsync`` make one call fail, or act at that moment, because neither a full disk
nor that timing can be arranged safely.
"""

import importlib
import io
import json
import locale
import os
import runpy
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest


safe_rename = importlib.import_module("tools.safe_rename")
SCRIPT = Path(__file__).resolve().parents[1] / "tools/safe_rename.py"
REFUSED = "safe-rename: refused, nothing changed: "
FAILED = "safe-rename: failed, every file is as it was: "
SMILE = "\U0001f642"

LIB = (
    "export function addTwo(a: number, b: number): number { return a + b; }\n"
    "export function keep(): number { return 1; }\n"
)
DUP = (
    'type T = typeof import("./lib").addTwo;\n'
    "let addTwo: T;\n"
    'export async function go() { ({ addTwo } = await import("./lib")); return addTwo(1, 2); }\n'
)
UNI = f'import {{ addTwo }} from "./lib";\r\nconst s = "{SMILE}"; console.log(s, addTwo(3, 4), "addTwo");\r\n'
FILES = {"src/lib.ts": LIB, "src/dup.ts": DUP, "src/uni.ts": UNI}
DONE = {
    "src/lib.ts": LIB.replace("addTwo", "sum"),
    "src/dup.ts": (
        'type T = typeof import("./lib").sum;\n'
        "let addTwo: T;\n"
        'export async function go() { ({ sum: addTwo } = await import("./lib")); return addTwo(1, 2); }\n'
    ),
    "src/uni.ts": f'import {{ sum }} from "./lib";\r\nconst s = "{SMILE}"; console.log(s, sum(3, 4), "addTwo");\r\n',
}


def edit(line, start, end, text="sum", last=None):
    return {
        "range": {
            "start": {"line": line, "character": start},
            "end": {"line": line if last is None else last, "character": end},
        },
        "newText": text,
    }


# real: TypeScript, addTwo to sum
EDITS = {
    "src/lib.ts": [edit(0, 16, 22)],
    "src/dup.ts": [edit(0, 32, 38), edit(0, 32, 38), edit(2, 32, 38, "sum: addTwo")],
    "src/uni.ts": [edit(0, 9, 15), edit(1, 31, 37)],
}


class Box:
    def __init__(self, tmp, monkeypatch, capsys):
        self.home, self.root = tmp / "home", tmp / "home/code/app"
        self.mp, self.cap = monkeypatch, capsys
        self.root.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(self.home))
        self.sets = [self.settings("a.json", [])]
        self.write(FILES)

    def write(self, files):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode() if isinstance(text, str) else text)

    def settings(self, name, deny):
        path = self.home / name
        path.write_text(json.dumps({"permissions": {"deny": deny}}))
        return str(path)

    def deny(self, *rules):
        self.sets = [self.settings("a.json", list(rules))]

    def uri(self, name):
        return (self.root / name).as_uri()

    def change(self, edits):
        return json.dumps(
            {"changes": {self.uri(name): found for name, found in edits.items()}}
        )

    def args(self, old="addTwo", new="sum"):
        args = ["--checkout", str(self.root), "--old", old, "--new", new]
        for name in self.sets:
            args += ["--settings", name]
        return args

    def run(self, edits=EDITS, old="addTwo", new="sum", raw=None):
        body = self.change(edits) if raw is None else raw
        self.mp.setattr(sys, "stdin", io.StringIO(body))
        code = safe_rename.main(self.args(old, new))
        out = self.cap.readouterr()
        return code, out.out, out.err

    def tree(self):
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and ".git" not in path.relative_to(self.root).parts[:1]
        }

    def refusal(self, **kwargs):
        """Run a rename that must be refused without a change, and give the reason."""
        before = self.tree()
        code, out, err = self.run(**kwargs)
        assert (code, out) == (1, ""), err
        assert err.startswith(REFUSED) and err.endswith("\n") and err.count("\n") == 1
        assert self.tree() == before
        return err.removeprefix(REFUSED).removesuffix("\n")


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    return Box(tmp_path, monkeypatch, capsys)


def encoded(files):
    return {name: text.encode() for name, text in files.items()}


def fake_git(box, tmp_path, script):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "git").write_text(f"#!/bin/sh\n{script}\n")
    os.chmod(folder / "git", 0o755)
    box.mp.setenv("PATH", str(folder))


# The change itself


def test_1_real_typescript(box):
    code, out, err = box.run()
    assert (code, err) == (0, "")
    files = [
        str(box.root / name) for name in ("src/dup.ts", "src/lib.ts", "src/uni.ts")
    ]
    assert out == json.dumps({"files": files, "places": 5, "repeats": 1}) + "\n"
    assert box.tree() == encoded(DONE)


def test_2_real_python(box):
    lib = (
        'def add_two(a, b):\n    """add_two adds."""\n    return a + b\n\n\n'
        "class Box:\n    def lid(self):\n        return add_two(1, 2)\n"
    )
    test = (
        "from pkg.lib import add_two as plus, Box\nfrom pkg import lib\n\n\ndef test_it():\n"
        f'    s = "{SMILE}"; assert (s, plus(1, 2), lib.add_two(3, 4), Box().lid())\n'
    )
    box.write({"pkg/lib.py": lib, "tests/test_lib.py": test})

    def total(line, start, end):
        return {**edit(line, start, end, "total"), "annotationId": "default"}

    def document(name, *edits):
        return {
            "textDocument": {"uri": box.uri(name), "version": None},
            "edits": list(edits),
        }

    raw = json.dumps(
        {
            "documentChanges": [
                document("pkg/lib.py", total(0, 4, 11), total(7, 15, 22)),
                document("tests/test_lib.py", total(0, 20, 27), total(5, 41, 48)),
            ]
        }
    )
    code, out, _ = box.run(old="add_two", new="total", raw=raw)
    assert (code, json.loads(out)["places"], json.loads(out)["repeats"]) == (0, 4, 0)
    expected = lib.replace("def add_two", "def total").replace(
        "return add_two", "return total"
    )
    assert box.tree()["pkg/lib.py"].decode() == expected
    assert box.tree()["tests/test_lib.py"].decode() == test.replace("add_two", "total")


def test_10_three_addresses_one_file(box):
    box.write({"src/a b@.ts": "addTwo addTwo\n"})
    base = box.uri("src")
    raw = json.dumps(
        {
            "changes": {
                base + "/a%20b%40.ts": [edit(0, 0, 6)],
                base + "/a%20b@.ts": [edit(0, 7, 13)],
                base + "/x/../a%20b@.ts": [edit(0, 7, 13)],
            }
        }
    )
    code, out, _ = box.run(raw=raw)
    assert code == 0
    assert json.loads(out) == {
        "files": [str(box.root / "src/a b@.ts")],
        "places": 2,
        "repeats": 1,
    }
    assert (box.root / "src/a b@.ts").read_text() == "sum sum\n"


@pytest.mark.parametrize(
    "wrong,line,held",
    [
        (edit(0, 15, 21), 1, " addTw"),
        (edit(0, 16, 23), 1, "addTwo("),
        (edit(1, 16, 22), 2, "functi"),
        (edit(0, 16, 6, last=1), 1, ""),
        (edit(9, 0, 6), 10, ""),
        (edit(3, 0, 6), 4, ""),  # one past the empty last line
        (edit(0, 500, 506), 1, ""),
        (edit(0, 16, 500), 1, ""),
    ],
)
def test_11_wrong_place(box, wrong, line, held):
    held = LIB.splitlines()[1][16:22] if held == "functi" else held
    edits = {**EDITS, "src/lib.ts": [wrong]}
    assert (
        box.refusal(edits=edits)
        == f"{box.root / 'src/lib.ts'} line {line} holds {held!r} where 'addTwo' was expected"
    )


@pytest.mark.parametrize("text", ["total", "sum2", "$sum", "#sum", "xsum", "sum$"])
def test_11_new_text_without_the_new_name(box, text):
    edits = {**EDITS, "src/lib.ts": [edit(0, 16, 22, text)]}
    expected = f"{box.root / 'src/lib.ts'} line 1 would become {text!r}, without 'sum'"
    assert box.refusal(edits=edits) == expected


@pytest.mark.parametrize(
    "edits,line",
    [
        ([edit(0, 1, 8), edit(0, 2, 8)], 1),  # the first starts inside the emoji
        ([edit(0, 2, 8), edit(-1, 2, 8)], 0),  # a line before the first
    ],
)
def test_11_position_that_is_not_in_the_file(box, edits, line):
    box.write({"src/o.ts": f"{SMILE}addTwo"})
    expected = (
        f"{box.root / 'src/o.ts'} line {line} holds '' where 'addTwo' was expected"
    )
    assert box.refusal(edits={"src/o.ts": edits}) == expected


@pytest.mark.parametrize("char,units", [("\uffff", 1), ("\U00010000", 2)])
def test_11_positions_count_utf16_units(box, char, units):
    box.write({"src/o.ts": f"{char} addTwo\n"})
    code, _, err = box.run(edits={"src/o.ts": [edit(0, units + 1, units + 7)]})
    assert code == 0, err
    assert box.tree()["src/o.ts"] == f"{char} sum\n".encode()


def test_11_past_the_end_holds_nothing_whatever_the_name(box):
    assert (
        box.refusal(old="XXXX", edits={"src/lib.ts": [edit(9, 0, 4)]})
        == f"{box.root / 'src/lib.ts'} line 10 holds '' where 'XXXX' was expected"
    )


def test_12_two_changes_in_one_place(box):
    edits = {**EDITS, "src/lib.ts": [edit(0, 16, 22), edit(0, 16, 22, "sum: addTwo")]}
    assert (
        box.refusal(edits=edits)
        == f"{box.root / 'src/lib.ts'} line 1 has two different changes in one place"
    )


def test_13_overlap(box):
    box.write({"src/o.ts": "aaaa\n"})
    edits = {"src/o.ts": [edit(0, 0, 2, "b"), edit(0, 1, 3, "b")]}
    expected = f"{box.root / 'src/o.ts'} line 1 holds 'aa' only inside a longer name"
    assert box.refusal(old="aa", new="b", edits=edits) == expected


@pytest.mark.parametrize(
    "old,new", [("$a", "_b$"), ("#x", "#yy"), ("\u00e9t\u00e9", "z9"), ("a", "b")]
)
def test_17_good_names_and_line_ends(box, old, new):
    text = f"\ufeff{old};\r{old}\n\n{SMILE}{SMILE}{old} {old}"
    size = len(old)
    box.write({"src/n.ts": text})
    edits = [
        edit(3, 5 + size, 5 + 2 * size, new),
        edit(0, 1, 1 + size, new),
        edit(1, 0, size, new),
        edit(3, 4, 4 + size, new),
    ]
    code, _, err = box.run(old=old, new=new, edits={"src/n.ts": edits})
    assert code == 0, err
    assert box.tree()["src/n.ts"].decode() == text.replace(old, new)


@pytest.mark.parametrize(
    "text,start",
    [
        ("$addTwo\n", 1),
        ("addTwo$\n", 0),
        ("addTwoMore\n", 0),
        ("xaddTwo\n", 1),
        ("\u00e9addTwo", 1),
        ("addTwo2", 0),
    ],
)
def test_24_inside_a_longer_name(box, text, start):
    box.write({"src/o.ts": text})
    edits = {**EDITS, "src/o.ts": [edit(0, start, start + 6)]}
    expected = (
        f"{box.root / 'src/o.ts'} line 1 holds 'addTwo' only inside a longer name"
    )
    assert box.refusal(edits=edits) == expected


# What may not change


@pytest.mark.parametrize(
    "rule",
    [
        "Edit(~/code/app/src/lib.ts)",
        "Write(~/code/app/src/**)",
        "Read(~/code/**/lib.ts)",
        "Edit(~/code/app/src)",
        "Edit(~/code/*/s*c/l*.ts)",
        "Edit(~/**)",
        "Edit(//**/src/lib.ts)",
        "Edit(//**/lib.ts)",
        "Edit",
        "Write",
        "Edit(~/link/src/lib.ts)",
        "Edit(~/code/app/**/src/lib.ts)",
        "Edit(~/code/app/s**/l*b.ts)",
    ],
)
def test_3_protected(box, rule):
    (box.home / "link").symlink_to(box.root)
    box.deny("Bash(rm *)", rule, "Edit(~/other/**)")
    reason = box.refusal()
    assert reason.startswith("protected: ")
    assert f"{box.root / 'src/lib.ts'} ({rule})" in reason


def test_104_rules_already_read(box):
    file = box.home / "rules.json"
    box.args = lambda old, new: [
        *("--checkout", str(box.root), "--rules", str(file)),
        *("--old", old, "--new", new),
    ]
    file.write_text(json.dumps([[f"{box.root}/src/lib.ts", "Edit(~/gone/lib.ts)"]]))
    try:
        reason = box.refusal()
    except SystemExit:
        pytest.fail(f"--rules isn't taken: {box.cap.readouterr().err}")
    assert f"{box.root / 'src/lib.ts'} (Edit(~/gone/lib.ts))" in reason
    file.write_text("[]")
    assert box.run()[0] == 0


def test_121_rules_read_under_a_locale_without_utf_8(box):
    file = box.home / "rules.json"
    box.args = lambda old, new: [
        *("--checkout", str(box.root), "--rules", str(file)),
        *("--old", old, "--new", new),
    ]
    rules = [[f"{box.root}/src/lib.ts", "Edit(~/é/lib.ts)"]]
    file.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    before = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        reason = box.refusal()
    finally:
        locale.setlocale(locale.LC_CTYPE, before)
    assert reason.startswith("protected: ")


@pytest.mark.parametrize(
    "rule,name",
    [
        ("Edit(~/code/app/dirX)", "dirX/x.ts"),
        ("Edit(~/code/app/my docs/a b*)", "my docs/a b1.ts"),
        ("Edit(~/code/app/*y docs/x.ts)", "my docs/x.ts"),
    ],
)
def test_3_names_with_spaces_and_capitals(box, rule, name):
    box.write({name: "addTwo\n"})
    box.deny(rule)
    reason = box.refusal(edits={name: [edit(0, 0, 6)]})
    assert reason == f"protected: {box.root / name} ({rule})"


@pytest.mark.parametrize("folder", ["odd [x] ", "st*r", "q?", "back\\slash"])
def test_3_link_to_a_folder_with_pattern_characters(box, folder):
    box.write({f"{folder}/x.ts": "addTwo\n"})
    (box.home / "odd").symlink_to(box.root / folder)
    box.deny("Edit(~/odd)")
    reason = box.refusal(edits={f"{folder}/x.ts": [edit(0, 0, 6)]})
    assert reason == f"protected: {box.root / folder / 'x.ts'} (Edit(~/odd))"


@pytest.mark.parametrize(
    "rule",
    [
        "Edit(~/code/app/src/*/lib.ts)",
        "Edit(~/code/app/src/li)",
        "Edit(~/code/app/lib.ts)",
        "NotebookEdit",
        "Edit(~/code/app/src/l.b.ts)",
        "Edit(~/code/app/src/lib.ts/**)",
        "Edit(~/code/app/src/*ib)",
        "Edit(~/code/*/lib.ts)",
        "Edit(//src/lib.ts)",
        "Edit(//src)",  # only the src at the top of the disk
        "Bash(cat Edit(~/code/**))",
        "mcp__server__*",
    ],
)
def test_4_not_protected(box, rule):
    box.deny(rule)
    assert box.run()[0] == 0
    assert box.tree() == encoded(DONE)


def test_5_second_settings_and_every_bad_file_named(box):
    rules = ["Edit(~/code/app/src/lib.ts)", "Edit(~/code/app/src/dup.ts)"]
    box.sets.append(box.settings("b.json", rules))
    assert box.refusal() == (
        f"protected: {box.root / 'src/dup.ts'} ({rules[1]}), {box.root / 'src/lib.ts'} ({rules[0]})"
    )


@pytest.mark.parametrize(
    "rule",
    [
        "Edit(src/**)",
        "Edit(/src/**)",
        "Edit(./src)",
        "Edit(*.ts)",
        "Edit(~/code/[ab])",
        "Edit(~/code/{a,b})",
        "Edit(~/code/!x)",
        "Edit(~/code/a\\b)",
        "Edit()",
        "Edit(~/code/ap?/s*c)x",
        "Write(~/code",
        "Read ~/code",
        "edit(~/code/**)",
        "*",
        " Edit(~/code/**)",
        "Edit(~/code/**) ",
        "",
        "Edit(~/code/**/src/)",
        "Edit(~/code/*/)",
        "Edit(~/code/*//src)",
        "Edit(~/code/**/./src)",
        "Edit(~/code/app/../app)",
        "Edit(~/)",
        "Edit(//)",
        "Edit(~/code/a\nb)",
        "Edit(~/code/app/src/lib.ts )",
        "Edit(~/code/app/src/** )",
        "Edit(~/code/app/src/l?b.ts)",
        "Edit(~/code/a\x7fb)",
    ],
)
def test_6_unreadable_rule(box, rule):
    box.deny(rule)
    shown = rule.replace("\n", "\\n").replace("\x7f", "\\x7f")
    assert box.refusal() == f"cannot read the rule {shown}"


def test_6_rule_through_a_link_with_a_line_end(box):
    (box.home / "two\nlines").mkdir()
    (box.home / "link").symlink_to("two\nlines")
    box.deny("Edit(~/link/x)")
    assert box.refusal() == "cannot read the rule Edit(~/link/x)"


@pytest.mark.parametrize(
    "text",
    [
        None,
        "{",
        "[]",
        '{"permissions": []}',
        '{"permissions": {"deny": 3}}',
        '{"permissions": {"deny": [3]}}',
        "\xff",
        '{"permissions": {"deny": "Edit(~/code/**)"}}',
        '{"permissions": {"deny": {"Edit": 1}}}',
    ],
)
def test_7_unreadable_settings(box, text):
    path = box.home / "bad.json"
    if text is not None:
        path.write_bytes(text.encode("latin-1"))
    box.sets.append(str(path))
    reason = box.refusal()
    assert reason.startswith(f"cannot read the settings {path}: ")
    if text is not None and '"deny"' in text:
        assert reason == f"cannot read the settings {path}: deny is not a list of rules"


def test_7_settings_with_a_byte_order_mark_are_read(box):
    rule = "Edit(~/code/app/src/lib.ts)"
    box.deny(rule)
    path = box.home / "a.json"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert box.refusal() == f"protected: {box.root / 'src/lib.ts'} ({rule})"


@pytest.mark.parametrize("text", ["{}", '{"permissions": {}}'])
def test_8_no_rules_is_fine(box, text):
    (box.home / "a.json").write_text(text)
    assert box.run()[0] == 0


@pytest.mark.parametrize("rule", ["Bash", "Edit(~/other/**)"])
def test_9_outside_and_git(box, rule):
    box.deny(rule)
    bad = {
        "../app2/x.ts": f"outside {box.root}",
        "../x.ts": f"outside {box.root}",
        ".git/hooks/x.ts": "inside .git",
        "sub/.git/x.ts": "inside .git",
    }
    for name, why in bad.items():
        box.write({name: "addTwo\n"})
        reason = box.refusal(edits={**EDITS, name: [edit(0, 0, 6)]})
        assert reason == f"protected: {os.path.realpath(box.root / name)} ({why})"
        assert (box.root / name).read_text() == "addTwo\n"
    (box.root / "src/out.ts").symlink_to(box.root / "../x.ts")
    reason = box.refusal(edits={**EDITS, "src/out.ts": [edit(0, 0, 6)]})
    assert (
        reason
        == f"protected: {os.path.realpath(box.root / '../x.ts')} (outside {box.root})"
    )
    box.write({".github/x.ts": "addTwo\n"})
    assert box.run(edits={".github/x.ts": [edit(0, 0, 6)]})[0] == 0


def test_9_a_checkout_below_a_git_folder_is_not_inside_git(box):
    box.root = box.home / ".git/app"
    box.write(FILES)
    code, _, err = box.run()
    assert (code, err) == (0, "")
    assert box.tree() == encoded(DONE)


@pytest.mark.parametrize(
    "folder,checkout,works",
    [
        ("home/code", "app", True),
        ("home/code/app/src", "..", True),
        ("home", "near", True),
        ("home", "code/app/", True),
        ("home", "app", False),
        ("home", "code/app/src/lib.ts", False),
    ],
)
def test_27_how_the_checkout_is_named(box, tmp_path, folder, checkout, works):
    (box.home / "near").symlink_to(box.root)
    box.mp.chdir(tmp_path / folder)
    root, box.root = box.root, checkout
    raw = json.dumps(
        {"changes": {(root / name).as_uri(): found for name, found in EDITS.items()}}
    )
    code, _, err = box.run(raw=raw)
    box.root = root
    if works:
        assert (code, err) == (0, "")
        assert box.tree() == encoded(DONE)
    else:
        used = os.path.realpath(tmp_path / folder / checkout)
        assert code == 1 and err.startswith(
            f"{REFUSED}cannot use the checkout {used}: "
        )
        assert box.tree() == encoded(FILES)


@pytest.mark.parametrize(
    "link,target,name",
    [
        ("src/l.ts", "lib.ts", "src/l.ts"),
        ("safe", "src", "safe/lib.ts"),
        ("src/self", "..", "src/self/src/lib.ts"),
    ],
)
def test_28_link_inside_the_checkout(box, link, target, name):
    (box.root / link).symlink_to(target)
    edits = {name: [edit(0, 16, 22)]}
    expected = f"protected: {box.root / name} (a link to {box.root / 'src/lib.ts'})"
    assert box.refusal(edits=edits) == expected
    box.deny(f"Edit(~/code/app/{name})")
    assert (
        box.refusal(edits=edits)
        == f"protected: {box.root / 'src/lib.ts'} (Edit(~/code/app/{name}))"
    )
    assert (box.root / link).is_symlink()


def test_28_link_from_outside(box):
    (box.home / "l.ts").symlink_to(box.root / "src/lib.ts")
    expected = f"protected: {box.home / 'l.ts'} (a link to {box.root / 'src/lib.ts'})"
    assert box.refusal(edits={"../../l.ts": [edit(0, 16, 22)]}) == expected


@pytest.mark.parametrize(
    "rule",
    [
        "Read(//**/.env)",
        "Edit(~/near/hop/**)",
        "Edit(~/near/hop/src/lib.ts)",
        "Edit(~/near/h*p/**)",
        "Edit(~/n*/hop/src/**)",
        "Edit(~/far/h*p/**)",
        "Edit(~/code/a*/src/lib.ts)",
    ],
)
def test_29_address_through_a_linked_checkout(box, rule):
    """The rule may name the checkout by its links or by its real path."""
    box.write({".env": "addTwo\n"})
    (box.home / "far").mkdir()
    (box.home / "near").symlink_to("far")
    (box.home / "far/hop").symlink_to(box.root)
    at = "far/hop" if "far" in rule else "near/hop"
    edits = {**EDITS, ".env": [edit(0, 0, 6)]}
    raw = json.dumps(
        {
            "changes": {
                (box.home / at / name).as_uri(): found for name, found in edits.items()
            }
        }
    )
    box.deny(rule)
    assert f"({rule})" in box.refusal(raw=raw)
    box.deny()
    assert box.run(raw=raw)[0] == 0


def test_31_read_only(box):
    os.chmod(box.root / "src/lib.ts", 0o444)
    assert box.refusal() == f"{box.root / 'src/lib.ts'} is read-only"


def test_38_other_git_settings_do_not_count(box):
    """A repository's own ignore file, or git's variables, can't switch a rule off."""
    subprocess.run(["git", "init", "-q", str(box.root)], check=True)
    box.write({".gitignore": "!*\n!**/lib.ts\n"})
    box.mp.setenv("GIT_DIR", str(box.root / ".git"))
    box.mp.setenv("GIT_WORK_TREE", str(box.root))
    (box.home / ".gitconfig").write_text("[core\n")
    box.deny("Edit(~/code/app/src/lib.ts)")
    assert (
        box.refusal()
        == f"protected: {box.root / 'src/lib.ts'} (Edit(~/code/app/src/lib.ts))"
    )


def test_38_the_users_own_ignore_file_does_not_count(box):
    """Git reads this file even when it is told to skip the user's configuration."""
    box.mp.delenv("XDG_CONFIG_HOME", raising=False)
    (box.home / ".config/git").mkdir(parents=True)
    (box.home / ".config/git/ignore").write_text("\n*.ts\n")
    box.deny("Read(//**/.env)", "Edit(~/other/**)")
    code, out, _ = box.run()
    assert code == 0 and str(box.root / "src/lib.ts") in json.loads(out)["files"]


def ignoring_case(box):
    """A configuration under which git would let a rule for LIB.ts protect lib.ts."""
    box.deny("Edit(~/code/app/src/LIB.ts)")
    path = box.home / "any-case"
    path.write_text("[core]\n\tignoreCase = true\n")
    return path


def test_38_the_users_git_configuration_does_not_count(box):
    ignoring_case(box).rename(box.home / ".gitconfig")
    code, _, err = box.run()
    assert (code, err) == (0, "")


@pytest.mark.parametrize(
    "variable,value",
    [("GIT_CONFIG_SYSTEM", "any-case"), ("GIT_TEMPLATE_DIR", "template")],
)
def test_38_what_the_machine_gives_git_does_not_count(box, tmp_path, variable, value):
    """A git that brings the machine's own configuration or template unless told not to."""
    path = ignoring_case(box)
    (box.home / "template").mkdir()
    (box.home / "template/config").write_bytes(path.read_bytes())
    real = shutil.which("git")
    fake_git(
        box,
        tmp_path,
        f': "${{{variable}:={box.home / value}}}"\nexport {variable}\nexec {real} "$@"',
    )
    code, _, err = box.run()
    assert (code, err) == (0, "")


def test_39_ignored_files_are_changed_and_listed(box):
    subprocess.run(["git", "init", "-q", str(box.root)], check=True)
    box.write({".gitignore": "dist/\n", "dist/x.ts": "addTwo\n"})
    code, out, _ = box.run(edits={"dist/x.ts": [edit(0, 0, 6)]})
    assert code == 0 and json.loads(out)["files"] == [str(box.root / "dist/x.ts")]


# What can't be read


@pytest.mark.parametrize(
    "raw,reason",
    [
        ("", "cannot read the change: JSONDecodeError: "),
        ("null", "cannot read the change: AttributeError: "),
        ("[]", "cannot read the change: AttributeError: "),
        ("{}", "the language server returned no changes"),
        ('{"changes": null}', "the language server returned no changes"),
        ('{"changes": {"file:///x": []}}', "the language server returned no changes"),
        (
            '{"documentChanges": [], "changes": {"file:///x": [{}]}}',
            "the language server returned no changes",
        ),
        (
            '{"documentChanges": [{"kind": "rename", "oldUri": "file:///a", "newUri": "file:///b"}]}',
            "it would rename a file",
        ),
        (
            '{"changes": {"untitled:x": [{}]}}',
            "not a file on this computer: untitled:x",
        ),
        ('{"changes": {"ftp:///x": [{}]}}', "not a file on this computer: ftp:///x"),
        (
            '{"changes": {"file://host/x": [{}]}}',
            "not a file on this computer: file://host/x",
        ),
        ('{"changes": {"file:x": [{}]}}', "not a file on this computer: file:x"),
        (
            '{"changes": {"file:///x?a": [{}]}}',
            "not a file on this computer: file:///x?a",
        ),
        (
            '{"changes": {"file:///x#a": [{}]}}',
            "not a file on this computer: file:///x#a",
        ),
    ],
)
def test_14_unreadable_change(box, raw, reason):
    found = box.refusal(raw=raw)
    assert found.startswith(reason) if reason.endswith(": ") else found == reason


def test_15_bad_edit_shape_and_missing_file(box):
    assert (
        box.refusal(edits={"src/lib.ts": [{"newText": "sum"}]})
        == "cannot read the change: KeyError: 'range'"
    )
    reason = box.refusal(edits={**EDITS, "src/gone.ts": [edit(0, 0, 6)]})
    assert (
        reason.startswith("cannot read the change: FileNotFoundError: ")
        and "src/gone.ts" in reason
    )
    box.write({"src/bin.ts": b"addTwo \xff\n"})
    reason = box.refusal(edits={**EDITS, "src/bin.ts": [edit(0, 0, 6)]})
    assert reason == f"{box.root / 'src/bin.ts'} is not UTF-8 text"


@pytest.mark.parametrize("name", ["", "a b", "1a", "a.b", "a-b", "a\n", "##a", "#"])
def test_16_names(box, name):
    assert box.refusal(new=name) == f"not a single name: {name!r}"
    assert box.refusal(old=name) == f"not a single name: {name!r}"


@pytest.mark.parametrize("char", ["\u2028", "\u2029"])
def test_30_line_separator(box, char):
    # real: TypeScript's edits for the function abc
    box.write(
        {
            "src/sep.ts": f"export function abc() {{}}\nconst s = 'a{char}b';\nabc();\nabc: while (s) {{ break; }}\n"
        }
    )
    edits = {"src/sep.ts": [edit(0, 16, 19, "xyz"), edit(3, 0, 3, "xyz")]}
    assert box.refusal(old="abc", new="xyz", edits=edits) == (
        f"{box.root / 'src/sep.ts'} holds a U+2028 or U+2029 line separator, which language servers count differently"
    )


def test_37_git_fails(box, tmp_path):
    box.deny("Edit(~/other/**)")
    fake_git(box, tmp_path, "echo broken >&2\necho again >&2\nexit 128")
    assert box.refusal() == "git could not check the rules: broken\\nagain"


def test_37_git_is_missing(box, tmp_path):
    box.deny("Edit(~/other/**)")
    box.mp.setenv("PATH", str(tmp_path / "none"))
    assert (
        box.refusal()
        == "git could not check the rules: [Errno 2] No such file or directory: 'git'"
    )


# When a write fails


def swaps(box, act):
    """Call ``act`` with the number of each swap, just before it happens."""
    real, seen = os.replace, []

    def replace(source, target):
        seen.append(target)
        act(len(seen))
        real(source, target)

    box.mp.setattr(os, "replace", replace)


def fail_at(*numbers, error=None):
    def act(number):
        if number in numbers:
            raise error or OSError(28, "No space left on device")

    return act


def kept(box, err):
    """The one file kept aside, which the message has to name, beside the file it came from."""
    path = Path(err.split("its old content is in ")[1].split(")")[0])
    assert path.parent == box.root / "src"
    assert path.name.startswith(".safe-rename-") and path.name.endswith(".old")
    return path


def test_18_mode_kept(box):
    os.chmod(box.root / "src/lib.ts", 0o755)
    os.chmod(box.root / "src/dup.ts", 0o600)
    assert box.run()[0] == 0
    modes = [
        stat.S_IMODE(os.stat(box.root / name).st_mode)
        for name in ("src/lib.ts", "src/dup.ts")
    ]
    assert modes == [0o755, 0o600]


def test_19_middle_swap_fails(box):
    swaps(box, fail_at(2, error=OSError(16, "Device or resource busy")))
    assert box.run() == (
        3,
        "",
        f"{FAILED}OSError: [Errno 16] Device or resource busy\n",
    )
    assert box.tree() == encoded(FILES)


def test_20_file_changed_meanwhile(box):
    swaps(
        box,
        lambda number: number == 1 and (box.root / "src/uni.ts").write_text("mine\n"),
    )
    expected = f"{FAILED}OSError: {box.root / 'src/uni.ts'} changed during the rename\n"
    assert box.run() == (3, "", expected)
    assert box.tree() == {**encoded(FILES), "src/uni.ts": b"mine\n"}


def test_21_cannot_put_back(box):
    swaps(box, fail_at(3, 4))
    code, out, err = box.run()
    assert (code, out) == (4, "")
    old = kept(box, err)
    assert err == (
        "safe-rename: failed (OSError: [Errno 28] No space left on device) and could not put back: "
        f"{box.root / 'src/dup.ts'} (its old content is in {old})\n"
    )
    assert box.tree() == {
        **encoded(FILES),
        "src/dup.ts": DONE["src/dup.ts"].encode(),
        str(old.relative_to(box.root)): DUP.encode(),
    }


def test_21_every_file_that_cannot_be_put_back_is_named(box):
    swaps(box, fail_at(3, 4, 5))
    code, _, err = box.run()
    assert code == 4
    assert f"), {box.root / 'src/lib.ts'} (its old content is in " in err


def test_32_changed_after_its_swap(box):
    def act(number):
        if number == 3:
            (box.root / "src/dup.ts").write_text("mine\n")
            raise OSError(28, "No space left on device")

    swaps(box, act)
    code, out, err = box.run()
    old = kept(box, err)
    assert (code, out) == (4, "")
    assert err.count("src/dup.ts") == 1 and "src/lib.ts" not in err
    assert box.tree() == {
        **encoded(FILES),
        "src/dup.ts": b"mine\n",
        str(old.relative_to(box.root)): DUP.encode(),
    }


@pytest.mark.parametrize(
    "number", [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM]
)
def test_33_asked_to_stop_midway(box, number):
    heard = []
    before = signal.signal(number, lambda *_: heard.append(number))
    try:
        swaps(box, lambda swap: swap == 2 and os.kill(os.getpid(), number))
        assert box.run()[0] == 0 and heard == []
        assert box.tree() == encoded(DONE)
        os.kill(os.getpid(), number)
        assert heard == [number]
    finally:
        signal.signal(number, before)


class Stopping(io.StringIO):
    """An output that is asked to stop as the answer is written to it."""

    def __init__(self, number):
        super().__init__()
        self.number = number

    def write(self, text):
        os.kill(os.getpid(), self.number)
        return super().write(text)


@pytest.mark.parametrize("number", safe_rename.STOPS)
def test_33_asked_to_stop_before_the_answer(box, number):
    heard = []
    before = signal.signal(number, lambda *_: heard.append(number))
    try:
        answer = Stopping(number)
        box.mp.setattr(sys, "stdout", answer)
        assert box.run()[0] == 0 and heard == []
        assert json.loads(answer.getvalue())["places"] == 5
    finally:
        signal.signal(number, before)


def test_34_any_failure_is_undone(box):
    swaps(box, fail_at(2, error=MemoryError("full")))
    assert box.run() == (3, "", f"{FAILED}MemoryError: full\n")
    assert box.tree() == encoded(FILES)


def test_35_another_rename_is_running(box):
    answers = []
    swaps(
        box,
        lambda number: (
            number == 1
            and answers.append(box.run(edits={"src/uni.ts": EDITS["src/uni.ts"]}))
        ),
    )
    assert box.run()[0] == 0
    assert answers == [(1, "", f"{REFUSED}another rename is running in {box.root}\n")]
    assert box.tree() == encoded(DONE)
    assert (
        box.run(
            old="sum", new="addTwo", edits={"src/lib.ts": [edit(0, 16, 19, "addTwo")]}
        )[0]
        == 0
    )


def test_36_not_on_the_disk_yet(box):
    def fsync(_):
        raise OSError(5, "Input/output error")

    box.mp.setattr(os, "fsync", fsync)
    assert box.run() == (3, "", f"{FAILED}OSError: [Errno 5] Input/output error\n")
    assert box.tree() == encoded(FILES)


def test_22_folder_not_writable(box):
    box.write({"locked/x.ts": "addTwo\n"})
    before = box.tree()
    os.chmod(box.root / "locked", 0o555)
    try:
        code, out, err = box.run(edits={**EDITS, "locked/x.ts": [edit(0, 0, 6)]})
    finally:
        os.chmod(box.root / "locked", 0o755)
    assert (code, out) == (3, "") and err.startswith(f"{FAILED}PermissionError: ")
    assert box.tree() == before


def test_25_disk_full_while_writing(box):
    real, modes = os.chmod, []

    def chmod(path, mode):
        modes.append(path)
        if len(modes) == 2:
            raise OSError(28, "No space left on device")
        real(path, mode)

    box.mp.setattr(os, "chmod", chmod)
    assert box.run() == (
        3,
        "",
        f"{FAILED}OSError: [Errno 28] No space left on device\n",
    )
    assert box.tree() == encoded(FILES)


# As a program


def test_23_as_a_program(box):
    raw = box.change({"src/lib.ts": [edit(0, 16, 22)]})
    command = [sys.executable, str(SCRIPT), *box.args()]
    done = subprocess.run(
        command, input=raw, capture_output=True, text=True, timeout=20
    )
    assert done.returncode == 0 and json.loads(done.stdout)["places"] == 1
    without = command[: command.index("--settings")]
    assert (
        subprocess.run(
            without, input=raw, capture_output=True, text=True, timeout=20
        ).returncode
        == 2
    )


@pytest.mark.parametrize("missing", ["--checkout", "--settings", "--old", "--new"])
def test_23_every_argument_is_needed(box, missing):
    args = box.args()
    at = args.index(missing)
    del args[at : at + 2]
    with pytest.raises(SystemExit) as stop:
        safe_rename.main(args)
    assert stop.value.code == 2
    said = f"the following arguments are required: {missing}\n"
    if missing == "--settings":
        said = "one of the arguments --settings --rules is required\n"
    assert said in box.cap.readouterr().err


def test_23_help_says_what_it_does(box):
    with pytest.raises(SystemExit) as stop:
        safe_rename.main(["--help"])
    assert stop.value.code == 0
    assert (
        "Apply a language server's proposed rename completely, or change nothing."
        in box.cap.readouterr().out
    )


def test_26_run_from_the_file_itself(box):
    box.mp.setattr(
        sys, "stdin", io.StringIO(box.change({"src/lib.ts": [edit(0, 16, 22)]}))
    )
    box.mp.setattr(sys, "argv", [str(SCRIPT), *box.args()])
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert stop.value.code == 0 and json.loads(box.cap.readouterr().out)["places"] == 1


def test_40_the_program_with_nobody_listening(box):
    read, write = os.pipe()
    os.close(read)
    done = subprocess.run(
        [sys.executable, str(SCRIPT), *box.args()],
        input=box.change({"src/lib.ts": [edit(0, 16, 22)]}),
        stdout=write,
        stderr=subprocess.PIPE,
        text=True,
        timeout=20,
    )
    os.close(write)
    assert (done.returncode, done.stderr) == (0, "")
    assert (box.root / "src/lib.ts").read_text() == DONE["src/lib.ts"]


def test_40_output_closed_under_it(box):
    read, write = os.pipe()
    os.close(read)
    with os.fdopen(write, "w") as closed:
        box.mp.setattr(sys, "stdout", closed)
        assert box.run()[0] == 0
    assert box.tree() == encoded(DONE)


def test_40_no_error_stream_keeps_the_output_clean(box):
    box.mp.setattr(sys, "stderr", None)
    assert box.run(new="a b") == (1, "", "")
