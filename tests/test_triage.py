"""A failed CI run becomes the measured page without changing its checkout."""

import importlib
import io
import json
import os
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


VIEW = "conclusion,status,headSha,displayTitle,jobs"


def fake_gh(
    monkeypatch,
    triage,
    metadata,
    log="job\tstep\t##[error]failed\n",
    *,
    run="123",
    repo="example/repo",
    attempt=None,
):
    """gh, answering only the two commands that the tool may run."""
    tail = () if attempt is None else ("--attempt", str(attempt))
    view = ("run", "view", run, "--repo", repo, "--json", VIEW, *tail)
    failed = ("run", "view", run, "--repo", repo, "--log-failed", *tail)

    def answer(*args):
        assert args in (view, failed)
        return json.dumps(metadata) if args == view else log

    monkeypatch.setattr(triage, "gh", answer)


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
    triage, checkout, monkeypatch, capfd, changes, message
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
    out = capfd.readouterr()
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
    fake_gh(monkeypatch, triage, metadata(head), attempt=2)
    assert (
        triage.main(
            ["page", "example/repo", "123", "--checkout", str(root), "--attempt", "2"]
        )
        == 0
    )

    def no_log(*args):
        if "--json" in args:
            return json.dumps(metadata(head))
        raise triage.PageError("unavailable")

    monkeypatch.setattr(triage, "gh", no_log)
    capsys.readouterr()
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 1
    assert capsys.readouterr().err == "run 123 has no log: unavailable\n"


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
    with pytest.raises(triage.PageError) as refused:
        triage.checked("x" * (32 * 1024 * 1024 + 1))
    assert str(refused.value) == (
        "the page can't be checked for secrets: text is over 32 MiB"
    )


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


def test_a_link_to_a_file_inside_the_tree_is_not_a_requested_file(
    triage, tmp_path, scanner
):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "real.py").write_text("value = 1\n")
    (tree / "alias.py").symlink_to("real.py")

    assert triage.added("NEED: alias.py", tree, "") == (
        "### alias.py\nNot found in the repository at this commit.",
        [],
    )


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
            ("../outside.py", tarfile.REGTYPE, b"outside\n"),
            ("link.py", tarfile.SYMTYPE, b""),
            ("safe.py", tarfile.REGTYPE, b"safe\n"),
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
    fake_gh(
        monkeypatch,
        triage,
        {**answer, "headSha": head},
        log,
        run=info["run"],
        repo=f"example/{info['repo']}",
    )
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


def test_a_byte_that_is_not_utf_8_in_the_log_still_gives_a_page(
    triage, checkout, tmp_path, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    (tmp_path / "answer.json").write_text(json.dumps(metadata(head)))
    program = tmp_path / "bin/gh"
    program.parent.mkdir()
    program.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "*--log-failed*) printf 'job\\tstep\\t##[error]byte \\377 here\\n' ;;\n"
        f"*) cat '{tmp_path}/answer.json' ;;\n"
        "esac\n"
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}:{os.environ['PATH']}")
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    assert "##[error]byte \ufffd here" in capsys.readouterr().out


