"""What Serena is shown in place of a checkout's TypeScript settings, from made-up facts. test_typescript_settings.py has TypeScript's own."""

import pytest

from tools import serena_settings as module

ROOT = "/co"


def own(file, files, config=None, js=False, out=None, paths=None):
    return {"file": f"{ROOT}/{file}", "files": [f"{ROOT}/{f}" for f in files], "config": config or {}, "js": js, "out": out and f"{ROOT}/{out}", "paths": paths or {}}


def widened(files, *settings, names=None, ignored=()):
    got = module.widened(ROOT, [f"{ROOT}/{f}" for f in files], [f"{ROOT}/{f}" for f in ignored], {"settings": list(settings), "names": names or {}, "read": []})
    return {f.removeprefix(f"{ROOT}/"): shown for f, shown in got.items()}


def test_122_files_a_package_leaves_out():
    config = {"extends": "../base.json", "compilerOptions": {"strict": True, "rootDir": "src", "composite": True}, "include": ["src"], "exclude": ["dist", "test"], "references": [{"path": "../b"}]}
    files = ["a/tsconfig.json", "a/src/x.ts", "a/test/x.test.ts", "a/test/deep/y.tsx", "a/vite.config.mts", "a/z.cts", "a/read.md"]
    assert widened(files, own("a/tsconfig.json", ["a/src/x.ts"], config, out="a/dist")) == {
        "a/tsconfig.json": {
            "extends": "../base.json",
            "compilerOptions": {"strict": True, "rootDir": ROOT, "composite": False, "paths": {}},
            "include": ["src", "test/**/*", "vite.config.mts", "z.cts"],
            "exclude": ["**/node_modules", "dist"],
            "references": [{"path": "../b"}],
        }
    }


def test_123_when_there_is_nothing_to_show():
    one, two = own("a/tsconfig.json", ["a/x.ts"]), own("b/tsconfig.json", ["b/x.ts"])
    assert widened([]) == {}
    assert widened(["a/tsconfig.json", "a/x.ts"], one) == {}
    # Two packages that leave nothing out still need each other's names.
    assert sorted(widened(["a/tsconfig.json", "a/x.ts", "b/tsconfig.json", "b/x.ts"], one, two)) == ["a/tsconfig.json", "b/tsconfig.json"]


@pytest.mark.parametrize("js", [False, True])
def test_124_javascript_counts_where_the_package_allows_it(js):
    files = ["tsconfig.json", "src/x.ts", *(f"t{n}/x{end}" for n, end in enumerate([".js", ".jsx", ".mjs", ".cjs"]))]
    got = widened(files, own("tsconfig.json", ["src/x.ts"], {"include": ["src"]}, js=js))
    assert got == ({} if not js else {"tsconfig.json": {"compilerOptions": {"paths": {}, "rootDir": ROOT, "composite": False}, "include": ["src", *(f"t{n}/**/*" for n in range(4))], "exclude": ["**/node_modules"]}})


@pytest.mark.parametrize(
    "config, include",
    [
        ({}, ["**/*", "test/**/*"]),
        ({"files": ["src/x.ts"]}, ["test/**/*"]),
        ({"include": []}, ["test/**/*"]),
        ({"include": ["src", "test/**/*"], "exclude": ["test"]}, ["src", "test/**/*"]),
    ],
)
def test_125_what_is_included_already(config, include):
    got = widened(["tsconfig.json", "src/x.ts", "test/x.ts"], own("tsconfig.json", ["src/x.ts"], config))
    assert got["tsconfig.json"]["include"] == include
    assert got["tsconfig.json"].get("files") == config.get("files")


