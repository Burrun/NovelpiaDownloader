"""HTTPS (CONNECT) proxy that lets the NovelpiaDownloader bot on oracle-a1 reach
novelpia.com from this PC's home IP (novelpia's CloudFront blocks the server's IP).

- listens on this PC's Tailscale IP only (retries until Tailscale is up)
- only CONNECT to *.novelpia.com:443; everything else gets 403
- Basic auth with the token in token.txt (user "novelpia")
Runs at boot from the "NovelpiaProxy" scheduled task.
"""
import asyncio
import base64
import hmac
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIND = ("100.73.241.66", 8118)
ALLOW = re.compile(r"(?:[a-z0-9-]+\.)*novelpia\.com", re.I)
TOKEN = (HERE / "token.txt").read_text(encoding="ascii").strip()
EXPECT = "Basic " + base64.b64encode(f"novelpia:{TOKEN}".encode()).decode()


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def handle(cr, cw):
    try:
        head = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), 15)
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
        if not hmac.compare_digest(headers.get("proxy-authorization", "").encode(), EXPECT.encode()):
            cw.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic\r\n\r\n")
            return
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or port != "443" or not ALLOW.fullmatch(host):
            cw.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        ur, uw = await asyncio.wait_for(asyncio.open_connection(host, 443), 15)
        cw.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await cw.drain()
        await asyncio.gather(pipe(cr, uw), pipe(ur, cw))
    except Exception:
        pass
    finally:
        cw.close()


async def main():
    while True:
        try:
            server = await asyncio.start_server(handle, *BIND)
            break
        except OSError:               # Tailscale not up yet
            await asyncio.sleep(10)
    async with server:
        while server.is_serving():    # if the listener ever dies, exit; the task restarts us
            await asyncio.sleep(30)
    raise SystemExit(1)


if __name__ == "__main__":
    # Proactor (the Windows default) closes the listening socket after one failed
    # accept (WinError 10014 on this PC); the selector loop doesn't.
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
