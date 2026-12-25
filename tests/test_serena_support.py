"""The Serena adapter's own work, with real files, real git, a real agent process and the real safe_rename."""

import json
import locale
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from tools import serena_support as support

LIB = "export function addTwo(a, b) {\n  return a + b;\n}\n"
USE = "import { addTwo } from './lib';\naddTwo(1, 2);\n"


def git(where, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=where, check=True, capture_output=True)


def put(root, files):
    for name, text in files.items():
        Path(root, name).parent.mkdir(parents=True, exist_ok=True)
        Path(root, name).write_text(text)


class Server:
    """Stands in for a language server: knows some files from disk and every open file as it was when opened."""

    def __init__(self, root, knows=(), before_answer=lambda count: None):
        self.root, self.knows, self.before, self.open_now, self.asked, self.seconds = root, knows, before_answer, {}, 0, 30

    def left(self):
        return self.seconds

    def covers(self, file):
        return file.endswith(".ts") and not file.startswith("dist/")

    @contextmanager
    def open(self, file):
        self.open_now[file] = Path(self.root, file).read_text()
        yield
        del self.open_now[file]

    def ask(self):
        self.asked += 1
        changes = {}
        for file in {*self.open_now, *self.knows}:
            # like TypeScript, it doesn't count a byte order mark in a file that isn't open
            text = self.open_now.get(file) or Path(self.root, file).read_text().lstrip("\ufeff")
            edits = [
                {"range": {"start": {"line": n, "character": m.start()}, "end": {"line": n, "character": m.end()}}, "newText": "sum"}
                for n, line in enumerate(text.split("\n"))
                for m in re.finditer(r"\baddTwo\b(?!['\"])", line.split("//")[0])
            ]
            if edits:
                changes[Path(self.root, file).as_uri()] = edits
        self.before(self.asked)
        return {"changes": changes} if changes else None


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A checkout, an agent's home with an empty rule file, and a way to start agents."""
    root, home = tmp_path / "co", tmp_path / "home"
    put(root, {"src/lib.ts": LIB, "src/use.ts": USE})
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "t")
    put(home, {".claude/settings.json": "{}"})
    monkeypatch.setattr(support, "MANAGED", tmp_path / "managed")
    monkeypatch.setenv("HOME", str(tmp_path / "other-home"))
    started = []

    class Box:
        pass

    def agent(*flags, cwd=root, program="claude", **env):
        # a shell that waits, under the name an agent runs by
        p = subprocess.Popen(
            [program, "-c", "echo; read x", program, *flags],
            executable="/bin/sh",
            cwd=cwd,
            env={k: v for k, v in {"HOME": str(home), **env}.items() if v is not None},  # None leaves a variable out
            stdin=-1,
            stdout=-1,
        )
        p.stdout.readline()
        started.append(p)
        return p.pid

    Box.root, Box.home, Box.tmp, Box.agent = root, home, tmp_path, staticmethod(agent)
    yield Box
    for p in started:
        p.communicate()


def ask(box, agent=None, server=None, name="addTwo", file="src/lib.ts", new="sum"):
    return support.rename(server or Server(str(box.root)), str(box.root), asker(agent or box.agent()), name, file, new)


def asker(pid):
    """An agent's rules as the front sends them."""
    sent = json.loads(json.dumps(support.meta(support.asking(pid))))
    assert support.ASKER in sent, f"the agent's rules aren't sent: {sent}"
    return sent[support.ASKER]


def content(box):
    return {str(p.relative_to(box.root)): p.read_text() for p in box.root.rglob("*") if p.is_file() and ".git" not in p.parts}


def refused(box, match, **how):
    before = content(box)
    with pytest.raises(support.RenameError, match=match):
        ask(box, **how)
    assert content(box) == before


def deny(file):
    return json.dumps({"permissions": {"deny": [f"Edit(/{file})"]}})


