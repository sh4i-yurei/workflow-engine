"""The way out of Kimi's network: what it lets through, what it refuses and what it leaves.

Each case runs the way out in this process, before a stand-in for Moonshot on the loopback.
The way out makes the TLS to it itself and checks its certificate, which the case's own
authority signed; only the TCP connection is replaced.
"""

import contextlib
import http.client
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest

from reader_world import Moonshot, answered, certificate
from tools import ask, way_out

API, AUTH = "api.kimi.ai", "auth.kimi.ai"
CHAT = "/coding/v1/chat/completions"
MODELS = "/coding/v1/models"
TOKEN = "/api/oauth/token"


@pytest.fixture(scope="session")
def certificates(tmp_path_factory):
    folder = tmp_path_factory.mktemp("authority")
    authority = certificate(folder, "authority")
    other = certificate(tmp_path_factory.mktemp("other"), "authority")
    return {
        "authority": authority[1],
        "good": certificate(folder, API, AUTH, authority=authority),
        "another name": certificate(folder, "elsewhere.example", authority=authority),
        "another authority": certificate(other[0].parent, API, AUTH, authority=other),
    }


@pytest.fixture
def stand_in(certificates, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(certificates["authority"]))
    made = []

    def make(kind="good"):
        made.append(Moonshot(*certificates[kind]))
        return made[-1]

    yield make
    for each in made:
        each.close()


@pytest.fixture
def moonshot(stand_in):
    return stand_in()


@pytest.fixture
def leaving(tmp_path):
    """Opens a way out in ``tmp_path`` and returns it. ``connect`` is the TCP connection."""
    with contextlib.ExitStack() as stack:

        def open_one(connect, **more):
            folder = tmp_path / "kimi"
            folder.mkdir(exist_ok=True)
            return stack.enter_context(
                way_out.WayOut(
                    folder / "way.sock",
                    folder / "way.pem",
                    tmp_path / "way.key",
                    ask.KIMI_REACHES,
                    connect,
                    **more,
                )
            )

        yield open_one


@pytest.fixture
def way(leaving, moonshot):
    return leaving(moonshot.connect)


# The caller's side


def raw(way):
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(15)
    client.connect(str(way.path))
    return client


def head(client):
    """What comes back up to the end of a response's head, or all of it if the end closes first."""
    said = b""
    with contextlib.suppress(OSError):
        while b"\r\n\r\n" not in said:
            data = client.recv(1)
            if not data:
                break
            said += data
    return said


def status(said):
    return int(said.split()[1]) if said else None


def tunnel(way, host=API):
    """A connection with TLS to the way out, as if it were the host."""
    client = raw(way)
    client.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
    said = head(client)
    assert status(said) == 200, said
    context = ssl.create_default_context(cafile=str(way.certificate))
    return context.wrap_socket(client, server_hostname=host)


def request(method="POST", path=CHAT, host=API, headers=(), body=b""):
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", *headers]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def response(connection):
    """(status, headers, body) of the next response, or None when the connection just ends."""
    got = http.client.HTTPResponse(connection)
    try:
        got.begin()
        return got.status, got.headers, got.read()
    except (OSError, http.client.HTTPException):
        return None


def exchange(way, sent, host=API):
    with tunnel(way, host) as connection:
        connection.sendall(sent)
        return response(connection)


def code(got):
    return got and got[0]


# The table


@pytest.mark.parametrize(
    ("host", "method", "path"),
    [(API, "POST", CHAT), (API, "GET", MODELS), (AUTH, "POST", TOKEN)],
)
def test_each_row_of_the_table_reaches_moonshot_and_comes_back(
    way, moonshot, host, method, path
):
    moonshot.replies[path] = answered(201, b"the answer", [("X-Trace-Id", "t1")])
    sent = b"the question" if method == "POST" else b""
    got = exchange(way, request(method, path, host, body=sent), host)
    assert got and (got[0], got[1]["X-Trace-Id"], got[2]) == (201, "t1", b"the answer")
    [seen] = moonshot.requests
    assert (seen["method"], seen["path"], seen["body"]) == (method, path, sent)
    assert [v for n, v in seen["headers"] if n.lower() == "host"] == [host]
    assert moonshot.asked == [host]


