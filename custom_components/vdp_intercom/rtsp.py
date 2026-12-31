"""Tiny local RTSP server (127.0.0.1 only) so Home Assistant's go2rtc can play video and sound together.

Serves two tracks over RTSP/TCP-interleaved:
  track 0 = the doorbell's H.264 RTP (relayed unchanged)
  track 1 = the doorbell's audio RTP (G.711 mu-law, device PT 49 rewritten to PT 0 = PCMU)
  track 2 = talk-back (ONVIF-style backchannel, a=sendonly): PCMU from go2rtc -> on_talk -> doorbell.
No commands are ever sent from here; the session decides when to open video/sound.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import time
from collections.abc import Awaitable, Callable

_LOGGER = logging.getLogger(__name__)


class _Client:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.playing = False
        self.chan = {0: 0, 1: 2}  # track -> interleaved RTP channel (2 = talk-back, set on SETUP)
        self.last_sent = time.monotonic()


class RtspServer:
    def __init__(
        self,
        on_play: Callable[[], Awaitable[None]],
        get_params: Callable[[], tuple[bytes | None, bytes | None]],
        on_talk: Callable[[bytes], None] | None = None,
    ) -> None:
        self._on_talk = on_talk          # RTP packets the client sends on the backchannel
        self._on_play = on_play          # make sure call + video + sound are running
        self._get_params = get_params    # cached (sps, pps) Annex-B units for the SDP
        self._server: asyncio.AbstractServer | None = None
        self.clients: set[_Client] = set()
        self.port = 0
        self._hb_task: asyncio.Task | None = None

    @property
    def url(self) -> str:
        return f"rtsp://127.0.0.1:{self.port}/intercom"

    @property
    def active(self) -> bool:
        return any(c.playing for c in self.clients)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_conn, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self._hb_task = asyncio.get_running_loop().create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        """Keep the viewer's stream open with small RTCP reports while the intercom is called again."""
        rr = b"\x80\xc9\x00\x01" + random.randint(1, (1 << 32) - 1).to_bytes(4, "big")
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            for c in list(self.clients):
                if not c.playing or c.writer.is_closing() or now - c.last_sent < 1.0:
                    continue
                try:
                    c.writer.write(b"$" + bytes([c.chan.get(0, 0) + 1]) + len(rr).to_bytes(2, "big") + rr)
                    c.last_sent = now
                except (ConnectionError, OSError):
                    self.clients.discard(c)

    def diag(self) -> str:
        return ",".join(f"{'P' if c.playing else 'c'}{c.writer.transport.get_write_buffer_size() if not c.writer.is_closing() else 'x'}"
                        for c in self.clients) or "-"

    def drop_clients(self) -> None:
        for c in list(self.clients):
            c.writer.close()
        self.clients.clear()

    def stop(self) -> None:
        if self._hb_task:
            self._hb_task.cancel()
        if self._server:
            self._server.close()
        for c in list(self.clients):
            c.writer.close()
        self.clients.clear()

    # -------------------------------------------------------------- media out
    def send(self, track: int, pkt: bytes) -> None:
        for c in list(self.clients):
            if not c.playing:
                continue
            if c.writer.is_closing():
                self.clients.discard(c)
                continue
            if c.writer.transport.get_write_buffer_size() > 2_000_000:
                # A reader this far behind is stuck; close it so the viewer reconnects.
                _LOGGER.warning("rtsp reader stuck (%d bytes queued); closing it", c.writer.transport.get_write_buffer_size())
                self.clients.discard(c)
                c.writer.close()
                continue
            ch = c.chan.get(track)
            if ch is None:
                continue
            try:
                c.writer.write(b"$" + bytes([ch]) + len(pkt).to_bytes(2, "big") + pkt)
                c.last_sent = time.monotonic()
            except (ConnectionError, OSError):
                self.clients.discard(c)

    # -------------------------------------------------------------- RTSP requests
    def _sdp(self) -> str:
        sps, pps = self._get_params()
        fmtp = "packetization-mode=1"
        if sps and pps:
            s, p = sps[4:], pps[4:]
            fmtp += f";profile-level-id={s[1:4].hex().upper()};sprop-parameter-sets=" \
                    f"{base64.b64encode(s).decode()},{base64.b64encode(p).decode()}"
        return (
            "v=0\r\n"
            f"o=- {random.randint(1, 1 << 30)} 1 IN IP4 127.0.0.1\r\n"
            "s=intercom\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
            "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
            f"a=fmtp:96 {fmtp}\r\na=control:trackID=0\r\na=recvonly\r\n"
            "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=control:trackID=1\r\na=recvonly\r\n"
            "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=control:trackID=2\r\na=sendonly\r\n"
        )

    async def _on_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        c = _Client(writer)
        self.clients.add(c)
        session = f"{random.randint(1 << 20, 1 << 30):x}"
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":  # interleaved data from the client: talk-back RTP, or RTCP (skip)
                    hdr = await reader.readexactly(3)
                    data = await reader.readexactly(int.from_bytes(hdr[1:3], "big"))
                    if c.playing and self._on_talk and 2 in c.chan and hdr[0] == c.chan[2]:
                        try:
                            self._on_talk(data)
                        except Exception:  # noqa: BLE001
                            _LOGGER.debug("talk-back packet dropped", exc_info=True)
                    continue
                head = first + await reader.readuntil(b"\r\n\r\n")
                text = head.decode("utf-8", "replace")
                lines = text.split("\r\n")
                method, uri = (lines[0].split(" ") + ["", ""])[:2]
                hdrs = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                if int(hdrs.get("content-length", "0") or 0):
                    await reader.readexactly(int(hdrs["content-length"]))
                cseq = hdrs.get("cseq", "0")
                extra, body, code = "", "", "200 OK"
                if method == "OPTIONS":
                    extra = "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER\r\n"
                elif method == "DESCRIBE":
                    try:
                        await self._on_play()   # need the call up to know SPS/PPS
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("RTSP describe: doorbell not reachable: %s", err)
                        code = "503 Service Unavailable"
                    if code.startswith("200"):
                        body = self._sdp()
                        extra = f"Content-Base: {uri.rstrip('/')}/\r\nContent-Type: application/sdp\r\n"
                elif method == "SETUP":
                    tr = hdrs.get("transport", "")
                    track = 2 if "trackID=2" in uri else 1 if "trackID=1" in uri else 0
                    if "TCP" not in tr.upper():
                        code = "461 Unsupported Transport"
                    else:
                        ch = 2 * track
                        if "interleaved=" in tr:
                            try:
                                ch = int(tr.split("interleaved=")[1].split("-")[0].split(";")[0])
                            except ValueError:
                                pass
                        c.chan[track] = ch
                        extra = f"Transport: RTP/AVP/TCP;unicast;interleaved={ch}-{ch + 1}\r\nSession: {session};timeout=60\r\n"
                elif method == "PLAY":
                    try:
                        await self._on_play()
                        c.playing = True
                        extra = f"Session: {session}\r\nRange: npt=0.000-\r\n"
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("RTSP play failed: %s", err)
                        code = "503 Service Unavailable"
                elif method == "TEARDOWN":
                    c.playing = False
                    extra = f"Session: {session}\r\n"
                elif method == "GET_PARAMETER":
                    extra = f"Session: {session}\r\n"
                else:
                    code = "405 Method Not Allowed"
                rsp = f"RTSP/1.0 {code}\r\nCSeq: {cseq}\r\n{extra}"
                rsp += f"Content-Length: {len(body.encode())}\r\n\r\n{body}"
                writer.write(rsp.encode())
                await writer.drain()
                if method == "TEARDOWN":
                    break
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError):
            pass
        finally:
            c.playing = False
            self.clients.discard(c)
            writer.close()