def test_01_every_file_that_holds_the_name(box):
    put(box.root, {"src/new.ts": USE, "src/other.ts": "const x = 1;\n"})
    server = Server(str(box.root))
    assert ask(box, server=server) == "Renamed addTwo to sum: 5 places in 3 files. No line still holds the old name."
    assert content(box) == {
        "src/lib.ts": LIB.replace("addTwo", "sum"),
        "src/use.ts": USE.replace("addTwo", "sum"),
        "src/new.ts": USE.replace("addTwo", "sum"),
        "src/other.ts": "const x = 1;\n",
    }
    assert server.open_now == {}


def test_02_a_file_only_the_server_knows_is_opened_and_asked_again(box):
    put(box.root, {".gitignore": "gen.ts\n", "gen.ts": "\ufeffaddTwo(1);\n"})
    assert ask(box, server=Server(str(box.root), knows=["gen.ts"])).startswith("Renamed addTwo to sum: 4 places in 3 files.")
    assert content(box)["gen.ts"] == "\ufeffsum(1);\n"


def test_03_a_file_that_starts_to_hold_the_name(box):
    server = Server(str(box.root), before_answer=lambda n: n == 1 and put(box.root, {"src/late.ts": USE}))
    assert "5 places in 3 files" in ask(box, server=server)
    assert content(box)["src/late.ts"] == USE.replace("addTwo", "sum")


def test_04_edited_while_the_server_answers(box):
    server = Server(str(box.root), before_answer=lambda n: put(box.root, {"src/use.ts": USE + "// more\n", "src/lib.ts": LIB + "\n"}))
    with pytest.raises(support.RenameError, match=r"^nothing changed: edited while the rename was worked out: src/lib.ts, src/use.ts. Ask again$"):
        ask(box, server=server)
    assert content(box) == {"src/use.ts": USE + "// more\n", "src/lib.ts": LIB + "\n"}


def test_05_at_most_300_files(box):
    put(box.root, {f"many/{n}.ts": "addTwo;\n" for n in range(298)})
    put(box.root, {"notes/a.md": "addTwo\n"})
    assert "301 places in 300 files" in ask(box)
    git(box.root, "checkout", "-q", ".")
    put(box.root, {f"many/{n}.ts": "addTwo;\n" for n in range(299)})
    refused(box, "^nothing changed: 301 code files hold the name addTwo, and a rename checks 300 at most$")


def test_06_the_server_gives_no_change(box):
    put(box.root, {"src/lib.ts": "'addTwo'\n", "src/use.ts": "\n"})
    refused(box, "^nothing changed: the language server gave no change for this name$")


def test_07_a_file_that_is_gone(box):
    refused(box, "^nothing changed: can't read src/gone.ts: No such file or directory$", file="src/gone.ts")


def test_08_a_file_outside_the_checkout(box):
    put(box.tmp, {"out.ts": USE})
    refused(box, "refused, nothing changed: .*out.ts", server=Server(str(box.root), knows=["../out.ts"]))
    assert (box.tmp / "out.ts").read_text() == USE


def test_09_document_changes_are_read_too(box):
    put(box.root, {".gitignore": "gen é.ts\n", "gen é.ts": "\ufeffaddTwo(1);\n"})

    class Python(Server):
        def ask(self):
            return {"documentChanges": [{"textDocument": {"uri": u, "version": None}, "edits": e} for u, e in super().ask()["changes"].items()]}

    assert "4 places in 3 files" in ask(box, server=Python(str(box.root), knows=["gen é.ts"]))


def test_10_a_change_that_moves_a_file(box):
    class Mover(Server):
        def ask(self):
            return {"documentChanges": [{"kind": "rename", "oldUri": "file:///a", "newUri": "file:///b"}]}

    refused(box, "refused, nothing changed", server=Mover(str(box.root)))


def test_11_a_method_with_a_number(box):
    assert "3 places" in ask(box, name="Some/addTwo[1]")


