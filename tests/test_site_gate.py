"""The browser helper's gate: which sites can be named, and what leaves through it."""

import ipaddress
import json
import re
import signal
import socket
import struct
import subprocess
import threading
import time

import pytest

from tools import site_gate
from tools.site_gate import Site

PUBLIC = "93.184.216.34"


@pytest.fixture(autouse=True)
def bounded(monkeypatch):
    """A case that would wait for ever fails, and so does one in which a thread of the gate
    ends with an error."""
    failed = []
    monkeypatch.setattr(threading, "excepthook", lambda raised: failed.append(raised.exc_value))
    before = set(threading.enumerate())

    def late(*_):
        raise TimeoutError("the case took too long")

    old = signal.signal(signal.SIGALRM, late)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)
    deadline = time.monotonic() + 1
    # Only the gate's threads: a stand-in site may hold its connection for longer.
    mine = [each for each in set(threading.enumerate()) - before
            if getattr(getattr(each, "_target", None), "__module__", "") == "tools.site_gate"]
    for thread in mine:
        thread.join(max(0, deadline - time.monotonic()))
    assert failed == []


# Which sites can be named (b2, b3, b4)


@pytest.mark.parametrize(
    ("text", "site"),
    [
        ("https://keepbreath.ing", Site("https", "keepbreath.ing", 443)),
        ("https://keepbreath.ing/", Site("https", "keepbreath.ing", 443)),
        ("HTTPS://Example.COM.", Site("https", "example.com", 443)),
        ("http://example.com", Site("http", "example.com", 80)),
        ("https://example.com:8443", Site("https", "example.com", 8443)),
        ("http://localhost:8000", Site("http", "localhost", 8000)),
        ("http://127.0.0.1", Site("http", "127.0.0.1", 80)),
        ("http://[::1]:3000", Site("http", "::1", 3000)),
        (f"http://{PUBLIC}", Site("http", PUBLIC, 80)),
        ("https://[2606:4700::1111]", Site("https", "2606:4700::1111", 443)),
    ],
)
def test_a_site_is_read(text, site):
    assert site_gate.parse_site(text) == site


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("ftp://a.example", "starts with http:// or https://"),
        ("a.example", "starts with http:// or https://"),
        ("https://a.example/path", "nothing after the name but one /"),
        ("https://a.example//", "nothing after the name but one /"),
        ("https://a.example?q=1", "nothing after the name but one /"),
        ("https://a.example#top", "nothing after the name but one /"),
        ("https://u:p@a.example", "no name or password"),
        ("https://*.a.example", "no wildcard"),
        ("https://", "isn't a host"),
        ("https://a_b.example", "isn't a host"),
        ("https://münchen.example", "isn't a host"),
        ("https://a..example", "isn't a host"),
        ("https://a.example:0", "isn't a port"),
        ("https://a.example:65536", "isn't a port"),
        ("https://a.example:", "isn't a port"),
        ("https://a.example:+80", "isn't a port"),
        ("https://[::1", "isn't a host"),
        ("https://[a.example]", "isn't a host"),
        ("https://[::1]x", "isn't a host"),
        ("http://127.1:8000", "isn't a host"),
        ("http://0x7f.0.0.1:8000", "isn't a host"),
        ("http://2130706433", "isn't a host"),
        ("http://192.168.1.5", "private network"),
        ("http://10.0.0.1", "private network"),
        ("http://100.64.0.1", "private network"),
        ("http://127.0.0.2", "private network"),
        ("http://[::ffff:127.0.0.1]", "private network"),
        ("http://[fec0::1]", "private network"),
    ],
)
def test_a_wrong_site_is_refused_with_the_reason(text, reason):
    with pytest.raises(ValueError, match=re.escape(reason)):
        site_gate.parse_site(text)


def test_sites_of_this_computer_and_of_the_internet_never_stand_together():
    with pytest.raises(ValueError, match="never stand in one call"):
        site_gate.parse_sites(["http://localhost:8000", "https://keepbreath.ing"])
    with pytest.raises(ValueError, match="never stand in one call"):
        site_gate.parse_sites(["https://keepbreath.ing", "http://[::1]:8000"])
    assert (
        len(site_gate.parse_sites(["http://localhost:8000", "http://127.0.0.1:8001"]))
        == 2
    )
    assert len(site_gate.parse_sites(["https://a.example", "https://b.example"])) == 2


@pytest.mark.parametrize("port", [22, 53, 631, 4318, 7433, 8499, 32768, 45000, 60999])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_a_closed_port_of_this_computer_is_refused_and_the_range_is_named(host, port):
    with pytest.raises(ValueError) as error:
        site_gate.parse_sites([f"http://{host}:{port}"])
    assert str(error.value) == (
        f"port {port} of this computer can't be named: 22, 53, 631, 4318, 7433, 8499 and "
        "32768 to 60999 are closed, so start a test server on a port below 32768"
    )


@pytest.mark.parametrize("port", [21, 23, 7432, 7434, 32767, 61000, 65535])
def test_the_ports_beside_the_closed_ones_are_open(port):
    assert site_gate.parse_sites([f"http://localhost:{port}"]) == [
        Site("http", "localhost", port)
    ]


def test_a_closed_port_on_the_internet_is_no_concern():
    assert site_gate.parse_sites(["https://a.example:7433", "https://a.example:40000"])


# Where a named site may lead (b6)


@pytest.mark.parametrize(
    "address", [PUBLIC, "8.8.8.8", "2606:4700::1111", "2001:4860:4860::8888"]
)
def test_a_public_address_is_allowed(address):
    assert site_gate.allowed_address(address, [])


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "192.168.1.5",
        "169.254.1.1",
        "224.0.0.1",
        "0.0.0.0",
        "255.255.255.255",
        "::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "fec0::1",
        "::10.0.0.1",
        "2002:7f00:1::",
        "2001::1",
        "ff02::1",
        "ff0e::1",
        "fe80::1",
        "fc00::1",
        "not an address",
    ],
)
def test_an_address_that_is_not_public_is_refused(address):
    assert not site_gate.allowed_address(address, [])


