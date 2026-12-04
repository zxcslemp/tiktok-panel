import asyncio
import base64
import re
import ssl
from urllib.parse import urlsplit


HEADER_LIMIT = 65536
BUFFER = 65536
MAX_CLIENTS = 100
CONNECT_TIMEOUT = 15
IDLE_TIMEOUT = 180
HEADER_NAME = re.compile(rb"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+")
HOP_HEADERS = {b"connection", b"keep-alive", b"proxy-connection", b"proxy-authenticate", b"proxy-authorization"}
IO_ERRORS = (OSError, ValueError, IndexError, asyncio.IncompleteReadError, asyncio.LimitOverrunError)


def forward_request(head, authorization):
    line, *headers = head[:-4].split(b"\r\n")
    method, target, version = line.decode("ascii").split(" ")
    if not HEADER_NAME.fullmatch(method.encode("ascii")) or version not in {"HTTP/1.0", "HTTP/1.1"}:
        raise ValueError("unrecognized request")
    if any(ord(char) < 33 or ord(char) > 126 for char in target):
        raise ValueError("invalid request target")
    tunnel = method == "CONNECT"
    address = urlsplit(f"//{target}" if tunnel else target)
    if not address.hostname or address.username is not None or address.fragment:
        raise ValueError("invalid destination")
    if tunnel and (not address.port or address.path or address.query):
        raise ValueError("CONNECT requires host and port")
    if not tunnel and address.scheme != "http":
        raise ValueError("HTTP proxy requires an absolute HTTP URL")

    fields = {}
    for header in headers:
        name, separator, value = header.partition(b":")
        if not separator or not HEADER_NAME.fullmatch(name) or re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", value):
            raise ValueError("invalid header")
        fields.setdefault(name.lower(), []).append(value.strip())
    lengths = fields.get(b"content-length", [])
    if len(lengths) > 1 or (lengths and not re.fullmatch(rb"[0-9]{1,10}", lengths[0])):
        raise ValueError("invalid body length")
    length = int(lengths[0]) if lengths else 0
    if b"transfer-encoding" in fields or b"expect" in fields or (tunnel and length):
        raise ValueError("unsupported request body")

    upstream = [
        f"{method} {target} HTTP/1.1".encode("ascii"),
        b"Host: " + address.netloc.encode("ascii"),
        b"Proxy-Authorization: " + authorization,
    ]
    if not tunnel:
        nominated = {
            entry.strip().lower()
            for value in fields.get(b"connection", [])
            for entry in value.split(b",")
        }
        ignore = HOP_HEADERS | nominated | {b"host", b"content-length", b"te", b"trailer", b"upgrade"}
        upstream.extend(
            name + b": " + value
            for name, values in fields.items() if name not in ignore
            for value in values
        )
        if lengths:
            upstream.append(b"Content-Length: " + lengths[0])
        upstream.append(b"Connection: close")
    return b"\r\n".join(upstream) + b"\r\n\r\n", tunnel, length


async def read_head(reader):
    return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)


async def transfer(reader, writer, remaining=None, half_close=False):
    while remaining is None or remaining > 0:
        count = BUFFER if remaining is None else min(BUFFER, remaining)
        chunk = await asyncio.wait_for(reader.read(count), IDLE_TIMEOUT)
        if not chunk:
            if remaining:
                raise OSError("incomplete body")
            if half_close and writer.can_write_eof():
                writer.write_eof()
            return
        writer.write(chunk)
        await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
        if remaining is not None:
            remaining -= len(chunk)


