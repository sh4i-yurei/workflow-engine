"""Holding back keys, tokens and private keys before a text reaches a model.

Every fake secret is made at random while the test runs, so none is committed.
"""

import base64
from dataclasses import dataclass
import functools
import hashlib
import http.server
import io
import json
import os
import re
from pathlib import Path
import runpy
import secrets
import site
import socket
import string
import subprocess
import sys
import tarfile
import time
import tempfile
import threading
import urllib.request
import uuid

import pytest

from tools import secret_text
from tools.secret_text import Masked, NotInstalled, Unchecked, mask

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = "08300905d9c526a19712779ba05084a734ed9fdcc633da72a8ec4a708a6ba2ac"
SCANNER = "180e4c18aa5f556b4b8e25c900840370bced8b6775105de9b84b20ef7f96b171"
M = "[held back: possible secret]"
ALPHANUMERIC = string.ascii_letters + string.digits
HEX = "0123456789abcdef"
DIGITS = "123456789"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="session")
def archive():
    """The pinned release, downloaded once and checked at every use."""
    kept = Path.home() / ".cache/workflow-engine/betterleaks-2.0.3.tar.gz"
    if not kept.is_file() or sha256(kept.read_bytes()) != ARCHIVE:
        with urllib.request.urlopen(secret_text.URL, timeout=120) as answer:
            data = answer.read()
        assert sha256(data) == ARCHIVE
        kept.parent.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(f"{kept.name}.{os.getpid()}")
        part.write_bytes(data)
        part.replace(kept)
    return kept


@pytest.fixture(scope="session")
def real_scanner(archive, tmp_path_factory):
    with tarfile.open(archive) as members:
        data = members.extractfile("betterleaks").read()
    assert sha256(data) == SCANNER
    program = tmp_path_factory.mktemp("scanner") / "betterleaks"
    program.write_bytes(data)
    program.chmod(0o755)
    return program


@pytest.fixture
def scanner(real_scanner, monkeypatch):
    monkeypatch.setattr(secret_text, "PROGRAM", real_scanner)


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """Put a small Python program in the scanner's place."""

    def put(body):
        program = tmp_path / "stand-in"
        program.write_text(f"#!/usr/bin/python3\nimport json, os, sys, time\n{body}\n")
        program.chmod(0o755)
        monkeypatch.setattr(secret_text, "PROGRAM", program)

    return put


def some(count, alphabet=ALPHANUMERIC):
    """Random characters, with a letter and a digit among the first ones."""
    start = "k7" if alphabet == ALPHANUMERIC else ""
    return start + "".join(secrets.choice(alphabet) for _ in range(count - len(start)))


def varied(count):
    """As `some`, with no character twice, because the scanner passes over one with little variety."""
    rest = ALPHANUMERIC.replace("k", "").replace("7", "")
    return "k7" + "".join(secrets.SystemRandom().sample(rest, count - 2))


def token():
    return "ghp_" + some(36)


def private_key(*command):
    done = subprocess.run(["openssl", *command], capture_output=True, text=True, check=True)
    return done.stdout


@functools.cache
def rsa_key():
    return private_key("genrsa", "2048")


@dataclass(frozen=True)
class Fake:
    """A secret and the ordinary text it stands between."""

    secret: str
    before: str = ""
    after: str = ""

    def __str__(self):
        return self.before + self.secret + self.after


