#!/usr/bin/env python3
"""Check the claims in this seat's queue rows, each with one fixed yes-or-no request."""

import json
import os
import re
import sys
from http.client import HTTPException
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if __package__:
    from tools import gatherer
else:
    import gatherer


SOURCE_LIMIT = 24000
CLAIMS_LIMIT = 20
CLAIM_LENGTH = 500
# One Bonsai answer may take 15 minutes, with one caller ahead in the queue.
TIMEOUT = 1800
ATTEMPTS = 3
RETRY_WAIT = 10
TOO_LONG = "the source is too long for the model's window; name a line range"
CAUTION = (
    "A flag means the checker found the source does not support the claim: read that part of the source again before acting on it. "
    "No flag does not mean the claim is true."
)
HEADER = re.compile(r"CHECK (\S+) (/.*?)(?::([0-9]+)-([0-9]+))?")
CLAIM = re.compile(r"([0-9]+)\. (.+)")


class NotChecked(Exception):
    """The row can't be checked as it is written, so it closes with this reason."""


class ServiceError(Exception):
    """The model gave no usable reply, so the row stays in progress."""


def allowed_paths():
    raw = os.environ.get("CHECKER_READS")
    if raw is None:
        raise gatherer.GathererError("CHECKER_READS is missing")
    try:
        values = json.loads(raw)
    except ValueError:
        values = None
    if not isinstance(values, list) or not all(
        isinstance(value, str) and value.startswith("/") for value in values
    ):
        raise gatherer.GathererError(
            "CHECKER_READS must be a JSON list of absolute paths"
        )
    return [Path(os.path.realpath(value)) for value in values]


def model_service():
    """The chat endpoint and key in the seat's own models.json."""
    folder = os.environ.get("PI_CODING_AGENT_DIR")
    if not folder:
        raise gatherer.GathererError("PI_CODING_AGENT_DIR is missing")
    try:
        models = json.loads((Path(folder) / "models.json").read_text())
        provider = models["providers"]["llamaswap"]
        return f"{provider['baseUrl']}/chat/completions", provider["apiKey"]
    except (OSError, ValueError, LookupError, TypeError) as error:
        raise gatherer.GathererError(
            "models.json has no usable llamaswap provider"
        ) from error


def parse_body(body):
    """The kind, path, line range or None, and claims that a row's body names."""
    first, *rest = (line.strip() for line in body.split("\n"))
    header = HEADER.fullmatch(first)
    if header is None:
        raise NotChecked("line 1 must be CHECK <kind> <absolute path>[:<first>-<last>]")
    kind, path, start, end = header.groups()
    if kind not in ("log", "page"):
        raise NotChecked("the kind must be log or page")
    span = None
    if start is not None:
        span = int(start), int(end)
        if not 1 <= span[0] <= span[1]:
            raise NotChecked(
                "the line range must start at 1 and not end before it starts"
            )
    claims = []
    for number, line in enumerate(filter(None, rest), 1):
        found = CLAIM.fullmatch(line)
        if found is None or found[1] != str(number):
            raise NotChecked(
                "claims must be written '<n>. <claim>', numbered from 1 with no gaps"
            )
        if len(found[2]) > CLAIM_LENGTH:
            raise NotChecked(f"claim {number} is over {CLAIM_LENGTH} characters")
        claims.append(found[2])
    if not claims:
        raise NotChecked("at least 1 claim is needed")
    if len(claims) > CLAIMS_LIMIT:
        raise NotChecked(f"at most {CLAIMS_LIMIT} claims are allowed")
    return kind, path, span, claims


def source_text(path, span, reads):
    """The text to check against; a refused path is never opened."""
    real = Path(os.path.realpath(path))
    if not any(real.is_relative_to(allowed) for allowed in reads):
        raise NotChecked("the path is outside the folders the checker may read")
    gatherer.secret_check(path)  # the name the row gave
    gatherer.secret_check(str(real))  # the file that would be opened
    if not real.is_file():
        raise NotChecked("the source is missing or is not a file")
    data = real.read_bytes()
    if span is not None:
        lines = data.split(b"\n")
        if not lines[-1]:
            lines.pop()
        first, last = span
        if last > len(lines):
            raise NotChecked(
                f"the line range is past the file's end, which is line {len(lines)}"
            )
        data = b"\n".join(lines[first - 1 : last])
    if len(data) > SOURCE_LIMIT:
        raise NotChecked(
            f"the source is {len(data):,} bytes, over {SOURCE_LIMIT:,}; "
            "name a line range"
        )
    return data.decode(errors="replace")


