#!/usr/bin/env python3
"""Build the measured failed-run page from GitHub and a checkout."""

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

if __package__:
    from tools import secret_text
else:
    import secret_text

ANSI = re.compile(
    r"(?:\x1b|\^\[)\[[0-9;]*m"
)  # some logs hold the escape as the two characters ^[
STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
MARK = re.compile(
    r"^\s*(FAILED |ERROR |SUBFAILED|E  +\S|not ok|\[-\]|fatal:|failed: \[|ASSERTION FAILED|CLEANUP FAILED|AssertionError|Traceback|E: |curl: \(|[Ee]rror:|configuration error|##\[error\])"
)
SUMMARY = re.compile(
    r"=+ .*\b(failed|passed|error)s?\b.* in [\d.]+s|^Tests Passed: \d+|PLAY RECAP|^\S+ +: ok=\d+.*failed=\d+|^\d+ failed, "
)
NAME = re.compile(r"^(?:FAILED|ERROR|SUBFAILED\S*) (\S+::[^\s\[]+)")
RUN = re.compile(r"^##\[group\]Run ")
MOST = 16000  # characters of log on the page


def steps(text):
    """The log as {(job, step): [(line number, text)]}. Lines are numbered as in log.txt."""
    out = {}
    for n, line in enumerate(text.splitlines(), 1):
        part = line.split("\t", 2)
        job, step, body = part if len(part) == 3 else ("?", "?", line)
        out.setdefault((job, step), []).append(
            (n, ANSI.sub("", STAMP.sub("", body)).rstrip())
        )
    return out


def short(line):
    """Both ends of a long line, because the reason is often at the end."""
    return (
        line
        if len(line) <= 1000
        else f"{line[:400]} [... {len(line) - 1000} characters left out ...] {line[-600:]}"
    )


def failed_groups(lines):
    """The commands that hold an error line. GitHub starts each command's log with '##[group]Run', and an earlier command that passed may
    print refusals it expected, so only the failed command is shown."""
    starts = [i for i, (_, t) in enumerate(lines) if RUN.match(t)] or [0]
    out = []
    for a, b in zip(starts, starts[1:] + [len(lines)]):
        if any("##[error]" in t for _, t in lines[a:b]):
            out.append(lines[a:b])
    return out or [lines]


def log_excerpt(lines, room):
    """The command and its first output, its end, then a few lines around each different mark from the top, until the room is used."""
    end = next(
        (i for i, (_, t) in enumerate(lines) if "##[error]" in t), len(lines) - 1
    )
    head = next(
        (i for i, (_, t) in enumerate(lines) if t.startswith("##[endgroup]")), 0
    )
    keep = set(range(0, min(2, end + 1))) | set(range(head, min(head + 16, end + 1)))
    tail = [
        i for i in range(max(0, end - 60), end + 1) if not NAME.match(lines[i][1])
    ]  # the failing tests are listed above the excerpt
    keep.update(tail[-25:])
    size, seen = sum(len(short(lines[i][1])) + 8 for i in keep), set()
    for i, (_, t) in enumerate(lines[: end + 1]):
        if not MARK.match(t) or NAME.match(t):
            continue
        same = re.sub(r"\d+|0x[0-9a-f]+", "N", t.strip())[:160]
        if same in seen:
            continue
        seen.add(same)
        new = [k for k in range(max(0, i - 6), min(len(lines), i + 5)) if k not in keep]
        cost = sum(len(short(lines[k][1])) + 8 for k in new)
        if size + cost > room:
            continue
        keep.update(new)
        size += cost
    out, last = [], None
    for i in sorted(keep):
        if last is not None and i != last + 1:
            out.append("   ...")
        out.append(f"{lines[i][0]:>6}  {short(lines[i][1])}")
        last = i
    return "\n".join(out)


PAGE = 26000  # characters, about 8,000 tokens
LOG, CODE = (
    9500,
    10000,
)  # the log's share, and the code's. The change gets what is left.
TEXT = {
    ".py",
    ".sh",
    ".yml",
    ".yaml",
    ".toml",
    ".j2",
    ".ts",
    ".js",
    ".ps1",
    ".psd1",
    ".cfg",
    ".ini",
    ".json",
    ".md",
    ".hcl",
    "",
}
SKIP = {"node_modules", ".git", "fixtures", "__pycache__"}
COMMON = {
    "failed",
    "commit",
    "change",
    "repository",
    "python",
    "checks",
    "ansible",
    "tests",
}
NOT_CODE = (".md", ".json", ".lock")