def aws_key_id():
    # No repeated character, because the scanner passes over one with little variety.
    return "AKIA" + "".join(secrets.SystemRandom().sample("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16))


def json_web_token():
    claims = base64.urlsafe_b64encode(b'{"sub":"1234567890","name":"x"}').decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{claims}.{some(43)}"


FAKES = {
    "GitHub token": lambda: Fake(token()),
    "GitHub fine-grained token": lambda: Fake(f"github_pat_{some(22)}_{some(59)}"),
    "GitHub app token": lambda: Fake("ghs_" + some(36)),
    "Anthropic key": lambda: Fake(f"sk-ant-api03-{some(93)}AA"),
    "OpenAI project key": lambda: Fake(f"sk-proj-{some(74)}T3BlbkFJ{some(74)}"),
    "AWS key id": lambda: Fake(aws_key_id()),
    "AWS secret": lambda: Fake(some(40), "aws_secret_access_key = "),
    "AWS secret in the environment": lambda: Fake(some(40), "AWS_SECRET_ACCESS_KEY="),
    "DigitalOcean token": lambda: Fake("dop_v1_" + some(64, HEX)),
    "Tailscale key": lambda: Fake(f"tskey-auth-k{some(11)}CNTRL-{some(32)}"),
    "Slack token": lambda: Fake(f"xoxb-{some(12, DIGITS)}-{some(12, DIGITS)}-{some(24)}"),
    "npm token": lambda: Fake("npm_" + some(36)),
    "PyPI token": lambda: Fake("pypi-AgEIcHlwaS5vcmc" + some(160)),
    "Vault token": lambda: Fake("hvs." + some(95)),
    "OpenBao token": lambda: Fake("s." + some(24)),
    "JSON web token": lambda: Fake(json_web_token()),
    "short private key": lambda: Fake(private_key("genpkey", "-algorithm", "ed25519")),
    "RSA private key": lambda: Fake(rsa_key()),
    "age key": lambda: Fake("AGE-SECRET-KEY-1" + some(58, "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L")),
    "Cloudflare token": lambda: Fake(some(40), "CLOUDFLARE_API_TOKEN="),
    "password setting": lambda: Fake(some(24), "DB_PASSWORD="),
    "pass setting": lambda: Fake(some(24), "DB_PASS="),
    "pwd setting": lambda: Fake(some(24), "pwd: "),
    "Django secret key": lambda: Fake(some(24) + "!@#%^&*(-_=+)" + some(13), 'SECRET_KEY = "', '"'),
    "bearer header": lambda: Fake(some(48), "Authorization: Bearer "),
    "cookie": lambda: Fake(some(40), "Cookie: theme=dark; sessionid="),
    "cookie of an answer": lambda: Fake(some(32), "Set-Cookie: sid=", "; Path=/"),
    "database address": lambda: Fake(some(24), "postgres://app:", "@db.internal:5432/app"),
    "address with a password": lambda: Fake(some(16), "https://deploy:", "@host.example/x"),
    "address with a token": lambda: Fake(some(40), "https://", "@host.example/team/x"),
    "address without a user": lambda: Fake(some(24), "redis://:", "@cache:6379"),
    "address with a query": lambda: Fake(some(32), "https://h.example/x?access_token=", "&b=1"),
    "netrc line": lambda: Fake(some(20), "machine h.example login me password "),
    "password option": lambda: Fake(some(20), "mysql --password ", " -h db"),
    "token option": lambda: Fake(some(32), "tool --token=", " -v"),
    "sshpass": lambda: Fake(some(20), "sshpass -p '", "' ssh host"),
    "curl user": lambda: Fake(some(24), "curl -s -u me:", " https://h.example"),
    "shadow line": lambda: Fake(f"$6${some(16)}${some(86)}", "root:", ":19000:0:99999:7:::"),
    "htpasswd line": lambda: Fake("$2y$05$" + some(53), "me:"),
    "Moonshot setting": lambda: Fake("sk-" + some(48), "MOONSHOT_API_KEY="),
    "bare sk- key": lambda: Fake("sk-" + some(48)),
    "Telegram token": lambda: Fake(f"{some(10, DIGITS)}:AA{some(33)}", "bot "),
    "Discord webhook": lambda: Fake(some(68), f"https://discord.com/api/webhooks/{some(18, DIGITS)}/"),
    "Google key": lambda: Fake("AIza" + some(35)),
    "Stripe key": lambda: Fake("sk_live_" + some(24)),
    "restic password": lambda: Fake(some(32), "RESTIC_PASSWORD="),
    "Bitwarden session": lambda: Fake(
        base64.b64encode(secrets.token_bytes(64)).decode(), "BW_SESSION="
    ),
}


def numbered(template, value):
    lines = f"before\n{value}\nafter".split("\n")
    return "\n".join(template.format(n, line) for n, line in enumerate(lines, 1))


FORMS = {
    "note": lambda v: f"The value is here for now:\n\n{v}\n\nNext step.",
    "sentence": lambda v: f"I used `{v}` for the call.",
    "log line": lambda v: f"05:00:00Z INFO start ok\n05:00:01Z DEBUG got {v} from server\n",
    "JSON": lambda v: json.dumps({"a": 1, "value": v, "b": 2}),
    "coloured": lambda v: f"ok \x1b[1;31m{v}\x1b[0m done\n",
    "one-byte colour code": lambda v: f"ok \x9b31m{v}\x9b0m done\n",
    "line numbers": lambda v: numbered("{}\t{}", v),
    "grep output": lambda v: numbered("notes/a.md:{}:{}", v),
    "last line": lambda v: f"last\n{v}".rstrip("\n"),
}


def leaks(secret, text):
    """Whether any 8 characters in a row of the secret are left in the text.

    The BEGIN and END lines of a private key are no secret.
    """
    rest = text.replace(M, "\n")
    parts = [line for line in secret.splitlines() if "-----" not in line]
    return any(part[at : at + 8] in rest for part in parts for at in range(len(part) - 7))


@pytest.mark.parametrize("form", FORMS)
def test_every_kind_of_secret_is_held_back(scanner, form):
    fakes = {kind: make() for kind, make in FAKES.items()}
    results = mask([FORMS[form](str(fake)).encode() for fake in fakes.values()])
    bad = [
        kind
        for (kind, fake), result in zip(fakes.items(), results, strict=True)
        if result.held < 1 or M not in result.text or leaks(fake.secret, result.text)
    ]
    assert bad == []


PASSWORD_PLACES = {
    "netrc line": ("machine h.example login me password ", "\n"),
    "password setting": ("DB_PASSWORD=", "\n"),
    "quoted password": ('password: "', '"\n'),
    "pass setting": ("DB_PASS=", "\n"),
    "quoted pass": ("DB_PASS='", "'\n"),
    "pwd setting": ("pwd: ", "\n"),
    "password option": ("mysql --password ", " -h db\n"),
    "sshpass": ("sshpass -p '", "' ssh host\n"),
    "curl user": ("curl -s -u me:", " https://h.example\n"),
    "database address": ("postgres://app:", "@db.internal:5432/app\n"),
}


@pytest.mark.parametrize("sign", "$(){}[]<>*/,;:@!#%&\"'`")
@pytest.mark.parametrize("position", ["start", "middle"])
def test_a_password_with_a_sign_in_it_is_held_back(scanner, sign, position):
    places = dict(PASSWORD_PLACES)
    if sign == "/":  # A slash ends the name and password of an address.
        del places["database address"]
    halves = {place: varied(20) for place in places}
    value = {
        place: f"{sign}{half}"
        if position == "start"
        else f"{half[:10]}{sign}{half[10:]}"
        for place, half in halves.items()
    }
    texts = [
        f"{before}{value[place]}{after}" for place, (before, after) in places.items()
    ]
    results = mask([text.encode() for text in texts])
    bad = [
        place
        for place, result in zip(places, results, strict=True)
        if result.held != 1 or leaks(value[place], result.text)
    ]
    assert bad == []


@pytest.mark.parametrize("separator", [":", "!"])
@pytest.mark.parametrize("setting", ['export API_KEY="{}"', "client_secret: {}"])
def test_a_uuid_prefix_does_not_hide_the_rest_of_a_secret(scanner, separator, setting):
    value = f"{uuid.uuid4()}{separator}{varied(24)}"
    (result,) = mask([setting.format(value).encode()])
    assert result.held == 1 and not leaks(value, result.text)


@pytest.mark.parametrize(
    "line",
    [
        "DB_PASS=$DB_PASS_1",
        "DB_PASS=$dbPasswordOfTheApp",
        "DB_PASS=$db_password_1",
        "DB_PASS=${DB_PASS_2:-none}",
        "DB_PASS=$(</run/secrets/db1)",
        "pass: <your-password-1>",
        "pwd: {settings.db_password_1}",
        "DB_PASS=(settings.db_password_1);",
        "DB_PASSWORD={settings.db_password_1}",
        "PWD=/var/home/me/Documents/project-1",
        'pass=os.environ["DB_PASS_1"]',
        "pass = get_password(user_id1)",
        '--password "$DB_PASSWORD_1" -h db',
        "--password ${DB_PASSWORD_1} -h db",
        "--password <your-password-1> -h db",
        "--password-file /run/secrets/db_password_1 -v",
        "--key=~/.ssh/id_ed25519.pub",
        "the password /run/secrets/db1/password is old",
        "the password reset/change-page-2 is old",
        "the password (see section-3.1.2-below) is old",
        "password $DB_PASSWORD_1",
        "password = get_password(user_id1)",
        "postgres://app:${DB_PASSWORD}@db/app",
        "postgres://app:$DB_PASSWORD1@db/app",
        "postgres://app:<password1>@db/app",
        "postgres://app:********@db/app",
        "postgres://{user}:{password1}@{host}/app",
        "postgresql://%(user)s:%(password)s@%(host)s/x",
        'sh -c "mysql --password $DB_PASSWORD_1"',
        'sh -c "curl -u me:$DB_PASSWORD_1" https://h.example',
        'Use `--password <your-password-1>` here.',
        'echo "PASSWORD=<your-password-1>"',
        'Set `PWD=/var/home/me/Documents/project-1` then.',
        'echo "DB_PASS=/run/secrets/db_password_1"',
        'the `password /run/secrets/db1/password` line',
        'see `SESSION_ID=123e4567-e89b-12d3-a456-426614174000`.',
        'SESSION_ID=123e4567-e89b-12d3-a456-426614174000.',
        'the "password reset/change-page-2" route.',
        '{"url":"http://localhost:8080","admin":"me@example.com"}',
        '{"api":"https://h.example:443","contact":"ops@example.com","x":1}',
        'see `http://localhost:8080`,mail:bob@example.com.',
        "PASSWORD: `<your-password-1>`",
        "the password `/run/secrets/db1/password` is old",
        "DB_PASS: **<your-password-1>**",
        "if db_pass == other_pass(id1a2b3) then",
        '{"cmd":"mysql --password $DB_PASSWORD_1\\n"}',
        '{"cmd":"mysql --password $DB_PASSWORD_1\\nexport A=1"}',
        "mysql --password $DB_PASSWORD_1|cat",
        "PASSWORD=$DB_PASSWORD_1,host=db1",
        "https://h.example/x?token=$API_TOKEN_1&page=2",
        'pass: "at least 8 characters, or 12."',
        "DB_PASS=`cat /run/secrets/db1`",
        'DB_PASS=f"{settings.db_password_1}"',
        "PASSWORD=\nAPI_URL=https://h1.example.org/a1",
        "db_pass:\nhost: db1.internal.lan",
    ],
)
def test_a_placeholder_a_path_or_a_call_is_kept(scanner, line):
    assert mask([f"{line}\n".encode()]) == [Masked(f"{line}\n")]



@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize(
    "setting",
    ["DB_PASS=", "mysql --password ", "machine h.example login me password "],
)
def test_a_password_with_an_internal_matching_quote_is_held_back(scanner, quote, setting):
    value = f"{quote}{varied(12)}{quote}!{varied(14)}"
    (result,) = mask([f"{setting}{value}\n".encode()])
    assert result.held >= 1 and not leaks(value, result.text)


@pytest.mark.parametrize("sign", ",;:)]}>")
@pytest.mark.parametrize("quote", ['"', "'", "`"])
def test_a_quote_and_a_sign_inside_the_password_of_an_address_hide_nothing(scanner, quote, sign):
    value = f"{varied(10)}{quote}{sign}{varied(10)}"
    (result,) = mask([f"postgres://app:{value}@db.internal:5432/app\n".encode()])
    assert result == Masked(f"postgres://app:{M}@db.internal:5432/app\n", 1)


@pytest.mark.parametrize(("quote", "other"), ["\"'", "'\"", "\"`"])
def test_only_the_same_quote_ends_a_quoted_password(scanner, quote, other):
    value = f"{varied(10)}{other},{varied(12)}"
    (result,) = mask([f"DB_PASS={quote}{value}{quote}, next\n".encode()])
    assert result == Masked(f"DB_PASS={quote}{M}{quote}, next\n", 1)


@pytest.mark.parametrize(
    "line", ['{{"password":"{}","note":"kept"}}', '{{\\"password\\":\\"{}\\",\\"note\\":\\"kept\\"}}']
)
def test_a_quoted_password_in_json_ends_at_its_own_quote(scanner, line):
    value = varied(20)
    (result,) = mask([line.format(value).encode()])
    # The scanner's own rule may hold the name back too, but nothing after the value goes.
    assert result.held == 1 and not leaks(value, result.text)
    assert result.text.endswith(line.partition("{}")[2].format().lstrip('\\",'))


@pytest.mark.parametrize("size", [600, 7900])
def test_a_long_password_is_held_back_whole(scanner, size):
    values = {place: some(size) for place in PASSWORD_PLACES}
    texts = [f"{before}{values[place]}{after}" for place, (before, after) in PASSWORD_PLACES.items()]
    results = mask([text.encode() for text in texts])
    assert [
        place
        for place, result in zip(PASSWORD_PLACES, results, strict=True)
        if result.held != 1 or leaks(values[place], result.text)
    ] == []


@pytest.mark.parametrize(
    "template",
    [
        "password: '{}''{}'\n",
        "DB_PASS='{}''{}' next\n",
        'DB_PASS="{}""{}", next\n',
        "DB_PASSWORD='{}'\\''{}'\n",
        "mysql --password '{}'\\''{}' -h db\n",
        'DB_PASS="{}\\"{}" next\n',
        '{{"cmd":"mysql --password \'{}\'\\\\\'\'{}\' -h db"}}\n',
        "DB_PASS='{} {}'\n",
        'password: "{}, {}" next\n',
        "DB_PASS := {}{}\n",
        '"db_pass" => "{}{}",\n',
        "DB_PASS  =  {}{}\n",
        "db_pass\t:\t{}{}\n",
        '["mysql", "--password", "{}{}"]\n',
        "['--password','{}{}']\n",
        "DB_PASSWORD:\n{}{}\n",
        "--password {}{}\n",
        "PASSWORD: `{}{}`\n",
        "DB_PASS='{}{}\n",
        "DB_PASS=={}{}\n",
        "DB_PASSWORD=={}{}\n",
    ],
)
def test_a_password_is_read_to_its_own_end(scanner, template):
    first, second = varied(10), varied(14)
    (result,) = mask([template.format(first, second).encode()])
    assert result.held >= 1 and not leaks(first, result.text) and not leaks(second, result.text)


@pytest.mark.parametrize("start", ["k7@{}", "{}@", "123", "{}"])
@pytest.mark.parametrize("inside", ['",', "';", "`)", '">'])
def test_an_at_sign_or_digits_before_a_quote_do_not_end_the_password_of_an_address(
    scanner, start, inside
):
    value = f"{start.format(varied(6))}{inside}{varied(16)}"
    (result,) = mask([f"postgres://app:{value}@db.internal:5432/app\n".encode()])
    # The scanner's own rule may hold the start of the address back too.
    assert result.held == 1 and not leaks(value, result.text)
    assert result.text.endswith(f"{M}@db.internal:5432/app\n")


@pytest.mark.parametrize("word", ["Q", "1234567.5,", "(ab)", "x/y"])
def test_a_long_row_of_words_is_judged_at_once(scanner, word):
    value = " ".join([word] * 40) + f" [ref_{varied(12)}]"
    began = time.monotonic()
    (result,) = mask([f'client_secret: "{varied(12)} {value}"\n'.encode()])
    assert time.monotonic() - began < 5
    assert result.held == 1 and not leaks(value, result.text)


def test_an_empty_password_in_quotes_ends_there(scanner):
    text = 'password: "", note: "seen 3 of 4a", DB_PASS=\'\'\n'
    assert mask([text.encode()]) == [Masked(text)]


@pytest.mark.parametrize(
    "template",
    ['password="" note="{}"\n', 'DB_PASS="" MSG="a1B2 ordinary words here ok"\n'],
)
def test_the_quoted_text_after_an_empty_password_is_not_taken_for_it(scanner, template):
    text = template.format(varied(20))
    assert mask([text.encode()]) == [Masked(text)]


@pytest.mark.parametrize("setting", ["DB_PASS=", "mysql --password "])
def test_a_password_of_digits_only_is_held_back(scanner, setting):
    # All nine digits and five of them again: enough variety in every run.
    value = "".join(secrets.SystemRandom().sample(DIGITS, 9) + secrets.SystemRandom().sample(DIGITS, 5))
    (result,) = mask([f"{setting}{value}\n".encode()])
    assert result.held == 1 and not leaks(value, result.text)


def test_a_quoted_password_with_a_blank_may_be_followed_by_a_full_stop(scanner):
    first, second = varied(12), varied(12)
    (result,) = mask([f'Set DB_PASS="{first} {second}". Then run.\n'.encode()])
    assert not leaks(first, result.text) and not leaks(second, result.text)
    assert result.text.endswith('". Then run.\n')


@pytest.mark.parametrize("setting", ["DB_PASS=", "mysql --password ", "sshpass -p "])
def test_all_of_a_quoted_password_is_held_back_with_its_closing_signs(scanner, setting):
    value = varied(14) + ")]}>."
    (result,) = mask([f'{setting}"{value}"\n'.encode()])
    assert result == Masked(f'{setting}"{M}"\n', 1)


def test_a_quote_on_a_later_line_does_not_close_a_password(scanner):
    later = 'then a line\nsay "hi" now\n'
    value = varied(14)
    (result,) = mask([f'DB_PASS="{value}\n{later}'.encode()])
    assert not leaks(value, result.text) and result.text.endswith(f"\n{later}")


def letters(count, alphabet):
    return "".join(secrets.SystemRandom().sample(alphabet, count))


def alternating(count):
    """Letters in turn small and capital, so that two capitals never stand together."""
    pairs = zip(letters(count, string.ascii_lowercase), letters(count, string.ascii_uppercase))
    return "".join(small + capital for small, capital in pairs)


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: f"{letters(6, string.ascii_lowercase)}({varied(14)}", id="like a call"),
        pytest.param(lambda: f"{letters(6, string.ascii_lowercase)}[{varied(14)}", id="like an index"),
        pytest.param(lambda: f"$Q{varied(18)}", id="like a variable"),
        pytest.param(lambda: f"{alternating(5)}!{alternating(5)}", id="no digit"),
        pytest.param(lambda: "%{0[0]};{0[1]},".format((lambda v: (v[:6], v[6:]))(varied(13))), id="16 characters, a comma last"),
    ],
)
def test_a_password_that_looks_like_code_is_held_back(scanner, make):
    value = {place: make() for place in PASSWORD_PLACES}
    texts = [f"{before}{value[place]}{after}" for place, (before, after) in PASSWORD_PLACES.items()]
    results = mask([text.encode() for text in texts])
    assert [
        place
        for place, result in zip(PASSWORD_PLACES, results, strict=True)
        if result.held != 1 or leaks(value[place], result.text)
    ] == []