def retry_after(headers):
    value = headers.get("Retry-After", "")
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value) else 1


def reply_text(response):
    content = json.load(response)["choices"][0]["message"]["content"]
    if content is None:
        return ""
    if not isinstance(content, str):
        raise TypeError("the reply's content is not text")
    return content


def ask(service, kind, source, claim):
    """The model's reply to one claim. The request is the one slice 10 tested."""
    url, key = service
    payload = {
        "model": "gen",
        "temperature": 0,
        "max_tokens": 8,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {
                "role": "system",
                "content": f"You check whether a {kind} supports a claim. Reply with one word: yes if the {kind} supports the claim, no if it does not.",
            },
            {
                "role": "user",
                "content": f"{kind.title()}:\n\n{source}\n\nClaim: {claim}",
            },
        ],
    }
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    failures = 0
    while True:
        try:
            try:
                with urlopen(request, timeout=TIMEOUT) as response:
                    return reply_text(response)
            except HTTPError as error:
                if error.code == 429:
                    sleep(retry_after(error.headers))
                    continue
                # llama-swap may reword llama-server's refusal, so look for its name
                # anywhere in the body.
                if error.code == 400 and b"exceed_context_size_error" in error.read():
                    raise NotChecked(TOO_LONG) from error
                raise ServiceError(f"HTTP {error.code}: {error.reason}") from error
        except (
            ServiceError,
            OSError,
            HTTPException,
            ValueError,
            LookupError,
            TypeError,
        ) as error:
            failures += 1
            if failures == ATTEMPTS:
                raise ServiceError(str(error)) from error
        sleep(RETRY_WAIT)


def report(path, span, claims, replies):
    flagged, unreadable, clear = [], [], []
    for number, (claim, reply) in enumerate(zip(claims, replies, strict=True), 1):
        answer = reply.lower().strip().rstrip(".")
        if answer == "no":
            flagged.append(f"FLAGGED {number}: {claim}")
        elif answer == "yes":
            clear.append(f"NO FLAG {number}: {claim}")
        else:
            unreadable.append(f"UNREADABLE {number}: {claim} (reply: {reply})")
    lines = f":{span[0]}-{span[1]}" if span else ""
    return "\n".join(
        [
            f"CHECKED {len(claims)} claims against {path}{lines}: "
            f"{len(flagged)} flagged, {len(unreadable)} unreadable.",
            *flagged,
            *unreadable,
            *clear,
            CAUTION,
        ]
    )


def check(body, reads, service):
    """The text that closes a row with this body."""
    try:
        kind, path, span, claims = parse_body(body)
        source = source_text(path, span, reads)
        replies = [ask(service, kind, source, claim) for claim in claims]
    except (NotChecked, gatherer.GathererError, OSError, ValueError) as error:
        return f"NOT CHECKED: {error}"
    return report(path, span, claims, replies)


def take(attempted):
    """The next row to try: pending rows first, then rows a past run left."""
    rows = [
        row
        for row in gatherer.call_rig(
            "queue", "list", "--owned", "--state", "pending,in-progress", "--json"
        )
        if "stuck-sweep-finding" not in row.get("tags", [])
        and row["qitemId"] not in attempted
    ]
    for row in sorted(
        rows, key=lambda row: (row["state"] != "pending", row["tsCreated"])
    ):
        if row["state"] == "pending":
            try:
                gatherer.call_rig("queue", "claim", row["qitemId"], "--json")
            except gatherer.GathererError as error:
                if re.search("qitem_not_claimable|qitem_state_changed", str(error)):
                    continue
                raise
        return gatherer.call_rig("queue", "show", row["qitemId"], "--full", "--json")
    return None


def run():
    reads = allowed_paths()
    service = model_service()
    attempted = set()
    while row := take(attempted):
        row_id = row["qitemId"]
        attempted.add(row_id)
        try:
            gatherer.close_row(row_id, check(row["body"], reads, service))
        except (ServiceError, gatherer.GathererError) as error:
            print(f"{row_id}: not checked, left in progress: {error}", file=sys.stderr)


def main(argv):
    if argv == ["run"]:
        run()
        return 0
    if argv[:1] == ["launch"]:
        return gatherer.main(["launch", "--agent", "checker", *argv[1:]])
    raise gatherer.GathererError("expected run or launch -- <pi command>")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except gatherer.GathererError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