def ip_json(*addresses):
    return json.dumps(
        [
            {
                "ifname": "x",
                "addr_info": [{"local": a, "prefixlen": p} for a, p in addresses],
            },
            {"ifname": "down"},
        ]
    )


def test_the_networks_of_this_computers_interfaces_are_read_once_from_ip():
    asked = []

    def run(command, **options):
        asked.append((command, options))
        return subprocess.CompletedProcess(
            command, 0, ip_json(("93.184.216.1", 24), ("2606:4700:1::5", 64)), ""
        )

    own = site_gate.own_networks(run)
    assert asked[0][0] == ["ip", "-j", "address"] and len(asked) == 1
    assert not site_gate.allowed_address(PUBLIC, own)
    assert not site_gate.allowed_address("2606:4700:1::9999", own)
    assert site_gate.allowed_address("93.184.217.34", own)
    assert site_gate.allowed_address("2606:4700:2::1", own)


@pytest.mark.parametrize(
    "result",
    [(1, ""), (0, "not json"), (0, "[]"), (0, '[{"addr_info": [{"local": "x"}]}]')],
)
def test_interfaces_that_cannot_be_read_are_a_failure(result):
    def run(command, **options):
        return subprocess.CompletedProcess(command, result[0], result[1], "no")

    with pytest.raises(OSError, match="this computer's network interfaces"):
        site_gate.own_networks(run)


def test_no_ip_program_is_a_failure():
    def run(command, **options):
        raise FileNotFoundError(2, "No such file or directory", "ip")

    with pytest.raises(OSError, match="this computer's network interfaces"):
        site_gate.own_networks(run)


# The gate itself


class Server:
    """A site on the loopback that keeps what it was sent."""

    def __init__(
        self,
        reply=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
        family=socket.AF_INET,
        host="127.0.0.1",
        act=None,
    ):
        self.listener = socket.create_server((host, 0), family=family)
        self.port = self.listener.getsockname()[1]
        self.reply, self.act = reply, act
        self.received, self.connections, self.ended = [], 0, 0
        self.held = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            self.held.append(connection)
            threading.Thread(
                target=self.handle, args=(connection,), daemon=True
            ).start()

    def handle(self, connection):
        got = bytearray()
        self.received.append(got)
        try:
            if self.act:
                return self.act(self, connection, got)
            connection.settimeout(0.3)
            while b"\r\n\r\n" not in got:
                got += connection.recv(65536) or b"\r\n\r\n"
            connection.sendall(self.reply)
            while data := connection.recv(65536):
                got += data
        except OSError:
            pass
        finally:
            self.ended += 1
            connection.close()

    def close(self):
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        for each in self.held:
            each.close()


class Gate:
    def __init__(self, tmp_path, sites, own=(), names=None, connect=None, clock=None):
        self.notes, self.looked, self.connected = [], [], []
        self.names = names or {}
        self.ports = {}

        def resolve(host, port, **_):
            self.looked.append(host)
            answer = self.names.get(host)
            if callable(answer):
                answer = answer()
            if answer is None:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return [
                (
                    socket.AF_INET6 if ":" in a else socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (a, port),
                )
                for a in answer
            ]

        def to_fake(address, timeout):
            self.connected.append(address[:2])
            if address[0] in ("127.0.0.1", "::1"):
                return socket.create_connection(address[:2], timeout)
            return socket.create_connection(
                ("127.0.0.1", self.ports[address[1]]), timeout
            )

        self.path = str(tmp_path / "gate")
        self.gate = site_gate.Gate(
            self.path,
            sites,
            list(own),
            lambda *note: self.notes.append(note),
            resolve=resolve,
            connect=connect or to_fake,
            **({"clock": clock} if clock else {}),
        )
        self.gate.start()

    def open(self):
        client = socket.socket(socket.AF_UNIX)
        client.settimeout(5)
        client.connect(self.path)
        return client

    def ask(self, request):
        with self.open() as client:
            client.sendall(request)
            return read_all(client)


def read_all(client):
    got = bytearray()
    try:
        while data := client.recv(65536):
            got += data
    except ConnectionResetError:
        pass
    return bytes(got)


def get(url, *headers, method="GET", body=b""):
    return "\r\n".join([f"{method} {url} HTTP/1.1", *headers, "", ""]).encode() + body


def status(reply):
    return int(reply.split(b" ", 2)[1])


@pytest.fixture
def server():
    made = []

    def make(*args, **kwargs):
        made.append(Server(*args, **kwargs))
        return made[-1]

    yield make
    for each in made:
        each.close()


@pytest.fixture
def gate(tmp_path):
    made = []

    def make(*args, **kwargs):
        made.append(Gate(tmp_path, *args, **kwargs))
        return made[-1]

    yield make
    for each in made:
        each.gate.close()


def local(site, scheme="http", host="127.0.0.1"):
    return Site(scheme, host, site.port)


def test_a_plain_request_reaches_a_named_site_and_the_answer_comes_back(server, gate):
    site = server()
    it = gate([local(site)])
    reply = it.ask(get(f"http://127.0.0.1:{site.port}/a/b?c=d%20e", "Accept: */*"))
    assert (
        reply == b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    )
    assert (
        bytes(site.received[0])
        == (
            f"GET /a/b?c=d%20e HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n"
            "Accept: */*\r\nConnection: close\r\n\r\n"
        ).encode()
    )
    assert it.notes == [] and it.looked == []


def test_connect_goes_through_both_ways(server, gate):
    def echo(site, connection, got):
        while data := connection.recv(100):
            got += data
            connection.sendall(data.upper())

    site = server(act=echo)
    it = gate([local(site, "https")])
    with it.open() as client:
        client.sendall(
            f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\nHost: x\r\n\r\nearly".encode()
        )
        got = b""
        while len(got) < len(b"HTTP/1.1 200 Connection established\r\n\r\nEARLY"):
            got += client.recv(100) or pytest.fail(f"closed after {got!r}")
        assert got == b"HTTP/1.1 200 Connection established\r\n\r\nEARLY"
        client.sendall(b"later")
        assert client.recv(100) == b"LATER"
        client.shutdown(socket.SHUT_WR)
        assert read_all(client) == b""
    assert bytes(site.received[0]) == b"earlylater"


