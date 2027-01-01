"""The browser helper's gate: the only way out of its sandbox, to the named sites alone.

It is a proxy on a Unix socket. It connects to a named site by scheme, host and port, and to
nothing else. A host that wasn't named is refused without a connection and without a look-up
of its name, because a page could send something out in the name itself. A plain request is
written anew, so that only one reading of it reaches the site.
"""

import collections
from contextlib import suppress
from functools import partial
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
import weakref

Site = collections.namedtuple("Site", "scheme host port")

USUAL = {"http": 80, "https": 443}
THIS_COMPUTER = ("localhost", "127.0.0.1", "::1")
# Ports of this computer that no call may name: SSH, DNS, printing, collectors and OpenRig,
# which answers without a password.
CLOSED = (22, 53, 631, 4318, 7433, 8499)
# Where programs get a port at random.
RANDOM = range(32768, 61000)
# A connection to a site is ready within this many seconds, or it counts as not reached.
CONNECT_SECONDS = 10
# The most a request's or an answer's head holds.
HEAD = 65536
PIECE = 65536
NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9-])?(\.[a-z0-9-]+)*")
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
DIGITS = re.compile(r"[0-9]+")
# A body's length: more digits than these are no length, and Python refuses to read thousands.
LENGTH = re.compile(r"[0-9]{1,18}")
# What a browser says about its own connection, and what the gate writes itself.
HOP = {
    "host",
    "connection",
    "proxy-connection",
    "keep-alive",
    "content-length",
    "te",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "expect",
}
NO_ADDRESS = "its address isn't allowed"
NO_NAME = "no such name"
NOTHING = "nothing answers"
NO_ANSWER = "no answer"
# ``host[:port]``: an address in brackets or a name, and what follows its colon.
AUTHORITY = re.compile(r"(\[[^\]]*\]|[^:\[\]]*)(?::(.*))?", re.DOTALL)
# What ends the authority of an address.
AUTHORITY_END = re.compile("[/?#]")
# The one reading of a head's bytes: each byte is its own character.
BYTES = "latin-1"
REASONS = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}
ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"
# Headers of an answer that speak of the gate's connection to the site.
SITE_HOP = {"connection", "keep-alive", "proxy-connection"}
BACKLOG = 64
# On the internet, IPv6 addresses lie here, and these two blocks of it hold IPv4 addresses.
GLOBAL_6 = ipaddress.ip_network("2000::/3")
HIDDEN_4 = (ipaddress.ip_network("2001::/32"), ipaddress.ip_network("2002::/16"))
# How the system is asked for its addresses.
IP_COMMAND = ("ip", "-j", "address")
IP_OPTIONS = {"capture_output": True, "text": True, "timeout": 10}
# No thread of the gate keeps the program from ending.
Thread = partial(threading.Thread, daemon=True)


def read_host(text):
    """A host as it is compared: small letters, no dot at its end, an IPv6 address bare.

    Raises ``ValueError`` for what is no host, and for a number written in a way that a
    browser would read as another address.
    """
    host = text.lower()
    if host.startswith("["):
        return str(ipaddress.IPv6Address(host[1:-1]))
    host = host.removesuffix(".")
    if not NAME.fullmatch(host):
        raise ValueError
    last = host.rpartition(".")[2]
    if DIGITS.fullmatch(last) or last.startswith("0x"):
        ipaddress.IPv4Address(host)
    return host