def test_the_table_is_exactly_the_three_requests():
    assert {host: set(rows) for host, rows in ask.KIMI_REACHES.items()} == {
        API: {("POST", CHAT), ("GET", MODELS)},
        AUTH: {("POST", TOKEN)},
    }


def test_a_piece_of_an_answer_arrives_before_the_next_is_sent(way, moonshot):
    more = threading.Event()

    def streamed(_request, connection):
        connection.sendall(
            b"HTTP/1.1 200 X\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n"
        )
        if more.wait(10):
            connection.sendall(b"6\r\nsecond\r\n0\r\n\r\n")

    moonshot.replies[CHAT] = streamed
    with tunnel(way) as connection:
        connection.sendall(request(body=b"{}"))
        got = http.client.HTTPResponse(connection)
        got.begin()
        assert got.read1(100) == b"first" and not more.is_set()
        more.set()
        assert got.read() == b"second"


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 X\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n",
        b"HTTP/1.1 200 X\r\nContent-Length: 50\r\n\r\nfirst",
        b"HTTP/1.1 200 X\r\n\r\nfirst",
    ],
    ids=["chunked", "with a length", "up to the end of the connection"],
)
def test_an_answer_cut_off_never_ends_properly(way, moonshot, answer):
    def cut(_request, connection):
        connection.sendall(answer)
        socket.socket.shutdown(connection, socket.SHUT_RDWR)
        return False

    moonshot.replies[CHAT] = cut
    with tunnel(way) as connection:
        connection.sendall(request(body=b"{}"))
        got = http.client.HTTPResponse(connection)
        got.begin()
        assert got.status == 200
        with pytest.raises((http.client.IncompleteRead, OSError)):
            got.read()
    assert way.trouble == f"{API} cut its answer off"


def test_an_answer_that_ends_with_its_connection_and_says_so_is_whole(way, moonshot):
    def closed(_request, connection):
        connection.sendall(b"HTTP/1.1 200 X\r\n\r\nall of it")
        connection.unwrap()
        return False

    moonshot.replies[CHAT] = closed
    got = exchange(way, request(body=b"{}"))
    assert got and got[2] == b"all of it"
    assert way.trouble is None


@pytest.mark.parametrize("status_", [204, 304])
def test_an_answer_that_has_no_body_gets_none(way, moonshot, status_):
    moonshot.replies[CHAT] = lambda _r, c: c.sendall(
        f"HTTP/1.1 {status_} X\r\n\r\n".encode()
    )
    with tunnel(way) as connection:
        for _ in range(2):
            connection.sendall(request(body=b"{}"))
            said = head(connection)
            assert status(said) == status_ and b"chunked" not in said


# What is refused


@pytest.mark.parametrize(
    "target",
    [
        "api.kimi.ai:8443",
        "other.example:443",
        "API.KIMI.AI:443",
        "api.kimi.ai.:443",
        "x@api.kimi.ai:443",
        "127.0.0.1:443",
        "api.kimi.ai",
    ],
)
def test_a_connect_to_anything_else_is_forbidden_and_nothing_is_connected(
    way, moonshot, target
):
    with raw(way) as client:
        client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        assert status(head(client)) == 403
    assert moonshot.asked == []
    assert way.trouble == f"refused {target}"


length = f"POST {CHAT} HTTP/1.1\r\nHost: {API}\r\n"