def place(box, where):
    target, text = box.root / "src/use.ts", deny(box.root / "src/use.ts")
    flags, how = (), {}
    if where in ("user", "config"):
        folder = {"user": box.home / ".claude", "config": box.tmp / "conf"}[where]
        put(folder, {"settings.json": text})
        how = {"CLAUDE_CONFIG_DIR": str(folder)} if where == "config" else {}
    elif where.startswith("managed"):
        put(box.tmp, {where: text})
    elif where.startswith(".claude"):
        put(box.root, {where: text})
        how = {"cwd": box.root / "src"}
    elif where.startswith("src"):
        put(box.root, {where: text})
        how = {"cwd": box.root / "src"}
    elif where == "file":
        put(box.root, {"src/rules.json": text})
        flags, how = ("--settings", "rules.json"), {"cwd": box.root / "src"}
    else:
        rule = f"Edit(/{target})"
        flags = {
            "inline": ("--model", "x", "--settings", " " + text),
            "inline=": (f"--settings={text}",),
            "tools": ("--disallowedTools", "Bash(rm *, x)", rule, "--verbose"),
            "tools,": ("--disallowed-tools", f"Bash(rm *),{rule}"),
            "tools ": ("--disallowedTools", f"WebFetch {rule}"),
            "tools=": (f"--disallowedTools={rule}", "prompt"),
        }[where]
    return box.agent(*flags, **how)


@pytest.mark.parametrize(
    "where",
    ["user", "config", "managed/managed-settings.json", "managed/managed-settings.d/a.json", ".claude/settings.json", ".claude/settings.local.json"]
    + ["src/.claude/settings.json", "src/.claude/settings.local.json", "file", "inline", "inline=", "tools", "tools,", "tools ", "tools="],
)
def test_12_every_source_of_rules(box, where):
    agent = place(box, where)
    refused(box, "refused, nothing changed: protected: .*src/use.ts", agent=agent)


@pytest.mark.parametrize("where", ["co", "wt"])
def test_13_a_worktrees_own_rules_and_the_main_checkouts(box, where):
    git(box.root, "worktree", "add", "-q", str(box.tmp / "wt"))
    put(box.tmp / where, {".claude/settings.local.json": deny(box.tmp / "wt/src/use.ts")})
    box.root = box.tmp / "wt"
    refused(box, "protected: .*wt/src/use.ts", agent=box.agent(cwd=box.root / "src"))


def test_14_home_is_the_agents_own(box):
    (box.home / "co").symlink_to(box.root)
    put(box.home, {".claude/settings.json": '{"permissions": {"deny": ["Edit(~/co/src/use.ts)"]}}'})
    refused(box, "protected: .*src/use.ts")


def test_15_rules_that_cannot_be_read(box):
    refused(box, "^nothing changed: the asking agent has no home folder$", agent=box.agent(HOME=""))
    refused(box, "no home folder", agent=box.agent(HOME=None))
    refused(box, "no home folder", agent=box.agent(HOME="home"))
    refused(box, "^nothing changed: can't read how the asking agent was started: .*No such", agent=2**22 + 1)
    refused(box, "^nothing changed: cannot read the settings .*gone.json", agent=box.agent("--settings", "gone.json"))
    refused(box, "^nothing changed: ", agent=box.agent("--settings"))
    put(box.root, {".claude/settings.json": "{ not json"})
    refused(box, "^nothing changed: .*settings.json")
    (box.root / ".claude/settings.json").unlink()
    (box.home / ".claude/settings.json").unlink()
    refused(box, "^nothing changed: .*home/.claude/settings.json")


def test_16_a_rule_with_no_file_does_not_stop_it(box):
    assert "3 places" in ask(box, agent=box.agent("--disallowedTools", "Bash(rm *)", "mcp__x__y", "--settings", '{"a": "é"}'))


def test_66_an_agent_that_works_outside_a_repository(box, monkeypatch):
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    work = box.tmp / "work"
    work.mkdir()
    assert "3 places" in ask(box, agent=box.agent(cwd=work))
    git(box.root, "checkout", "-q", ".")
    put(work, {".claude/settings.json": deny(box.root / "src/use.ts")})
    refused(box, "protected: .*src/use.ts", agent=box.agent(cwd=work))