def test_connect_ends_when_the_site_closes(server, gate):
    def once(site, connection, got):
        connection.sendall(b"bye")
        connection.close()

    site = server(act=once)
    it = gate([local(site, "https")])
    assert it.ask(f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\n".encode()).endswith(
        b"\r\n\r\nbye"
    )


def test_either_case_and_a_dot_at_the_end_are_the_same_host(server, gate):
    site = server()
    it = gate(
        site_gate.parse_sites([f"https://Example.COM.:{site.port}"]),
        names={"example.com": [PUBLIC]},
    )
    it.ports[site.port] = site.port
    assert (
        status(it.ask(f"CONNECT example.com:{site.port} HTTP/1.1\r\n\r\n".encode()))
        == 200
    )
    assert (
        status(it.ask(f"CONNECT EXAMPLE.com.:{site.port} HTTP/1.1\r\n\r\n".encode()))
        == 200
    )
    assert it.looked == ["example.com", "example.com"]


@pytest.mark.parametrize(
    ("line", "host"),
    [
        ("GET http://other.example/ HTTP/1.1", "other.example"),
        ("GET http://keepbreath.ing.example/ HTTP/1.1", "keepbreath.ing.example"),
        ("GET http://not-keepbreath.ing/ HTTP/1.1", "not-keepbreath.ing"),
        ("GET http://www.keepbreath.ing/ HTTP/1.1", "www.keepbreath.ing"),
        ("GET http://keepbreath.ing:8080/ HTTP/1.1", "keepbreath.ing"),
        ("GET http://secure.example/ HTTP/1.1", "secure.example"),
        ("CONNECT secure.example:8443 HTTP/1.1", "secure.example"),
        ("CONNECT plain.example:443 HTTP/1.1", "plain.example"),
        ("CONNECT other.example:443 HTTP/1.1", "other.example"),
        ("CONNECT [2606:4700::1]:443 HTTP/1.1", "2606:4700::1"),
        ("GET http://keepbreath.ing@other.example/ HTTP/1.1", "other.example"),
        ("GET http://other.example?x=http://keepbreath.ing/ HTTP/1.1", "other.example"),
        ("GET https://keepbreath.ing/ HTTP/1.1", "keepbreath.ing"),
    ],
)
def test_what_is_not_named_is_refused_without_a_connection_or_a_look_up(
    gate, line, host
):
    sites = [
        Site("http", "keepbreath.ing", 80),
        Site("https", "secure.example", 443),
        Site("http", "plain.example", 80),
    ]
    it = gate(
        sites,
        names={
            name: [PUBLIC]
            for name in (
                "keepbreath.ing",
                "other.example",
                "secure.example",
                "plain.example",
            )
        },
    )
    reply = it.ask(f"{line}\r\n\r\n".encode())
    assert status(reply) == 403
    head, body = reply.split(b"\r\n\r\n", 1)
    assert (
        b"Connection: close" in head and f"Content-Length: {len(body)}".encode() in head
    )
    assert body.startswith(b"The helper's gate")
    assert it.notes == [("refused", host)]
    assert it.looked == [] and it.connected == []


def test_a_named_site_of_either_scheme_takes_connect(server, gate):
    site = server()
    it = gate([local(site, "http")])
    assert (
        status(it.ask(f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\n".encode()))
        == 200
    )


def test_a_named_site_passes_after_a_redirect(server, gate):
    there = server()
    here = server(
        f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{there.port}/\r\nContent-Length: 0\r\n\r\n".encode()
    )
    it = gate([local(here), local(there)])
    assert status(it.ask(get(f"http://127.0.0.1:{here.port}/"))) == 302
    assert status(it.ask(get(f"http://127.0.0.1:{there.port}/"))) == 200


@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.0.1"],
        ["100.64.0.1"],
        ["::ffff:127.0.0.1"],
        ["224.0.0.1"],
        ["64:ff9b::7f00:1"],
        ["fec0::1"],
        ["::10.0.0.1"],
        ["2002:7f00:1::"],
        ["93.184.216.200"],
        [PUBLIC, "10.0.0.1"],
        ["127.0.0.1"],
    ],
)
def test_a_name_that_leads_to_a_refused_address_is_not_reached(gate, addresses):
    own = [ipaddress.ip_network("93.184.216.192/26")]
    it = gate([Site("http", "a.example", 80)], own=own, names={"a.example": addresses})
    reply = it.ask(get("http://a.example/"))
    assert status(reply) == 502 and reply.split(b"\r\n\r\n")[1].startswith(
        b"The helper's gate"
    )
    assert it.connected == []
    assert it.notes == [("unreached", "a.example", "its address isn't allowed")]


@pytest.mark.parametrize("host", ["10.0.0.1", "93.184.216.200"])
def test_a_named_address_in_an_own_network_is_not_reached(gate, host):
    it = gate(
        [Site("http", host, 80)],
        own=[ipaddress.ip_network("93.184.216.192/26")],
    )
    assert status(it.ask(get(f"http://{host}/"))) == 502
    assert it.connected == [] and it.looked == []


def test_one_look_up_gives_the_address_that_is_connected(server, gate):
    site = server()
    answers = iter([[PUBLIC], ["127.0.0.1"]])
    it = gate(
        [Site("http", "a.example", site.port)],
        names={"a.example": lambda: next(answers)},
    )
    it.ports[site.port] = site.port
    assert status(it.ask(get(f"http://a.example:{site.port}/"))) == 200
    assert it.looked == ["a.example"] and it.connected == [(PUBLIC, site.port)]