def test_the_title_and_the_names_of_jobs_and_steps_are_masked(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    token = "ghp_" + "Q7m4B9n2x" * 4
    jobs = [
        {
            "name": f"job {token}",
            "conclusion": "failure",
            "steps": [{"name": f"step {token}", "conclusion": "failure"}],
        }
    ]
    answer = metadata(head, jobs=jobs)
    answer["displayTitle"] = f"title {token}"
    fake_gh(monkeypatch, triage, answer)
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    output = capsys.readouterr().out
    assert token not in output
    assert f"Change: title {HELD}" in output
    assert f"- Job `job {HELD}` failed at step: step {HELD}" in output


def test_a_users_text_converter_does_not_replace_the_change(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    (root / ".git/info/attributes").write_text("*.py diff=shout\n")
    git(root, "config", "diff.shout.textconv", "echo converted #")
    fake_gh(monkeypatch, triage, metadata(head))
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    assert "+after" in capsys.readouterr().out


# Boundaries: what is chosen, ranked and cut, compared as exact output.


def numbered(texts):
    return list(enumerate(texts, 1))


def shown(lines, *spans):
    """The excerpt that holds these spans of line indexes, with its gaps."""
    out, last = [], None
    for i in sorted({i for span in spans for i in span}):
        if last is not None and i != last + 1:
            out.append("   ...")
        out.append(f"{lines[i][0]:>6}  {lines[i][1]}")
        last = i
    return "\n".join(out)


def log_of(count, marks, error=None):
    """A log of short lines with marks at some places, and an error line at the end or at the place given."""
    texts = [f"line {i:03}" for i in range(count)]
    texts[count - 1 if error is None else error] = "##[error]boom"
    for place, text in marks.items():
        texts[place] = text
    return numbered(texts)


def test_a_log_line_keeps_its_tabs_and_a_line_without_a_job_is_kept(triage):
    assert triage.steps("job\tstep\tone\ttwo\nplain") == {
        ("job", "step"): [(1, "one\ttwo")],
        ("?", "?"): [(2, "plain")],
    }


def test_a_long_line_is_cut_only_past_a_thousand_characters(triage):
    assert triage.short("a" * 1000) == "a" * 1000
    line = "h" * 400 + "m" + "t" * 600
    assert triage.short(line) == (
        "h" * 400 + " [... 1 characters left out ...] " + "t" * 600
    )


def test_a_log_without_a_command_line_still_gives_the_failed_part(triage):
    lines = numbered(["before", "##[error]boom"])
    assert triage.failed_groups(lines) == [lines]


def test_the_log_part_is_cut_to_a_third_and_two_thirds(triage):
    assert triage.cut_log("a" * 9500) == "a" * 9500
    long = "h" * 3166 + "m" * 100 + "t" * 6333
    assert triage.cut_log(long) == "h" * 3166 + "\n... (left out) ...\n" + "t" * 6333


def test_excerpt_without_an_endgroup_or_an_error_line(triage):
    lines = log_of(100, {})
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(16), range(75, 100))
    lines = numbered([f"line {i:03}" for i in range(40)])
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(40))


def test_excerpt_keeps_the_first_lines_when_failing_cases_stand_between(triage):
    lines = numbered(["FAILED a::one", "FAILED a::two", "##[endgroup] ##[error]x"])
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(3))
    lines = numbered(
        ["##[group]Run x", "##[endgroup]", "ok", "FAILED p::q", "##[error]e"]
    )
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(5))


def test_excerpt_keeps_a_failing_test_at_the_end_of_the_first_output(triage):
    lines = numbered(
        ["##[group]Run pytest", "##[endgroup]"]
        + [f"output {i}" for i in range(13)]
        + ["FAILED path::test", "##[error]failed"]
    )
    assert triage.log_excerpt(lines, 0) == shown(lines, range(17))


def test_excerpt_end_reaches_back_sixty_lines_and_no_further(triage):
    lines = log_of(100, {i: f"FAILED a::t{i}" for i in range(39, 90)})
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(16), range(90, 100))


def test_excerpt_marks_end_at_the_first_error(triage):
    lines = log_of(71, {61: "Error: late"}, error=60)
    # The error line is a mark too, and brings the four lines after it. A later mark brings nothing.
    assert triage.log_excerpt(lines, 10000) == shown(lines, range(16), range(36, 65))


def test_excerpt_takes_a_mark_only_while_there_is_room(triage):
    # The first lines and the end cost 661, and each mark's lines cost 176.
    lines = log_of(120, {40: "Error: a", 70: "Error: b"})
    base = (range(16), range(95, 120))
    assert triage.log_excerpt(lines, 837) == shown(lines, *base, range(34, 45))
    assert triage.log_excerpt(lines, 836) == shown(lines, *base)
    # A mark that is too big is passed over, and the next one still fits.
    lines = log_of(120, {36: "y" * 100, 40: "Error: a", 70: "Error: b"})
    assert triage.log_excerpt(lines, 837) == shown(lines, *base, range(64, 75))


@pytest.mark.parametrize(
    ("marks", "kept"),
    [
        (["Error: code 1", "Error: code 2", "Error: other"], [40, 100]),
        (["Error: code N", "Error: code 7", "Error: code n"], [40, 100]),
        (["Error: " + "z" * 153 + "a", "Error: " + "z" * 153 + "b"], [40]),
    ],
)
def test_excerpt_shows_each_different_mark_once(triage, marks, kept):
    lines = log_of(200, dict(zip((40, 70, 100), marks)))
    spans = [range(place - 6, place + 5) for place in kept]
    assert triage.log_excerpt(lines, 10000) == shown(
        lines, range(16), range(175, 200), *spans
    )