def address_of(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def parse_site(text):
    """A site as a call names it. Raises ``ValueError`` with the reason."""
    scheme, separator, rest = text.partition("://")
    scheme = scheme.lower()
    if not separator or scheme not in USUAL:
        raise ValueError(f"{text}: a site starts with http:// or https://")
    rest = rest.removesuffix("/")
    if any(mark in rest for mark in "/?#"):
        raise ValueError(f"{text}: a site has nothing after the name but one /")
    if "@" in rest:
        raise ValueError(f"{text}: a site has no name or password in it")
    if "*" in rest:
        raise ValueError(f"{text}: there is no wildcard; name each host")
    parts = AUTHORITY.fullmatch(rest)
    written, port = parts.groups() if parts else (rest, None)
    try:
        if not parts or not written.isascii():
            raise ValueError
        host = read_host(written)
    except ValueError:
        raise ValueError(
            f"{text}: that isn't a host; write a name in ASCII, or an address in its usual form"
        ) from None
    if port is None:
        number = USUAL[scheme]
    elif DIGITS.fullmatch(port) and 0 < int(port) < 65536:
        number = int(port)
    else:
        raise ValueError(f"{text}: that isn't a port")
    address = address_of(host)
    if (
        address is not None
        and host not in THIS_COMPUTER
        and not allowed_address(host, [])
    ):
        raise ValueError(f"{text}: an address in a private network is refused")
    return Site(scheme, host, number)


def parse_sites(texts):
    """The sites of one call. Raises ``ValueError`` with the reason."""
    sites = [parse_site(text) for text in texts]
    local = [site for site in sites if site.host in THIS_COMPUTER]
    if local and len(local) != len(sites):
        raise ValueError(
            "sites of this computer and sites on the internet never stand in one call"
        )
    for site in local:
        if site.port in CLOSED or site.port in RANDOM:
            listed = ", ".join(map(str, CLOSED[:-1]))
            raise ValueError(
                f"port {site.port} of this computer can't be named: {listed}, {CLOSED[-1]} and "
                f"{RANDOM.start} to {RANDOM.stop - 1} are closed, so start a test server on a port below {RANDOM.start}"
            )
    return sites


def allowed_address(text, own):
    """Whether a site on the internet may lead to this address. ``own`` holds the networks
    of this computer's interfaces."""
    address = address_of(text)
    if address is None:
        return False
    # Python calls global some IPv6 addresses that are not, or that hide an IPv4 address.
    usual = address.version == 4 or address in GLOBAL_6
    return (
        address.is_global
        and not address.is_multicast
        and usual
        and not any(address in network for network in (*HIDDEN_4, *own))
    )


def own_networks(run=subprocess.run):
    """The network of each address of this computer. Raises ``OSError`` when it can't be read."""
    try:
        done = run(list(IP_COMMAND), **IP_OPTIONS)
        if done.returncode:
            raise ValueError(done.stderr.strip())
        networks = [
            ipaddress.ip_interface(f"{each['local']}/{each['prefixlen']}").network
            for interface in json.loads(done.stdout)
            for each in interface.get("addr_info", [])
        ]
        # A computer has at least its loopback: nothing read is something gone wrong.
        if not networks:
            raise ValueError("it listed no address")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ) as error:
        raise OSError(
            f"couldn't read this computer's network interfaces: {error}"
        ) from None
    return networks


class Refused(Exception):
    """A request the gate doesn't pass on: the status and what is said."""

    def __init__(self, status, why):
        self.status, self.why = status, why


class Unreached(Exception):
    """A named site that couldn't be reached: why, in a few words."""


def authority_of(text, port):
    """The host and port of ``host[:port]``, with ``port`` when none is written."""
    parts = AUTHORITY.fullmatch(text)
    if not parts:
        raise Refused(400, "got an address whose host can't be told from its port")
    written, number = parts.groups()
    if number is not None:
        if not DIGITS.fullmatch(number):
            raise Refused(400, "got an address whose port isn't a number")
        port = int(number)
    try:
        host = read_host(written)
    except ValueError:
        # Refused as a host that wasn't named, and never looked up.
        host = written.lower()
    if not host or port is None:
        raise Refused(400, "got an address without its host or port")
    return host, port


def read_headers(lines):
    """The headers a plain request is passed on with, and its body's length or None."""
    kept, length, named = [], None, set()
    for line in lines:
        name, separator, value = line.partition(":")
        if (
            not separator
            or not TOKEN.fullmatch(name)
            or any(mark in line for mark in "\r\n\0")
        ):
            raise Refused(400, "got a header that can't be read one way only")
        lowered, value = name.lower(), value.strip(" \t")
        if lowered == "transfer-encoding":
            raise Refused(400, "doesn't pass on a request with Transfer-Encoding")
        if lowered == "content-length":
            if length is not None or not LENGTH.fullmatch(value):
                raise Refused(400, "got a Content-Length that isn't one number")
            length = int(value)
        if lowered == "connection":
            named.update(each.strip().lower() for each in value.split(","))
        kept.append((lowered, line))
    return [line for lowered, line in kept if lowered not in HOP | named], length


def written_host(site):
    host = f"[{site.host}]" if ":" in site.host else site.host
    return host if site.port == USUAL[site.scheme] else f"{host}:{site.port}"


class TooLong(ValueError):
    """A head that goes on past HEAD."""


def read_head(connection, got):
    """Read into ``got`` up to the end of a head. Returns where the body starts, or None when
    the connection ended first."""
    while b"\r\n\r\n" not in got:
        if len(got) > HEAD:
            raise TooLong
        data = connection.recv(PIECE)
        if not data:
            return None
        got += data
    return got.index(b"\r\n\r\n") + 4


def shut(connection, how=socket.SHUT_RDWR):
    """End a connection's direction, or both, if the other side hasn't already."""
    with suppress(OSError):
        connection.shutdown(how)