def test_the_next_address_is_tried_when_one_does_not_answer(server, gate):
    site = server()
    tried = []

    def connect(address, timeout):
        tried.append(address[0])
        if address[0] == "8.8.8.8":
            raise ConnectionRefusedError(111, "Connection refused")
        return socket.create_connection(("127.0.0.1", site.port), timeout)

    it = gate(
        [Site("http", "a.example", 80)],
        names={"a.example": ["8.8.8.8", PUBLIC]},
        connect=connect,
    )
    assert status(it.ask(get("http://a.example/"))) == 200
    assert tried == ["8.8.8.8", PUBLIC] and it.notes == []


# A plain request is written anew (b7)


def test_the_name_port_and_host_come_from_the_named_site(server, gate):
    site = server()
    it = gate([local(site, host="localhost")])
    it.ask(
        get(
            f"HTTP://LocalHost.:{site.port}/p",
            "Host: evil.example",
            "host: other.example",
            "Proxy-Connection: keep-alive",
            "Connection: keep-alive, X-Mine",
            "X-Mine: 1",
            "Keep-Alive: 5",
            "TE: trailers",
            "Upgrade: h2c",
            "Proxy-Authorization: Basic x",
            "Expect: 100-continue",
            "Trailer: a",
            "Cookie: a=b",
        )
    )
    assert (
        bytes(site.received[0])
        == (
            f"GET /p HTTP/1.1\r\nHost: localhost:{site.port}\r\nCookie: a=b\r\nConnection: close\r\n\r\n"
        ).encode()
    )


@pytest.mark.parametrize(
    ("target", "path"), [("", "/"), ("?q=1", "/?q=1"), ("/", "/"), ("/x#frag", "/x")]
)
def test_the_request_line_has_only_the_path_and_the_query(server, gate, target, path):
    site = server()
    it = gate([local(site)])
    assert status(it.ask(get(f"http://127.0.0.1:{site.port}{target}"))) == 200
    assert bytes(site.received[0]).split(b"\r\n")[0] == f"GET {path} HTTP/1.1".encode()


def test_the_usual_port_is_left_out_of_the_host(server, gate):
    site = server()
    it = gate([Site("http", "a.example", 80)], names={"a.example": [PUBLIC]})
    it.ports[80] = site.port
    it.ask(get("http://a.example:80/"))
    assert b"\r\nHost: a.example\r\n" in bytes(site.received[0])


def test_a_named_ipv6_address_stands_in_brackets(server, gate):
    site = server(family=socket.AF_INET6, host="::1")
    it = gate([local(site, host="::1")])
    assert status(it.ask(get(f"http://[::1]:{site.port}/"))) == 200
    assert f"\r\nHost: [::1]:{site.port}\r\n".encode() in bytes(site.received[0])


def test_a_body_is_passed_on_by_its_length_and_what_follows_never_arrives(server, gate):
    site = server()
    it = gate([local(site)])
    url = f"http://127.0.0.1:{site.port}/send"
    second = get(f"http://127.0.0.1:{site.port}/second")
    reply = it.ask(get(url, "Content-Length: 5", method="POST", body=b"hello" + second))
    assert status(reply) == 200
    assert (
        bytes(site.received[0])
        == (
            f"POST /send HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n"
            "Content-Length: 5\r\nConnection: close\r\n\r\nhello"
        ).encode()
    )
    assert site.connections == 1 and reply.count(b"HTTP/1.1") == 1


def test_a_body_that_comes_in_pieces_arrives_whole(server, gate):
    def take(site, connection, got):
        while not got.endswith(b"\r\n\r\n" + b"x" * 200_000):
            got += connection.recv(65536)
        connection.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")

    site = server(act=take)
    it = gate([local(site)])
    with it.open() as client:
        client.sendall(
            get(
                f"http://127.0.0.1:{site.port}/",
                "Content-Length: 200000",
                method="POST",
            )
            + b"x" * 10
        )
        time.sleep(0.1)
        client.sendall(b"x" * 199_990)
        assert status(read_all(client)) == 204


@pytest.mark.parametrize(
    "headers",
    [
        ["Content-Length: 1", "Content-Length: 1"],
        ["Content-Length: +3"],
        ["Content-Length: -1"],
        ["Content-Length: 1,1"],
        ["Content-Length: "],
        ["Content-Length : 3"],
        ["Transfer-Encoding: chunked"],
        ["transfer-encoding: identity"],
        ["X-A: 1", " folded"],
        ["X-A: 1", "\tfolded"],
        ["no colon"],
        [": empty"],
        ["X A: 1"],
        ["X-A: a\nX-B: b"],
        ["X-A: a\rb"],
        ["X-A: a\0b"],
    ],
)
def test_a_request_that_could_be_read_two_ways_is_refused_and_the_site_gets_nothing(
    server, gate, headers
):
    site = server()
    it = gate([local(site)])
    reply = it.ask(get(f"http://127.0.0.1:{site.port}/", *headers, method="POST"))
    assert status(reply) == 400 and reply.split(b"\r\n\r\n")[1].startswith(
        b"The helper's gate"
    )
    assert site.connections == 0 and it.notes == []


@pytest.mark.parametrize(
    "head",
    [
        b"GET\r\n\r\n",
        b"GET http://127.0.0.1:1/ \r\n\r\n",
        b"GET http://127.0.0.1:1/ x HTTP/1.1\r\n\r\n",
        b"GET /path HTTP/1.1\r\n\r\n",
        b"GET http://127.0.0.1:x/ HTTP/1.1\r\n\r\n",
        b"G(T http://127.0.0.1:1/ HTTP/1.1\r\n\r\n",
        b"GET http://127.0.0.1:1/ FTP/1\r\n\r\n",
        b"CONNECT 127.0.0.1 HTTP/1.1\r\n\r\n",
        b"CONNECT :443 HTTP/1.1\r\n\r\n",
        b"GET http://127.0.0.1:1/\x01 HTTP/1.1\r\n\r\n",
    ],
)
def test_a_request_that_is_no_request_is_refused(gate, head):
    it = gate([Site("http", "127.0.0.1", 1)])
    assert status(it.ask(head)) == 400
    assert it.connected == []


def test_a_head_without_end_is_refused(gate):
    it = gate([Site("http", "127.0.0.1", 1)])
    assert (
        status(it.ask(b"GET http://127.0.0.1:1/ HTTP/1.1\r\nX: " + b"x" * 70_000))
        == 400
    )