@pytest.mark.parametrize("setting", ["pwd: ", "DB_PASSWORD="])
@pytest.mark.parametrize(("start", "end"), ["()", "{}"])
def test_a_password_that_only_starts_with_a_bracketed_part_is_held_back(
    scanner, setting, start, end
):
    value = f"{start}{some(16)}{end}{some(12)}"
    (result,) = mask([f"{setting}{value}\n".encode()])
    assert result.held == 1 and not leaks(value, result.text)


@pytest.mark.parametrize("first", "$({<")
def test_a_quoted_key_may_start_with_a_sign_of_a_placeholder(scanner, first):
    key = first + some(20) + "-%" + some(20)
    assert mask([f'SECRET_KEY = "{key}"'.encode()]) == [Masked(f'SECRET_KEY = "{M}"', 1)]


def test_only_the_secret_is_replaced(scanner):
    first, second = token(), token()
    text = f"start é\nuse {first} here, then {second}\t.\r\n\r\nlast line"
    assert mask([text.encode()]) == [
        Masked(f"start é\nuse {M} here, then {M}\t.\r\n\r\nlast line", 2)
    ]


def test_the_same_secret_is_held_back_each_time(scanner):
    value = token()
    texts = [f"{value} and {value}\n{value}", f"again {value}"]
    assert mask([text.encode() for text in texts]) == [
        Masked(f"{M} and {M}\n{M}", 3),
        Masked(f"again {M}", 1),
    ]