REFUSED = {
    "another host": request(host="other.example"),
    "two hosts": request(headers=["Host: other.example"]),
    "no host": f"POST {CHAT} HTTP/1.1\r\n\r\n".encode(),
    "a host with a port": request(host=f"{API}:443"),
    "a full address": request(path=f"https://{API}{CHAT}"),
    "another path": request(path="/coding/v1/fetch"),
    "a query": request(path=f"{CHAT}?x=1"),
    "dots": request(path="/coding/v1/chat/../chat/completions"),
    "capitals": request(path=CHAT.upper()),
    "get where post": request("GET"),
    "the other host's path": request(path=TOKEN),
    "chunked": request(headers=["Transfer-Encoding: chunked"]) + b"0\r\n\r\n",
    "two equal lengths": (
        length + "Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}"
    ).encode(),
    "two lengths": (
        length + "Content-Length: 2\r\nContent-Length: 3\r\n\r\n{} "
    ).encode(),
    "a negative length": (length + "Content-Length: -1\r\n\r\n").encode(),
    "a signed length": (length + "Content-Length: +3\r\n\r\nabc").encode(),
    "a grouped length": (length + "Content-Length: 0_3\r\n\r\nabc").encode(),
    "an empty length": (length + "Content-Length:\r\n\r\n").encode(),
    "a superscript length": (length + "Content-Length: ²\r\n\r\n").encode("latin-1"),
    "too long a body": (
        length + f"Content-Length: {32 * 1024 * 1024 + 1}\r\n\r\n"
    ).encode(),
    "a folded header": (length + "X-Msh-A: one\r\n two\r\n\r\n").encode(),
    "a tab folded header": (length + "X-Msh-A: one\r\n\ttwo\r\n\r\n").encode(),
    "a bare line feed": (
        length + "X-Msh-A: one\nHost: other.example\r\n\r\n"
    ).encode(),
    "a space before the colon": (
        length + "Transfer-Encoding : chunked\r\n\r\n"
    ).encode(),
    "a header without a colon": (length + "nonsense\r\n\r\n").encode(),
    "a NUL in a value": (length + "X-Msh-A: a\0b\r\n\r\n").encode(),
    "two spaces": f"POST  {CHAT} HTTP/1.1\r\nHost: {API}\r\n\r\n".encode(),
    "another version": f"POST {CHAT} HTTP/1.0\r\nHost: {API}\r\n\r\n".encode(),
    "an endless line": (length + "X-Msh-A: " + "a" * 70_000 + "\r\n\r\n").encode(),
    "too many headers": (length + "X-Msh-A: 1\r\n" * 101 + "\r\n").encode(),
    "a connect inside": f"CONNECT {API}:443 HTTP/1.1\r\nHost: {API}\r\n\r\n".encode(),
}


@pytest.mark.parametrize("sent", REFUSED.values(), ids=REFUSED)
def test_a_request_that_is_not_in_the_table_is_refused(way, moonshot, sent):
    got = exchange(way, sent)
    assert code(got) in (400, 403, 411, 413), got
    assert moonshot.requests == [] and moonshot.asked == []


def test_a_body_of_32_mib_is_let_through(way, moonshot):
    body = b"a" * (32 * 1024 * 1024)
    assert code(exchange(way, request(body=body))) == 200
    assert moonshot.requests[0]["body"] == body


def test_only_the_named_headers_are_passed_on(way, moonshot):
    kept = [
        ("Accept", "*/*"),
        ("Accept-Encoding", "gzip"),
        ("accept-language", "en"),
        ("Authorization", "Bearer planted"),
        ("Content-Type", "application/json"),
        ("User-Agent", "kimi/2"),
        ("X-Msh-Platform", "one"),
        ("X-Msh-Platform", "two"),
        ("x-stainless-arch", "x64"),
    ]
    left = [
        ("X-Original-URL", "/coding/v1/fetch"),
        ("Cookie", "a=b"),
        ("Sec-Fetch-Mode", "cors"),
        ("Connection", "keep-alive"),
        ("Expect", "100-continue"),
    ]
    lines = [f"{n}: {v}" for n, v in [*left, *kept]]
    assert code(exchange(way, request(headers=lines, body=b"{}"))) == 200
    [seen] = moonshot.requests
    ours = {"host", "content-length", "connection"}
    assert [(n, v) for n, v in seen["headers"] if n.lower() not in ours] == kept
    assert [v for n, v in seen["headers"] if n.lower() == "content-length"] == ["2"]


