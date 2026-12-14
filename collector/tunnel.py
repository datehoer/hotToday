"""One HTTPS request through the server's HTTP proxy, pinned to a vetted IP.

Both clients CONNECT by hostname. Give them a single-use loopback endpoint
that sends only the validated numeric address to subpool. TLS and certificate
verification remain end-to-end, using the publisher's original hostname.
"""

import asyncio
import base64
from contextlib import asynccontextmanager
from urllib.parse import unquote

from . import network


class ProxyError(Exception):
    pass


async def _pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def _relay(reader, writer, upstream, remote):
    tasks = [asyncio.create_task(_pipe(reader, remote)), asyncio.create_task(_pipe(upstream, writer))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _connect_request(ip, proxy):
    target = f"[{ip}]:443" if ":" in ip else f"{ip}:443"
    lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
    if proxy.username is not None:
        pair = unquote(proxy.username) + ":" + unquote(proxy.password or "")
        lines.append("Proxy-Authorization: Basic " + base64.b64encode(pair.encode()).decode())
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


@asynccontextmanager
async def pinned_proxy(host, addresses):
    proxy = network.subpool()
    if not proxy:
        raise ProxyError("subpool_unconfigured")
    ip = min((addr for addr, _ in addresses), key=lambda s: (":" in s, s))
    tasks = set()
    failure = None

    async def accept(reader, writer):
        nonlocal failure
        remote = None
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            if request.split(b"\r\n", 1)[0] != f"CONNECT {host}:443 HTTP/1.1".encode():
                return
            server.close()
            upstream, remote = await asyncio.open_connection(proxy.hostname, proxy.port, limit=16384)
            remote.write(_connect_request(ip, proxy))
            await remote.drain()
            response = await upstream.readuntil(b"\r\n\r\n")
            code = response.split(b"\r\n", 1)[0].split()[1:2]
            if code != [b"200"]:
                failure = "subpool_auth" if code == [b"407"] else "subpool_connect"
                return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await _relay(reader, writer, upstream, remote)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            failure = "subpool_connect"
        finally:
            writer.close()
            if remote:
                remote.close()

    def connected(reader, writer):
        task = asyncio.create_task(accept(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, limit=8192)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    except Exception:
        if failure:
            raise ProxyError(failure) from None
        raise
    finally:
        server.close()
        pending = list(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()