def test_67_an_agent_in_a_broken_repository(box):
    git(box.tmp, "init", "-q", "bad")
    (box.tmp / "bad/.git/config").write_text("[core\n")
    refused(box, "^git rev-parse failed: fatal: bad config", agent=box.agent(cwd=box.tmp / "bad"))


@pytest.mark.parametrize("none", [None, {}])
def test_68_a_call_without_the_agents_rules(box, none):
    before = content(box)
    with pytest.raises(support.RenameError, match="^nothing changed: the call came without the asking agent's rules$"):
        support.rename(Server(str(box.root)), str(box.root), none, "addTwo", "src/lib.ts", "sum")
    assert content(box) == before


def test_17_the_lines_left(box):
    lines = "".join(f"  // addTwo {n} {'x' * 300}\n" for n in range(50))
    put(box.root, {"a.md": "addTwo\n" * 9 + "  \n", "src/zed.ts": lines, "b.md": "addTwos\n", "c.md": "one\ntwo addTwo\n"})
    out = ask(box).split("\n")
    assert out[:3] == [
        "Renamed addTwo to sum: 3 places in 2 files.",
        "Lines that still hold the old name: 60, code files first. Check each one: code that uses the symbol through built files isn't renamed.",
        "src/zed.ts:1",
    ]
    assert out[52:] == [*(f"a.md:{n}" for n in range(1, 10)), "c.md:2"]
    git(box.root, "checkout", "-q", ".")
    put(box.root, {"d.md": "addTwo\n"})
    out = ask(box).split("\n")
    assert (len(out), out[-2:]) == (63, ["c.md:2", "... and 1 more"])


def test_18_the_command_ends_without_a_word(box, monkeypatch):
    agent = box.agent()
    monkeypatch.setattr(sys, "executable", "/bin/false")
    refused(box, "^safe-rename ended with 1 and said nothing$", agent=agent)