def test_a_client_that_goes_without_a_request_gets_nothing(gate):
    it = gate([Site("http", "127.0.0.1", 1)])
    with it.open() as client:
        client.sendall(b"GET ")
        client.shutdown(socket.SHUT_WR)
        assert read_all(client) == b""
    assert it.notes == [] and it.connected == []


# The answer (b8, b8a)


def test_the_first_piece_arrives_before_the_second_is_sent(server, gate):
    go = threading.Event()

    def two(site, connection, got):
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nfirst")
        assert go.wait(5)
        connection.sendall(b"later")

    site = server(act=two)
    it = gate([local(site)])
    with it.open() as client:
        client.sendall(get(f"http://127.0.0.1:{site.port}/"))
        got = b""
        while not got.endswith(b"first"):
            got += client.recv(100) or pytest.fail(f"closed after {got!r}")
        go.set()
        assert read_all(client) == b"later"


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nwhole",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nwho\r\n2;x=y\r\nle\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nwhole\r\n0\r\nX-Sum: 1\r\n\r\n",
        b"HTTP/1.1 204 No Content\r\n\r\n",
        b"HTTP/1.1 304 Not Modified\r\nContent-Length: 9\r\n\r\n",
    ],
)
@pytest.mark.parametrize("step", [1, 1000], ids=["byte by byte", "at once"])
def test_a_whole_answer_ends_while_the_site_holds_the_connection(
    server, gate, reply, step
):
    def hold(site, connection, got):
        connection.recv(65536)
        for at in range(0, len(reply), step):
            connection.sendall(reply[at : at + step])
        time.sleep(10)

    site = server(act=hold)
    it = gate([local(site)])
    started = time.monotonic()
    got = it.ask(get(f"http://127.0.0.1:{site.port}/"))
    head, body = reply.split(b"\r\n\r\n", 1)
    assert got == head + b"\r\nConnection: close\r\n\r\n" + body
    assert time.monotonic() - started < 3


def test_the_answer_to_a_head_request_has_no_body(server, gate):
    def hold(site, connection, got):
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n")
        time.sleep(10)

    site = server(act=hold)
    it = gate([local(site)])
    assert it.ask(get(f"http://127.0.0.1:{site.port}/", method="HEAD")).endswith(
        b"Connection: close\r\n\r\n"
    )


def test_an_answer_without_a_length_ends_when_the_site_closes(server, gate):
    def close(site, connection, got):
        connection.recv(65536)
        connection.sendall(
            b"HTTP/1.0 200 OK\r\nConnection: keep-alive\r\nKeep-Alive: 9\r\n\r\nall of it"
        )
        connection.close()

    site = server(act=close)
    it = gate([local(site)])
    assert (
        it.ask(get(f"http://127.0.0.1:{site.port}/"))
        == b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nall of it"
    )


def test_a_go_on_before_the_answer_is_left_out(server, gate):
    site = server(
        b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nz"
    )
    it = gate([local(site)])
    assert (
        it.ask(get(f"http://127.0.0.1:{site.port}/"))
        == b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nConnection: close\r\n\r\nz"
    )


@pytest.mark.parametrize("reply", [b"", b"nonsense\r\n\r\n", b"HTTP/1.1 2"])
def test_a_site_that_gives_no_answer_is_not_reached(server, gate, reply):
    def end(site, connection, got):
        connection.recv(65536)
        connection.sendall(reply)
        connection.close()

    site = server(act=end)
    it = gate([local(site)])
    assert status(it.ask(get(f"http://127.0.0.1:{site.port}/"))) == 502
    assert it.notes == [("unreached", "127.0.0.1", "no answer")]


# A site that cannot be reached (b8b, b8c)


