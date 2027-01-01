"""A failed CI run becomes the measured page without changing its checkout."""

import importlib
import io
import json
import runpy
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from tools import secret_text
from test_secret_text import archive, real_scanner, scanner  # noqa: F401 - scanner fixtures


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/triage.py"
FIXTURES = Path(__file__).parent / "fixtures/triage"
HELD = secret_text.MARKER


@pytest.fixture
def triage():
    assert SCRIPT.is_file(), "the triage command is missing"
    return importlib.import_module("tools.triage")


def case(name):
    root = FIXTURES / name
    return (
        json.loads((root / "case.json").read_text()),
        (root / "log.txt").read_text(),
        root / "tree",
        (root / "change.diff").read_text(),
        (root / "page.md").read_text(),
    )


@pytest.mark.parametrize("name", ["R09", "R15", "R17"])
def test_saved_page_is_reproduced(triage, scanner, name):
    info, log, tree, diff, saved = case(name)
    expected = secret_text.mask([saved.encode()])[0].text if name == "R09" else saved
    assert triage.render(info, log, tree, diff) == expected


def test_only_the_failed_command_is_shown(triage):
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["job", ["step"]]],
    }
    log = (
        "job\tstep\t##[group]Run echo first\n"
        "job\tstep\t##[endgroup]\n"
        "job\tstep\tfirst command passed\n"
        "job\tstep\t##[group]Run echo second\n"
        "job\tstep\t##[endgroup]\n"
        "job\tstep\t##[error]second command failed\n"
    )
    page = triage.packet(info, log)
    assert "second command failed" in page
    assert "first command passed" not in page


def test_packet_ignores_success_step_and_names_unknown_step(triage):
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["job", []]],
    }
    log = "job\tpass\tpassed\njob\tUNKNOWN STEP\t##[error]failed\n"
    output = triage.packet(info, log)
    assert "failed at step: not named" in output
    assert "## job, the command that failed" in output
    assert "passed" not in output


def test_long_log_keeps_both_ends_with_cut_mark(triage):
    text = "head\n" + "middle\n" * 3000 + "tail"
    cut = triage.cut_log(text)
    assert cut.startswith("head\n")
    assert cut.endswith("tail")
    assert "... (left out) ..." in cut
    assert len(cut) <= 9525


def test_log_excerpt_deduplicates_marks_and_respects_room(triage):
    lines = [
        (n, "Error: repeated 123" if n in (20, 40) else f"line {n}")
        for n in range(1, 81)
    ]
    lines[-1] = (80, "##[error]failed")
    output = triage.log_excerpt(lines, 300)
    assert output.count("Error: repeated") <= 1
    assert "##[error]failed" in output
    assert "   ..." in output


def test_non_text_and_broken_test_source_are_skipped(triage, tmp_path, scanner):
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe")
    (tmp_path / "broken.py").write_text("def broken(:\n")
    packet = "FAILED tests/broken.py::broken\n"
    files = triage.sources(tmp_path)
    assert "bad.py" not in files
    assert "broken.py" in files
    assert list(triage.failing_tests(packet, files)) == []


def test_failed_command_points_to_role_script_and_workflow(triage):
    packet = "- Job `foo` failed at step: run\n##[group]Run tests/foo/run.sh\n"
    files = {
        "roles/foo/tasks/main.yml": ["role action"],
        "tests/foo/run.sh": ["script action"],
        ".github/workflows/ci.yml": [
            "jobs:",
            "  foo:",
            "    runs-on: ubuntu",
            "    steps:",
            "      - run: tests/foo/run.sh",
        ],
    }
    points = list(triage.failed_commands(packet, files))
    assert (
        "roles/foo/tasks/main.yml",
        1,
        90,
        "the role that this test drives",
    ) in points
    assert ("tests/foo/run.sh", 1, 30, "the script that failed") in points
    assert any(p[0] == ".github/workflows/ci.yml" for p in points)
    assert triage.job_block(files[".github/workflows/ci.yml"], "missing") is None
    assert not any(
        p[0] == ".github/workflows/ci.yml"
        for p in triage.failed_commands(packet.replace("`foo`", "`missing`"), files)
    )


def test_requested_workflow_is_cut_to_failed_job(triage, tmp_path, scanner):
    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("jobs:\n  first:\n    run: one\n  second:\n    run: two\n")
    response, names = triage.added(
        "NEED: .github/workflows/ci.yml", tmp_path, "- Job `second` failed"
    )
    assert names == [".github/workflows/ci.yml"]
    assert "run: two" in response
    assert "run: one" not in response


