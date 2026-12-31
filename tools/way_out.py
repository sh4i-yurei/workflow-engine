"""The one way out of a worker's own network: a proxy that reads every request.

It listens on a Unix socket. It takes a ``CONNECT`` to port 443 of a host in its table, ends
the encryption with a certificate of its own, and passes on only the requests the table
names, over a connection of its own whose certificate it checks. It keeps nothing of what
passes through: no log, no header, no body.
"""

from contextlib import contextmanager, suppress
import errno
import http.client
import os
import re
import select
import socket
import ssl
import subprocess
import threading
import time

# The longest a connection to a host may take to be ready.
OPEN_SECONDS = 10
# The longest openssl may take over the certificate.
CERTIFICATE_SECONDS = 30
# How long a refused caller is still read from, so that the refusal reaches it.
LINGER_SECONDS = 2
BODY_BYTES = 32 * 1024 * 1024
LINE_BYTES = 64 * 1024
HEADERS = 100
# The request headers that are passed on; any other is left out.
PASSED = frozenset(
    (
        "accept",
        "accept-encoding",
        "accept-language",
        "authorization",
        "content-type",
        "user-agent",
    )
)
PREFIXES = ("x-msh-", "x-stainless-")
# The headers of an answer that belong to one connection, or that are written here.
HOP = frozenset(
    (
        "connection",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    )
)
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")


class Refused(Exception):
    """A request that isn't passed on, with the status that says so."""

    def __init__(self, status=400, target=None):
        self.status, self.target = status, target