def cut_log(packet):
    """The packet as it is, or its two ends when it is too long: the head names the failures, the end holds the last error."""
    if len(packet) <= LOG:
        return packet
    return packet[: LOG // 3] + "\n... (left out) ...\n" + packet[-(LOG * 2 // 3) :]


def in_page_order(folder):
    """Every path under the folder, in the order that the measured pages were built in. The first matches win a place on the page, and a file
    system lists a folder in an order of its own, so the order is set here. It is git's order, in which a folder's name ends in "/":
    a folder's files come last name first, the folders beside one another are listed last name first too, and then each is opened first
    name first."""

    def listed(where):
        return sorted(
            where.iterdir(),
            key=lambda f: (
                os.fsencode(f.name)
                + (b"/" if f.is_dir() and not f.is_symlink() else b"")
            ),
            reverse=True,
        )

    def below(entries):
        folders = [f for f in entries if f.is_dir() and not f.is_symlink()]
        inside = [listed(f) for f in folders]
        for entries_there in inside:
            yield from (f for f in entries_there if not f.is_dir())
        for entries_there in reversed(inside):
            yield from below(entries_there)

    top = listed(folder)
    yield from (f for f in top if not f.is_dir())
    yield from below(top)


def sources(root):
    """The tree's code as {path: lines}, checked for secrets."""
    texts = {}
    for f in in_page_order(root):
        if f.is_symlink():
            continue
        if (
            f.is_file()
            and f.suffix in TEXT
            and f.stat().st_size < 400_000
            and not SKIP & set(f.relative_to(root).parts)
        ):
            try:
                texts[f.relative_to(root).as_posix()] = f.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                pass
    # One check for the whole tree: a check of each file on its own takes a minute for a few hundred.
    return {
        name: text.splitlines()
        for name, text in zip(texts, checked_all(list(texts.values())))
    }


def same_file(f, path):
    return f == path or f.endswith("/" + path) or path.endswith("/" + f)


def failing_tests(packet, files):
    for path, name in dict.fromkeys(
        re.findall(r"([\w./-]+\.py)::(?:\w+::)*(\w+)", packet)
    ):
        for f in files:
            if not same_file(f, path):
                continue
            try:
                tree = ast.parse("\n".join(files[f]))
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if (
                    isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == name
                ):
                    yield (
                        f,
                        n.lineno,
                        min(n.end_lineno or n.lineno, n.lineno + 70),
                        "the failing test",
                    )


def error_texts(packet, files):
    """Where the code holds the words of an error message. Words found in more than four places say nothing, so they are left out."""
    pieces = []
    for line in packet.splitlines():
        if re.match(r"\s*\d+  .*(FAILED|[Ee]rror|failed|fatal|E  )", line):
            message = re.sub(r"^\S*(ASSERTION|CLEANUP) FAILED:?", "", line[8:])
            for q in re.split(r"[\"'`{}$:]|\s/\S+|/tmp/\S+|\b\d+\b", message):
                q = q.strip(" .=>()[]")
                if len(q) >= 14 and " " in q:
                    pieces.append(q)
    for q in dict.fromkeys(pieces):
        hits = [
            (f, i)
            for f, ls in files.items()
            if not f.endswith(NOT_CODE)
            for i, l in enumerate(ls, 1)
            if q in l
        ]
        if 0 < len(hits) <= 4:
            for f, i in hits:
                yield f, max(1, i - 28), i + 8, f'holds the text "{q[:60]}"'


def named_lines(packet, files):
    for path, line in dict.fromkeys(
        re.findall(r"([\w./-]+\.(?:py|sh|yml|ts|js|ps1)):(\d+)", packet)
    ):
        for f in files:
            if same_file(f, path) and int(line) <= len(files[f]):
                yield f, max(1, int(line) - 14), int(line) + 8, "named in the log"


def failed_jobs(packet):
    return list(dict.fromkeys(re.findall(r"(?m)^- Job `([^`]+)` failed", packet)))


def job_block(lines, label):
    """First and last line of a job in a workflow file, by its key or its name. A reused workflow's job is shown as "caller / job"."""
    starts = [i for i, l in enumerate(lines, 1) if re.match(r"  [\w-]+:\s*$", l)]
    want = label.split(" / ")[0].split(" (")[0].strip()
    for a, b in zip(starts, starts[1:] + [len(lines) + 1]):
        names = {lines[a - 1].strip(" :")}
        names |= {
            m[1].strip("\"' ")
            for l in lines[a : b - 1]
            if (m := re.match(r"    name: (.+)$", l))
        }
        if want in names:
            return a, b - 1
    return None


def failed_commands(packet, files):
    runs = list(
        dict.fromkeys(r.strip() for r in re.findall(r"##\[group\]Run (.+)", packet))
    )
    for run in runs:
        for role in re.findall(
            r"tests/([a-z_]+)/run\.sh", run
        ):  # a role's test folder has the role's name
            for f in files:
                if f.endswith(f"roles/{role}/tasks/main.yml"):
                    yield f, 1, 90, "the role that this test drives"
        for path in re.findall(r"[\w./-]+\.(?:sh|py|ps1)", run):
            for f in files:
                if same_file(f, path):
                    yield f, 1, 30, "the script that failed"
    for f, ls in files.items():
        if not f.startswith(".github/workflows/"):
            continue
        for label in failed_jobs(packet):
            block = job_block(ls, label)
            if not block:
                continue
            a, b = block
            hits = [
                i
                for i in range(a, b + 1)
                if ls[i - 1].strip().removeprefix("- ").removeprefix("run: ") in runs
            ]
            for i in hits:
                yield (
                    f,
                    max(a, i - 10),
                    min(b, i + 14),
                    f"the failed step of job {label}",
                )
            if not hits:
                yield f, a, min(b, a + 45), f"the start of job {label}"


def shown_code(points, files):
    size, parts, taken = 0, [], {}
    for f, a, b, why in points:
        done = taken.setdefault(f, set())
        lines = [n for n in range(a, min(b, len(files[f])) + 1) if n not in done]
        text = "\n".join(f"{n:>5}  {files[f][n - 1][:300]}" for n in lines)
        if len(lines) < 3 or size + len(text) > CODE:
            continue
        done.update(lines)
        size += len(text)
        parts.append(f"### {f}, {why}\n```\n{text}\n```")
    return "\n".join(parts) or "Nothing in the code could be tied to the error.", taken


def change(diff, taken, words, room):
    """Every changed file by name, then the hunks, nearest to the failure first. A hunk that only adds lines already on the page is skipped.
    One that is too long is cut, so that a large new file under test isn't lost."""
    names, hunks = [], []
    for d in re.split(r"(?m)^(?=diff --git )", diff)[1:]:
        name = d.splitlines()[0].rsplit(" b/", 1)[-1]
        plus, minus = (
            len(re.findall(r"(?m)^\+(?!\+\+)", d)),
            len(re.findall(r"(?m)^-(?!--)", d)),
        )
        names.append(f"{name} (+{plus} -{minus})")
        score = (
            (3 if taken.get(name) else 0)
            + sum(w in name for w in words)
            - (2 if name.endswith(NOT_CODE) else 0)
        )
        for h in re.split(r"(?m)^(?=@@ )", d)[1:]:
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))?", h)
            new = set(range(int(m[1]), int(m[1]) + int(m[2] or 1))) if m else set()
            seen = len(new & taken.get(name, set())) / len(new) if new else 0
            if seen < 0.8 or re.search(r"(?m)^-", h):
                hunks.append((-score, len(h), name, h))
    out, size = ["Files: " + ", ".join(names[:60])], 0
    for _, _, name, h in sorted(hunks, key=lambda x: (x[0], x[1])):
        h = "\n".join(l[:300] for l in h.splitlines())
        if size + len(h) > room:
            if room - size < 1500:
                continue
            h = h[: room - size - 60].rsplit("\n", 1)[0] + "\n... (cut here)"
        size += len(h) + len(name) + 12
        out.append(f"### {name}\n```diff\n{h}\n```")
    left = len(hunks) - (len(out) - 1)
    return "\n".join(out) + (
        f"\n{left} other parts of the change aren't shown." if left else ""
    )