def test_126_each_file_belongs_to_its_nearest_package():
    files = ["tsconfig.json", "x.ts", "a/jsconfig.json", "a/x.ts", "a/b/tsconfig.json", "a/b/x.ts", "ab/x.ts"]
    got = widened(files, own("tsconfig.json", []), own("a/jsconfig.json", []), own("a/b/tsconfig.json", []))
    assert {f: (c["include"], c["exclude"]) for f, c in got.items()} == {
        "tsconfig.json": (["**/*", "ab/**/*", "x.ts"], ["**/node_modules", "a", "a/b"]),
        "a/jsconfig.json": (["**/*", "x.ts"], ["**/node_modules", "b"]),
        "a/b/tsconfig.json": (["**/*", "x.ts"], ["**/node_modules"]),
    }
    # A package whose settings TypeScript couldn't read still owns its files.
    assert widened(["tsconfig.json", "a/tsconfig.json", "a/x.ts"], own("tsconfig.json", [])) == {}
    assert module.nearest({"/co/a"}, "/co/ab/x.ts") is None


def test_127_names_lead_to_source():
    paths = {"~/*": [f"{ROOT}/a/src/*"], "@x/b": [f"{ROOT}/a/dist/b.js"]}
    got = widened(["a/tsconfig.json", "a/t.ts"], own("a/tsconfig.json", [], {"compilerOptions": {"paths": {"old": ["./old"]}}}, paths=paths), names={"@x/b": f"{ROOT}/b/src/index.ts"})
    assert got["a/tsconfig.json"]["compilerOptions"]["paths"] == {"~/*": [f"{ROOT}/a/src/*"], "@x/b": [f"{ROOT}/b/src/index.ts"]}


def test_128_which_files_are_opened(tmp_path):
    for f in ("a/tsconfig.json", "a/in/jsconfig.json", "real.json"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("{}")
    (tmp_path / "c").mkdir()
    (tmp_path / "c/tsconfig.json").symlink_to("../real.json")
    held = ["a/one.js", "a/one.d.ts", "a/src/deep/one.ts", "a/src/two.ts", "a/in/one.tsx", "b/one.ts", "b/two.ts", "c/one.ts", "c/two.ts", "top.ts"]
    assert module.to_open(str(tmp_path), held) == ["a/src/deep/one.ts", "a/in/one.tsx", "c/one.ts", "a/one.js", "a/one.d.ts", "b/one.ts", "b/two.ts", "top.ts"]
    assert module.to_open(str(tmp_path), []) == []
    (tmp_path / "jsconfig.json").write_text("{}")  # now the top is a package too
    assert module.to_open(str(tmp_path), held) == ["a/src/deep/one.ts", "a/in/one.tsx", "b/one.ts", "c/one.ts", "a/one.js", "a/one.d.ts"]


@pytest.mark.parametrize("js", [False, True])
def test_158_what_git_ignores_stays_out(js):
    files = ["tsconfig.json", "src/x.ts", "test/x.ts", "a/tsconfig.json", "a/x.ts"]
    ignored = ["dist/x.d.ts", "distant/x.ts", "gen/api.ts", "gen/late.ts", "gen/old/deep/x.ts", "gen/old/y.ts", "test/out/x.js", "test/out/deep/x.js", "src/made.ts", "src/old.ts", "a/build/x.ts"]
    top = own("tsconfig.json", ["src/x.ts", "gen/api.ts", "src/made.ts"], {"exclude": ["build", "test"]}, js=js, out="dist")
    got = widened(files, top, own("a/tsconfig.json", ["a/x.ts"]), ignored=ignored)
    # What the package took in by itself, gen/api.ts and src/made.ts, it keeps, and nothing beside them comes in.
    assert {f: c["exclude"] for f, c in got.items()} == {
        "tsconfig.json": ["**/node_modules", "dist", "distant", "gen/late.ts", "gen/old", "src/old.ts", *(["test/out"] if js else []), "a"],
        "a/tsconfig.json": ["**/node_modules", "build"],
    }


def test_164_a_package_built_into_its_own_folder():
    config = {"include": ["src"], "exclude": ["x"]}
    files = ["tsconfig.json", "src/x.ts", "test/x.ts"]
    for out in (".", "src"):
        got = widened(files, {**own("tsconfig.json", ["src/x.ts"], config), "out": ROOT if out == "." else f"{ROOT}/src"}, ignored=["src/x.d.ts"])
        assert {f: c["exclude"] for f, c in got.items()} == {"tsconfig.json": ["**/node_modules", "src/x.d.ts"]}