def test_requested_file_is_capped_and_single_line_span_expands(
    triage, tmp_path, scanner
):
    (tmp_path / "many.py").write_text("long line " + "a" * 400 + "\n" + "line\n" * 5000)
    response, names = triage.added("NEED: many.py", tmp_path, "")
    assert names == ["many.py"]
    assert len(response) <= 15000
    response, names = triage.added("NEED: many.py:90", tmp_path, "")
    assert names == ["many.py:90"]
    assert "lines 30 to " in response


def test_sure_cause_does_not_request_files(triage, tmp_path):
    assert triage.added("CAUSE: done\nSURE: sure\nNEED: file.py", tmp_path, "") is None


def git(root, *args):
    return (
        subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE)
        .decode()
        .strip()
    )


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / "file.py").write_text("before\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/main", base)
    (root / "file.py").write_text("after\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "change")
    head = git(root, "rev-parse", "HEAD")
    return root, base, head


def fake_gh(monkeypatch, triage, metadata, log="job\tstep\t##[error]failed\n"):
    calls = []

    def answer(*args):
        calls.append(args)
        return json.dumps(metadata) if "--json" in args else log

    monkeypatch.setattr(triage, "gh", answer)
    return calls


def metadata(head, *, status="completed", conclusion="failure", jobs=None):
    return {
        "headSha": head,
        "displayTitle": "change",
        "status": status,
        "conclusion": conclusion,
        "jobs": jobs
        if jobs is not None
        else [
            {
                "name": "job",
                "conclusion": "failure",
                "steps": [{"name": "step", "conclusion": "failure"}],
            }
        ],
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"status": "in_progress", "conclusion": ""}, "run 123 is still in_progress"),
        (
            {"conclusion": "success", "jobs": []},
            "run 123 ended success with no failed job",
        ),
        (
            {"conclusion": "cancelled", "jobs": []},
            "run 123 ended cancelled with no failed job",
        ),
        ({"headSha": "f" * 40}, None),
    ],
)
def test_refused_runs_print_one_line_and_no_page(
    triage, checkout, monkeypatch, capsys, changes, message
):
    root, _base, head = checkout
    meta = metadata(head)
    meta.update(changes)
    fake_gh(monkeypatch, triage, meta)
    expected = (
        message
        or f"commit {'f' * 40} isn't in {root}: run git -C {root} fetch origin {'f' * 40}"
    )
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == expected + "\n"


def test_cancelled_run_with_failed_job_still_has_page(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    fake_gh(monkeypatch, triage, metadata(head, conclusion="cancelled"))
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    output = capsys.readouterr().out
    assert "- Job `job` failed at step: step" in output
    assert "Repository repo, commit " in output
    assert "Repository example/repo" not in output


def test_attempt_and_missing_log(triage, checkout, monkeypatch, capsys, scanner):
    root, _base, head = checkout
    calls = fake_gh(monkeypatch, triage, metadata(head))
    assert (
        triage.main(
            ["page", "example/repo", "123", "--checkout", str(root), "--attempt", "2"]
        )
        == 0
    )
    assert all(("--attempt", "2") == args[-2:] for args in calls)

    def no_log(*args):
        if "--json" in args:
            return json.dumps(metadata(head))
        raise triage.PageError("run 123 has no log: unavailable")

    monkeypatch.setattr(triage, "gh", no_log)
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    assert capsys.readouterr().err.endswith("run 123 has no log: unavailable\n")


def test_empty_gh_log_fails_without_a_page(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    fake_gh(monkeypatch, triage, metadata(head), log="")
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("run 123 has no log:")


def test_masking_fails_closed(triage, scanner, monkeypatch, tmp_path):
    fake = "sk-" + "Q7m4B9n2" * 6
    assert HELD in triage.checked(f"token={fake}\n")
    assert fake not in triage.checked(f"token={fake}\n")
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "missing-scanner")
    with pytest.raises(
        triage.PageError, match="the page can't be checked for secrets:"
    ):
        triage.checked("ordinary text")
    with pytest.raises(
        triage.PageError, match="the page can't be checked for secrets:"
    ):
        triage.checked("x" * (32 * 1024 * 1024 + 1))


def test_links_are_skipped_for_page_and_requests(triage, tmp_path, scanner):
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET_OUTSIDE_TREE\n")
    (tree / "outside.py").symlink_to(outside)
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["job", ["step"]]],
    }
    log = "job\tstep\t##[error]outside.py:1 failure\n"
    assert "SECRET_OUTSIDE_TREE" not in triage.render(info, log, tree, "")
    answer = triage.added("NEED: outside.py", tree, "- Job `job` failed")
    assert answer == ("### outside.py\nNot found in the repository at this commit.", [])