def page(packet, files, diff):
    tests = list(failing_tests(packet, files))[
        :3
    ]  # many failing tests often share one cause, and the rest needs room
    texts = list(error_texts(packet, files))[:4]
    points = (
        tests
        + texts
        + list(failed_commands(packet, files))
        + list(named_lines(packet, files))
    )
    code, taken = shown_code(points, files)
    head = "\n".join(packet.splitlines()[:12])
    words = set(re.findall(r"[a-z][a-z_]{5,}", head.lower())) - COMMON
    top = (
        cut_log(packet)
        + "\n\n# The code this points at\n\n"
        + code
        + "\n\n# The change under test\n\n"
    )
    return top + change(diff, taken, words, max(2000, PAGE - len(top)))


LEAD = r"(?m)^[\s>*_`#-]*"
MOST_ADDED = 14000


def added_excerpt(f, name, a, b, page):
    """The lines asked for. For a workflow file without a range, the failed job. Otherwise the file from its start."""
    lines = checked(f.read_text(encoding="utf-8", errors="replace")).splitlines()
    if not a and name.startswith(".github/workflows/"):
        a, b = next(
            (x for label in failed_jobs(page) if (x := job_block(lines, label))),
            (None, None),
        )
    a, b = max(1, a or 1), min(len(lines), b or len(lines))
    out, size = [], 0
    for n in range(a, b + 1):
        row = f"{n:>5}  {lines[n - 1][:300]}"
        size += len(row) + 1
        if size > MOST_ADDED:
            break
        out.append(row)
    last = a + len(out) - 1
    return (
        f"### {name}, lines {a} to {last} of {len(lines)}\n```\n"
        + "\n".join(out)
        + "\n```"
    )