def test_the_page_names_twenty_failing_tests_and_the_last_four_counts(triage):
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["build", ["one", "two"]]],
    }
    body = [f"FAILED t.py::test_{i:02}" for i in range(21)]
    body += [f"{i} failed, 0 passed" for i in range(1, 6)]
    body += ["##[error]x"]
    output = triage.packet(info, "".join(f"build\ts\t{line}\n" for line in body))
    lines = output.splitlines()
    assert "- Job `build` failed at step: one, two" in lines
    assert (
        "Failing test cases: 21, in 21 test functions: "
        + ", ".join(f"t.py::test_{i:02}" for i in range(20))
    ) in lines
    assert (
        "Counts, with line numbers: "
        + " | ".join(f"{21 + i}: {i} failed, 0 passed" for i in range(2, 6))
        in lines
    )


def test_one_failed_job_gets_the_whole_room_for_its_log(triage):
    info = {
        "repo": "example/repo",
        "sha": "a" * 40,
        "title": "change",
        "failed": [["job", ["step"]]],
    }
    body = ["p" * 100] * 200
    words = ["disk", "net", "cpu", "ram", "gpu", "usb"]
    for number, word in enumerate(words):
        body[30 + 20 * number] = f"Error: {word}"
    body[-1] = "##[error]x"
    output = triage.packet(info, "".join(f"job\tstep\t{line}\n" for line in body))
    assert all(f"Error: {word}" in output for word in words)


def test_failing_tests_are_found_past_other_and_broken_files(triage):
    files = {
        "other.py": ["x = 1"],
        "a/test_x.py": ["def broken(:"],
        "b/test_x.py": ["def test_long():"] + ["    pass"] * 80,
    }
    found = triage.failing_tests("FAILED test_x.py::test_long - boom", files)
    assert list(found) == [("b/test_x.py", 1, 71, "the failing test")]


def texts_found(triage, message, lines):
    return list(triage.error_texts(f"     1  {message}", {"a.py": lines}))


def held(words, first=1, last=9):
    return ("a.py", first, last, f'holds the text "{words}"')


@pytest.mark.parametrize("word", ["Error", "error", "failed", "fatal", "FAILED"])
def test_each_kind_of_error_line_is_looked_up(triage, word):
    found = texts_found(triage, f"{word}: the backup is gone", ["the backup is gone"])
    assert found == [held("the backup is gone")]


@pytest.mark.parametrize(
    ("message", "words"),
    [
        ("error: disk is broken", "disk is broken"),
        ("error: (the backup is missing).", "the backup is missing"),
        ("error: Xray tool could not start", "Xray tool could not start"),
        (
            "failed=/tmp/x/y then the cleanup step stopped",
            "then the cleanup step stopped",
        ),
    ],
)
def test_the_words_of_an_error_are_found_in_the_code(triage, message, words):
    assert texts_found(triage, message, [words]) == [held(words)]


def test_the_assertion_label_is_not_looked_up(triage):
    found = texts_found(
        triage,
        "ASSERTION FAILED: the disk is full now",
        ["ASSERTION FAILED", "the disk is full now"],
    )
    assert found == [held("the disk is full now", 1, 10)]


def test_words_in_more_than_four_places_say_nothing(triage):
    four = texts_found(triage, "error: disk is broken", ["disk is broken"] * 4)
    assert len(four) == 4
    assert texts_found(triage, "error: disk is broken", ["disk is broken"] * 5) == []


def test_a_long_error_text_is_named_by_its_first_sixty_characters(triage):
    words = ("word " * 20).strip()
    assert texts_found(triage, f"error: {words}", [words]) == [held(words[:60])]


def test_lines_named_in_the_log(triage):
    files = {"other.py": [""] * 50, "x.py": [""] * 40}
    found = triage.named_lines("x.py:40 and x.py:5", files)
    assert list(found) == [
        ("x.py", 26, 48, "named in the log"),
        ("x.py", 1, 13, "named in the log"),
    ]


def test_a_file_matches_by_the_end_of_its_path(triage):
    assert triage.same_file("a/b.py", "b.py")
    assert triage.same_file("b.py", "a/b.py")
    assert not triage.same_file("a/xb.py", "b.py")