def test_log_code_and_change_are_masked_before_page(triage, tmp_path, scanner):
    token = "sk-" + "Q7m4B9n2" * 6
    (tmp_path / "sample.py").write_text(f"TOKEN = '{token}'\n")
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["job", ["step"]]],
    }
    log = f"job\tstep\t##[error]sample.py:1 token={token}\n"
    diff = f"diff --git a/sample.py b/sample.py\n@@ -0,0 +1 @@\n+TOKEN = '{token}'\n"
    output = triage.render(info, log, tmp_path, diff)
    assert token not in output
    assert HELD in output


def test_added_files_stay_in_tree_and_stop_at_three(triage, tmp_path, scanner):
    tree = tmp_path / "tree"
    (tree / "deep").mkdir(parents=True)
    (tree / "deep/only.py").write_text("one\ntwo\n")
    (tree / "two.py").write_text("two\n")
    (tree / "three.py").write_text("three\n")
    text, names = triage.added(
        "NEED: ../../../etc/passwd missing.py only.py two.py three.py", tree, ""
    )
    assert "Not found in the repository at this commit." in text
    assert "There is no only.py. The only file of that name is this one:" in text
    assert names == ["deep/only.py"]
    assert "three.py" not in text


def test_added_response_masks_the_requested_name(triage, tmp_path, scanner):
    token = "sk-" + "Q7m4B9n2" * 6
    response, names = triage.added(f"NEED: {token}", tmp_path, "")
    assert token not in response
    assert HELD in response
    assert names == []


def test_diff_base_and_checkout_untouched(
    triage, checkout, monkeypatch, capsys, scanner, tmp_path
):
    root, base, head = checkout
    git(root, "checkout", "-qb", "other", base)
    (root / "file.py").write_text("dirty checkout\n")
    before = (
        git(root, "branch", "--show-current"),
        git(root, "status", "--porcelain"),
        (root / "file.py").read_text(),
    )
    fake_gh(monkeypatch, triage, metadata(head))
    monkeypatch.setattr(triage.tempfile, "tempdir", str(tmp_path))
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    output = capsys.readouterr()
    assert output.err == f"change: {base[:12]}..{head[:12]}\n"
    assert "after" in output.out
    assert "dirty checkout" not in output.out
    assert before == (
        git(root, "branch", "--show-current"),
        git(root, "status", "--porcelain"),
        (root / "file.py").read_text(),
    )
    assert not list(tmp_path.glob("triage-*"))


def test_checkout_survives_log_error(triage, checkout, monkeypatch, capsys):
    root, _base, head = checkout
    (root / "file.py").write_text("dirty checkout\n")
    before = (git(root, "status", "--porcelain"), (root / "file.py").read_text())

    def no_log(*args):
        if "--json" in args:
            return json.dumps(metadata(head))
        raise triage.PageError("gone")

    monkeypatch.setattr(triage, "gh", no_log)
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    assert capsys.readouterr().out == ""
    assert before == (
        git(root, "status", "--porcelain"),
        (root / "file.py").read_text(),
    )


def test_temporary_tree_is_removed_after_render_error(
    triage, checkout, monkeypatch, capsys, tmp_path
):
    root, _base, head = checkout
    fake_gh(monkeypatch, triage, metadata(head))
    monkeypatch.setattr(triage.tempfile, "tempdir", str(tmp_path))

    def fail_render(*_args):
        raise triage.PageError("the page can't be checked for secrets: scan failed")

    monkeypatch.setattr(triage, "render", fail_render)
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "the page can't be checked for secrets: scan failed\n"
    assert not list(tmp_path.glob("triage-*"))