def added(text, code, page):
    """What the NEED line asked for: the text to add and the names given. None when nothing was asked for."""
    m = re.search(LEAD + r"NEED[*_`]*:[*_`]* *(.+)$", text)
    sure = re.findall(LEAD + r"SURE[*_`]*:[*_`]* *(not sure|sure)\b", text, re.I)
    if not m or (
        re.search(LEAD + r"CAUSE\b", text) and sure[-1:] != ["not sure"]
    ):  # an unsure cause beside a request still gets the files
        return None
    parts, names = [], []
    code = Path(code).resolve()
    for want in [
        w for w in re.split(r"[,\s]+", m[1].replace("`", " ").replace("*", " ")) if w
    ][:3]:
        path, _, span = want.strip("'\"").partition(":")
        r = re.match(r"(\d+)(?:-(\d+))?$", span)
        a = int(r[1]) if r else None
        b = (int(r[2]) if r[2] else a + 120) if r else None
        if r and not r[2]:
            a = max(1, a - 60)
        candidate = code / path
        outside = Path(path).is_absolute() or ".." in Path(path).parts
        linked = any(
            p.is_symlink()
            for p in (candidate, *candidate.parents)
            if p != code and code in p.parents
        )
        f = candidate.resolve()
        if outside or linked:
            parts.append(f"### {path}\nNot found in the repository at this commit.")
            continue
        if not (f.is_file() and f.is_relative_to(code)):
            same = (
                [
                    p
                    for p in code.rglob(f.name)
                    if p.is_file()
                    and not p.is_symlink()
                    and p.resolve().is_relative_to(code)
                ]
                if f.name
                else []
            )
            if len(same) != 1:
                parts.append(f"### {path}\nNot found in the repository at this commit.")
                continue
            f = same[0].resolve()  # the one file of that name
            parts.append(f"There is no {path}. The only file of that name is this one:")
        name = f.relative_to(code).as_posix()
        names.append(name + (f":{span}" if r else ""))
        parts.append(added_excerpt(f, name, a, b, page))
    return checked("\n".join(parts)), names


class PageError(Exception):
    """A run cannot safely produce a page."""


def checked_all(texts):
    """Return only texts that the shared scanner checked and masked."""
    try:
        results = [m.text for m in secret_text.mask([t.encode() for t in texts])]
    except secret_text.Unchecked as error:
        raise PageError(f"the page can't be checked for secrets: {error}") from error
    if None in results:
        raise PageError("the page can't be checked for secrets: text is over 32 MiB")
    return results


def checked(text):
    return checked_all([text])[0]