def test_a_job_is_found_by_its_key_or_its_name(triage):
    lines = [
        "jobs:",
        "  first:",
        "    runs-on: x",
        "    name: 'Run the tests'",
        "  second:",
        '    name: "X-ray"',
        "    runs-on: x",
        "  Xcode:",
        "    runs-on: x",
    ]
    assert triage.job_block(lines, "Run the tests (3.12) / inner") == (2, 4)
    assert triage.job_block(lines, "X-ray") == (5, 7)
    assert triage.job_block(lines, "Xcode") == (8, 9)
    assert triage.job_block(lines, "missing") is None


def test_the_failed_step_is_shown_from_its_own_job(triage):
    path = ".github/workflows/ci.yml"
    workflow = [
        "jobs:",
        "  other:",
        "    steps:",
        "      - run: make test",
        "  build:",
        "    steps:",
        "      - run: make test",
        "      - name: again",
        "        run: make test",
    ]
    packet = "- Job `build` failed at step: x\n##[group]Run make test\n"
    found = triage.failed_commands(packet, {"notes.txt": ["x"], path: workflow})
    assert list(found) == [(path, 5, 9, "the failed step of job build")] * 2
    long = ["jobs:", "  build:"] + ["    x: 1"] * 60
    found = triage.failed_commands("- Job `build` failed\n", {path: long})
    assert list(found) == [(path, 2, 47, "the start of job build")]


def test_a_missing_failed_job_does_not_hide_the_next_job(triage):
    path = ".github/workflows/ci.yml"
    workflow = [
        "jobs:",
        "  build:",
        "    steps:",
        "      - run: make test",
    ]
    packet = (
        "- Job `missing` failed at step: x\n"
        "- Job `build` failed at step: test\n"
        "##[group]Run make test\n"
    )
    assert list(triage.failed_commands(packet, {path: workflow})) == [
        (path, 2, 4, "the failed step of job build")
    ]


def test_the_code_part_holds_ten_thousand_characters(triage):
    lines = ["a" * 301] * 32 + ["b" * 137]
    text = "\n".join(f"{n:>5}  {line[:300]}" for n, line in enumerate(lines, 1))
    assert len(text) == 10000
    assert triage.shown_code([("f", 1, 33, "why")], {"f": lines}) == (
        f"### f, why\n```\n{text}\n```",
        {"f": set(range(1, 34))},
    )


def test_a_part_of_code_that_does_not_fit_is_left_out(triage):
    points = [("f", a, a + 12, "why") for a in (1, 14, 27)]
    output, _ = triage.shown_code(points, {"f": ["x" * 293] * 39})
    assert output.count("### f, why") == 2


def test_no_code_says_so(triage):
    assert triage.shown_code([], {}) == (
        "Nothing in the code could be tied to the error.",
        {},
    )


def hunk_of(name, body="+x", header="@@ -1 +1 @@"):
    return (
        f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n{header}\n{body}\n"
    )


def headings(output):
    return [line[4:] for line in output.splitlines() if line.startswith("### ")]


@pytest.mark.parametrize(
    ("first", "second", "taken", "words", "order"),
    [
        # Taken code counts as three words of the failure.
        (
            ("a_taken.py", "+" + "y" * 20),
            ("one/two/three.py", "+x"),
            "a_taken.py",
            {"one", "two", "three"},
            ["one/two/three.py", "a_taken.py"],
        ),
        # A note counts two less than code.
        (("a.md", "+x"), ("code.py", "+" + "y" * 20), None, set(), ["code.py", "a.md"]),
        (
            ("a.md", "+x"),
            ("two.py", "+" + "y" * 20),
            "a.md",
            {"two"},
            ["a.md", "two.py"],
        ),
        (
            ("a.md", "+" + "y" * 20),
            ("two.py", "+x"),
            "a.md",
            {"two"},
            ["two.py", "a.md"],
        ),
        # Equal parts stay in the order of the change.
        (("b.py", "+x"), ("a.py", "+x"), None, set(), ["b.py", "a.py"]),
    ],
)
def test_the_change_is_ranked_by_the_failure(
    triage, first, second, taken, words, order
):
    diff = hunk_of(*first) + hunk_of(*second)
    output = triage.change(diff, {taken: {999}} if taken else {}, words, 10000)
    assert headings(output) == order


def test_a_hunk_that_git_does_not_number_is_shown(triage):
    output = triage.change(hunk_of("a.py", header="@@ odd @@"), {}, set(), 10000)
    assert headings(output) == ["a.py"]