async def tunnel_streams(reader, writer, upstream_reader, upstream_writer):
    tasks = (
        asyncio.create_task(transfer(reader, upstream_writer, half_close=True)),
        asyncio.create_task(transfer(upstream_reader, writer, half_close=True)),
    )
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ProxyRelay:
    """Local browser adapter for one authenticated HTTP or HTTPS proxy."""

    def __init__(self, proxy):
        upstream = urlsplit(proxy["server"])
        if upstream.scheme not in {"http", "https"} or not upstream.hostname or not upstream.port:
            raise ValueError("expected an HTTP(S) proxy with a host and port")
        self._host = upstream.hostname
        self._port = upstream.port
        self._ssl = ssl.create_default_context() if upstream.scheme == "https" else None
        credential = f"{proxy['username']}:{proxy.get('password', '')}".encode()
        self._authorization = b"Basic " + base64.b64encode(credential)
        self._listener = None
        self._clients = {}
        self.server = None

    async def start(self):
        if self._listener is None:
            self._listener = await asyncio.start_server(
                self._accept, host="127.0.0.1", port=0, limit=HEADER_LIMIT
            )
            port = self._listener.sockets[0].getsockname()[1]
            self.server = f"http://127.0.0.1:{port}"

    def _accept(self, reader, writer):
        if len(self._clients) >= MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def close(self):
        listener = self._listener
        if listener is not None:
            listener.close()
            self._listener = None
            self.server = None
        clients = tuple(self._clients.items())
        for task, writer in clients:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for task, _ in clients), return_exceptions=True)
        if listener is not None:
            await listener.wait_closed()

    async def _serve(self, reader, writer):
        upstream_writer = None
        response_started = False
        error = b"400 Bad Request"
        try:
            request, tunnel, length = forward_request(await read_head(reader), self._authorization)
            error = b"502 Bad Gateway"
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port, ssl=self._ssl, limit=HEADER_LIMIT),
                CONNECT_TIMEOUT,
            )
            upstream_writer.write(request)
            await asyncio.wait_for(upstream_writer.drain(), CONNECT_TIMEOUT)
            if length:
                await transfer(reader, upstream_writer, remaining=length)
            for _ in range(5):
                response = await read_head(upstream_reader)
                status = int(response.split(b" ", 2)[1])
                if status >= 200:
                    break
            else:
                raise ValueError("no final proxy response")
            if status == 407 or (tunnel and not 200 <= status < 300):
                raise ValueError("upstream refused proxy request")
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                response_started = True
                await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)
                await tunnel_streams(reader, writer, upstream_reader, upstream_writer)
            else:
                writer.write(response)
                response_started = True
                await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)
                await transfer(upstream_reader, writer)
        except IO_ERRORS:
            if not response_started and not writer.is_closing():
                writer.write(b"HTTP/1.1 " + error + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        finally:
            writer.close()
            if upstream_writer is not None:
                upstream_writer.close()


class SocksRelay(ProxyRelay):
    """Expose an authenticated upstream SOCKS5 proxy to a local browser."""

    def __init__(self, proxy):
        upstream = urlsplit(proxy["server"])
        self._host, self._port = upstream.hostname, upstream.port
        self._username = proxy["username"].encode()
        self._password = proxy.get("password", "").encode()
        self._listener = None
        self._clients = {}
        self.server = None

    async def start(self):
        await super().start()
        self.server = self.server.replace("http://", "socks5://", 1)

    @staticmethod
    async def read(reader, size):
        return await asyncio.wait_for(reader.readexactly(size), CONNECT_TIMEOUT)

    async def address(self, reader, kind):
        if kind == 3:
            length = await self.read(reader, 1)
            return length + await self.read(reader, length[0] + 2)
        if kind in (1, 4):
            return await self.read(reader, 6 if kind == 1 else 18)
        raise ValueError("invalid SOCKS5 address type")

    async def _serve(self, reader, writer):
        upstream_writer = None
        try:
            version, count = await self.read(reader, 2)
            if version != 5 or 0 not in await self.read(reader, count):
                writer.write(b"\x05\xff")
                return
            writer.write(b"\x05\x00")
            await writer.drain()
            request = await self.read(reader, 4)
            if request[:3] != b"\x05\x01\x00":
                raise ValueError("expected SOCKS5 CONNECT")
            request += await self.address(reader, request[3])
            upstream, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), CONNECT_TIMEOUT
            )
            upstream_writer.write(b"\x05\x01\x02")
            await upstream_writer.drain()
            if await self.read(upstream, 2) != b"\x05\x02":
                raise ValueError("upstream did not select password authentication")
            upstream_writer.write(
                b"\x01" + bytes([len(self._username)]) + self._username
                + bytes([len(self._password)]) + self._password
            )
            await upstream_writer.drain()
            if await self.read(upstream, 2) != b"\x01\x00":
                raise ValueError("upstream rejected credentials")
            upstream_writer.write(request)
            await upstream_writer.drain()
            reply = await self.read(upstream, 4)
            writer.write(reply + await self.address(upstream, reply[3]))
            await writer.drain()
            if reply[:3] == b"\x05\x00\x00":
                await tunnel_streams(reader, writer, upstream, upstream_writer)
        except IO_ERRORS:
            pass
        finally:
            writer.close()
            if upstream_writer is not None:
                upstream_writer.close()