def packet(info, log):
    """The measured packet rules, with the log supplied by GitHub."""
    found = steps(log)
    out = [
        f"# Failed CI run\n\nRepository {info['repo']}, commit {info['sha'][:12]}. Change: {info['title']}\n"
    ]
    for job, names in info["failed"]:
        out.append(f"- Job `{job}` failed at step: {', '.join(names) or 'not named'}")
    for (job, step), lines in found.items():
        if not any("##[error]" in t for _, t in lines):
            continue
        for group in failed_groups(lines):
            hits = [m[1] for _, t in group if (m := NAME.match(t))]
            names = list(dict.fromkeys(hits))
            sums = [f"{n}: {t.strip()}" for n, t in group if SUMMARY.search(t)]
            out.append(
                f"\n## {job}, "
                + (
                    f"step {step}"
                    if step != "UNKNOWN STEP"
                    else "the command that failed"
                )
                + "\n"
            )
            if names:
                out.append(
                    f"Failing test cases: {len(hits)}, in {len(names)} test functions: "
                    + ", ".join(names[:20])
                )
            if sums:
                out.append("Counts, with line numbers: " + " | ".join(sums[-4:]))
            out.append(
                "\n```\n"
                + log_excerpt(group, MOST // max(1, len(info["failed"])))
                + "\n```"
            )
    return "\n".join(out)


def checked_names(info):
    """The title and the names of the failed jobs and steps, checked for secrets like every other text on the page."""
    texts = [info["title"]]
    for job, steps_there in info["failed"]:
        texts += [job, *steps_there]
    masked = iter(checked_all(texts))
    title = next(masked)
    failed = [
        [next(masked), [next(masked) for _ in steps_there]]
        for _, steps_there in info["failed"]
    ]
    return {**info, "title": title, "failed": failed}


def render(info, log, tree, diff):
    """Build the measured page from individually checked inputs."""
    info = checked_names(info)
    return page(packet(info, checked(log)), sources(Path(tree)), checked(diff))


def gh(*args):
    result = subprocess.run(["gh", *args], capture_output=True, check=False)
    # A log can hold any bytes, and one that isn't UTF-8 must not cost the page.
    output, error = (
        raw.decode(errors="replace") for raw in (result.stdout, result.stderr)
    )
    if result.returncode:
        raise PageError(error.strip() or output.strip() or "gh failed")
    return output


def git(checkout, *args):
    result = subprocess.run(
        ["git", "-C", str(checkout), *args], capture_output=True, check=False
    )
    if result.returncode:
        raise PageError(result.stderr.decode(errors="replace").strip() or "git failed")
    return result.stdout


def archive(checkout, commit, tree):
    """Materialize regular files only, without following archive links."""
    data = git(checkout, "archive", commit)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive_file:
        for item in archive_file:
            name = PurePosixPath(item.name)
            if name.is_absolute() or ".." in name.parts:
                continue
            if not item.isfile():
                continue
            target = tree.joinpath(*name.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive_file.extractfile(item) as source, target.open("wb") as output:
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)


def default_branch(checkout):
    symbolic = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if symbolic.returncode == 0:
        return symbolic.stdout.strip()
    for name in ("origin/main", "origin/master"):
        if (
            subprocess.run(
                ["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet", name],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ):
            return name
    raise PageError("the checkout has no origin default branch")


def change_base(checkout, commit):
    branch = default_branch(checkout)
    on_branch = (
        subprocess.run(
            ["git", "-C", str(checkout), "merge-base", "--is-ancestor", commit, branch],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if on_branch:
        return git(checkout, "rev-parse", f"{commit}^").decode().strip()
    return git(checkout, "merge-base", commit, branch).decode().strip()


def page_for_run(repo, run, checkout, attempt=None):
    checkout = Path(checkout).resolve()
    tail = ("--attempt", str(attempt)) if attempt is not None else ()
    data = json.loads(
        gh(
            "run",
            "view",
            str(run),
            "--repo",
            repo,
            "--json",
            "conclusion,status,headSha,displayTitle,jobs",
            *tail,
        )
    )
    if data["status"] != "completed":
        raise PageError(f"run {run} is still {data['status']}")
    failed = [
        [
            job["name"],
            [step["name"] for step in job["steps"] if step["conclusion"] == "failure"],
        ]
        for job in data["jobs"]
        if job["conclusion"] == "failure"
    ]
    if not failed:
        raise PageError(f"run {run} ended {data['conclusion']} with no failed job")
    commit = data["headSha"]
    exists = subprocess.run(
        ["git", "-C", str(checkout), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if exists.returncode:
        raise PageError(
            f"commit {commit} isn't in {checkout}: run git -C {checkout} fetch origin {commit}"
        )
    try:
        log = gh("run", "view", str(run), "--repo", repo, "--log-failed", *tail)
    except PageError as error:
        raise PageError(f"run {run} has no log: {error}") from error
    if not log:
        raise PageError(f"run {run} has no log: gh returned no log")
    base = change_base(checkout, commit)
    # The page's rules read git's plain form, whatever the user's own diff settings are.
    plain = (
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )
    diff = git(checkout, "diff", *plain, base, commit).decode(errors="replace")
    info = {
        "repo": repo.split("/", 1)[-1],
        "sha": commit,
        "title": data["displayTitle"],
        "failed": failed,
    }
    with tempfile.TemporaryDirectory(prefix="triage-") as folder:
        tree = Path(folder)
        archive(checkout, commit, tree)
        output = render(info, log, tree, diff)
    return output, base, commit


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["page"])
    parser.add_argument("repo")
    parser.add_argument("run")
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--attempt", type=int)
    args = parser.parse_args(argv)
    try:
        output, base, commit = page_for_run(
            args.repo, args.run, args.checkout, args.attempt
        )
    except (PageError, OSError, ValueError, KeyError) as error:
        print(str(error).replace("\n", " "), file=sys.stderr)
        return 1
    print(f"change: {base[:12]}..{commit[:12]}", file=sys.stderr)
    print(output, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