def test_main_commit_uses_first_parent_and_checkout_paths(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, base, head = checkout
    git(root, "update-ref", "refs/remotes/origin/main", head)
    fake_gh(monkeypatch, triage, metadata(head))
    monkeypatch.chdir(root.parent)
    assert triage.main(["page", "example/repo", "123", "--checkout", root.name]) == 0
    relative = capsys.readouterr()
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    absolute = capsys.readouterr()
    assert relative == absolute
    assert relative.err == f"change: {base[:12]}..{head[:12]}\n"


def test_archive_skips_links_and_unsafe_names(triage, tmp_path, monkeypatch):
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w") as stream:
        for name, kind, data in [
            ("safe.py", tarfile.REGTYPE, b"safe\n"),
            ("link.py", tarfile.SYMTYPE, b""),
            ("../outside.py", tarfile.REGTYPE, b"outside\n"),
        ]:
            item = tarfile.TarInfo(name)
            item.type = kind
            item.size = len(data)
            if kind == tarfile.SYMTYPE:
                item.linkname = "/etc/passwd"
            stream.addfile(item, io.BytesIO(data))
    monkeypatch.setattr(triage, "git", lambda *_: content.getvalue())
    tree = tmp_path / "tree"
    tree.mkdir()
    triage.archive(tmp_path, "a" * 40, tree)
    assert (tree / "safe.py").read_text() == "safe\n"
    assert not (tree / "link.py").exists()
    assert not (tmp_path / "outside.py").exists()


def test_git_and_gh_failures_and_script_entrypoint(triage, tmp_path, monkeypatch):
    with pytest.raises(triage.PageError):
        triage.git(tmp_path, "rev-parse", "HEAD")
    program = tmp_path / "gh"
    program.write_text("#!/bin/sh\necho unavailable >&2\nexit 1\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(triage.PageError, match="unavailable"):
        triage.gh("run", "view", "123")
    program.write_text("#!/bin/sh\necho available\n")
    assert triage.gh("run", "view", "123") == "available\n"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert "--checkout" in result.stdout


def test_script_entrypoint_prints_help_in_process(triage, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--help"])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert result.value.code == 0
    assert "--checkout" in capsys.readouterr().out


def test_default_branch_resolution(triage, checkout, tmp_path):
    root, _base, head = checkout
    git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert triage.default_branch(root) == "origin/main"
    git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    git(root, "update-ref", "refs/remotes/origin/master", head)
    assert triage.default_branch(root) == "origin/master"
    git(root, "update-ref", "-d", "refs/remotes/origin/master")
    with pytest.raises(triage.PageError, match="no origin default branch"):
        triage.default_branch(root)


def test_code_comes_in_the_measured_order(triage, tmp_path, scanner):
    """The order of the measured pages: a folder's files last name first. The folders beside one another are listed last name first too,
    and then each is opened first name first. Made in that order here, so that no file system's own order gives it by chance."""
    expected = ["two.py", "one.py", "b/y.py", "a/x.py", "a/deep/z.py", "b/deep/w.py"]
    for name in expected:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("value = 1\n")
    assert list(triage.sources(tmp_path)) == expected


@pytest.mark.parametrize("name", ["R09", "R15", "R17"])
def test_command_gives_the_saved_page_from_what_gh_printed(
    triage, tmp_path, monkeypatch, capsys, scanner, name
):
    """gh's real answer for the run, the saved log and the saved tree. The tree has another commit here, and the change is the saved one."""
    info, log, tree, diff, saved = case(name)
    answer = json.loads((FIXTURES / "gh" / f"{name}.json").read_text())
    root = tmp_path / "checkout"
    shutil.copytree(tree, root)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "commit", "-q", "--allow-empty", "-m", "base")
    git(root, "add", "-f", ".")
    git(root, "commit", "-qm", "change")
    head = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/main", head)
    fake_gh(monkeypatch, triage, {**answer, "headSha": head}, log=log)
    real_git = triage.git
    monkeypatch.setattr(
        triage,
        "git",
        lambda where, *args: (
            diff.encode() if args[0] == "diff" else real_git(where, *args)
        ),
    )
    repo = f"example/{info['repo']}"
    assert triage.main(["page", repo, info["run"], "--checkout", str(root)]) == 0
    saved = saved.replace(info["sha"][:12], head[:12])
    if name == "R09":  # that page holds two paths of password files
        saved = secret_text.mask([saved.encode()])[0].text
    assert capsys.readouterr().out == saved


def test_cancelled_run_as_gh_prints_it_shows_its_failed_job(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    answer = json.loads((FIXTURES / "gh/cancelled.json").read_text())
    fake_gh(monkeypatch, triage, {**answer, "headSha": head})
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    failed = [job["name"] for job in answer["jobs"] if job["conclusion"] == "failure"]
    output = capsys.readouterr().out
    assert answer["conclusion"] == "cancelled" and failed
    assert all(f"- Job `{job}` failed" in output for job in failed)


def test_the_change_reads_the_same_with_a_users_diff_settings(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    git(root, "config", "diff.noprefix", "true")
    git(root, "config", "color.diff", "always")
    fake_gh(monkeypatch, triage, metadata(head))
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    output = capsys.readouterr().out
    assert "Files: file.py (+1 -1)" in output
    assert "\x1b" not in output


def test_only_small_text_files_outside_the_skipped_folders_are_code(
    triage, tmp_path, scanner
):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/dependency.py").write_text("value = 1\n")
    (tmp_path / "picture.png").write_text("value = 1\n")
    (tmp_path / "large.py").write_text("#" * 400_000)
    (tmp_path / "kept.py").write_text("value = 1\n")
    assert list(triage.sources(tmp_path)) == ["kept.py"]