def test_a_hunk_that_only_removes_lines_is_shown(triage):
    diff = hunk_of("a.py", "-x", "@@ -5,2 +4,0 @@")
    assert headings(triage.change(diff, {}, set(), 10000)) == ["a.py"]


@pytest.mark.parametrize(
    ("header", "body", "taken"),
    [
        ("@@ -0,0 +7 @@", "+x", {7}),
        ("@@ -0,0 +1,5 @@", "\n".join(["+x"] * 5), {1, 2, 3, 4}),
    ],
)
def test_added_lines_that_are_already_on_the_page_are_skipped(
    triage, header, body, taken
):
    diff = hunk_of("a.py", body, header)
    assert headings(triage.change(diff, {"a.py": taken}, set(), 10000)) == []


def test_the_change_names_sixty_files(triage):
    diff = "".join(hunk_of(f"f{i:02}.py") for i in range(61))
    first = triage.change(diff, {}, set(), 100000).splitlines()[0]
    assert first == "Files: " + ", ".join(f"f{i:02}.py (+1 -0)" for i in range(60))


def test_unusual_file_names_in_the_change(triage):
    assert triage.change(hunk_of("x b/y.py"), {}, set(), 10000).startswith(
        "Files: y.py (+1 -0)\n"
    )
    quoted = 'diff --git "a/\\303.py" "b/\\303.py"\n@@ -1 +1 @@\n+x\n'
    assert "303" in triage.change(quoted, {}, set(), 10000)


def test_a_hunk_that_just_fits_is_whole(triage):
    body = "+" + "a" * 100
    hunk = f"@@ -1 +1 @@\n{body}"
    assert triage.change(hunk_of("a.py", body), {}, set(), len(hunk)) == (
        f"Files: a.py (+1 -0)\n### a.py\n```diff\n{hunk}\n```"
    )
    diff = hunk_of("a.py", body) + hunk_of("b.py", body)
    room = 2 * len(hunk) + len("a.py") + 12
    assert headings(triage.change(diff, {}, set(), room)) == ["a.py", "b.py"]
    assert headings(triage.change(diff, {}, set(), room - 1)) == ["a.py"]


def test_a_hunk_that_is_too_long_is_cut_at_a_line(triage):
    lines = ["+" + "a" * 202] * 10
    output = triage.change(hunk_of("a.py", "\n".join(lines)), {}, set(), 1500)
    cut = "\n".join(["@@ -1 +1 @@", *lines[:7], "... (cut here)"])
    assert output == f"Files: a.py (+10 -0)\n### a.py\n```diff\n{cut}\n```"


def test_a_hunk_with_too_little_room_is_left_for_a_smaller_one(triage):
    diff = hunk_of("big.py", "\n".join(["+" + "a" * 202] * 10)) + hunk_of("small.py")
    assert triage.change(diff, {}, {"big"}, 1000) == (
        "Files: big.py (+10 -0), small.py (+1 -0)\n"
        "### small.py\n```diff\n@@ -1 +1 @@\n+x\n```\n"
        "1 other parts of the change aren't shown."
    )


def test_the_page_shows_three_failing_tests(triage):
    code = []
    for name in "abcd":
        code += [f"def test_{name}():", "    a = 1", "    b = 2"]
    packet = "".join(f"FAILED t_x.py::test_{name}\n" for name in "abcd")
    output = triage.page(packet, {"t_x.py": code}, "")
    assert output.count("### t_x.py, the failing test") == 3


def test_the_page_looks_up_four_places_of_error_texts(triage):
    files = {f"f{i}.py": ["disk is broken"] + [""] * 8 for i in range(1, 5)}
    files["f5.py"] = ["net is down badly"] + [""] * 8
    packet = "     1  error: disk is broken\n     2  error: net is down badly"
    output = triage.page(packet, files, "")
    assert "### f4.py, holds" in output
    assert "### f5.py" not in output


@pytest.mark.parametrize(
    ("packet", "order"),
    [
        ("first storage\nsecond", ["storage.py", "a.py"]),
        ("\n".join(["x"] * 12 + ["storage"]), ["a.py", "storage.py"]),
    ],
)
def test_words_of_the_first_twelve_lines_rank_the_change(triage, packet, order):
    diff = hunk_of("storage.py", "+" + "y" * 20) + hunk_of("a.py")
    assert headings(triage.page(packet, {}, diff)) == order