class Gate:
    """``note(kind, host, why)`` is told each refused host and each site not reached, and
    nothing else: no address, header or body."""

    def __init__(self, path, sites, own, note, resolve=None, connect=None, clock=None):
        self.path, self.sites, self.own, self.note = path, sites, own, note
        self.resolve = resolve or socket.getaddrinfo
        self.connect = connect or socket.create_connection
        self.clock = clock or time.monotonic
        # The connections that a thread holds: closing the gate ends them.
        self.lock, self.open, self.closed = threading.Lock(), weakref.WeakSet(), False

    def start(self):
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(BACKLOG)
        Thread(target=self.accept).start()

    def close(self):
        """Stop listening, and end every connection."""
        with self.lock:
            self.closed = True
            held = list(self.open)
        # shutdown wakes a thread that waits on the socket; close alone doesn't.
        for each in [self.listener, *held]:
            shut(each)
        self.listener.close()
        with suppress(FileNotFoundError):
            os.unlink(self.path)

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            Thread(target=self.serve, args=(client,)).start()

    def hold(self, connection):
        with self.lock:
            if self.closed:
                connection.close()
                raise OSError
            self.open.add(connection)
        return connection

    def serve(self, client):
        with suppress(OSError):
            self.hold(client)
            try:
                self.request(client)
            except Refused as refusal:
                text = f"The helper's gate {refusal.why}.\n".encode()
                head = (
                    f"HTTP/1.1 {refusal.status} {REASONS[refusal.status]}\r\nContent-Type: text/plain\r\n"
                    f"Content-Length: {len(text)}\r\nConnection: close\r\n\r\n"
                )
                client.sendall(head.encode() + text)
            finally:
                client.close()

    def request(self, client):
        got = bytearray()
        try:
            start = read_head(client, got)
        except TooLong:
            raise Refused(400, "got a request whose head is too long") from None
        if start is None:
            return
        first, *lines = str(got[: start - 4], BYTES).split("\r\n")
        words = first.split(" ")
        if (
            len(words) != 3
            or not TOKEN.fullmatch(words[0])
            or not words[2].startswith("HTTP/1.")
        ):
            raise Refused(400, "got a request that it can't read")
        method, target = words[0], words[1]
        if method == "CONNECT":
            host, port = authority_of(target, None)
            site = self.named(host, port, USUAL)
            self.tunnel(client, self.reach(site), bytes(got[start:]))
            return
        scheme, separator, rest = target.partition("://")
        if not separator:
            raise Refused(400, "takes a request only with the whole address")
        authority = AUTHORITY_END.split(rest)[0]
        path = rest[len(authority) :].partition("#")[0]
        if not path.startswith("/"):
            path = f"/{path}"
        if "@" in authority:
            self.refuse(authority_of(authority.rpartition("@")[2], USUAL["http"])[0])
        host, port = authority_of(authority, USUAL["http"])
        if scheme.lower() != "http":
            self.refuse(host)
        site = self.named(host, port, ("http",))
        # Only now: a host that isn't named is noted as refused, whatever follows it.
        if not path.isascii() or not path.isprintable():
            raise Refused(400, "got an address with a character that has no place in one")
        headers, length = read_headers(lines)
        head = [f"{method} {path} HTTP/1.1", f"Host: {written_host(site)}", *headers]
        if length is not None:
            head.append(f"Content-Length: {length}")
        head = "\r\n".join([*head, "Connection: close", "", ""]).encode(BYTES)
        far = self.reach(site)
        try:
            self.exchange(
                client, far, head, bytes(got[start:]), length or 0, method, site
            )
        finally:
            far.close()

    def refuse(self, host):
        self.note("refused", host)
        raise Refused(403, f"refused this: {host} is not a site that this call named")

    def named(self, host, port, schemes):
        for site in self.sites:
            if site.host == host and site.port == port and site.scheme in schemes:
                return site
        self.refuse(host)

    def unreached(self, site, why):
        self.note("unreached", site.host, why)
        raise Refused(502, f"could not reach {site.host}: {why}")

    def reach(self, site):
        """A connection to a named site, ready within CONNECT_SECONDS."""
        seconds = CONNECT_SECONDS
        deadline = self.clock() + seconds
        late = f"no answer in {seconds} seconds"
        try:
            addresses = self.addresses(site, deadline, late)
            why = NOTHING
            for address in addresses:
                left = deadline - self.clock()
                if left <= 0:
                    raise Unreached(late)
                try:
                    far = self.connect((address, site.port), left)
                except TimeoutError:
                    why = late
                    continue
                except OSError:
                    continue
                if self.clock() > deadline:
                    far.close()
                    raise Unreached(late)
                far.settimeout(None)
                return self.hold(far)
            raise Unreached(why)
        except Unreached as error:
            self.unreached(site, str(error))

    def addresses(self, site, deadline, late):
        """Where a named site may lead. A site on the internet is looked up once, here, and
        each of its addresses has to be allowed."""
        if site.host == "localhost":
            return ["127.0.0.1", "::1"]
        if site.host in THIS_COMPUTER:
            return [site.host]
        if address_of(site.host) is not None:
            found = [site.host]
        else:
            found = self.look_up(site, deadline, late)
        if not all(allowed_address(address, self.own) for address in found):
            raise Unreached(NO_ADDRESS)
        return found

    def look_up(self, site, deadline, late):
        """The system's look-up takes no limit, so it runs beside the clock."""
        result = []

        def ask():
            try:
                result.append(self.resolve(site.host, None))
            except (OSError, UnicodeError):
                result.append(None)

        thread = Thread(target=ask)
        thread.start()
        thread.join(deadline - self.clock())
        if not result:
            raise Unreached(late)
        if not result[0]:
            raise Unreached(NO_NAME)
        return list(dict.fromkeys(entry[4][0] for entry in result[0]))

    def tunnel(self, client, far, early):
        """Pass bytes both ways until both have ended."""
        try:
            client.sendall(ESTABLISHED)
            if early:
                far.sendall(early)

            def back():
                pump(far, client)
                # The site is done: the browser's side ends too.
                shut(client)

            thread = Thread(target=back)
            thread.start()
            pump(client, far)
            shut(far, socket.SHUT_WR)
            thread.join()
        finally:
            far.close()

    def exchange(self, client, far, head, body, length, method, site):
        """Send one request, and pass the answer on piece by piece."""
        got = bytearray()
        try:
            # A site may answer and close before it has the whole body.
            with suppress(ConnectionError):
                body = body[:length]
                far.sendall(head + body)
                left = length - len(body)
                while left:
                    data = client.recv(min(left, PIECE))
                    if not data:
                        return
                    far.sendall(data)
                    left -= len(data)
            while True:
                start = read_head(far, got)
                if start is None:
                    raise ValueError
                first, *lines = str(got[: start - 4], BYTES).split("\r\n")
                version, status = first.split(" ")[:2]
                if not version.startswith("HTTP/1.") or not DIGITS.fullmatch(status):
                    raise ValueError
                del got[:start]
                # 100 Continue and its like come before the answer.
                if not status.startswith("1"):
                    break
        except (OSError, ValueError):
            self.unreached(site, NO_ANSWER)
        headers = collections.defaultdict(str)
        kept = [first]
        for line in lines:
            name, _, value = line.partition(":")
            name = name.strip().lower()
            headers[name] = value.strip()
            if name not in SITE_HOP:
                kept.append(line)
        client.sendall("\r\n".join([*kept, "Connection: close", "", ""]).encode(BYTES))
        if method == "HEAD" or status in ("204", "304"):
            return
        stream = Stream(client, far, got)
        if "chunked" in headers["transfer-encoding"].lower():
            stream.chunks()
        elif DIGITS.fullmatch(headers["content-length"]):
            stream.count(int(headers["content-length"]))
        else:
            stream.rest()