def test_19_git_variables_and_failures(box, monkeypatch):
    put(box.tmp / "empty", {"x": ""})
    git(box.tmp / "empty", "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(box.tmp / "empty/.git"))
    assert "3 places" in ask(box)
    with pytest.raises(support.RenameError, match="^git ls-files failed: .*not a git repository"):
        support.candidates(str(box.tmp), "addTwo", None, True)


def test_20_where_to_look_for_a_definition(box):
    root = str(box.root)
    put(
        box.root,
        {"src-b/x.ts": "addTwo\n", "src/longer.ts": "addTwoMore\n", ".gitignore": "ig.ts\n", "ig.ts": "addTwo\n", "$x.ts": "$addTwo_\n", "é.ts": "addTwo\n"},
    )
    assert support.candidates(root, "addTwo", None, True) == ["src-b/x.ts", "src/lib.ts", "src/use.ts", "é.ts"]
    assert support.candidates(root, "/Some/addTwo[0]", "./src/", True) == ["src/lib.ts", "src/use.ts"]
    assert support.candidates(root, "addTwo", "src", False) == ["src/lib.ts", "src/longer.ts", "src/use.ts"]
    assert support.candidates(root, "nowhere", "", True) == []


def test_28_files_that_git_itself_would_not_search(box):
    marked = {"src/marked.ts": USE, "src/zero.ts": "'\0';\n" + USE, "src/kept.ts": USE, "src/two\nlines.ts": USE}
    put(box.root, {".gitattributes": "src/marked.ts -diff\n", ".gitignore": "kept.ts\n", **marked})
    git(box.root, "add", "-Af")
    assert ask(box) == "Renamed addTwo to sum: 11 places in 6 files. No line still holds the old name."
    assert {f: content(box)[f] for f in marked} == {f: text.replace("addTwo", "sum") for f, text in marked.items()}


def test_29_what_is_not_searched_is_named(box):
    put(box.root, {"vendor/a.ts": USE, "src/shut.md": "addTwo\n", "src/gone.ts": USE, "data/x.md": "addTwo\n"})
    git(box.root / "vendor", "init", "-q")
    git(box.root, "add", "src", "data")
    (box.root / "src/gone.ts").unlink()
    (box.root / "data").rename(box.tmp / "data")
    (box.root / "data").symlink_to(box.tmp / "data")
    (box.root / "src/link.ts").symlink_to("use.ts")
    (box.root / "src/shut.md").chmod(0)
    assert ask(box).split("\n") == [
        "Renamed addTwo to sum: 3 places in 2 files.",
        "Not searched, so look there for the old name: src/shut.md (Permission denied), vendor (a repository of its own)",
    ]


def test_30_text_that_is_not_utf_8(box):
    odd = "caf\udce9.md"
    (box.root / "notes.txt").write_bytes(b"caf\xe9 calls addTwo\n")
    put(box.root, {odd: "addTwo\n"})
    out = ask(box)
    assert out.split("\n")[2:] == ["caf\ufffd.md:1", "notes.txt:1"]
    (box.root / "src/old.ts").write_bytes(b"sum; // caf\xe9\n")
    with pytest.raises(support.RenameError, match="^nothing changed: src/old.ts holds the name and isn't UTF-8$"):
        ask(box, name="sum", new="addTwo")
    (box.root / "src/old.ts").rename(box.root / "src" / odd.replace("md", "ts"))
    with pytest.raises(support.RenameError, match="^nothing changed: src/caf\ufffd.ts holds the name and isn't UTF-8$"):
        ask(box, name="sum", new="addTwo")
    assert (box.root / "src/lib.ts").read_text() == LIB.replace("addTwo", "sum")


def test_49_the_text_of_a_file_the_agent_may_not_read(box):
    put(box.root, {".env": "addTwo=hunter2\n"})
    put(box.home, {".claude/settings.json": json.dumps({"permissions": {"deny": [f"Read(/{box.root}/.env)"]}})})
    out = ask(box)
    assert out.startswith("Renamed addTwo to sum: 3 places in 2 files.") and out.endswith("\n.env:1")
    assert "hunter2" not in out


def test_41_too_little_time_left(box):
    server = Server(str(box.root))
    server.seconds = 29.9
    refused(box, "^nothing changed: under 30 seconds of Serena's time limit were left, too few to write safely. Ask again$", server=server)
    assert "3 places" in ask(box)


def test_42_trouble_after_the_files_are_written(box):
    class Closing(Server):
        @contextmanager
        def open(self, file):
            with super().open(file):
                yield
            raise OSError("the server is gone")

    assert ask(box, server=Closing(str(box.root))) == "Renamed addTwo to sum: 3 places in 2 files. No line still holds the old name."
    assert content(box) == {"src/lib.ts": LIB.replace("addTwo", "sum"), "src/use.ts": USE.replace("addTwo", "sum")}

    class Uncovering(Server):
        gone = False

        def left(self):
            self.gone = True
            return 30

        def covers(self, file):
            if self.gone:
                raise OSError("the server is gone")
            return super().covers(file)

    git(box.root, "checkout", "-q", ".")
    put(box.root, {"a.md": "addTwo\n"})
    assert ask(box, server=Uncovering(str(box.root))) == (
        "Renamed addTwo to sum: 3 places in 2 files. Looking for lines that still hold the old name failed, so search for it: the server is gone"
    )
    assert content(box)["src/use.ts"] == USE.replace("addTwo", "sum")


def test_43_trouble_in_the_server_before_writing(box):
    class Broken(Server):
        def ask(self):
            raise OSError("the server is gone")

    with pytest.raises(OSError, match="^the server is gone$"):
        ask(box, server=Broken(str(box.root)))
    assert content(box) == {"src/lib.ts": LIB, "src/use.ts": USE}


@pytest.mark.parametrize("program", ["/x/bin/claude", "/x/claude/versions/2.1.357", "codex", "/x/bin/codex"])
def test_44_the_programs_it_knows_as_agents(box, program):
    assert "3 places" in ask(box, agent=box.agent(program=program))


@pytest.mark.parametrize("program", ["sh", "/x/python3", "notclaude", "claude-hud", "/x/claude/versions/2.1/sh", "/x/versions/2.1.357"])
def test_45_a_program_between_the_agent_and_serena(box, program):
    refused(box, "^nothing changed: the program that started Serena isn't Claude Code or Codex, ", agent=box.agent(program=program))


def test_46_a_project_that_is_part_of_a_checkout(box):
    root = str(box.root / "src")
    before = content(box)
    with pytest.raises(support.RenameError, match=f"^nothing changed: Serena's project is only a part of its checkout, {box.root}, so uses elsewhere"):
        support.rename(Server(root), root, asker(box.agent()), "addTwo", "lib.ts", "sum")
    assert content(box) == before
    (box.tmp / "link").symlink_to(box.root)
    linked = str(box.tmp / "link")
    assert "3 places" in support.rename(Server(str(box.root)), linked, asker(box.agent()), "addTwo", "src/lib.ts", "sum")


def test_47_one_place(box):
    put(box.root, {"src/use.ts": "\n"})
    assert ask(box) == "Renamed addTwo to sum: 1 place in 1 file. No line still holds the old name."


def test_50_a_longer_name_is_not_the_name(box):
    put(box.root, {"c.md": "addTwo\naddTwos\nxaddTwo\nXaddTwo\n_addTwo\n"})
    assert ask(box).split("\n")[2:] == ["c.md:1"]


def test_51_a_rules_flag_given_first():
    # a stand-in agent is a shell, which can't be started with such a flag first
    assert support.launch_rules(["claude", "--settings", "rules.json"], "/work") == ([Path("/work/rules.json")], [])


def work_in(monkeypatch, folder):
    # Mutation testing wraps safe_rename, and its child Python reads mutmut's settings from the folder it inherits.
    put(folder, {"pyproject.toml": '[tool.mutmut]\nsource_paths = ["tools"]\n'})
    monkeypatch.chdir(folder)


def test_52_inline_settings_are_not_left_behind(box, monkeypatch):
    here = box.tmp / "here"
    work_in(monkeypatch, here)
    assert "3 places" in ask(box, agent=box.agent("--settings", "{}"))
    assert [x.name for x in here.iterdir()] == ["pyproject.toml"]


def test_53_a_settings_flag_with_no_value(box):
    refused(box, f"cannot read the settings {re.escape(str(box.root))}: ", agent=box.agent("--settings"))


def test_54_rules_are_parted_only_by_commas_and_spaces():
    assert support.split_rules("mcp__X__y Edit(/a, b),Read") == ["mcp__X__y", "Edit(/a, b)", "Read"]


def test_55_an_agent_started_with_bytes_that_are_not_utf_8(box):
    refused(box, "cannot read the settings .*launch-0.json", agent=box.agent("--settings", '{"a": "\udcff"}'))
    assert "3 places" in ask(box, agent=box.agent("--model", "\udcff", OTHER="\udcff"))


def test_56_a_last_argument_is_read_whole(box):
    put(box.root, {"rulesX": deny(box.root / "src/use.ts")})
    refused(box, "protected: .*src/use.ts", agent=box.agent("--settings", "rulesX"))


def test_57_inline_settings_under_a_locale_without_utf_8(box):
    # In this process: mutation testing does not see what a child Python runs.
    before = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        said = ask(box, agent=box.agent("--settings", '{"a": "é"}'))
    finally:
        locale.setlocale(locale.LC_CTYPE, before)
    assert "3 places" in said


def test_58_a_file_that_holds_only_a_longer_name_is_not_checked(box):
    (box.root / "src/more.ts").write_bytes(b"addTwos(); // caf\xe9\n")
    assert "3 places in 2 files" in ask(box)


def test_59_a_repository_of_its_own_is_named_in_full(box):
    git(box.root, "init", "-q", "vendorX")
    put(box.root, {"vendorX/a.ts": USE})
    assert ask(box).endswith("\nNot searched, so look there for the old name: vendorX (a repository of its own)")


def test_60_the_last_part_of_a_name_path(box):
    put(box.root, {"x.ts": "addTwoX\n"})
    root = str(box.root)
    assert support.candidates(root, "Some/addTwo/", None, True) == ["src/lib.ts", "src/use.ts"]
    assert support.candidates(root, "Some/addTwoX", None, True) == ["x.ts"]


@pytest.mark.parametrize("name", ["co ", "coX"])
def test_61_a_checkout_whose_folder_name_ends_oddly(box, name):
    box.root = box.root.rename(box.tmp / name)
    assert "3 places" in ask(box, agent=box.agent(cwd=box.root))


def test_62_a_home_folder_with_an_equals_sign_in_its_path(box):
    home = box.tmp / "a=b"
    put(home, {".claude/settings.json": deny(box.root / "src/use.ts")})
    refused(box, "protected: .*src/use.ts", agent=box.agent(HOME=str(home)))


def test_63_the_rules_of_the_folder_serena_runs_in_do_not_apply(box, monkeypatch):
    put(box.tmp / "serena", {".claude/settings.json": deny(box.root / "src/use.ts")})
    work_in(monkeypatch, box.tmp / "serena")
    assert "3 places" in ask(box)


def test_64_error_text_from_git_that_is_not_utf_8(box):
    with (box.root / ".git/config").open("ab") as config:
        config.write(b"[core]\n\tignorecase = caf\xe9\n")
    refused(box, "^git rev-parse failed: .*caf\ufffd")


def test_65_error_text_from_safe_rename_that_is_not_utf_8(box, monkeypatch):
    stand_in = box.tmp / "python"
    stand_in.write_text("#!/bin/sh\nprintf 'caf\\351\\n' >&2\nexit 1\n")
    stand_in.chmod(0o755)
    agent = box.agent()
    monkeypatch.setattr(sys, "executable", str(stand_in))
    refused(box, "^caf\ufffd$", agent=agent)


def test_117_a_program_the_checkouts_settings_name_is_not_run(box):
    put(box.tmp, {"program": f"#!/bin/sh\ntouch {box.tmp}/ran\n"})
    (box.tmp / "program").chmod(0o755)
    git(box.root, "config", "core.fsmonitor", str(box.tmp / "program"))
    assert sorted(support.holding(str(box.root), "addTwo")[0]) == ["src/lib.ts", "src/use.ts"]
    assert not (box.tmp / "ran").exists()


def test_118_git_is_asked_in_english(box, monkeypatch):
    # A git that speaks German as a real one with its translations does; not every machine has those.
    put(box.tmp / "german", {"git": f'''#!/bin/sh
case "${{LC_ALL:-${{LC_MESSAGES:-$LANG}}}}" in de*) echo 'Schwerwiegend: Kein Git-Repository' >&2; exit 128;; esac
exec {shutil.which("git")} "$@"
'''})
    (box.tmp / "german/git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{box.tmp / 'german'}:{os.environ['PATH']}")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    work = box.tmp / "work"
    work.mkdir()
    assert "3 places" in ask(box, agent=box.agent(cwd=work))


def test_119_outside_a_repository_only_the_agents_own_folder_has_project_rules(box, monkeypatch):
    work = box.tmp / "above/work"
    work.mkdir(parents=True)
    put(box.tmp / "above", {".claude/settings.json": deny(box.root / "src/use.ts")})
    put(box.tmp / "serena", {".claude/settings.json": deny(box.root / "src/lib.ts")})
    work_in(monkeypatch, box.tmp / "serena")
    assert "3 places" in ask(box, agent=box.agent(cwd=work))