def test_ordinary_text_comes_back_unchanged(scanner):
    text = (
        "# Notes\n\nThe token is read from its file. PASSWORD=<yours>\n"
        f"commit {secrets.token_hex(20)}\nid qitem-20261225051849-6595f059906aa57f\n"
        "SESSION=123e4567-e89b-12d3-a456-426614174000\n"
        "token = config.reader.token_from_file_1\n"
        "PASSWORD=$DB_PASSWORD_1\npassword: \"{settings.db_password_1}\"\n"
        "secret = \"<your-secret-goes-here-1>\"\nhttps://user:password@host.example/x\n"
        "pass: ~/.config/app/password-1.txt\n\n\x1b[32mok\x1b[0m\u00a0é\u200b 日本\n\x1e\n"
    )
    assert mask([text.encode(), b"", b"\n"]) == [Masked(text), Masked(""), Masked("\n")]


@pytest.mark.parametrize("pairs", [1, 12])
def test_an_aws_secret_beside_its_key_id_is_held_back(scanner, pairs):
    ids = [aws_key_id() for _ in range(pairs)]
    values = [some(40) for _ in range(pairs)]
    lines = [
        f"id {name}\naws_secret_access_key = {value}"
        for name, value in zip(ids, values, strict=True)
    ]
    (result,) = mask(["\n".join(lines).encode()])
    assert [part for part in ids + values if part in result.text] == []
    assert result.held == 2 * pairs


def test_more_pairs_than_the_scanner_lists_are_not_vouched_for(scanner):
    text = f"id {aws_key_id()} " + "; ".join(str(FAKES["AWS secret"]()) for _ in range(101))
    with pytest.raises(Unchecked) as raised:
        mask([text.encode()])
    assert str(raised.value) == INCOMPLETE


def test_no_texts_need_no_scanner(monkeypatch, tmp_path):
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "missing")
    assert mask([]) == []


def test_each_marker_is_in_the_right_text(scanner):
    texts = ["plain é", f"a {token()}", "", "日本 plain", f"{token()} b\n"]
    assert mask([text.encode() for text in texts]) == [
        Masked("plain é"),
        Masked(f"a {M}", 1),
        Masked(""),
        Masked("日本 plain"),
        Masked(f"{M} b\n", 1),
    ]


@pytest.mark.parametrize(
    "before, after",
    [
        ("\u200b", "\u200b"),
        ("\u00a0", "\u00a0"),
        ("\u3000", "\u2028"),
        ("\ufeff", "\u2029"),
        ("é", "é"),
        ("\x00", "\x07"),
        ("\x1b[38;5;196m", "\x1b[K"),
        ("\x1b[m\x1b(B", "\x1b(B"),
        ("\r", "\r"),
    ],
)
def test_a_hidden_character_beside_a_secret_does_not_hide_it(scanner, before, after):
    text = f"x{before}{token()}{after}y"
    assert mask([text.encode()]) == [Masked(f"x{before}{M}{after}y", 1)]


@pytest.mark.parametrize(
    "inside",
    ["\x1b[m\x1b[K", "\x1b(B", "\x9b0m", "\u200b", "\u00ad", "\ufeff", "\x00", "\x1b[1m\u2060\x1b[0m"],
)
@pytest.mark.parametrize("at", [2, 4, 20])
def test_a_hidden_character_inside_a_secret_does_not_hide_it(scanner, inside, at):
    value = token()
    text = f"é {inside}a {value[:at]}{inside}{value[at:]} b{inside}\n"
    assert mask([text.encode()]) == [Masked(f"é {inside}a {M} b{inside}\n", 1)]


def test_a_hidden_character_inside_a_secret_that_starts_the_text_does_not_hide_it(scanner):
    value = token()
    assert mask([f"{value[:4]}\x1b[1m{value[4:]}".encode()]) == [Masked(M, 1)]


def test_letters_and_digits_stay_when_a_text_has_two_kinds_of_hidden_character(scanner):
    # A token has a fixed length, so one that loses a character isn't found.
    every = secrets.SystemRandom().sample(string.ascii_uppercase + string.digits, 36)
    text = "\u200b\u00ad ghp_" + "".join(every)
    assert mask([text.encode()]) == [Masked(f"\u200b\u00ad {M}", 1)]


# The scanner cuts its input into chunks. A text is longer than several of them here.


@pytest.mark.parametrize("between", ["\n", " ", "\n\n", "\n \t\r\n"])
def test_a_secret_is_held_back_wherever_the_scanner_cuts_its_input(scanner, between):
    count = 4000
    text = between.join(token() for _ in range(count))
    assert mask([text.encode()]) == [Masked(between.join([M] * count), count)]


def test_a_private_key_is_held_back_wherever_the_scanner_cuts_its_input(scanner):
    lines = rsa_key().rstrip("\n").split("\n")
    lines[1:1] = ["Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-256-CBC,00", ""]
    words = [secrets.randbelow(200) for _ in range(150)]
    text = "".join("some words\n" * count + "\n".join(lines) + "\n" for count in words)
    masked = "\n".join(M if line else "" for line in lines)
    expected = "".join("some words\n" * count + masked + "\n" for count in words)
    assert mask([text.encode()]) == [Masked(expected, 150)]