def pump(source, sink):
    with suppress(OSError):
        while data := source.recv(PIECE):
            sink.sendall(data)


class Stream:
    """An answer's body on its way: each piece goes on as it comes."""

    def __init__(self, client, far, got):
        self.client, self.far, self.got = client, far, got

    def more(self):
        if not self.got:
            self.got += self.far.recv(PIECE)
        return bool(self.got)

    def send(self, size):
        self.client.sendall(bytes(self.got[:size]))
        del self.got[:size]

    def count(self, left):
        while left and self.more():
            size = min(left, len(self.got))
            self.send(size)
            left -= size

    def rest(self):
        self.count(math.inf)

    def line(self):
        """The next line, sent on. None when the site closed in it."""
        while (end := self.got.find(b"\n")) < 0:
            data = self.far.recv(PIECE)
            if not data or len(self.got) > HEAD:
                return None
            self.got += data
        line = bytes(self.got[: end + 1])
        self.send(end + 1)
        return line

    def chunks(self):
        while (line := self.line()) is not None:
            try:
                size = int(line.split(b";")[0].strip(), 16)
            except ValueError:
                return self.rest()
            if size == 0:
                # The trailers, up to the empty line.
                while self.line() not in (None, b"\r\n", b"\n"):
                    pass
                return
            # The chunk and the line end after it.
            self.count(size + 2)