def test_the_change_keeps_two_thousand_characters_on_a_full_page(triage):
    name = "d" * 200 + ".py"
    packet = "\n".join(f"{name}:{20 + 30 * i}" for i in range(60))
    diff = hunk_of("z.py", "\n".join(["+" + "a" * 197] * 10))
    output = triage.page(packet, {name: ["x = 1"] * 2000}, diff)
    assert len(output.split("# The change under test")[0]) > 24000
    assert "... (cut here)" in output


def test_files_and_folders_are_ordered_as_git_orders_them(triage, tmp_path):
    for name in ("c", "c.d", "c0", "a/f", "a.b/f", "a0/f"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    found = [f.relative_to(tmp_path).as_posix() for f in triage.in_page_order(tmp_path)]
    assert found == ["c0", "c.d", "c", "a0/f", "a/f", "a.b/f"]


def test_a_link_does_not_end_the_search_for_code(triage, tmp_path, scanner):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tmp_path / "outside.py").write_text("outside\n")
    (tree / "z.py").symlink_to(tmp_path / "outside.py")
    (tree / "a.py").write_text("inside\n")
    assert list(triage.sources(tree)) == ["a.py"]


@pytest.fixture
def asked(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in ("a.py", "Xa.py"):
        (tree / name).write_text("".join(f"line {i}\n" for i in range(1, 401)))
    return tree


@pytest.mark.parametrize(
    "reply",
    [
        "CAUSE: x\nSure: not sure\nNEED: a.py",
        "CAUSE: x\nSURE: sure\nSURE: not sure\nNEED: a.py",
    ],
)
def test_the_last_sure_line_decides(triage, asked, scanner, reply):
    assert triage.added(reply, asked, "")[1] == ["a.py"]


@pytest.mark.parametrize(
    ("want", "name"),
    [("`a.py`", "a.py"), ("**a.py**", "a.py"), ("'a.py'", "a.py"), ("Xa.py", "Xa.py")],
)
def test_marks_around_a_wanted_name_are_left_off(triage, asked, scanner, want, name):
    assert triage.added(f"NEED: {want}", asked, "")[1] == [name]


@pytest.mark.parametrize(
    ("want", "first", "last"),
    [("a.py:10-20", 10, 20), ("a.py:100", 40, 220), ("a.py:30", 1, 150)],
)
def test_the_wanted_lines_are_given(triage, asked, scanner, want, first, last):
    text, names = triage.added(f"NEED: {want}", asked, "")
    assert text.startswith(f"### a.py, lines {first} to {last} of 400\n")
    assert names == [want]


def not_found(path):
    return (f"### {path}\nNot found in the repository at this commit.", [])


def test_a_way_out_of_the_tree_is_refused_for_a_name_it_holds(triage, asked, scanner):
    assert triage.added("NEED: ../a.py", asked, "") == not_found("../a.py")


def test_a_link_is_refused_where_the_tree_holds_a_file_of_that_name(
    triage, asked, tmp_path, scanner
):
    (tmp_path / "outside.py").write_text("outside\n")
    (asked / "linked.py").symlink_to(tmp_path / "outside.py")
    (asked / "sub").mkdir()
    (asked / "sub/linked.py").write_text("inside\n")
    assert triage.added("NEED: linked.py", asked, "") == not_found("linked.py")


def test_a_folder_of_the_wanted_name_is_not_a_file(triage, tmp_path, scanner):
    (tmp_path / "deep").mkdir()
    (tmp_path / "deep/only.py").write_text("one\n")
    (tmp_path / "other/only.py").mkdir(parents=True)
    assert triage.added("NEED: only.py", tmp_path, "")[1] == ["deep/only.py"]


def test_two_wanted_files_are_given_exactly(triage, tmp_path, scanner):
    (tmp_path / "a.py").write_text("one\n")
    (tmp_path / "b.py").write_text("two\n")
    assert triage.added("NEED: a.py b.py", tmp_path, "") == (
        "### a.py, lines 1 to 1 of 1\n```\n    1  one\n```\n"
        "### b.py, lines 1 to 1 of 1\n```\n    1  two\n```",
        ["a.py", "b.py"],
    )


def test_a_workflow_range_and_a_workflow_without_a_failed_job(
    triage, tmp_path, scanner
):
    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("jobs:\n  first:\n    run: one\n  second:\n    run: two\n")
    page = "- Job `second` failed"
    ranged = triage.added("NEED: .github/workflows/ci.yml:1-2", tmp_path, page)[0]
    assert "lines 1 to 2 of 5" in ranged
    whole = triage.added("NEED: .github/workflows/ci.yml", tmp_path, "")[0]
    assert "lines 1 to 5 of 5" in whole


def test_an_added_file_stops_at_its_size(triage, tmp_path, scanner):
    (tmp_path / "big.py").write_text(("a" * 301 + "\n") * 45 + "b" * 132 + "\nc\n")
    text, _ = triage.added("NEED: big.py", tmp_path, "")
    assert text.startswith("### big.py, lines 1 to 46 of 47\n")


def test_an_added_file_may_hold_any_bytes(triage, tmp_path, scanner):
    (tmp_path / "odd.py").write_bytes(b"one \xff\n")
    assert "one \ufffd" in triage.added("NEED: odd.py", tmp_path, "")[0]


def test_a_change_may_hold_any_bytes(triage, checkout, monkeypatch, capsys, scanner):
    root, _base, _head = checkout
    (root / "file.py").write_bytes(b"later \xff\n")
    git(root, "commit", "-qam", "bytes")
    fake_gh(monkeypatch, triage, metadata(git(root, "rev-parse", "HEAD")))
    assert triage.main(["page", "example/repo", "123", "--checkout", str(root)]) == 0
    assert "+later \ufffd" in capsys.readouterr().out


def test_the_default_branch_may_have_any_name(triage, checkout, capfd):
    root, _base, head = checkout
    git(root, "update-ref", "refs/remotes/origin/trunk", head)
    git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    capfd.readouterr()
    assert triage.default_branch(root) == "origin/trunk"
    assert capfd.readouterr() == ("", "")


def test_without_a_head_the_usual_branch_is_found_quietly(triage, checkout, capfd):
    root, _base, _head = checkout
    capfd.readouterr()
    assert triage.default_branch(root) == "origin/main"
    assert capfd.readouterr() == ("", "")


def test_a_file_named_like_the_branch_is_not_the_branch(triage, checkout):
    root, _base, _head = checkout
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    (root / "origin").mkdir()
    (root / "origin/main").write_text("x")
    with pytest.raises(triage.PageError) as refused:
        triage.default_branch(root)
    assert str(refused.value) == "the checkout has no origin default branch"


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("echo said; echo why >&2; exit 1", "why"),
        ("echo said; exit 1", "said"),
        ("exit 1", "gh failed"),
        ("printf 'why \\377' >&2; exit 1", "why \ufffd"),
    ],
)
def test_what_gh_says_when_it_fails(triage, tmp_path, monkeypatch, script, message):
    program = tmp_path / "gh"
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(triage.PageError) as refused:
        triage.gh("run", "view", "1")
    assert str(refused.value) == message