@pytest.mark.parametrize("method", ["GET", "CONNECT"])
def test_nothing_listening_and_no_such_name(gate, method):
    free = socket.create_server(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    it = gate([Site("http", "127.0.0.1", port), Site("http", "nowhere.example", 80)])
    first = (
        f"GET http://127.0.0.1:{port}/"
        if method == "GET"
        else f"CONNECT 127.0.0.1:{port}"
    )
    second = (
        "GET http://nowhere.example/"
        if method == "GET"
        else "CONNECT nowhere.example:80"
    )
    assert status(it.ask(f"{first} HTTP/1.1\r\n\r\n".encode())) == 502
    assert status(it.ask(f"{second} HTTP/1.1\r\n\r\n".encode())) == 502
    assert it.notes == [
        ("unreached", "127.0.0.1", "nothing answers"),
        ("unreached", "nowhere.example", "no such name"),
    ]


def test_a_connection_that_takes_eleven_seconds_counts_as_not_reached(server, gate):
    site = server()
    now, given = [100.0], []

    def slow(address, timeout):
        given.append(timeout)
        now[0] += 11
        return socket.create_connection(("127.0.0.1", site.port), 1)

    it = gate(
        [Site("http", "a.example", 80)],
        names={"a.example": [PUBLIC, "8.8.8.8"]},
        connect=slow,
        clock=lambda: now[0],
    )
    assert status(it.ask(get("http://a.example/"))) == 502
    assert given == [10]
    assert it.notes == [("unreached", "a.example", "no answer in 10 seconds")]


def test_the_time_for_the_next_address_is_what_is_left(gate):
    now, given = [0.0], []

    def slow(address, timeout):
        given.append(timeout)
        now[0] += 4
        raise TimeoutError("timed out")

    it = gate(
        [Site("http", "a.example", 80)],
        names={"a.example": [PUBLIC, "8.8.8.8", "8.8.4.4", "9.9.9.9"]},
        connect=slow,
        clock=lambda: now[0],
    )
    assert status(it.ask(get("http://a.example/"))) == 502
    assert given == [10, 6, 2]
    assert it.notes == [("unreached", "a.example", "no answer in 10 seconds")]


def test_a_look_up_that_never_ends_counts_against_the_same_time(gate, monkeypatch):
    monkeypatch.setattr(site_gate, "CONNECT_SECONDS", 0.3)
    it = gate(
        [Site("http", "a.example", 80)], names={"a.example": lambda: time.sleep(5)}
    )
    started = time.monotonic()
    assert status(it.ask(get("http://a.example/"))) == 502
    assert time.monotonic() - started < 3
    assert it.notes == [("unreached", "a.example", "no answer in 0.3 seconds")]


def test_when_the_gate_closes_every_connection_ends_with_it(server, gate):
    def run_on(site, connection, got):
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 200 OK\r\n\r\nstart")
        while connection.recv(100):
            pass

    site = server(act=run_on)
    it = gate([local(site)])
    with it.open() as plain, it.open() as tunnel:
        plain.sendall(get(f"http://127.0.0.1:{site.port}/"))
        tunnel.sendall(f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\n".encode())
        assert b"200" in tunnel.recv(100) and b"200" in plain.recv(100)
        it.gate.close()
        assert read_all(plain) in (b"", b"start")
        assert read_all(tunnel) == b""
    deadline = time.monotonic() + 3
    while site.ended < site.connections and time.monotonic() < deadline:
        time.sleep(0.02)
    assert site.ended == site.connections == 2
    with pytest.raises(OSError):
        it.open()


def test_localhost_is_never_looked_up_and_falls_back_to_ipv6(server, gate):
    site = server(family=socket.AF_INET6, host="::1")
    it = gate([local(site, host="localhost")], names={"localhost": ["10.0.0.1"]})
    assert status(it.ask(get(f"http://localhost:{site.port}/"))) == 200
    assert it.looked == [] and it.connected == [
        ("127.0.0.1", site.port),
        ("::1", site.port),
    ]


def test_localhost_takes_ipv4_when_something_answers_there(server, gate):
    site = server()
    it = gate([local(site, host="localhost")], names={"localhost": ["10.0.0.1"]})
    assert status(it.ask(get(f"http://localhost:{site.port}/"))) == 200
    assert it.looked == [] and it.connected == [("127.0.0.1", site.port)]


@pytest.mark.parametrize(
    ("host", "address"), [("127.0.0.1", "127.0.0.1"), ("::1", "::1")]
)
def test_a_numbered_site_of_this_computer_leads_only_to_its_own_address(
    gate, host, address
):
    other = (
        socket.create_server(("::1", 0), family=socket.AF_INET6)
        if host == "127.0.0.1"
        else socket.create_server(("127.0.0.1", 0))
    )
    port = other.getsockname()[1]
    try:
        it = gate([Site("http", host, port)])
        written = f"[{host}]" if ":" in host else host
        assert status(it.ask(get(f"http://{written}:{port}/"))) == 502
        assert it.connected == [(address, port)]
    finally:
        other.close()


# What the gate says of what it doesn't pass on


GATE = "The helper's gate "
REFUSALS = {400: "HTTP/1.1 400 Bad Request", 403: "HTTP/1.1 403 Forbidden", 502: "HTTP/1.1 502 Bad Gateway"}
BEYOND = "got an address whose host can't be told from its port"
PORTLESS = "got an address without its host or port"
NOT_A_PORT = "got an address whose port isn't a number"
UNREAD = "got a request that it can't read"
HEADER = "got a header that can't be read one way only"
CODED = "doesn't pass on a request with Transfer-Encoding"
LENGTH = "got a Content-Length that isn't one number"
HERE = "GET http://127.0.0.1:1/ HTTP/1.1"


def said(reply):
    head, body = reply.split(b"\r\n\r\n", 1)
    first, kind, length, closing = head.decode().split("\r\n")
    assert (kind, closing, length) == ("Content-Type: text/plain", "Connection: close", f"Content-Length: {len(body)}")
    return first, body.decode()


@pytest.mark.parametrize(("head", "status_", "why"), [
    ("CONNECT a.example:1:80 HTTP/1.1", 400, NOT_A_PORT),
    ("CONNECT a.example:x HTTP/1.1", 400, NOT_A_PORT),
    ("GET http://a.example:+80/ HTTP/1.1", 400, NOT_A_PORT),
    ("CONNECT [::1]x HTTP/1.1", 400, BEYOND),
    ("CONNECT [2606:4700::1]]:80 HTTP/1.1", 400, BEYOND),
    ("CONNECT :443 HTTP/1.1", 400, PORTLESS),
    ("CONNECT a.example HTTP/1.1", 400, PORTLESS),
    ("GET /path HTTP/1.1", 400, "takes a request only with the whole address"),
    ("GET  http://127.0.0.1:1/ HTTP/1.1", 400, UNREAD),
    ("G(T http://127.0.0.1:1/ HTTP/1.1", 400, UNREAD),
    ("", 400, UNREAD),
    (f"{HERE}\r\nno colon", 400, HEADER),
    (f"{HERE}\r\nTransfer-Encoding: chunked", 400, CODED),
    (f"{HERE}\r\nContent-Length: 1\r\nContent-Length: 1", 400, LENGTH),
    (f"{HERE}\r\nContent-Length: 3\x0b", 400, LENGTH),
    (f"{HERE}\r\nContent-Length: X3", 400, LENGTH),
    ("GET http://127.0.0.1:1/\x01 HTTP/1.1", 400, "got an address with a character that has no place in one"),
    ("GET http://x.example/ HTTP/1.1", 403, "refused this: x.example is not a site that this call named"),
    (HERE, 502, "could not reach 127.0.0.1: nothing answers"),
])
def test_the_answer_of_the_gate_says_why(gate, head, status_, why):
    def connect(address, timeout):
        raise ConnectionRefusedError

    it = gate([Site("http", "127.0.0.1", 1)], connect=connect)
    assert said(it.ask(f"{head}\r\n\r\n".encode())) == (REFUSALS[status_], f"{GATE}{why}.\n")


@pytest.mark.parametrize(("line", "host"), [
    ("CONNECT Bad_Host.EXAMPLE:443", "bad_host.example"),
    ("GET http://a@b@evil.example/", "evil.example"),
    ("GET http://127.0.0.1:1@evil.example:1/", "evil.example"),
])
def test_the_refused_host_is_noted_as_it_would_be_compared(gate, line, host):
    it = gate([Site("http", "127.0.0.1", 1)])
    assert status(it.ask(f"{line} HTTP/1.1\r\n\r\n".encode())) == 403
    assert it.notes == [("refused", host)] and it.connected == []


def test_a_head_is_taken_up_to_its_limit(gate):
    it = gate([Site("http", "127.0.0.1", 1)])
    for length, answered in ((site_gate.HEAD, False), (site_gate.HEAD + 1, True)):
        with it.open() as client:
            client.sendall(b"GET " + b"x" * (length - 4))
            client.shutdown(socket.SHUT_WR)
            reply = read_all(client)
        assert (reply != b"") is answered
    assert said(reply)[1] == f"{GATE}got a request whose head is too long.\n"


@pytest.mark.parametrize("text", ["http://0x7f000001:8000", "http://a.0X1f", "http://127.1:80", "http://a.b.0x1f"])
def test_a_number_a_browser_would_read_as_an_address_is_no_host(text):
    with pytest.raises(ValueError) as error:
        site_gate.parse_site(text)
    assert str(error.value) == f"{text}: that isn't a host; write a name in ASCII, or an address in its usual form"


@pytest.mark.parametrize(("text", "why"), [
    ("https://a.example://b", "a site has nothing after the name but one /"),
    ("https://[::1]]:80", "that isn't a host; write a name in ASCII, or an address in its usual form"),
    ("https://a.example:1:80", "that isn't a port"),
])
def test_a_wrong_site_says_which_thing_is_wrong(text, why):
    with pytest.raises(ValueError) as error:
        site_gate.parse_site(text)
    assert str(error.value) == f"{text}: {why}"


def test_a_name_with_any_letter_is_a_site():
    assert site_gate.parse_site("HTTPS://X.Example") == Site("https", "x.example", 443)


def test_mixed_sites_are_refused_in_these_words():
    with pytest.raises(ValueError) as error:
        site_gate.parse_sites(["http://localhost:8000", "https://keepbreath.ing"])
    assert str(error.value) == "sites of this computer and sites on the internet never stand in one call"


def test_the_browsers_headers_reach_the_site_and_the_connections_own_do_not(server, gate):
    site = server()
    it = gate([local(site)])
    it.ask(get(f"http://127.0.0.1:{site.port}/", "Referer: http://a.example/x", "Connection: close,X-Mine,X-Other",
               "X-Mine: 1", "X-Other: 2", "X-Kept: a:b"))
    assert bytes(site.received[0]) == (f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\nReferer: http://a.example/x\r\n"
                                       "X-Kept: a:b\r\nConnection: close\r\n\r\n").encode()


@pytest.mark.parametrize(("done", "reason"), [
    ((1, "", " no \n"), "no"), ((0, "[]", ""), "it listed no address"),
])
def test_why_the_interfaces_could_not_be_read_is_said(done, reason):
    with pytest.raises(OSError) as error:
        site_gate.own_networks(lambda command, **_: subprocess.CompletedProcess(command, *done))
    assert str(error.value) == f"couldn't read this computer's network interfaces: {reason}"


# The time a connection has


def clocked(gate, addresses, takes, fails=TimeoutError):
    """A gate whose connections take these many seconds of a clock of the case's own."""
    now, given, waits = [0.0], [], iter(takes)

    def connect(address, timeout):
        given.append(timeout)
        now[0] += next(waits)
        if fails:
            raise fails("timed out")
        return Far([b"HTTP/1.1 204 No Content\r\n\r\n"])

    it = gate([Site("http", "a.example", 80)], names={"a.example": addresses}, connect=connect, clock=lambda: now[0])
    return it, given, it.ask(get("http://a.example/"))


def test_a_connection_that_takes_just_ten_seconds_is_used(gate):
    _, _, reply = clocked(gate, [PUBLIC], [10], fails=None)
    assert status(reply) == 204


def test_half_a_second_that_is_left_is_still_used_and_none_is_not(gate):
    it, given, _ = clocked(gate, [PUBLIC, "8.8.8.8", "8.8.4.4"], [9.5, 0.5])
    assert given == [10, 0.5]
    assert it.notes == [("unreached", "a.example", "no answer in 10 seconds")]


def test_an_address_that_does_not_answer_in_time_is_called_so(gate):
    it, _, _ = clocked(gate, [PUBLIC], [1])
    assert it.notes == [("unreached", "a.example", "no answer in 10 seconds")]


def test_a_connection_made_as_the_gate_closes_carries_nothing(gate):
    far = Far([b"HTTP/1.1 204 No Content\r\n\r\n"])
    made = []

    def connect(address, timeout):
        made[0].gate.close()
        return far

    made.append(gate([Site("http", "a.example", 80)], names={"a.example": [PUBLIC]}, connect=connect))
    try:
        made[0].ask(get("http://a.example/"))
    except OSError:
        pass
    assert far.ended.wait(3) and far.sent == b""


# The answer, as it comes from the site


class Far:
    """A site's side of a connection that hands out these pieces, one at each read. A read
    beyond them is an error unless the site then closes."""

    def __init__(self, pieces, closes=False, refuses=None):
        self.pieces, self.closes, self.refuses = list(pieces), closes, refuses
        self.sent, self.ended = b"", threading.Event()

    def settimeout(self, _):
        pass

    def sendall(self, data):
        if self.refuses:
            raise self.refuses()
        self.sent += data

    def recv(self, _):
        if self.pieces:
            return self.pieces.pop(0)
        assert self.closes, "read on past the answer"
        return b""

    def shutdown(self, _):
        pass

    def close(self):
        self.ended.set()


def answered(gate, far, request=None):
    it = gate([Site("http", "a.example", 80)], names={"a.example": [PUBLIC]}, connect=lambda *_: far)
    return it, it.ask(request or get("http://a.example/"))


OK = b"HTTP/1.1 200 OK\r\n"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n"


@pytest.mark.parametrize("body", [
    b"3\r\nwho\r\n2;x=y\r\nle\r\n0\r\n\r\n",
    b"A\r\n0123456789\r\n0\r\n\r\n",
    b"10\r\n0123456789abcdef\r\n0\r\n\r\n",
    b"7\r\na\r\n\r\nbc\r\n0\r\nX-Sum: 1\r\n\r\n",
    b"1\r\na\r\n0\r\n\n",
])
@pytest.mark.parametrize("step", [1, 7, 1000], ids=["byte by byte", "in sevens", "at once"])
def test_a_chunked_answer_goes_on_whole_and_ends_with_its_last_chunk(gate, body, step):
    pieces = [body[at : at + step] for at in range(0, len(body), step)]
    _, reply = answered(gate, Far([CHUNKED + b"\r\n", *pieces]))
    assert reply == CHUNKED + b"Connection: close\r\n\r\n" + body


def test_a_chunk_size_that_is_no_number_passes_the_rest_on_to_the_end(gate):
    _, reply = answered(gate, Far([CHUNKED + b"\r\n", b"zz\r\n", b"more", b" and more"], closes=True))
    assert reply.endswith(b"\r\n\r\nzz\r\nmore and more")


@pytest.mark.parametrize("pieces", [[b"3"], [b"0\r\n", b"X-Sum"], [b"1" * (site_gate.HEAD + 1), b"1"]],
                         ids=["in a size", "in a trailer", "a line without end"])
def test_a_chunked_answer_that_breaks_off_ends(gate, pieces):
    _, reply = answered(gate, Far([CHUNKED + b"\r\n", *pieces], closes=True))
    assert reply.startswith(CHUNKED)


def test_the_connections_own_headers_of_an_answer_are_left_out(gate):
    head = OK + b"Proxy-Connection: keep-alive\r\nKeep-Alive: t:1\r\nCONNECTION : a:b\r\nLocation: http://a/\r\nContent-Length: 2\r\n"
    _, reply = answered(gate, Far([head + b"\r\nok"]))
    assert reply == OK + b"Location: http://a/\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


@pytest.mark.parametrize("line", [b"HTTP/1.1  200 OK", b"HTTP/2 200 OK", b"HTTP/1.1 abc OK", b"HTTP/1.1", b"ICY 200 OK"])
def test_a_status_line_that_is_none_counts_as_no_answer(gate, line):
    it, reply = answered(gate, Far([line + b"\r\n\r\n"]))
    assert status(reply) == 502 and it.notes == [("unreached", "a.example", "no answer")]


def test_a_head_of_an_answer_without_end_counts_as_no_answer(gate):
    it, reply = answered(gate, Far([OK, b"X" * site_gate.HEAD, b"more"]))
    assert status(reply) == 502 and it.notes == [("unreached", "a.example", "no answer")]


@pytest.mark.parametrize("refuses", [BrokenPipeError, ConnectionResetError])
def test_a_site_that_answers_before_it_has_the_body_is_heard(gate, refuses):
    far = Far([b"HTTP/1.1 413 Too Large\r\nContent-Length: 0\r\n\r\n"], refuses=refuses)
    _, reply = answered(gate, far, get("http://a.example/", "Content-Length: 3", method="POST", body=b"abc"))
    assert status(reply) == 413


def test_a_browser_that_leaves_in_the_middle_of_its_body_ends_the_sites_connection(gate):
    far = Far([])
    it = gate([Site("http", "a.example", 80)], names={"a.example": [PUBLIC]}, connect=lambda *_: far)
    with it.open() as client:
        client.sendall(get("http://a.example/", "Content-Length: 9", method="POST", body=b"abc"))
    assert far.ended.wait(3) and far.sent.endswith(b"\r\n\r\nabc")


def test_a_browser_that_leaves_in_the_middle_of_an_answer_is_no_error(server, gate):
    def pour(site, connection, got):
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        for _ in range(200):
            connection.sendall(b"x" * 65536)

    site = server(act=pour)
    it = gate([local(site)])
    for request in (get(f"http://127.0.0.1:{site.port}/"), f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\nGO".encode()):
        with it.open() as client:
            client.sendall(request)
            client.recv(10)
    deadline = time.monotonic() + 5
    while site.ended < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert site.ended == 2


def test_a_site_that_resets_a_tunnel_is_no_error(server, gate):
    def reset(site, connection, got):
        connection.recv(65536)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        connection.close()

    site = server(act=reset)
    it = gate([local(site, "https")])
    with it.open() as client:
        client.sendall(f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\nGO".encode())
        assert status(read_all(client)) == 200


def test_the_look_up_is_left_behind_when_its_time_is_over(gate, monkeypatch):
    monkeypatch.setattr(site_gate, "CONNECT_SECONDS", 0)
    go = threading.Event()
    it = gate([Site("http", "a.example", 80)], names={"a.example": lambda: go.wait(5) and [PUBLIC]})
    started = time.monotonic()
    assert status(it.ask(get("http://a.example/"))) == 502
    assert time.monotonic() - started < 0.5
    go.set()


def test_what_a_site_sends_after_the_browser_has_ended_its_side_arrives(server, gate):
    def late(site, connection, got):
        while data := connection.recv(100):
            got += data
        connection.sendall(b"late answer")

    site = server(act=late)
    it = gate([local(site, "https")])
    with it.open() as client:
        client.sendall(f"CONNECT 127.0.0.1:{site.port} HTTP/1.1\r\n\r\nall".encode())
        client.shutdown(socket.SHUT_WR)
        assert read_all(client) == b"HTTP/1.1 200 Connection established\r\n\r\nlate answer"
    assert bytes(site.received[0]) == b"all"


def test_a_content_length_too_long_to_be_one_is_refused(server, gate):
    site = server()
    it = gate([local(site)])
    reply = it.ask(get(f"http://127.0.0.1:{site.port}/", "Content-Length: " + "1" * 5000, method="POST"))
    assert said(reply) == (REFUSALS[400], f"{GATE}{LENGTH}.\n")
    assert site.connections == 0