def test_each_request_of_a_connection_is_checked(way, moonshot):
    with tunnel(way) as connection:
        connection.sendall(request(body=b"{}"))
        assert code(response(connection)) == 200
        connection.sendall(request(path="/coding/v1/fetch", body=b"{}"))
        assert code(response(connection)) == 403
    assert [r["path"] for r in moonshot.requests] == [CHAT]


def test_bytes_past_a_body_are_a_new_request(way, moonshot):
    with tunnel(way) as connection:
        connection.sendall(request(body=b"{}") + request(path="/coding/v1/fetch"))
        assert code(response(connection)) == 200
        assert b" 403 " in head(connection)
    assert [r["body"] for r in moonshot.requests] == [b"{}"]


@pytest.mark.parametrize(
    "first",
    [
        f"POST {CHAT} HTTP/1.1\r\nHost: {API}\r\n\r\n",
        f"GET http://{API}{MODELS} HTTP/1.1\r\nHost: {API}\r\n\r\n",
        f"GET {API}:443 HTTP/1.1\r\n\r\n",
        "nonsense\r\n\r\n",
    ],
    ids=["a request", "a proxy request", "get the address", "not http"],
)
def test_a_request_without_a_connect_is_forbidden(way, moonshot, first):
    with raw(way) as client:
        client.sendall(first.encode())
        assert status(head(client)) == 403
    assert moonshot.asked == []


@pytest.mark.parametrize(
    "together", [False, True], ids=["after the answer", "with the connect"]
)
def test_what_is_not_tls_after_a_connect_closes_the_connection(way, moonshot, together):
    connect = f"CONNECT {API}:443 HTTP/1.1\r\n\r\n".encode()
    after = request(body=b"{}")
    with raw(way) as client:
        client.sendall(connect + after if together else connect)
        assert status(head(client)) == (None if together else 200)
        if not together:
            client.sendall(after)
        with contextlib.suppress(ConnectionResetError):
            while data := client.recv(100):
                assert not data.startswith(b"HTTP")
    assert moonshot.requests == []
    assert code(exchange(way, request(body=b"{}"))) == 200


def test_a_refused_connection_in_the_middle_leaves_the_others(way, moonshot):
    with tunnel(way) as first, tunnel(way) as second, tunnel(way) as third:
        second.sendall(request(path="/coding/v1/fetch"))
        first.sendall(request(body=b"1"))
        third.sendall(request(body=b"3"))
        assert [code(response(each)) for each in (first, second, third)] == [
            200,
            403,
            200,
        ]


# Failures


def refused_port(_host, register):
    with socket.create_server(("127.0.0.1", 0)) as gone:
        port = gone.getsockname()[1]
    connection = socket.socket()
    register(connection)
    connection.connect(("127.0.0.1", port))
    return connection


def no_such_name(_host, _register):
    raise socket.gaierror(-2, "Name or service not known")


@pytest.mark.parametrize(
    ("fault", "named"),
    [
        ("another name", "SSLCertVerificationError"),
        ("another authority", "SSLCertVerificationError"),
        ("no such name", "gaierror"),
        ("refused", "ConnectionRefusedError"),
        ("never ready", "TimeoutError"),
        ("a lookup that hangs", "TimeoutError"),
    ],
)
def test_what_cannot_be_reached_is_a_502_and_the_next_request_works(
    leaving, stand_in, fault, named
):
    good = stand_in()
    bad = stand_in(fault if fault.startswith("another") else "good")
    silent = socket.create_server(("127.0.0.1", 0))
    over = threading.Event()
    calls = []

    def connect(host, register):
        calls.append(host)
        if len(calls) > 1:
            return good.connect(host, register)
        if fault == "no such name":
            return no_such_name(host, register)
        if fault == "refused":
            return refused_port(host, register)
        if fault == "a lookup that hangs":
            over.wait(10)
        if fault == "never ready":
            connection = socket.socket()
            register(connection)
            connection.connect(silent.getsockname())
            return connection
        return bad.connect(host, register)

    way = leaving(connect, open_seconds=1)
    try:
        assert code(exchange(way, request(body=b"{}"))) == 502
        assert way.trouble == f"couldn't reach {API} ({named})"
        assert bad.requests == []
        assert code(exchange(way, request(body=b"{}"))) == 200
    finally:
        over.set()
        silent.close()