# Where a key of 28 lines, or about 1,700 characters, lies over the end of the first window.
@pytest.mark.parametrize("before", [22_400, 23_000, 23_900])
def test_ordinary_text_around_a_key_over_a_window_edge_is_kept(scanner, before):
    words = "some words\n" * (before // 11)
    key = rsa_key()
    masked = "\n".join([M] * key.count("\n")) + "\n"
    assert mask([(words + key + words).encode()]) == [Masked(words + masked + words, 1)]


def test_a_key_with_short_lines_over_a_window_edge_is_held_back_whole(scanner):
    words = "some words\n" * 2100
    lines = [some(48) for _ in range(40)]
    key = "\n".join(["-----BEGIN PRIVATE KEY-----", *lines, "-----END PRIVATE KEY-----"])
    masked = "\n".join([M] * 42)
    text = f"{words}{key}\n{words}"
    assert mask([text.encode()]) == [Masked(f"{words}{masked}\n{words}", 1)]


# The second place lies over the scanner's first cut, after five windows.
@pytest.mark.parametrize("before", [1400, 7636])
@pytest.mark.parametrize("last", [["-----END PRIVATE KEY-----"], []])
def test_a_key_longer_than_the_overlap_is_held_back_whole(scanner, before, last):
    words = "some words\n" * before
    lines = ["-----BEGIN PRIVATE KEY-----", *(some(64) for _ in range(200)), *last]
    key = "\n".join(lines)
    masked = "\n".join([M] * len(lines))
    text = f"{words}{key}\n{words}"
    assert mask([text.encode()]) == [Masked(f"{words}{masked}\n{words}", 1)]


@pytest.mark.parametrize("last", [["-----END PRIVATE KEY-----"], []])
def test_a_key_of_any_length_is_held_back_without_the_scanner(stand_in, last):
    stand_in(answering([]))
    words = "some words\n" * 9000
    lines = ["-----BEGIN PRIVATE KEY-----", *(some(64) for _ in range(2000)), *last]
    key = "\n".join(lines)
    masked = "\n".join([M] * len(lines))
    text = f"{words}{key}\n{words}"
    assert mask([text.encode()]) == [Masked(f"{words}{masked}\n{words}", 1)]


@pytest.mark.parametrize("length", [48, 56, 64, 76])
def test_a_key_without_an_end_is_held_back_at_any_line_length(stand_in, length):
    stand_in(answering([]))
    commit = f"commit {secrets.token_hex(20)}\n"
    lines = ["-----BEGIN PRIVATE KEY-----", *(some(length) for _ in range(20))]
    masked = "\n".join([M] * len(lines))
    text = "\n".join(lines) + f"\n{commit}"
    assert mask([text.encode()]) == [Masked(f"{masked}\n{commit}", 1)]


def test_a_key_without_an_end_leaves_the_text_before_the_next_key(stand_in):
    stand_in(answering([]))
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    text = f"{begin}\n{some(64)}\nsome words\n{begin} is a first line\n{begin}\n{some(64)}\n{end}, the end\n"
    kept = f"{M}\n{M}\nsome words\n{begin} is a first line\n{M}\n{M}\n{M}, the end\n"
    assert mask([b"no key", text.encode()]) == [Masked("no key"), Masked(kept, 2)]


def test_a_key_without_an_end_leaves_the_text_before_it(scanner):
    # The colour code makes a second reading of the text, which the scanner gets after the first.
    lines = rsa_key().rstrip("\n").split("\n")
    whole, cut = "\n".join(lines), "\n".join(lines[:12])
    text = f"some \x1b[31mwords\x1b[0m\n{whole}\nmore words\n{cut}"
    expected = text.replace(whole, "\n".join([M] * len(lines))).replace(cut, "\n".join([M] * 12))
    assert mask([text.encode()]) == [Masked(expected, 2)]


def test_a_blank_line_between_a_key_id_and_its_secret_keeps_them_together(scanner):
    name, value = aws_key_id(), some(40)
    (result,) = mask([f"id {name}\n\nsecret = {value}\n".encode()])
    assert result.held == 2 and not leaks(name + value, result.text)


@pytest.mark.parametrize("before", ["%1B", "%20%20"])
def test_a_short_key_after_an_encoded_character_is_held_back(scanner, before):
    # The scanner decodes the text and says that the key ends at column 0 of the next line.
    key = varied(14)
    (got,) = mask([f"a='{before}API_KEY={key}\nmore\n".encode()])
    assert got == Masked(f"a='{before}{M}\nmore\n", 1)


def test_a_comment_can_not_switch_the_scanner_off(scanner):
    for word in ("betterleaks", "gitleaks"):
        assert mask([f"{token()} # {word}:allow\n".encode()]) == [
            Masked(f"{M} # {word}:allow\n", 1)
        ]


def test_bad_bytes_are_replaced_and_the_secret_still_found(scanner):
    value = token().encode()
    assert mask([b"\xff\xfe " + value + b" \xc3", b"next " + value]) == [
        Masked(f"\ufffd\ufffd {M} \ufffd", 1),
        Masked(f"next {M}", 1),
    ]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_secrets_in_utf_16_are_held_back(scanner, encoding):
    value, word, key = token(), some(30), rsa_key()
    (result,) = mask([f"one\n{value}\nPASSWORD={word}\n{key}last\n".encode(encoding)])
    left = result.text.replace("\0", "")
    assert result.held == 3
    assert left.lstrip("\ufffd").startswith("one\n") and left.endswith("last\n")
    assert [x for x in (value, word, *key.split("\n")[1:-2]) if x[:12] in left] == []


def test_a_private_key_keeps_its_line_numbers(scanner):
    key = rsa_key().rstrip("\n")
    lines = key.count("\n") + 1
    masked = "\n".join([M] * lines)
    assert mask([f"one\n{key}\nlast\n".encode()]) == [Masked(f"one\n{masked}\nlast\n", 1)]
    crlf = key.replace("\n", "\r\n")
    assert mask([f"one\r\n{crlf}\r\nlast\r\n".encode()]) == [
        Masked("one\r\n" + "\r\n".join([M] * lines) + "\r\nlast\r\n", 1)
    ]


CUT_KEYS = {
    "after 10 lines": lambda lines: "\n".join(lines[:10]),
    "in the middle of a line": lambda lines: "\n".join(lines[:10])[:-30],
    "after its first line": lambda lines: "\n".join(lines[:2]),
    "with file names": lambda lines: "\n".join(f"a/key.pem-{n}-{x}" for n, x in enumerate(lines[:9])),
    "with line numbers": lambda lines: "\n".join(f"{n:6}\t{x}" for n, x in enumerate(lines[:9], 1)),
    "indented": lambda lines: "\n".join("      " + x for x in lines[:9]),
}


@pytest.mark.parametrize("cut", CUT_KEYS)
def test_a_private_key_with_no_end_line_is_held_back(scanner, cut):
    lines = rsa_key().split("\n")
    text = f"before\n{CUT_KEYS[cut](lines)}\nordinary words follow here\n"
    (result,) = mask([text.encode()])
    assert result.held == 1
    assert result.text.startswith("before\n") and result.text.endswith("words follow here\n")
    assert [line for line in lines[1:9] if line[:24] in result.text] == []


def test_a_key_split_over_two_texts_is_held_back_in_both(scanner):
    lines = rsa_key().rstrip("\n").split("\n")
    texts = ["\n".join(lines[:12]), "\n".join(lines[12:]) + "\nafter"]
    first, second = mask([text.encode() for text in texts])
    assert first == Masked("\n".join([M] * 12), 1)
    assert second == Masked("\n".join([M] * (len(lines) - 12)) + "\nafter", 1)


# The scanner's report, with a stand-in that says what it was asked and answers as told.


def report(findings, size=None, state="complete", **more):
    return {
        "scan": {"state": state, "bytes_scanned": size},
        "findings": [
            {"location": dict(zip(("start_line", "start_column", "end_line", "end_column"), f))} | more
            for f in findings
        ],
    }


ANSWER = """
data = sys.stdin.buffer.read()
report = json.loads({report!r})
if report["scan"]["bytes_scanned"] is None:
    report["scan"]["bytes_scanned"] = len(data)
print(json.dumps(report))
sys.exit({code})
"""


def answering(findings, code=None, **more):
    code = (42 if findings else 0) if code is None else code
    return ANSWER.format(report=json.dumps(report(findings, **more)), code=code)


def test_the_scanner_is_run_alone_and_without_contacting_anyone(stand_in, tmp_path, monkeypatch):
    monkeypatch.setenv("GITLEAKS_CONFIG", "elsewhere")
    seen = tmp_path / "seen"
    stand_in(
        f"open({str(seen)!r}, 'w').write(json.dumps("
        "[sys.argv[1:], dict(os.environ), os.listdir(), os.getcwd()]))\n" + answering([])
    )
    assert mask([b"text"]) == [Masked("text")]
    assert seen.exists(), "the scanner wasn't run"
    arguments, environment, files, folder = json.loads(seen.read_text())
    rules = str(ROOT / "agents/reader/secret-rules.toml")
    assert arguments[:3] == ["stdin", "-c", rules]
    assert "--no-allow-signatures" in arguments and "--redact" in arguments
    assert not {"--validate", "--analyze"} & set(arguments)
    assert set(environment) <= {"LC_CTYPE", "PWD"}
    assert files == [] and not Path(folder).exists()


@pytest.mark.parametrize(
    "findings, expected",
    [
        ([(1, 1, 1, 3), (1, 2, 1, 6)], Masked(f"{M}ghij\nsecond", 1)),
        ([(1, 1, 1, 8), (1, 2, 1, 3)], Masked(f"{M}ij\nsecond", 1)),
        ([(1, 5, 1, 6), (1, 1, 1, 2)], Masked(f"{M}cd{M}ghij\nsecond", 2)),
        ([(1, 1, 1, 2), (1, 3, 1, 4)], Masked(f"{M}{M}efghij\nsecond", 2)),
        ([(1, 9, 2, 2)], Masked(f"abcdefgh{M}\n{M}cond", 1)),
        ([(1, 9, 1, 11)], Masked(f"abcdefgh{M}\nsecond", 1)),
        ([(1, 9, 2)], Masked(f"abcdefgh{M}\nsecond", 1)),
        ([(2, 6, 2, 6)], Masked(f"abcdefghij\nsecon{M}", 1)),
        ([(2, 1, 2, 40)], Masked(f"abcdefghij\n{M}", 1)),
    ],
)
def test_places_become_markers(stand_in, findings, expected):
    stand_in(answering(findings))
    assert mask([b"abcdefghij\nsecond"]) == [expected]


@pytest.mark.parametrize("after", list(" \t\r\n\x0b\x0c\"'`;)&") + ["';\n"])
def test_what_follows_a_value_is_not_held_back(stand_in, after):
    stand_in(answering([(1, 1, 1, 6 + len(after))]))
    assert mask([f"secret{after}and".encode()]) == [Masked(f"{M}{after}and", 1)]


def test_a_match_over_the_edge_of_a_text_stays_out_of_the_next(stand_in):
    # Lines 2 and 3 are the separator between the texts, and line 4 is the second text.
    stand_in(answering([(1, 4, 2, 1)]))
    assert mask([b"onetwo", b"three"]) == [Masked(f"one{M}", 1), Masked("three")]
    stand_in(answering([(2, 1, 4, 2)]))
    assert mask([b"onetwo", b"three"]) == [Masked("onetwo"), Masked(f"{M}ree", 1)]
    # This one starts right behind the first text's last character.
    stand_in(answering([(1, 7, 4, 2)]))
    assert mask([b"onetwo", b"three"]) == [Masked("onetwo"), Masked(f"{M}ree", 1)]


def test_an_empty_text_inside_a_match_has_nothing_held_back(stand_in):
    # The scanner isn't given the empty text.
    stand_in(answering([(1, 1, 4, 2)]))
    assert mask([b"one", b"", b"three"]) == [Masked(M, 1), Masked(""), Masked(f"{M}ree", 1)]


def test_a_place_that_ends_inside_a_character_leaves_a_replacement(stand_in):
    stand_in(answering([(1, 1, 1, 2)]))
    assert mask(["aéb".encode()]) == [Masked(f"{M}\ufffdb", 1)]


INCOMPLETE = "the secret scanner gave an incomplete report"


@pytest.mark.parametrize(
    "body, message",
    [
        (answering([], state="partial"), INCOMPLETE),
        (answering([], size=3), INCOMPLETE),
        (answering([], size=5), INCOMPLETE),
        (answering([], code=42), INCOMPLETE),
        (answering([(1, 1, 1, 2)], code=0), INCOMPLETE),
        (answering([(0, 1, 1, 2)]), INCOMPLETE),
        (answering([(1, 0, 1, 2)]), INCOMPLETE),
        (answering([(1, 1, 0, 2)]), INCOMPLETE),
        (answering([(1, 1, 2, 1)]), INCOMPLETE),
        (answering([(2, 1, 2, 1)]), INCOMPLETE),
        (answering([(1, 9, 1, 9)]), INCOMPLETE),
        (answering([(1, 1, 1)]), INCOMPLETE),
        (answering([(1, 1)]), INCOMPLETE),
        (answering([(1, 1, 1, -1)]), INCOMPLETE),
        (answering([("1", 1, 1, 2)]), INCOMPLETE),
        (answering([(1, 1, 1, 2)], component_sets=[{}]), INCOMPLETE),
        (answering([(1, 1, 1, 2)], component_sets=[{"components": [{}]}]), INCOMPLETE),
        (answering([(1, 1, 1, 2)], component_sets_truncated=True), INCOMPLETE),
        ("sys.stdin.read()", INCOMPLETE),
        ("sys.stdin.read(); print('[]')", INCOMPLETE),
        ("sys.stdin.read(); print('null')", INCOMPLETE),
        ("sys.stdin.read(); print('{}')", INCOMPLETE),
        ("sys.stdin.read(); print('no report')", INCOMPLETE),
        ("sys.stdin.read(); sys.exit(1)", "the secret scanner failed with exit 1"),
        ("sys.stdin.read(); sys.exit(41)", "the secret scanner failed with exit 41"),
        ("os.kill(os.getpid(), 9)", "the secret scanner failed with exit -9"),
    ],
)
def test_nothing_is_vouched_for_without_a_whole_report(stand_in, body, message):
    stand_in(body)
    with pytest.raises(Unchecked) as raised:
        mask([b"text"])
    assert str(raised.value) == message


def test_a_scanner_that_never_ends_is_stopped(stand_in, monkeypatch):
    monkeypatch.setattr(secret_text, "SCAN_SECONDS", 0.3)
    stand_in("time.sleep(60)")
    with pytest.raises(Unchecked) as raised:
        mask([b"text"])
    assert str(raised.value) == "the secret scanner took over 0.3 seconds"


def test_without_a_temporary_folder_nothing_is_vouched_for(scanner, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    with pytest.raises(Unchecked) as raised:
        mask([b"text"])
    assert str(raised.value) == "the secret scanner can't run: No such file or directory"


def test_a_scanner_that_can_not_start_vouches_for_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "missing")
    with pytest.raises(Unchecked) as raised:
        mask([b"text"])
    assert str(raised.value) == "the secret scanner can't run: No such file or directory"


# How texts are shared out over windows and runs.


@pytest.fixture
def runs(stand_in, tmp_path, monkeypatch):
    """Small sizes, and the payload of each run so far. A separator takes 4 bytes."""
    monkeypatch.setattr(secret_text, "MAX_BYTES", 10)
    monkeypatch.setattr(secret_text, "SCAN_BYTES", 16)
    seen = tmp_path / "runs"
    seen.touch()
    stand_in(
        "data = sys.stdin.buffer.read()\n"
        f"open({str(seen)!r}, 'a').write(json.dumps(data.decode()) + '\\n')\n"
        "print(json.dumps({'scan': {'state': 'complete', 'bytes_scanned': len(data)}, "
        "'findings': []}))"
    )
    return lambda: [json.loads(line) for line in seen.read_text().splitlines()]


def test_texts_that_fit_together_are_scanned_in_one_run(runs):
    assert mask([b"abc", b"defgh"]) == [Masked("abc"), Masked("defgh")]
    assert runs() == ["abc\n\x1e\n\ndefgh"]


def test_texts_that_do_not_fit_together_are_scanned_in_turn(runs):
    texts = [b"abc", b"defghi", b"ij", b"k", b"0123456789", b"z"]
    assert mask(texts) == [Masked(text.decode()) for text in texts]
    assert runs() == ["abc", "defghi\n\x1e\n\nij", "k", "0123456789", "z"]


def test_a_text_that_is_too_large_is_left_out_and_the_rest_checked(runs):
    assert mask([b"a", b"0123456789x", b"b"]) == [Masked("a"), Masked(None), Masked("b")]
    assert runs() == ["a\n\x1e\n\nb"]
    assert mask([b"0123456789x"]) == [Masked(None)]


@pytest.fixture
def small_windows(runs, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 100)
    monkeypatch.setattr(secret_text, "SCAN_BYTES", 100)
    monkeypatch.setattr(secret_text, "WINDOW", 8)
    monkeypatch.setattr(secret_text, "OVERLAP", 3)
    return lambda: [window for run in runs() for window in run.split("\n\x1e\n\n")]


@pytest.mark.parametrize(
    "text, windows",
    [
        ("abcdefgh", ["abcdefgh"]),
        ("abcdefghi", ["abcdefgh", "fghi"]),
        ("abcdefghijklm", ["abcdefgh", "fghijklm"]),
        ("abcdefghijklmn", ["abcdefgh", "fghijklm", "klmn"]),
        ("abcdéghijk", ["abcdégh", "éghijk"]),
        ("a\n\nb\n \t\r\nc", ["a\n\x1eb\n \t\r", " \t\r\x1ec"]),
        ("\n\n\na", ["\n\x1e\x1ea"]),
    ],
)
def test_a_long_text_is_scanned_in_windows_that_overlap(small_windows, text, windows):
    assert mask([text.encode()]) == [Masked(text)]
    assert small_windows() == windows


def test_a_place_in_a_later_window_is_put_back_where_it_was(stand_in, monkeypatch):
    monkeypatch.setattr(secret_text, "WINDOW", 8)
    monkeypatch.setattr(secret_text, "OVERLAP", 3)
    # Line 4 is the second window, "fghijklm", and line 7 is the second text.
    stand_in(answering([(4, 2, 4, 4), (7, 1, 7, 1)]))
    assert mask([b"abcdefghijklm", b"xyz"]) == [Masked(f"abcdef{M}jklm", 1), Masked(f"{M}yz", 1)]


@pytest.mark.parametrize(
    "found, expected",
    [
        # The windows are abcdefgh and fghijklm, on lines 1 and 4 of what the scanner reads.
        ((1, 7, 4, 6), f"abcdef{M}lm"),
        ((1, 7, 4, 2), f"abcdef{M}ijklm"),
        ((1, 7, 4, 1), f"abcdef{M}ijklm"),
    ],
)
def test_a_match_over_two_windows_is_one_place(stand_in, monkeypatch, found, expected):
    monkeypatch.setattr(secret_text, "WINDOW", 8)
    monkeypatch.setattr(secret_text, "OVERLAP", 3)
    stand_in(answering([found]))
    assert mask([b"abcdefghijklm"]) == [Masked(expected, 1)]


def test_bytes_that_grow_when_decoded_count_at_their_new_size(runs):
    assert mask([b"\xff" * 4, b"\xff" * 3]) == [Masked(None), Masked("\ufffd" * 3)]


def test_the_largest_text_is_32_mib(scanner):
    value = token().encode()
    text = b"plain words\n" * (32 * 1024 * 1024 // 12 - 9)
    text += b" " * (32 * 1024 * 1024 - len(text) - len(value)) + value
    whole, over = mask([text, text + b"."])
    assert whole.held == 1 and whole.text.endswith(M) and over == Masked(None)


# Installing the scanner.


@pytest.fixture
def place(tmp_path, monkeypatch):
    program = tmp_path / "share/betterleaks-2.0.3/betterleaks"
    monkeypatch.setattr(secret_text, "PROGRAM", program)
    monkeypatch.setattr(secret_text, "URL", (tmp_path / "no-download").as_uri())
    return program


def left_in(place):
    return sorted(path.name for path in place.parent.iterdir())


@pytest.mark.parametrize("source", ["archive", "download"])
def test_install_puts_the_pinned_scanner_in_place(place, archive, monkeypatch, capsys, source):
    if source == "download":
        monkeypatch.setattr(secret_text, "URL", archive.as_uri())
    arguments = ["--archive", str(archive)] if source == "archive" else []
    assert secret_text.main(["install", *arguments]) == 0
    assert capsys.readouterr().out == f"the secret scanner is installed at {place}\n"
    assert sha256(place.read_bytes()) == SCANNER and os.access(place, os.X_OK)
    assert left_in(place) == ["betterleaks"]
    assert mask([token().encode()]) == [Masked(M, 1)]


def test_install_keeps_a_scanner_that_is_already_right(place, real_scanner, capsys):
    place.parent.mkdir(parents=True)
    place.symlink_to(real_scanner)
    assert secret_text.main(["install"]) == 0
    assert place.is_symlink()
    assert capsys.readouterr().out == f"the secret scanner is installed at {place}\n"


def test_install_replaces_a_scanner_that_is_not_the_pinned_one(place, archive):
    place.parent.mkdir(parents=True)
    place.write_text("another program")
    secret_text.install(archive)
    assert sha256(place.read_bytes()) == SCANNER


def test_install_unpacks_beside_the_scanner(place, archive, tmp_path, monkeypatch):
    # The usual folder for temporary files can be on another disk, where a rename fails.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    secret_text.install(archive)
    assert place.is_file()
    assert sha256(place.read_bytes()) == SCANNER


def test_a_command_is_needed(capsys):
    with pytest.raises(SystemExit) as raised:
        secret_text.main([])
    assert raised.value.code == 2
    assert "required" in capsys.readouterr().err


def refused(capsys, *arguments):
    assert secret_text.main(["install", *map(str, arguments)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    return output.err


def test_install_refuses_another_archive(place, archive, tmp_path, capsys):
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 1
    changed = tmp_path / "changed.tar.gz"
    changed.write_bytes(data)
    message = "secret_text: nothing was installed: the archive isn't the pinned one\n"
    assert refused(capsys, "--archive", changed) == message
    assert left_in(place) == []


def test_install_refuses_another_program(place, tmp_path, monkeypatch, capsys):
    packed = tmp_path / "packed.tar.gz"
    with tarfile.open(packed, "w:gz") as members:
        member = tarfile.TarInfo("betterleaks")
        member.size = 5
        members.addfile(member, io.BytesIO(b"other"))
    monkeypatch.setattr(secret_text, "ARCHIVE_SHA256", sha256(packed.read_bytes()))
    message = "secret_text: nothing was installed: the program in the archive isn't the pinned one\n"
    assert refused(capsys, "--archive", packed) == message
    assert left_in(place) == []


def test_install_says_when_the_archive_is_missing(place, tmp_path, capsys):
    message = refused(capsys, "--archive", tmp_path / "missing.tar.gz")
    assert message.startswith("secret_text: nothing was installed: ")
    assert "No such file or directory" in message and left_in(place) == []


@pytest.fixture
def server():
    """A web server on this computer that answers as the test says."""
    started = []

    def start(answer):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                answer(self)

            def log_message(self, *_):
                pass

        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        started.append(web)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{web.server_port}/archive"

    yield start
    for web in started:
        web.shutdown()
        web.server_close()


def cut_off(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "1000")
    handler.end_headers()
    handler.wfile.write(b"part")


def test_install_says_when_the_download_fails(place, server, monkeypatch, capsys):
    start = "secret_text: nothing was installed: the download failed: "
    assert refused(capsys).startswith(start)
    monkeypatch.setattr(secret_text, "URL", server(lambda handler: handler.send_error(404)))
    assert refused(capsys) == start + "HTTP Error 404: Not Found\n"
    monkeypatch.setattr(secret_text, "URL", server(cut_off))
    assert refused(capsys).startswith(start + "IncompleteRead")
    assert left_in(place) == []


def test_install_does_not_wait_for_a_silent_server(place, monkeypatch):
    monkeypatch.setattr(secret_text, "DOWNLOAD_SECONDS", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        monkeypatch.setattr(secret_text, "URL", f"http://127.0.0.1:{silent.getsockname()[1]}/a")
        with pytest.raises(NotInstalled) as raised:
            secret_text.install()
    assert str(raised.value) == "the download failed: timed out"


def test_the_file_runs_as_a_program(archive, tmp_path):
    env = {"HOME": str(tmp_path)}
    if "MUTANT_UNDER_TEST" in os.environ:
        # A mutated file imports mutmut, which may be in the user's own packages.
        env["MUTANT_UNDER_TEST"] = os.environ["MUTANT_UNDER_TEST"]
        env["PYTHONUSERBASE"] = site.getuserbase()
    run = functools.partial(subprocess.run, capture_output=True, text=True, env=env)
    program = [sys.executable, str(ROOT / "tools/secret_text.py")]
    done = run([*program, "install", "--archive", str(archive)])
    installed = tmp_path / ".local/share/workflow-engine/betterleaks-2.0.3/betterleaks"
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == f"the secret scanner is installed at {installed}\n"
    assert sha256(installed.read_bytes()) == SCANNER
    assert run(program).returncode == 2


def test_the_file_ends_with_the_result_of_its_command(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["secret_text.py"])
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(secret_text.__file__, run_name="__main__")
    assert raised.value.code == 2


def test_two_quoted_passwords_on_each_of_two_lines_are_held_back(scanner):
    values = [varied(20) for _ in range(4)]
    text = 'DB_PASS="{}" OLD_PASS="{}"\nDB_PASS="{}" OLD_PASS="{}"\n'.format(*values)
    (result,) = mask([text.encode()])
    assert not any(leaks(value, result.text) for value in values)
    assert result.text.count("\n") == 2


# The patterns for ordinary values are built when the module loads, so these call the builder.
@pytest.mark.parametrize(
    "value",
    [
        b"abc",
        b"de",
        b'"abc"',
        b"f'abc'",
        b'rb"abc"',
        b"\\*=abc",
        b"abc\"'`\\,;:.)]}>&*",
        b"abc\\nand more\nlines",
        b"abc\\r",
        b"abc\\tx",
        b"abc|grep",
        b"abc,Name_x=1 2",
        b"abc&page=2",
    ],
)
def test_a_whole_value_may_have_the_text_around_it(value):
    assert secret_text.whole_value(rb"abc", rb"de").fullmatch(value)


@pytest.mark.parametrize("value", [b"abcZ", b"Zabc", b'F"abc', b"abc,=1", b"abc\\x"])
def test_a_whole_value_has_nothing_else_around_it(value):
    assert not secret_text.whole_value(rb"abc", rb"de").fullmatch(value)


def test_a_finder_gives_the_next_match_from_any_place():
    pattern, data = re.compile(rb" "), b"a b cd e"
    find = secret_text.Finder(pattern, data)
    for at in (1, 1, 2, 3, 3, 4, 7, 2):
        found, expected = find(at), pattern.search(data, at)
        assert (found and found.span()) == (expected and expected.span())


@pytest.fixture
def no_findings(stand_in):
    """A scanner that finds nothing, so only the module's own search holds anything back."""
    stand_in(answering([]))


@pytest.mark.parametrize("end", ['\\\\', '""', '\\"'])
def test_a_quoted_password_ends_right_before_its_closing_quote(no_findings, end):
    value = varied(14) + end
    (result,) = mask([f'DB_PASS="{value}"\n'.encode()])
    assert result == Masked(f'DB_PASS="{M}"\n', 1)


def test_an_empty_password_in_escaped_json_takes_nothing_after_it(no_findings):
    text = f'{{\\"password\\":\\"\\",\\"note\\":\\"{varied(20)}\\"}}\n'
    assert mask([text.encode()]) == [Masked(text)]


def test_a_quoted_password_of_8000_bytes_is_held_back_whole(no_findings):
    value = some(8000)
    (result,) = mask([f'DB_PASS="{value}"\n'.encode()])
    assert result == Masked(f'DB_PASS="{M}"\n', 1)


@pytest.mark.parametrize("setting", ["DB_PASS=", "mysql --password "])
@pytest.mark.parametrize("last", ["", "X"])
def test_the_signs_that_close_the_text_around_a_password_stay(no_findings, setting, last):
    value = varied(14).replace("X", "Z") + last
    (result,) = mask([f"({setting}{value}).]}}>\n".encode()])
    assert result == Masked(f"({setting}{M}).]}}>\n", 1)


def odd():
    """A password with a sign in it, which only the module's own search finds."""
    return f"{varied(8)};{varied(8)}"


@pytest.mark.parametrize("first", ["a1;b2", "aaaaaaaaaaaaaaaa"])
def test_a_value_that_is_no_password_does_not_end_the_search(no_findings, first):
    value = odd()
    (result,) = mask([f"mysql --password {first}\nmysql --password {value}\n".encode()])
    assert result == Masked(f"mysql --password {first}\nmysql --password {M}\n", 1)


@pytest.mark.parametrize(
    "value",
    [
        "a1;B2;c3;D4",  # too short
        "a1a1a1a1;a1a1a1a1",  # too little variety
        "a1;b2;c3a1;b2;c3",  # little variety, though mixed
        "a1b2c3;da1b2c3;d",  # exactly 3 bits a byte
        "qwertyuiop;asdfgh",  # small letters and a sign, no digit
        "A!B#C$D%E^F&G*H?",  # capitals and signs, none together, no small letter
    ],
)
def test_a_value_without_a_passwords_length_variety_or_mix_is_kept(no_findings, value):
    text = f"then run mysql --password {value}\n"
    assert mask([text.encode()]) == [Masked(text)]


@pytest.mark.parametrize(
    "after",
    [
        "@db.internal/app mail admin@example.com\n",
        "@db.internal/x@example.com\n",
    ],
)
def test_the_password_of_an_address_ends_before_a_blank_or_slash(no_findings, after):
    value = odd()
    (result,) = mask([f"postgres://app:{value}{after}".encode()])
    assert result == Masked(f"postgres://app:{M}{after}", 1)


def test_an_address_in_a_list_ends_at_its_quote(no_findings):
    text = '{"url":"http://docs:welcome-page","mail":"admin@example.com"}\n'
    assert mask([text.encode()]) == [Masked(text)]


def test_a_port_does_not_end_the_search_for_addresses(no_findings):
    value = odd()
    first = '"http://localhost:8080" then'
    (result,) = mask([f"{first} postgres://app:{value}@db.internal/app\n".encode()])
    assert result == Masked(f"{first} postgres://app:{M}@db.internal/app\n", 1)


def test_a_password_of_six_bytes_in_an_address_is_held_back(no_findings):
    (result,) = mask([b"postgres://app:q;7!zK@db.internal/app\n"])
    assert result == Masked(f"postgres://app:{M}@db.internal/app\n", 1)
