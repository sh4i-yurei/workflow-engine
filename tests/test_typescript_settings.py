"""What the real TypeScript says of throwaway checkouts' settings files. Runs with TYPESCRIPT set to the folder of TypeScript 5.9.3."""

import json
import os
import subprocess
from pathlib import Path

import pytest

TYPESCRIPT = os.environ.get("TYPESCRIPT")
pytestmark = pytest.mark.skipif(not TYPESCRIPT, reason="needs Node and TypeScript 5.9.3")
SCRIPT = Path(__file__).resolve().parents[1] / "tools/typescript_settings.cjs"
X = "export const x = 1;\n"


@pytest.fixture
def ask(tmp_path):
    root = tmp_path / "a co[1]"

    def one(files, listing=None):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text if isinstance(text, str) else json.dumps(text))
        given = "\0".join(files if listing is None else listing).encode("utf-8", "surrogateescape")
        p = subprocess.run(["node", str(SCRIPT), str(root), TYPESCRIPT], input=given, capture_output=True)
        assert (p.returncode, p.stderr) == (0, b"")
        return json.loads(p.stdout.decode().replace(str(root), "/co"))

    return one


def test_140_what_a_settings_file_includes(ask):
    got = ask(
        {
            "base.json": {"compilerOptions": {"allowJs": True, "outDir": "built", "paths": {"~/*": ["./src/*"]}}, "include": ["src"]},
            "a/tsconfig.json": '// a note\n{"extends": "../base.json", /* one */ "compilerOptions": {"outDir": "out"},}',
            "src/x.ts": X,
            "a/src/é y.ts": X,
            "b/jsconfig.json": {"files": ["x.js"]},
            "b/x.js": X,
            "b/y.js": X,
        }
    )
    assert got["settings"] == [
        {"file": "/co/a/tsconfig.json", "config": {"extends": "../base.json", "compilerOptions": {"outDir": "out"}, "compileOnSave": False, "include": ["../src"]}, "files": ["/co/src/x.ts"], "js": True, "out": "/co/a/out", "paths": {"~/*": ["/co/src/*"]}},
        {"file": "/co/b/jsconfig.json", "config": {"files": ["x.js"], "compileOnSave": False}, "files": ["/co/b/x.js"], "js": True, "out": None, "paths": {}},
    ]
    assert sorted(got["read"]) == ["/co/a/tsconfig.json", "/co/b/jsconfig.json", "/co/base.json"]


@pytest.mark.parametrize("text", ['{"include": ["src"', "", None])
def test_141_a_settings_file_that_cannot_be_read(ask, text):
    files = {"a/tsconfig.json": {"include": ["x.ts"]}, "a/x.ts": X, **({} if text is None else {"tsconfig.json": text})}
    got = ask(files, ["tsconfig.json", *(f for f in files if f != "tsconfig.json")])
    assert [s["file"] for s in got["settings"]] == (["/co/tsconfig.json"] if text == "" else []) + ["/co/a/tsconfig.json"]


def test_142_package_names_lead_to_source(ask):
    exports = {".": {"types": "./dist/index.d.ts", "import": "./dist/index.js"}, "./lib": "./dist/deep/lib.js", "./w/*": "./dist/*.js", "./gone": "./dist/gone.js", "./none": None}
    build = {"compilerOptions": {"rootDir": "src", "outDir": "dist", "declaration": True}, "include": ["src"]}
    got = ask(
        {
            "a/package.json": {"name": "@x/a", "exports": exports},
            "a/tsconfig.json": build,
            "a/src/index.ts": X,
            "a/src/deep/lib.ts": X,
            "b/package.json": {"name": "b", "main": "main.js"},
            "b/main.js": X,
            "c/package.json": {"name": "c", "exports": {"import": "./i.js"}},
            "c/i.js": X,
            "d/package.json": {"name": "same"},
            "d/index.ts": X,
            "e/package.json": {"name": "same"},
            "e/index.ts": X,
            "f/package.json": "null",
            "g/package.json": "[",
            "h/package.json": {"name": 7},
            "i/package.json": {"name": "i", "types": "./dist/index.d.ts"},
            "i/tsconfig.json": build,
            "i/src/index.ts": X,
        }
    )
    assert got["names"] == {"@x/a": "/co/a/src/index.ts", "@x/a/lib": "/co/a/src/deep/lib.ts", "b": "/co/b/main.js", "c": "/co/c/i.js", "i": "/co/i/src/index.ts"}
    assert {f"/co/{f}/package.json" for f in "abcdefghi"} <= set(got["read"])


def test_143_paths_to_built_files_lead_to_source(ask):
    build = {"compilerOptions": {"rootDir": "src", "outDir": "dist", "declaration": True}, "include": ["src"]}
    got = ask({"a/tsconfig.json": build, "a/src/x.ts": X, "b/tsconfig.json": {"compilerOptions": {"baseUrl": "..", "paths": {"ax": ["a/dist/x.d.ts", "none.ts"]}}}, "b/y.ts": X})
    assert got["settings"][1]["paths"] == {"ax": ["/co/a/src/x.ts", "/co/none.ts"]}


def test_144_nothing_to_read(ask):
    assert ask({}, []) == {"names": {}, "read": [], "settings": []}
    assert ask({"tsconfig.json": {}, "x.ts": X}, ["x.ts", "te\udcffst.ts"]) == {"names": {}, "read": [], "settings": []}