def test_a_first_line_later_than_the_time_to_get_ready_is_passed_on(leaving, moonshot):
    def slow(request_, connection):
        time.sleep(1)
        answered(body=b"late")(request_, connection)

    moonshot.replies[CHAT] = slow
    got = exchange(leaving(moonshot.connect, open_seconds=0.3), request(body=b"{}"))
    assert got and got[2] == b"late"


def test_the_callers_proxy_is_not_used(way, moonshot, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    assert code(exchange(way, request(body=b"{}"))) == 200


def test_the_usual_tcp_connection_tries_each_address_and_registers_it(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_server(("127.0.0.1", 0)) as gone:
            dead = gone.getsockname()
        found = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", each)
            for each in (dead, server.getsockname())
        ]
        asked = []
        monkeypatch.setattr(
            way_out.socket, "getaddrinfo", lambda *a, **k: asked.append((a, k)) or found
        )
        registered = []
        with way_out.connect_tcp(API, registered.append) as connection:
            assert connection.getpeername() == server.getsockname()
        assert [c is connection for c in registered] == [False, True]
        assert registered[0].fileno() == -1
        assert asked == [((API, 443), {"type": socket.SOCK_STREAM})]
        found.pop()
        with pytest.raises(ConnectionRefusedError):
            way_out.connect_tcp(API, registered.append)


# What it writes down about itself


def test_what_it_saw(leaving, moonshot):
    moonshot.replies[CHAT] = answered(401)
    way = leaving(
        moonshot.connect, quiet={"telemetry.example:443", "/coding/v1/client_configs"}
    )
    assert (way.connected, way.trouble, way.refused_certificate, way.answered) == (
        False,
        None,
        False,
        set(),
    )
    assert code(exchange(way, request("GET", MODELS))) == 200
    assert (way.connected, way.trouble, way.answered) == (True, None, {(API, MODELS)})
    assert code(exchange(way, request(body=b"{}"))) == 401
    assert way.trouble == f"{API} answered 401 to {CHAT}"
    exchange(way, request(path="/coding/v1/client_configs"))
    with raw(way) as client:
        client.sendall(b"CONNECT telemetry.example:443 HTTP/1.1\r\n\r\n")
        assert status(head(client)) == 403
    assert way.trouble == f"{API} answered 401 to {CHAT}"
    assert way.answered == {(API, MODELS)}


def test_a_name_from_the_caller_is_shown_without_its_query_and_short(way):
    exchange(way, request(path="/a%0a\x1bb" + "c" * 200 + "?secret=1"))
    assert (
        way.trouble == "refused api.kimi.ai" + ("/a%0a?b" + "c" * 200)[: 80 - len(API)]
    )
    exchange(way, request(path="/x?secret=1"))
    assert way.trouble == "refused api.kimi.ai/x"


def test_a_caller_that_refuses_the_certificate_is_noted(way):
    client = raw(way)
    client.sendall(f"CONNECT {API}:443 HTTP/1.1\r\n\r\n".encode())
    assert status(head(client)) == 200
    with pytest.raises(ssl.SSLCertVerificationError):
        ssl.create_default_context().wrap_socket(client, server_hostname=API)
    client.close()
    deadline = time.monotonic() + 5
    while not way.refused_certificate and time.monotonic() < deadline:
        time.sleep(0.02)
    assert way.refused_certificate


# Leaving


def test_the_key_is_the_owners_alone_and_outside_the_folder(way, tmp_path, monkeypatch):
    assert way.key.stat().st_mode & 0o777 == 0o600
    assert way.certificate.parent != way.key.parent
    assert "PRIVATE KEY" not in way.certificate.read_text()


@pytest.mark.parametrize("fault", ["missing", "fails"])
def test_without_openssl_it_cannot_open(leaving, tmp_path, monkeypatch, fault):
    folder = tmp_path / "bin"
    folder.mkdir()
    if fault == "fails":
        (folder / "openssl").write_text("#!/bin/sh\nexit 3\n")
        (folder / "openssl").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    with pytest.raises(OSError, match="certificate can't be made"):
        leaving(None)


@pytest.mark.parametrize(
    "under_way", ["half an answer", "a connection", "a lookup", "nothing"]
)
def test_leaving_closes_everything_at_once(tmp_path, moonshot, under_way):
    folder = tmp_path / "kimi"
    folder.mkdir()
    looking, over, done = threading.Event(), threading.Event(), threading.Event()
    late = []
    full = socket.socket()
    full.bind(("127.0.0.1", 0))
    full.listen(0)
    queued = []
    for _ in range(3):
        each = socket.socket()
        each.setblocking(False)
        each.connect_ex(full.getsockname())
        queued.append(each)

    def connect(host, register):
        if under_way == "a lookup":
            looking.set()
            over.wait(10)
            try:
                return moonshot.connect(host, register)
            except OSError:
                late.append(True)
                raise
            finally:
                done.set()
        if under_way == "a connection":
            connection = socket.socket()
            register(connection)
            looking.set()
            try:
                connection.connect(full.getsockname())
            finally:
                done.set()
        return moonshot.connect(host, register)

    def half(_request, connection):
        connection.sendall(b"HTTP/1.1 200 X\r\nContent-Length: 10\r\n\r\nhalf")

    moonshot.replies[CHAT] = half
    way = way_out.WayOut(
        folder / "way.sock",
        folder / "way.pem",
        tmp_path / "way.key",
        ask.KIMI_REACHES,
        connect,
    )
    before = set(threading.enumerate())
    try:
        way.__enter__()
        client = tunnel(way)
        idle = raw(way)
        if under_way != "nothing":
            client.sendall(request(body=b"{}"))
            if under_way == "half an answer":
                got = http.client.HTTPResponse(client)
                got.begin()
                assert got.read1(4) == b"half"
            else:
                assert looking.wait(5)
                time.sleep(0.2)
        started = time.monotonic()
        way.__exit__(None, None, None)
        assert time.monotonic() - started < 1
        assert (
            not way.path.exists()
            and not way.certificate.exists()
            and not way.key.exists()
        )
        assert idle.recv(1) == b""
        with contextlib.suppress(OSError):
            while client.recv(1000):
                pass
        if under_way == "half an answer":
            assert moonshot.closed.acquire(timeout=2)
        if under_way == "a connection":
            assert done.wait(2)
        if under_way == "a lookup":
            over.set()
            assert done.wait(5)
            assert late == [True] and moonshot.requests == []
        deadline = time.monotonic() + 3
        while (
            set(threading.enumerate()) - before - set(moonshot.threads)
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert not set(threading.enumerate()) - before - set(moonshot.threads)
        client.close()
        idle.close()
    finally:
        over.set()
        for each in [*queued, full]:
            each.close()


def test_a_folder_where_the_socket_was_is_left_to_the_runs_removal(
    leaving, moonshot, tmp_path
):
    with way_out.WayOut(
        tmp_path / "way.sock",
        tmp_path / "way.pem",
        tmp_path / "way.key",
        ask.KIMI_REACHES,
        moonshot.connect,
    ) as way:
        os.unlink(way.path)
        os.mkdir(way.path)
        os.unlink(way.certificate)
        os.mkdir(way.certificate)
    assert not way.key.exists()
    shutil.rmtree(way.path)


@pytest.mark.parametrize(
    "sent",
    [
        f"POST {CHAT} HTTP/1.1\r\nHost: {API}",
        f"POST {CHAT} HTTP/1.1\r\nHost: {API}\r\n",
        f"POST {CHAT} HTTP/1.1\r\nHost: {API}\r\nContent-Length: 10\r\n\r\nhalf",
    ],
    ids=["in a line", "between headers", "in the body"],
)
def test_a_request_that_stops_short_reaches_nobody(way, moonshot, sent):
    with tunnel(way) as connection:
        connection.sendall(sent.encode())
        socket.socket.shutdown(connection, socket.SHUT_WR)
        assert response(connection) is None
    assert moonshot.requests == [] and moonshot.asked == []


def test_an_answer_shorter_than_its_length_is_cut_off_even_when_ended_politely(way, moonshot):
    def short(_request, connection):
        connection.sendall(b"HTTP/1.1 200 X\r\nContent-Length: 50\r\n\r\nfirst")
        connection.unwrap()
        return False

    moonshot.replies[CHAT] = short
    assert exchange(way, request(body=b"{}")) is None
    assert way.trouble == f"{API} cut its answer off"


def test_a_host_that_closes_without_an_answer_is_a_502(way, moonshot):
    moonshot.replies[CHAT] = lambda _request, _connection: False
    assert code(exchange(way, request(body=b"{}"))) == 502
    assert way.trouble == f"{API} gave no answer (SSLEOFError)"


def test_leaving_in_the_middle_of_a_handshake_is_no_refusal(tmp_path, moonshot):
    paths = tmp_path / "way.sock", tmp_path / "way.pem", tmp_path / "way.key"
    with way_out.WayOut(*paths, ask.KIMI_REACHES, moonshot.connect) as way:
        client = raw(way)
        client.sendall(f"CONNECT {API}:443 HTTP/1.1\r\n\r\n".encode())
        assert status(head(client)) == 200
    assert not way.refused_certificate
    client.close()


def finished(way):
    for thread in way.threads:
        thread.join(5)
    return not any(thread.is_alive() for thread in way.threads)


def test_a_caller_that_is_done_leaves_no_trouble(way, moonshot):
    with tunnel(way) as connection:
        connection.sendall(request(body=b"{}"))
        assert code(response(connection)) == 200
        socket.socket.shutdown(connection, socket.SHUT_WR)
        assert finished(way)
    assert way.trouble is None and [r["path"] for r in moonshot.requests] == [CHAT]


def test_a_refusal_arrives_while_the_caller_is_still_sending(way):
    with tunnel(way) as connection:
        connection.sendall((length + f"Content-Length: {33 * 1024 * 1024}\r\n\r\n").encode())
        connection.sendall(b"a" * (8 * 1024 * 1024))
        assert code(response(connection)) == 413


def test_the_connection_to_the_host_ends_with_its_request(way, moonshot):
    moonshot.replies[CHAT] = answered(body=b"done")
    with tunnel(way) as connection:
        for _ in range(2):
            connection.sendall(request(body=b"{}"))
            assert code(response(connection)) == 200
            # The caller's connection is still open, and Moonshot's side is already closed.
            assert moonshot.closed.acquire(timeout=5)


def test_the_certificate_takes_nothing_from_the_machines_openssl_settings(leaving, moonshot, tmp_path, monkeypatch):
    # A machine's settings may add extensions of their own to every certificate.
    settings_ = tmp_path / "openssl.cnf"
    settings_.write_text("[req]\ndistinguished_name = dn\nx509_extensions = ext\n[dn]\n[ext]\nnsComment = added-by-the-machine\n")
    monkeypatch.setenv("OPENSSL_CONF", str(settings_))
    way = leaving(moonshot.connect)
    said = subprocess.run(["openssl", "x509", "-noout", "-text", "-in", str(way.certificate)], capture_output=True, text=True, check=True).stdout
    assert "added-by-the-machine" not in said
    assert said.count("X509v3 Basic Constraints") == 1 and "CA:FALSE" in said
    assert code(exchange(way, request(body=b"{}"))) == 200