def test_what_git_says_when_it_fails(triage, checkout):
    root, _base, _head = checkout
    with pytest.raises(triage.PageError) as silent:
        triage.git(root, "rev-parse", "--verify", "--quiet", "nothing")
    assert str(silent.value) == "git failed"
    with pytest.raises(triage.PageError) as loud:
        triage.git(root, "cat-file", "-p", "\udcff")
    assert str(loud.value).startswith("fatal:")
    assert "\ufffd" in str(loud.value)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "the following arguments are required: command, repo, run, --checkout"),
        (["page", "example/repo", "1"], "arguments are required: --checkout"),
        (["nope", "example/repo", "1", "--checkout", "."], "invalid choice: 'nope'"),
    ],
)
def test_wrong_arguments_are_refused(triage, monkeypatch, capsys, argv, message):
    monkeypatch.setattr(triage, "gh", lambda *_: pytest.fail("gh was run"))
    with pytest.raises(SystemExit) as refused:
        triage.main(argv)
    assert refused.value.code == 2
    assert message in capsys.readouterr().err


def test_an_attempt_is_a_number_and_an_error_is_one_line(
    triage, checkout, monkeypatch, capsys, scanner
):
    root, _base, head = checkout
    fake_gh(monkeypatch, triage, metadata(head), attempt=2)
    argv = ["page", "example/repo", "123", "--checkout", str(root)]
    assert triage.main([*argv, "--attempt", "02"]) == 0
    capsys.readouterr()

    def broken(*_args):
        raise triage.PageError("two\nlines")

    monkeypatch.setattr(triage, "gh", broken)
    assert triage.main(argv) == 1
    assert capsys.readouterr().err == "two lines\n"