class Sockets:
    """Sockets and groups of them that are shut together.

    It holds a second handle on each socket, so that shutting it wakes whoever reads,
    writes or connects, whatever has happened to the first handle since.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.held = []
        self.shut_down = False
        # Set when what the group is waited for is over, one way or the other.
        self.over = threading.Event()

    def add(self, item, start=None):
        """Take a socket or group in. ``start`` is what would open the socket: it is run
        in the same step, so that a shut either comes first, and nothing is opened, or
        comes after, and stops what was."""
        with self.lock:
            if self.shut_down:
                item.close()
                raise ConnectionAbortedError("the way out is closing this")
            if isinstance(item, socket.socket):
                item = socket.socket(fileno=os.dup(item.fileno()))
            self.held.append(item)
            if start:
                start()

    def shut(self):
        with self.lock:
            self.shut_down = True
            held, self.held = self.held, []
        for item in held:
            if isinstance(item, Sockets):
                item.shut()
                continue
            with suppress(OSError):
                item.shutdown(socket.SHUT_RDWR)
            item.close()
        self.over.set()


@contextmanager
def closing(sockets):
    try:
        yield
    finally:
        sockets.shut()


class Incoming:
    """What the caller sends, read without losing what follows."""

    def __init__(self, connection):
        self.connection = connection
        self.waiting = bytearray()

    def more(self):
        data = self.connection.recv(65536)
        self.waiting += data
        return bool(data)

    def line(self):
        """The next line without its CR LF, or None when the caller is done."""
        while b"\n" not in self.waiting and len(self.waiting) <= LINE_BYTES:
            if not self.more():
                if self.waiting:
                    raise Refused()
                return None
        line, found, rest = self.waiting.partition(b"\n")
        if not found or len(line) > LINE_BYTES or line.find(b"\r") != len(line) - 1:
            raise Refused()
        self.waiting = rest
        return bytes(line[:-1])

    def read(self, count):
        while len(self.waiting) < count:
            if not self.more():
                raise ConnectionResetError("the body was cut off")
        data = bytes(self.waiting[:count])
        del self.waiting[:count]
        return data

    def head(self):
        """(method, target, headers) of the next request, or None."""
        first = self.line()
        if first is None:
            return None
        parts = first.split(b" ")
        if (
            len(parts) != 3
            or parts[2] != b"HTTP/1.1"
            or not TOKEN.fullmatch(parts[0])
            or not parts[1]
        ):
            raise Refused()
        method, target = parts[0].decode(), parts[1].decode("latin-1")
        headers = []
        while line := self.line():
            name, colon, value = line.partition(b":")
            value = value.strip(b" \t")
            # A folded line starts with a blank, so its name is no token.
            if (
                not colon
                or not TOKEN.fullmatch(name)
                or CONTROL.search(value)
                or len(headers) >= HEADERS
            ):
                raise Refused()
            headers.append((name.decode(), value.decode("latin-1")))
        if line is None:
            raise Refused()
        return method, target, headers


def connected(connection, started):
    """Wait for a connection that was started without blocking."""
    if started == errno.EINPROGRESS:
        # A shut of the socket ends this wait too.
        waiting = select.poll()
        waiting.register(connection, select.POLLOUT)
        waiting.poll()
        started = connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if started:
        raise OSError(started, os.strerror(started))
    connection.setblocking(True)


def connect_tcp(host, register):
    """A plain connection to port 443 of the host. Each socket is registered in the step
    that starts it connecting, so that it can be shut from then on."""
    error = OSError(f"{host} has no address")
    for family, kind, protocol, _, address in socket.getaddrinfo(
        host, 443, type=socket.SOCK_STREAM
    ):
        connection = socket.socket(family, kind, protocol)
        connection.setblocking(False)
        started = []
        register(connection, lambda: started.append(connection.connect_ex(address)))
        try:
            connected(connection, started[0])
            return connection
        except OSError as failed:
            connection.close()
            error = failed
    raise error


def shown(name):
    """A name the caller chose, as it may be repeated: no query, printable ASCII, short."""
    name = name.partition("?")[0]
    return "".join(c if " " <= c <= "~" else "?" for c in name)[:80]


def status_head(status, reason, headers):
    lines = [
        f"HTTP/1.1 {status} {reason}",
        *(f"{name}: {value}" for name, value in headers),
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def refuse(connection, status):
    """Say no and close, reading what the caller still sends so that the answer arrives."""
    connection.sendall(
        status_head(status, "Refused", [("Content-Length", 0), ("Connection", "close")])
    )
    socket.socket.shutdown(connection, socket.SHUT_WR)
    deadline = time.monotonic() + LINGER_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        connection.settimeout(left)
        if not connection.recv(65536):
            break


class WayOut:
    """The way out, open for as long as the ``with`` block.

    ``allowed`` maps each host to the (method, path) pairs it may be asked for, and
    ``connect`` makes the TCP connection to one. A refusal of a name in ``quiet`` is not
    noted as trouble.

    Afterwards it says what it saw: ``trouble``, the last thing that went wrong;
    ``connected``; ``refused_certificate``; and ``answered``, the requests that got a 200.
    """

    def __init__(
        self,
        path,
        certificate,
        key,
        allowed,
        connect=connect_tcp,
        quiet=(),
    ):
        self.path, self.certificate, self.key = path, certificate, key
        self.allowed, self.connect, self.quiet = allowed, connect, quiet

        self.trouble, self.connected, self.refused_certificate = None, False, False
        self.answered = set()
        self.sockets = Sockets()
        self.threads = []

    # Opening and leaving

    def make_certificate(self):
        names = ",".join(f"DNS:{host}" for host in self.allowed)
        # Settings of its own, so that none of the machine's add anything.
        settings = self.key.with_suffix(".cnf")
        settings.write_text(
            "[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = shown\n"
            "[name]\nCN = ask way out\n"
            # It signs nothing: it is only what this one server shows.
            "[shown]\nbasicConstraints = critical,CA:FALSE\n"
            f"subjectAltName = {names}\n"
        )
        command = [
            "openssl", "req", "-x509", "-config", str(settings), "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
            "-keyout", str(self.key), "-out", str(self.certificate),
        ]  # fmt: skip
        try:
            # openssl itself makes the key readable by its owner alone.
            subprocess.run(
                command, check=True, capture_output=True, timeout=CERTIFICATE_SECONDS
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise OSError(
                f"its certificate can't be made: {type(error).__name__}"
            ) from None
        finally:
            settings.unlink()

    def __enter__(self):
        self.make_certificate()
        self.inward = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.inward.minimum_version = ssl.TLSVersion.TLSv1_2
        self.inward.load_cert_chain(self.certificate, self.key)
        self.inward.set_alpn_protocols(["http/1.1"])
        self.outward = ssl.create_default_context()
        self.outward.minimum_version = ssl.TLSVersion.TLSv1_2
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.path))
        self.listener.listen()
        self.accepting = threading.Thread(target=self.serve, daemon=True)
        self.accepting.start()
        return self

    def __exit__(self, *_):
        # Ending the accept comes first: no connection can start after it.
        self.listener.shutdown(socket.SHUT_RDWR)
        self.accepting.join()
        self.listener.close()
        self.sockets.shut()
        # Each of them waits only on a socket or a group that is now shut.
        for thread in self.threads:
            thread.join()
        # The worker could write beside these: what it left goes with the run's folder.
        for path in (self.path, self.certificate, self.key):
            with suppress(OSError):
                path.unlink()

    def serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.connected = True
            group = Sockets()
            self.sockets.add(group)
            group.add(connection)
            thread = threading.Thread(
                target=self.handle, args=(connection, group), daemon=True
            )
            self.threads.append(thread)
            thread.start()

    def note(self, trouble):
        self.trouble = trouble

    # One connection

    def handle(self, connection, group):
        # Nothing is printed about a failure: its text could repeat what passed through.
        with connection, suppress(Exception):
            try:
                self.converse(connection, group)
            finally:
                group.shut()

    def converse(self, connection, group):
        incoming = Incoming(connection)
        try:
            head = incoming.head()
        except Refused:
            return refuse(connection, 403)
        if head is None:
            return None
        method, target, _ = head
        host = {f"{each}:443": each for each in self.allowed}.get(target)
        if method != "CONNECT" or host is None:
            if shown(target) not in self.quiet:
                self.note(f"refused {shown(target)}")
            return refuse(connection, 403)
        # A caller waits for the 200 before it starts TLS; what came early isn't TLS.
        if incoming.waiting:
            return None
        connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        try:
            inside = self.inward.wrap_socket(connection, server_side=True)
        except ssl.SSLError:
            if not self.sockets.shut_down:
                self.refused_certificate = True
            return None
        with inside:
            self.requests(inside, host, group)

    def requests(self, inside, host, group):
        """Each request of one connection, checked and passed on in turn."""
        incoming = Incoming(inside)
        while True:
            try:
                request = self.checked(incoming, host)
            except Refused as refusal:
                named = refusal.target
                if named is None:
                    self.note(f"refused a request to {host} that can't be read")
                elif shown(named) not in self.quiet:
                    # A path is shown after its host; anything else stands by itself.
                    whole = host + named if named.startswith("/") else named
                    self.note(f"refused {shown(whole)}")
                return refuse(inside, refusal.status)
            if request is None or not self.pass_on(inside, host, group, *request):
                return None

    def checked(self, incoming, host):
        """(method, target, headers, body) of the next request, if the table allows it."""
        head = incoming.head()
        if head is None:
            return None
        method, target, headers = head
        named = {}
        for name, value in headers:
            named.setdefault(name.lower(), []).append(value)
        if named.get("host") != [host] or (method, target) not in self.allowed[host]:
            raise Refused(403, target)
        if "transfer-encoding" in named:
            raise Refused(411, target)
        lengths = named.get("content-length", ["0"])
        if len(lengths) != 1 or not re.fullmatch("[0-9]+", lengths[0]):
            raise Refused(400, target)
        if len(lengths[0]) > 10 or int(lengths[0]) > BODY_BYTES:
            raise Refused(413, target)
        kept = [
            (name, value)
            for name, value in headers
            if name.lower() in PASSED or name.lower().startswith(PREFIXES)
        ]
        if method == "POST" or "content-length" in named:
            kept.append(("Content-Length", str(int(lengths[0]))))
        return method, target, kept, incoming.read(int(lengths[0]))

    # The other side

    def ready(self, host, group):
        """A connection to the host with its certificate checked, within the time to open,
        and the group that shuts it."""
        opening = Sockets()
        group.add(opening)
        # What stands if the way out is left before the thread has anything to say.
        outcome: list = [ConnectionAbortedError()]

        def open_():
            try:
                plain = self.connect(host, opening.add)
                outcome[0] = self.outward.wrap_socket(
                    plain,
                    server_hostname=host,
                    # A connection that ends without saying so was cut off.
                    suppress_ragged_eofs=False,
                )
            except Exception as error:
                outcome[0] = error
            finally:
                opening.over.set()

        # A thread of its own, because a name lookup can't be stopped.
        threading.Thread(target=open_, daemon=True).start()
        if not opening.over.wait(OPEN_SECONDS):
            opening.shut()
            raise TimeoutError
        if isinstance(outcome[0], Exception):
            opening.shut()
            raise outcome[0]
        return outcome[0], opening

    def pass_on(self, inside, host, group, method, target, headers, body):
        """Send one request and its answer on. Returns whether the connection goes on."""
        try:
            outside, opening = self.ready(host, group)
        except Exception as error:
            self.note(f"couldn't reach {host} ({type(error).__name__})")
            return refuse(inside, 502)
        with outside, closing(opening):
            client = http.client.HTTPConnection(host)
            client.sock, client.auto_open = outside, 0
            try:
                client.putrequest(
                    method, target, skip_host=True, skip_accept_encoding=True
                )
                for name, value in [("Host", host), *headers]:
                    client.putheader(name, value)
                client.endheaders(body)
                got = client.getresponse()
            except (OSError, ValueError, http.client.HTTPException) as error:
                self.note(f"{host} gave no answer ({type(error).__name__})")
                return refuse(inside, 502)
            with got:
                if got.status == 200:
                    self.answered.add((host, target))
                else:
                    self.note(f"{host} answered {got.status} to {target}")
                return self.relay(inside, host, got)

    def relay(self, inside, host, got):
        """An answer, piece by piece as it arrives. One that is cut off gets no proper end."""
        headers = [
            (name, " ".join(value.splitlines()))
            for name, value in got.headers.items()
            if name.lower() not in HOP
        ]
        empty = got.status in (204, 304)
        chunked = not empty and got.length is None
        if chunked:
            headers.append(("Transfer-Encoding", "chunked"))
        elif not empty:
            headers.append(("Content-Length", str(got.length)))
        inside.sendall(status_head(got.status, got.reason, headers))
        while True:
            try:
                data = got.read1(65536)
            except (OSError, http.client.HTTPException):
                data = None
            if data is None or (not data and got.length):
                self.note(f"{host} cut its answer off")
                return False
            if not data:
                break
            inside.sendall(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
        if chunked:
            inside.sendall(b"0\r\n\r\n")
        return True
