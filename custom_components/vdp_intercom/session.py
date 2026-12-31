"""Local stand-in for the vendor cloud: SIP endpoint + media proxy + RTP fan-out.

Pure asyncio, no Home Assistant imports, so it can be exercised standalone.

Lifecycle of a video/unlock session:
  1. We INVITE the doorbell directly (udp/5069) as the "phone" identity.
  2. The doorbell answers and connects to our media proxy (tcp/8850), logs in,
     sends a status frame which we acknowledge.
  3. We send the monitor code -> the doorbell pushes H.264 RTP to our video port.
  4. Control commands (unlock, light) are sent on the same proxy link.
  5. RTP is depacketized to Annex-B H.264 and served on local TCP ports to ffmpeg consumers.
A ring is an INVITE *from* the doorbell to us (it calls the phone account).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import defaultdict
from collections.abc import Callable, Coroutine
from typing import Any

from . import vdp
from .h264 import parse_sps
from .rtsp import RtspServer
from .talk_level import TalkLevel

# Sub-command 4 with this payload makes the intercom send the sound of the entrance.
# Never send "1#" or "2#" on sub-command 2: those open the door.
_SOUND_REQUEST = b"9#"
_SOUND_AFTER_VIDEO = 2.5  # s after video start before asking for sound
# The intercom ends every call by itself after about 36 s and refuses a new one for about 1 s.
# Calling back sooner than 1.25 s gives calls without sound.
_REDIAL_DELAY = 1.25
_REDIAL_FAST_TRIES = 6
_REDIAL_LIMIT = 120.0
_NO_KEYFRAME_AFTER = 6.0  # normal is one every 3.6 s
_UNLOCK_REFRESH_AFTER = 9.0  # the intercom hangs up about 8 s after an unlock, when it does
_STALL_AFTER = 1.5  # s without video while a call and a viewer are up

_LOGGER = logging.getLogger(__name__)
_TALK_SSRC = random.randbytes(4)

EVENT_RING = "ring"
EVENT_CALL = "call"          # data: "idle" | "calling" | "established" | "ended"
EVENT_PROXY = "proxy"        # data: "connected" | "logged_in" | "disconnected"
EVENT_VIDEO = "video"        # data: "on" | "off"
EVENT_REGISTERED = "registered"

EventCallback = Callable[[str, Any], None]


class _SipProtocol(asyncio.DatagramProtocol):
    def __init__(self, session: "IntercomSession") -> None:
        self.session = session
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self.session._on_sip(data, addr)


class _RtpProtocol(asyncio.DatagramProtocol):
    def __init__(self, session: "IntercomSession", kind: str) -> None:
        self.session = session
        self.kind = kind

    def datagram_received(self, data: bytes, addr) -> None:
        self.session._on_rtp(self.kind, data, addr)


class IntercomSession:
    """Owns all sockets and the call/proxy state for one doorbell."""

    def __init__(
        self,
        *,
        local_ip: str,
        device_ip: str,
        device_user: str,
        phone_user: str,
        mon_code: str,
        sip_port: int = 5068,
        proxy_port: int = 8850,
        audio_port: int = 30000,
        video_port: int = 30002,
        device_sip_port: int = 5069,
        idle_timeout: float = 30.0,
        auto_answer: bool = False,
        on_event: EventCallback | None = None,
    ) -> None:
        self.local_ip = local_ip
        self.device_ip = device_ip
        self.device_user = device_user
        self.phone_user = phone_user
        self.mon_code = mon_code
        self.sip_port = sip_port
        self.proxy_port = proxy_port
        self.audio_port = audio_port
        self.video_port = video_port
        self.device_sip_port = device_sip_port
        self.idle_timeout = idle_timeout
        self.auto_answer = auto_answer
        self._on_event = on_event or (lambda *_: None)

        self._loop = asyncio.get_event_loop()
        self._sip: _SipProtocol | None = None
        self._rtp_transports: list[asyncio.DatagramTransport] = []
        self._server: asyncio.AbstractServer | None = None
        self._proxy_writer: asyncio.StreamWriter | None = None
        self._logged_in = asyncio.Event()
        self._call_established = asyncio.Event()
        self._call_failed: str | None = None
        self._pending_acks: dict[int, asyncio.Future] = {}
        self._ctrl_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # one request per sub-command
        self._tasks: set[asyncio.Task] = set()
        self._dialog: vdp.Dialog | None = None
        self._incoming: dict[str, str] | None = None   # headers of the doorbell's INVITE (ring)
        # A ring we did not answer yet. While it rings the intercom refuses any call from us, so a
        # viewer has to pick up this call instead of dialing out.
        self._pending_ring: dict | None = None
        self._video_on = False
        self._consumers: dict[int, dict[str, Any]] = {}  # tcp port -> {server, writers}
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self.video_resolution: tuple[int, int, int] | None = None  # (w, h, profile_idc)
        self._fu_type = 0
        self._lock = asyncio.Lock()
        self._last_activity = 0.0
        self.registered_at: float | None = None
        self.last_ring_at: float | None = None
        self.rtp_video_packets = 0
        self.last_rtp_at: float | None = None
        self.last_idr_at = 0.0
        self.idr_count = 0
        self._video_on_at = 0.0
        self._hard_reset_at = 0.0
        self._recovered_at = 0.0
        self.hard_resets = 0
        self.rtp_audio_packets = 0
        self._audio_on = False
        self._last_audio_at = 0.0
        self._watch_dialog: vdp.Dialog | None = None
        self._sound_task: asyncio.Task | None = None
        self._sound_dialog: vdp.Dialog | None = None
        self._talk_ask_at = 0.0
        self._watch_task_running = False
        self._filler_task: asyncio.Task | None = None
        self.audio_filler_packets = 0
        self._play_lock = asyncio.Lock()
        self._dev_audio_addr: tuple[str, int] | None = None  # where the doorbell sends its sound from
        self.talk_packets = 0
        self.talk_dropped = 0
        self._talk_level = TalkLevel()
        self._talk_last_at = 0.0
        self.rtsp = RtspServer(self._rtsp_play, lambda: (self._sps, self._pps), self._on_talk)
        self._redial_task: asyncio.Task | None = None
        self._flush_task: asyncio.Task | None = None
        self._flush_at = 0.0
        self.flushes = 0
        self._stray_since: float | None = None
        self._stray_last = 0.0
        self.redials = 0
        # Video can stop with the call still up (seen after an unlock).
        self._recover_task: asyncio.Task | None = None
        self.stalls = 0
        # per-track RTP rewrite so the viewer sees ONE continuous stream across the device's re-calls
        self._norm: dict[int, dict[str, Any]] = {}

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        _, self._sip = await loop.create_datagram_endpoint(
            lambda: _SipProtocol(self), local_addr=(self.local_ip, self.sip_port)
        )
        for kind, port in (("audio", self.audio_port), ("video", self.video_port)):
            t, _ = await loop.create_datagram_endpoint(
                lambda k=kind: _RtpProtocol(self, k), local_addr=(self.local_ip, port)
            )
            self._rtp_transports.append(t)
        self._server = await asyncio.start_server(self._on_proxy_client, self.local_ip, self.proxy_port)
        await self.rtsp.start()
        self._spawn(self._idle_loop())
        self._spawn(self._stall_loop())
        _LOGGER.info(
            "intercom session up: sip %s:%d proxy tcp/%d rtp audio/%d video/%d",
            self.local_ip, self.sip_port, self.proxy_port, self.audio_port, self.video_port,
        )

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task:
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.hangup()
        self.rtsp.stop()
        if self._server:
            self._server.close()
        for t in self._rtp_transports:
            t.close()
        if self._sip and self._sip.transport:
            self._sip.transport.close()
        for port in list(self._consumers):
            self.remove_consumer(port)

    # ------------------------------------------------------------------ properties
    @property
    def call_active(self) -> bool:
        return self._call_established.is_set() and self._call_failed is None

    @property
    def proxy_logged_in(self) -> bool:
        return self._logged_in.is_set()

    @property
    def video_active(self) -> bool:
        return self._video_on

    def _emit(self, event: str, data: Any = None) -> None:
        try:
            self._on_event(event, data)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("event callback failed")

    def _touch(self) -> None:
        self._last_activity = time.monotonic()

    # ------------------------------------------------------------------ SIP
    def _sip_send(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._sip and self._sip.transport:
            _LOGGER.debug("SIP -> %s: %s", addr, vdp.sip_first_line(data))
            self._sip.transport.sendto(data, addr)

    def _on_sip(self, data: bytes, addr: tuple[str, int]) -> None:
        if data.startswith(b"jaK") or len(data) < 12:
            return  # doorbell keepalive
        text = data.decode("utf-8", "replace")
        first = vdp.sip_first_line(data)
        _LOGGER.debug("SIP <- %s: %s", addr, first)
        if first.startswith("SIP/2.0"):
            self._on_sip_response(text, first, addr)
            return
        method = first.split(" ", 1)[0]
        if method in ("REGISTER", "OPTIONS"):
            # Mirror exactly what the doorbell accepted from the standalone stand-in:
            # echoed Via/From/To/Call-ID/CSeq (no To tag), its Contact untouched, Expires.
            contact = vdp.sip_header(text, "Contact") or ""
            extra = (f"Contact: {contact}\r\n" if contact else "") + ("Expires: 3600\r\n" if method == "REGISTER" else "")
            rsp = vdp.sip_response(text, 200, "OK", extra, to_tag=False)
            _LOGGER.debug("SIP -> %s: %s", addr, rsp.decode("utf-8", "replace").replace("\r\n", " | ")[:400])
            self._sip_send(rsp, addr)
            if method == "REGISTER" and addr[0] == self.device_ip:
                if (self._dialog is not None or self._incoming is not None) and not self._logged_in.is_set():
                    _LOGGER.debug("doorbell re-registered without a proxy link; clearing stale call state")
                    self._end_call(notify=True)
                first_time = self.registered_at is None
                self.registered_at = time.time()
                if first_time:
                    self._emit(EVENT_REGISTERED, True)
        elif method == "INVITE":
            _LOGGER.debug("SIP <- full INVITE: %s", text.replace("\r\n", " | ")[:1500])
            self._on_incoming_invite(text, addr)
        elif method == "ACK":
            if self._incoming and not self._call_established.is_set():
                self._call_established.set()
                self._emit(EVENT_CALL, "established")
        elif method == "BYE":
            self._sip_send(vdp.sip_response(text, 200, "OK"), addr)
            was_ring = self._incoming is not None
            self._end_call(notify=True)
            if was_ring:
                # The ring we picked up is over and the intercom is free again.
                self._pending_ring = None
                self.last_ring_at = None
            self._schedule_redial()
        elif method == "CANCEL":
            self._sip_send(vdp.sip_response(text, 200, "OK"), addr)
            self._incoming = None
            if self._pending_ring is not None:
                # The ring stopped before anyone picked it up; a viewer may call out now.
                self._pending_ring = None
                self.last_ring_at = None
                _LOGGER.info("doorbell ring cancelled by the device before pick-up")
                self._schedule_redial()
        else:
            self._sip_send(vdp.sip_response(text, 200, "OK"), addr)

    def _on_incoming_invite(self, text: str, addr: tuple[str, int]) -> None:
        """The doorbell button was pressed: it calls the phone account through 'the cloud' (us)."""
        self.last_ring_at = time.time()
        self._touch()
        self._sip_send(vdp.sip_response(text, 100, "Trying"), addr)
        ringing = vdp.sip_response(text, 180, "Ringing")
        self._sip_send(ringing, addr)
        self._emit(EVENT_RING, {"from": vdp.sip_header(text, "From")})
        if not self.auto_answer or self._dialog is not None:
            if self._incoming is None:
                self._pending_ring = {"text": text, "addr": addr, "at": time.time()}
                _LOGGER.info("doorbell ring: call kept pending; a viewer will pick it up")
                if self.rtsp.active:
                    self._spawn(self._pickup_for_viewer())
            return
        self._answer_ring(text, addr)

    async def _pickup_for_viewer(self) -> None:
        try:
            await self._rtsp_play(timeout=6.0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("ring pick-up for the open viewer failed: %s", err)

    def _answer_ring(self, text: str, addr: tuple[str, int]) -> None:
        """Answer the doorbell's ring call so it opens its proxy link and we can stream / unlock."""
        self._pending_ring = None
        sdp = vdp.sdp_offer(self.local_ip, self.audio_port, self.video_port)
        rsp = vdp.sip_response(
            text, 200, "OK",
            f"Contact: <sip:{self.phone_user}@{self.local_ip}:{self.sip_port}>\r\nContent-Type: application/sdp\r\n",
            sdp,
        )
        to_tag = re.search(rb"^To:.*?;tag=([^\s;>]+)", rsp, re.M)
        self._incoming = {
            "text": text,
            "addr": addr,
            "to_tag": to_tag.group(1).decode() if to_tag else "",
        }
        _LOGGER.debug("SIP -> full ring 200 OK: %s", rsp.decode("utf-8", "replace").replace("\r\n", " | ")[:1500])
        self._sip_send(rsp, addr)
        self._emit(EVENT_CALL, "calling")

    def _on_sip_response(self, text: str, first: str, addr) -> None:
        dlg = self._dialog
        if dlg is None:
            return
        if vdp.sip_header(text, "Call-ID") != dlg.call_id:
            return
        code = int(first.split()[1])
        m = re.search(r"^To:.*?;tag=([^\s;>]+)", text, re.M)
        if m:
            dlg.to_tag = m.group(1)
        cseq = vdp.sip_header(text, "CSeq") or ""
        if "INVITE" not in cseq:
            return
        if code < 200:
            return
        dlg.remote_addr = addr
        if code == 200:
            self._sip_send(dlg.ack(), addr)
            if not dlg.established:
                dlg.established = True
                self._call_established.set()
                self._emit(EVENT_CALL, "established")
        else:
            self._sip_send(dlg.ack(), addr)
            self._call_failed = first
            self._call_established.set()  # wake waiter; it checks _call_failed

    # ------------------------------------------------------------------ media proxy (tcp/8850)
    async def _on_proxy_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        _LOGGER.debug("proxy client %s", peer)
        if self._proxy_writer is not None and not self._proxy_writer.is_closing():
            self._proxy_writer.close()
        self._proxy_writer = writer
        self._emit(EVENT_PROXY, "connected")
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                for frame in vdp.split_frames(chunk):
                    await self._on_proxy_frame(frame, writer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if self._proxy_writer is writer:
                self._proxy_writer = None
                self._logged_in.clear()
                self._audio_on = False
                self._set_video(False)
                self._emit(EVENT_PROXY, "disconnected")
            writer.close()

    async def _on_proxy_frame(self, frame: bytes, writer: asyncio.StreamWriter) -> None:
        _LOGGER.debug("proxy <- %s", frame[:16].hex())
        if vdp.is_login(frame):
            info = vdp.parse_login(frame)
            _LOGGER.debug("proxy login acct=%s rel=%s", info.acct, info.rel_acct)
            writer.write(vdp.login_ok(frame, self.audio_port, self.video_port))
            await writer.drain()
            self._logged_in.set()
            self._touch()
            self._emit(EVENT_PROXY, "logged_in")
            if self._incoming is not None:
                # We answered the doorbell's own (ring) call: start video right away so a
                # snapshot/notification is warm and fast.
                self._spawn(self._auto_video())
        elif vdp.is_device_cmd(frame):
            # The vendor cloud answers the status frame with "00 20" and also returns the frame itself,
            # four times about 1 s apart. Without that, talk-back was not heard.
            if frame[:2] == b"\x00\x40":
                echo = b"\x01" + frame[1:] + b"\x00\x00"
                writer.write(echo)
                writer.write(vdp.CMD_STATUS_OK)
                await writer.drain()

                async def _repeat_echo(w=writer, e=echo):
                    for _ in range(3):
                        await asyncio.sleep(0.9)
                        if w.is_closing() or self._proxy_writer is not w:
                            return
                        try:
                            w.write(e)
                            await w.drain()
                        except (ConnectionError, OSError):
                            return
                self._spawn(_repeat_echo())
            else:
                writer.write(vdp.CMD_STATUS_OK)
                await writer.drain()
        elif vdp.is_ctrl_ack(frame):
            sub = vdp.ack_sub(frame)
            fut = self._pending_acks.pop(sub, None)
            if fut and not fut.done():
                fut.set_result(frame)

    async def _send_ctrl(self, frame: bytes, timeout: float = 5.0) -> bytes:
        sub = int.from_bytes(frame[4:6], "little")
        async with self._ctrl_locks[sub]:
            writer = self._proxy_writer
            if writer is None or writer.is_closing():
                raise ConnectionError("doorbell proxy link is not connected")
            fut: asyncio.Future = self._loop.create_future()
            self._pending_acks[sub] = fut
            writer.write(frame)
            await writer.drain()
            self._touch()
            try:
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError as err:
                raise TimeoutError(f"no ack for control sub={sub}") from err
            finally:
                if self._pending_acks.get(sub) is fut:
                    del self._pending_acks[sub]

    # ------------------------------------------------------------------ RTP -> H.264 fan-out
    def _on_rtp(self, kind: str, data: bytes, addr) -> None:
        if kind == "audio":
            self.rtp_audio_packets += 1
            if addr[0] == self.device_ip:
                self._dev_audio_addr = addr
                self._last_audio_at = time.time()
            if len(data) > 12 and self.rtsp.active:
                self.rtsp.send(1, self._normalize(1, data, 0, 8000))  # payload type 49 -> 0 (PCMU)
            return
        if kind != "video":
            return
        self.rtp_video_packets += 1
        self._check_stray()
        if len(data) > 12 and self.rtsp.active:
            self.rtsp.send(0, self._normalize(0, data, 96, 90000))
        self.last_rtp_at = time.time()
        if not self._video_on and self._logged_in.is_set():
            self._set_video(True)
        nal = self._depacketize(data)
        if nal:
            self._broadcast(nal)

    def _normalize(self, track: int, pkt: bytes, pt: int, clock: int) -> bytes:
        """Rewrite PT, SSRC, sequence and timestamp so each re-call continues the same RTP stream."""
        now = time.monotonic()
        seq = int.from_bytes(pkt[2:4], "big")
        ts = int.from_bytes(pkt[4:8], "big")
        ssrc = pkt[8:12]
        n = self._norm.get(track)
        if n is None:
            n = self._norm[track] = {"ssrc": None, "out_ssrc": random.randint(1, (1 << 32) - 1).to_bytes(4, "big"),
                                     "seq_off": 0, "ts_off": 0, "in_ts": ts, "out_ts": ts, "out_seq": seq, "wall": now}
            n["seq_off"], n["ts_off"] = 0, 0
            n["ssrc"] = ssrc
        else:
            expect = (n["in_ts"] + int((now - n["wall"]) * clock)) & 0xFFFFFFFF
            jump = (ts - expect) & 0xFFFFFFFF
            jump = jump - (1 << 32) if jump >= (1 << 31) else jump
            if ssrc != n["ssrc"] or abs(jump) > 2 * clock:   # new call from the device: splice it on
                gap = max(1, int((now - n["wall"]) * clock))
                n["ts_off"] = (n["out_ts"] + gap - ts) & 0xFFFFFFFF
                n["seq_off"] = (n["out_seq"] + 1 - seq) & 0xFFFF
                n["ssrc"] = ssrc
        out_seq = (seq + n["seq_off"]) & 0xFFFF
        out_ts = (ts + n["ts_off"]) & 0xFFFFFFFF
        if ((out_seq - n["out_seq"]) & 0xFFFF) < 0x8000:
            n["out_seq"] = out_seq
        n["in_ts"], n["out_ts"], n["wall"] = ts, out_ts, now
        return (pkt[:1] + bytes([(pkt[1] & 0x80) | pt]) + out_seq.to_bytes(2, "big")
                + out_ts.to_bytes(4, "big") + n["out_ssrc"] + pkt[12:])

    def _check_stray(self) -> None:
        """Video still arriving without a call means the intercom is stuck streaming.

        A normal call and hang-up clears it, so do exactly that, rate-limited.
        """
        if self._dialog is not None or self._incoming is not None:
            self._stray_since = None
            return
        now = time.monotonic()
        if self._stray_since is None or now - self._stray_last > 1.0:
            self._stray_since = self._stray_last = now
            return
        self._stray_last = now
        if now - self._stray_since < 4 or now - self._flush_at < 60 or self._ring_recent():
            return
        if self._flush_task is None or self._flush_task.done():
            self._flush_at = now
            self._flush_task = self._spawn(self._flush_stray())

    async def _flush_stray(self) -> None:
        if self.rtsp.active:
            await self._rtsp_play()  # someone is watching: just give them a proper call
            return
        _LOGGER.info("doorbell kept streaming without a call; placing one short call to reset it")
        self.flushes += 1
        try:
            await self.ensure_call(timeout=4)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("flush call: %s", err)
        await self.hangup()
        self._stray_since = None

    def _ring_recent(self) -> bool:
        return self.last_ring_at is not None and time.time() - self.last_ring_at < 60

    def _schedule_redial(self) -> None:
        if not self.rtsp.active or self._ring_recent():
            return  # nobody watching, or a real ring is going on: never compete with it
        if self._redial_task is None or self._redial_task.done():
            self._redial_task = self._spawn(self._redial())

    async def _redial(self) -> None:
        """Someone is watching and the intercom hung up: bring video and sound back.

        After an unlock it can refuse new calls for a while, so keep trying while the viewer stays.
        """
        await asyncio.sleep(_REDIAL_DELAY)
        start = time.monotonic()
        attempt = 0
        while time.monotonic() - start < _REDIAL_LIMIT:
            if not self.rtsp.active or self._ring_recent():
                return
            if self.call_active and self.proxy_logged_in and self._video_on:
                return
            attempt += 1
            try:
                await self._rtsp_play(timeout=4.0)  # login normally comes ~1.5 s after INVITE; don't wait 12 s
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("doorbell re-call try %d failed: %s", attempt, err)
            if self.call_active and self._video_on:
                self.redials += 1
                self._recovered_at = time.time()
                _LOGGER.info("doorbell re-called after its own hang-up (try %d, redial #%d)", attempt, self.redials)
                return
            # declined / no proxy = device not ready yet; an instant retry fails too
            await asyncio.sleep(0.8 if attempt < _REDIAL_FAST_TRIES else 1.5)
        _LOGGER.warning("doorbell re-call gave up after %.0f s; the viewer's own reconnect will retry", _REDIAL_LIMIT)

    def _on_talk(self, pkt: bytes) -> None:
        """Talk-back: microphone -> go2rtc -> RTSP backchannel -> intercom.

        Sent like the vendor cloud does it: from our audio port back to the address the intercom sends
        its own sound from, mu-law, with sequence number and timestamp left at 0.
        """
        if len(pkt) <= 12 or not self._rtp_transports or not self._dev_audio_addr or not self.call_active:
            self.talk_dropped += 1
            if self.call_active and not self._dev_audio_addr and not self._watch_task_running \
                    and time.time() - self._talk_ask_at > 60:
                self._talk_ask_at = time.time()  # talk on a call without sound: ask for sound again
                self._spawn(self._audio_watch(self._dialog, time.time()))
            if self.talk_dropped % 250 == 1:
                _LOGGER.info("talk: dropped %d packets (sound port known=%s, call=%s)",
                             self.talk_dropped, bool(self._dev_audio_addr), self.call_active)
            return
        self.talk_packets += 1
        off = 12 + 4 * (pkt[0] & 0x0F)
        if pkt[0] & 0x10 and len(pkt) >= off + 4:   # skip an RTP header extension
            off += 4 + 4 * int.from_bytes(pkt[off + 2:off + 4], "big")
        voice = pkt[off:]
        if not voice:
            return
        now = time.monotonic()
        if now - self._talk_last_at > 1.0:
            self._talk_level.reset()
        self._talk_last_at = now
        voice = self._talk_level.process(voice)
        self._rtp_transports[0].sendto(b"\x80" + bytes(7) + _TALK_SSRC + voice, self._dev_audio_addr)

    def _depacketize(self, pkt: bytes) -> bytes:
        """RFC 6184 -> Annex-B bytes (single NAL, STAP-A, FU-A). Caches SPS/PPS for late joiners."""
        if len(pkt) < 13:
            return b""
        cc = pkt[0] & 0x0F
        hdr = 12 + 4 * cc
        if pkt[0] & 0x10 and len(pkt) >= hdr + 4:
            hdr += 4 + 4 * int.from_bytes(pkt[hdr + 2:hdr + 4], "big")
        p = pkt[hdr:]
        if not p:
            return b""
        t = p[0] & 0x1F
        out = b""
        if 1 <= t <= 23:
            out = b"\x00\x00\x00\x01" + p
            if t == 5:
                self._saw_idr()
            self._cache_param(t, p)
        elif t == 24:  # STAP-A
            j = 1
            while j + 2 <= len(p):
                sz = int.from_bytes(p[j:j + 2], "big")
                j += 2
                unit = p[j:j + sz]
                j += sz
                if unit:
                    out += b"\x00\x00\x00\x01" + unit
                    if unit[0] & 0x1F == 5:
                        self._saw_idr()
                    self._cache_param(unit[0] & 0x1F, unit)
        elif t == 28 and len(p) >= 2:  # FU-A
            start, fu_type = p[1] & 0x80, p[1] & 0x1F
            if start:
                out = b"\x00\x00\x00\x01" + bytes([(p[0] & 0xE0) | fu_type]) + p[2:]
                if fu_type == 5:
                    self._saw_idr()
                self._fu_type = fu_type
            else:
                out = p[2:]
        return out

    def _saw_idr(self) -> None:
        self.last_idr_at = time.time()
        self.idr_count += 1

    def _cache_param(self, t: int, unit: bytes) -> None:
        if t == 7:
            self._sps = b"\x00\x00\x00\x01" + unit
            res = parse_sps(unit)
            if res and res != self.video_resolution:
                self.video_resolution = res
                _LOGGER.info("doorbell video stream: %dx%d (H.264 profile %d)", *res)
        elif t == 8:
            self._pps = b"\x00\x00\x00\x01" + unit

    def _broadcast(self, data: bytes) -> None:
        for port, cons in list(self._consumers.items()):
            for w in list(cons["writers"]):
                if w.is_closing():
                    cons["writers"].discard(w)
                    continue
                try:
                    w.write(data)
                except (ConnectionError, OSError):
                    cons["writers"].discard(w)

    def _set_video(self, on: bool) -> None:
        if on and not self._video_on:
            self._video_on_at = time.time()
        if self._video_on != on:
            self._video_on = on
            self._emit(EVENT_VIDEO, "on" if on else "off")

    async def add_consumer(self) -> tuple[int, str]:
        """Start a local TCP server that streams raw Annex-B H.264 to whoever connects.

        Returns (port, ffmpeg input string).  The input string carries the input
        options because HA's ffmpeg helper appends ``extra_cmd`` after the output.
        """
        cons: dict[str, Any] = {"writers": set()}

        async def on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            # Prime late joiners with the last parameter sets so decoding can start at the next IDR.
            for unit in (self._sps, self._pps):
                if unit:
                    writer.write(unit)
            cons["writers"].add(writer)
            try:
                await reader.read()  # wait for the client to go away
            except (ConnectionError, OSError):
                pass
            finally:
                cons["writers"].discard(writer)
                writer.close()

        server = await asyncio.start_server(on_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        cons["server"] = server
        self._consumers[port] = cons
        self._touch()
        return port, f"-f h264 -fflags nobuffer -flags low_delay -i tcp://127.0.0.1:{port}"

    def remove_consumer(self, port: int) -> None:
        cons = self._consumers.pop(port, None)
        if not cons:
            return
        for w in list(cons["writers"]):
            w.close()
        cons["server"].close()
        self._touch()

    # ------------------------------------------------------------------ high level actions
    async def ensure_call(self, timeout: float = 12.0) -> None:
        """Make sure a call with the doorbell is up and its proxy link is logged in."""
        async with self._lock:
            self._touch()
            if self._call_established.is_set() and self._logged_in.is_set() and self._call_failed is None:
                return
            if (self._dialog is not None or self._incoming is not None) and not self._logged_in.is_set():
                # Stale call (e.g. the doorbell rebooted mid-session): tear it down and start over.
                _LOGGER.debug("stale call without proxy link; resetting")
                await self._hangup_locked()
            ring = self._pending_ring
            if self._dialog is None and self._incoming is None and ring is not None and time.time() - ring["at"] < 45:
                self._call_failed = None
                self._call_established.clear()
                # The intercom often logs in to the proxy before it sends the ring INVITE, and does not log in
                # again. Keep a live link.
                proxy_live = (
                    self._logged_in.is_set() and self._proxy_writer is not None and not self._proxy_writer.is_closing()
                )
                if not proxy_live:
                    self._logged_in.clear()
                _LOGGER.info("doorbell ring picked up for a viewer (%.1f s after the ring, proxy link %s)",
                             time.time() - ring["at"], "live" if proxy_live else "not open")
                self._answer_ring(ring["text"], ring["addr"])
                self._spawn(self._pickup_watch(time.time(), self.idr_count))
                try:
                    try:
                        await asyncio.wait_for(self._call_established.wait(), 3.0 if proxy_live else timeout)
                    except asyncio.TimeoutError:
                        # Some rings are never ACKed. If the proxy link is up, go on with it.
                        if not (self._logged_in.is_set() and self._incoming is not None):
                            raise
                        _LOGGER.info("doorbell ring pick-up: no ACK, using the open proxy link anyway")
                        self._call_established.set()
                    await asyncio.wait_for(self._logged_in.wait(), timeout)
                except asyncio.TimeoutError as err:
                    await self._hangup_locked()
                    raise TimeoutError("doorbell ring pick-up: no ACK / proxy link") from err
                return
            if self._dialog is None and self._incoming is None:
                self._pending_ring = None
                self._call_failed = None
                self._call_established.clear()
                self._logged_in.clear()
                dlg = vdp.new_dialog(
                    self.local_ip, self.sip_port, self.phone_user,
                    self.device_ip, self.device_sip_port, self.device_user,
                )
                self._dialog = dlg
                self._emit(EVENT_CALL, "calling")
                sdp = vdp.sdp_offer(self.local_ip, self.audio_port, self.video_port)
                self._sip_send(dlg.invite(sdp), (self.device_ip, self.device_sip_port))
            try:
                await asyncio.wait_for(self._call_established.wait(), timeout)
                if self._call_failed:
                    # Drop a declined call completely, including the proxy link. Otherwise a retry sends the monitor
                    # code on a call that does not exist and the intercom streams on with no call behind it.
                    failed = self._call_failed
                    self._end_call(notify=True)
                    raise ConnectionError(f"doorbell rejected call: {failed}")
                await asyncio.wait_for(self._logged_in.wait(), timeout)
            except asyncio.TimeoutError as err:
                await self._hangup_locked()
                raise TimeoutError("doorbell did not answer / connect to proxy") from err

    async def _pickup_watch(self, t0: float, idr0: int) -> None:
        """A picked-up ring sometimes brings packets but no picture. Then end it and call normally."""
        await asyncio.sleep(5.0)
        new_idr = self.idr_count - idr0
        if new_idr > 0 or self._incoming is None or not self.rtsp.active:
            return
        _LOGGER.info("ring pick-up gave no keyframe; ending the picked-up ring and calling the doorbell normally")
        await self.hangup()
        self.last_ring_at = None  # we answered the ring, it is over: let the normal redial run now
        self._pending_ring = None
        self._schedule_redial()

    async def _auto_video(self) -> None:
        try:
            await self._send_ctrl(vdp.ctrl_open_video(self.mon_code))
        except (TimeoutError, ConnectionError, OSError) as err:
            _LOGGER.debug("auto video after ring failed: %s", err)

    async def start_video(self, timeout: float = 12.0) -> None:
        await self.ensure_call(timeout)
        await self._send_ctrl(vdp.ctrl_open_video(self.mon_code))

    async def _rtsp_play(self, timeout: float = 12.0) -> None:
        """Live view with sound: call, video and sound, each requested only once per call."""
        if self._filler_task is None or self._filler_task.done():
            self._filler_task = self._spawn(self._audio_filler())
        async with self._play_lock:
            self._touch()
            if not (self.call_active and self.proxy_logged_in and self._video_on):
                await self.start_video(timeout)
                for _ in range(40):  # wait up to 4 s for SPS/PPS so the SDP is complete
                    if self._sps and self._pps and self._video_on:
                        break
                    if not self.call_active:
                        break
                    await asyncio.sleep(0.1)
            if not self._audio_on:
                # In the background: go2rtc gives up on a DESCRIBE that takes more than 5 s.
                dlg = self._dialog
                t = self._sound_task
                if t is None or t.done() or self._sound_dialog is not dlg:
                    self._sound_dialog = dlg
                    self._sound_task = self._spawn(self._ask_sound(dlg))

    async def _ask_sound(self, dlg) -> None:
        """Ask the intercom for its sound once per call, shortly after its video started."""
        try:
            while self.call_active and self._dialog is dlg and time.time() - self._video_on_at < _SOUND_AFTER_VIDEO:
                await asyncio.sleep(0.1)
            if not self.call_active or self._dialog is not dlg or self._audio_on:
                return
            try:
                await self._send_ctrl(vdp.ctrl(vdp.SUB_P2T, _SOUND_REQUEST))
                self._audio_on = True
                self._spawn(self._audio_watch(self._dialog, time.time()))
            except (TimeoutError, ConnectionError, OSError) as err:
                _LOGGER.warning("doorbell sound request failed (video still works): %s", err)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("doorbell sound request task error: %s", err)

    async def _audio_watch(self, dialog, asked_at: float) -> None:
        """Ask again while no sound arrives, for up to 60 s.

        Talk-back goes to the port the intercom sends its own sound from, so without sound there is no talk.
        Never hang up here: the intercom then declines calls for about 30 s.
        """
        if self._watch_dialog is dialog and self._watch_task_running:
            return
        self._watch_dialog, self._watch_task_running = dialog, True
        try:
            wait, n = 4.5, 0  # sound takes about 2.5 s to arrive; never ask again before it can
            while time.time() - asked_at < 60:
                await asyncio.sleep(wait)
                wait = 5.0
                if self._dialog is not dialog or not self.call_active or not self.rtsp.active or self._ring_recent():
                    return
                if self._last_audio_at >= asked_at:
                    _LOGGER.info("audio-watch: doorbell sound arrived (after %d re-asks)", n)
                    return
                try:
                    await self._send_ctrl(vdp.ctrl(vdp.SUB_P2T, _SOUND_REQUEST))
                    n += 1
                    _LOGGER.info("audio-watch: no doorbell sound %.1f s after '9#' -> re-ask #%d", time.time() - asked_at, n)
                except (TimeoutError, ConnectionError, OSError) as err:
                    _LOGGER.info("audio-watch: re-ask failed: %s", err)
                    return
            _LOGGER.info("audio-watch: doorbell sound still missing after %d re-asks (60 s)", n)
        finally:
            self._watch_task_running = False

    async def _audio_filler(self) -> None:
        """Feed the viewer silence while the intercom sends no sound, so the audio track never goes dead.

        Real sound always wins: this starts only after 0.3 s without it.
        """
        silence = b"\xff" * 160
        t0 = time.monotonic()
        sent = 0
        while self.rtsp.active or time.monotonic() - t0 < 5.0:  # PLAY may still be finishing when this starts
            sent += 1
            await asyncio.sleep(max(0.0, t0 + sent * 0.02 - time.monotonic()))
            if time.time() - self._last_audio_at < 0.3:
                continue
            now = time.monotonic()
            n = self._norm.get(1)
            if n is None:
                n = self._norm[1] = {"ssrc": None, "out_ssrc": random.randint(1, (1 << 32) - 1).to_bytes(4, "big"),
                                     "seq_off": 0, "ts_off": 0, "in_ts": 0, "out_ts": random.randint(0, 1 << 31),
                                     "out_seq": random.randint(0, 0x7FFF), "wall": now}
            out_seq = (n["out_seq"] + 1) & 0xFFFF
            out_ts = (n["out_ts"] + max(1, int((now - n["wall"]) * 8000))) & 0xFFFFFFFF
            n["out_seq"], n["out_ts"], n["wall"] = out_seq, out_ts, now
            n["ssrc"] = None  # the next real doorbell packet is spliced on after the filler
            self.audio_filler_packets += 1
            self.rtsp.send(1, b"\x80\x00" + out_seq.to_bytes(2, "big") + out_ts.to_bytes(4, "big") + n["out_ssrc"] + silence)

    async def unlock(self, index: int = 1) -> None:
        await self.ensure_call()
        ack = await self._send_ctrl(vdp.ctrl_unlock(index))
        _LOGGER.debug("unlock %d ack %s", index, ack.hex())
        self._spawn(self._unlock_refresh(self._dialog))

    async def _unlock_refresh(self, dlg) -> None:
        """Replace the call after an unlock if the intercom did not end it by itself.

        The first unlock makes it hang up. A second one often does not, and then the picture dies although
        packets keep coming. Only a new call brings it back.
        """
        await asyncio.sleep(_UNLOCK_REFRESH_AFTER)
        if dlg is None or self._dialog is not dlg or not self.rtsp.active or self._ring_recent():
            return  # device already hung up / new call made / nobody watching / real ring
        _LOGGER.info("unlock: device kept the same call %.0f s after the press; replacing it with a fresh call",
                     _UNLOCK_REFRESH_AFTER)
        self._recovered_at = time.time()
        self._video_on_at = time.time()
        await self.hangup()
        self._schedule_redial()

    async def light(self, index: int = 1) -> None:
        await self.ensure_call()
        await self._send_ctrl(vdp.ctrl_light(index))

    async def hangup(self) -> None:
        async with self._lock:
            await self._hangup_locked()

    async def _hangup_locked(self) -> None:
        dlg = self._dialog
        if dlg is not None:
            addr = dlg.remote_addr or (self.device_ip, self.device_sip_port)
            self._sip_send(dlg.bye() if dlg.established else dlg.cancel(), addr)
        inc = self._incoming
        if inc is not None:
            self._sip_send(self._incoming_bye(inc), inc["addr"])
        self._end_call(notify=dlg is not None or inc is not None)

    def _incoming_bye(self, inc: dict[str, str]) -> bytes:
        t = inc["text"]
        frm = vdp.sip_header(t, "From") or ""
        to = vdp.sip_header(t, "To") or ""
        to_tagged = to if ";tag=" in to else f"{to};tag={inc['to_tag']}"
        uri = re.search(r"<([^>]+)>", vdp.sip_header(t, "Contact") or "")
        req_uri = uri.group(1) if uri else f"sip:{self.device_user}@{inc['addr'][0]}:{inc['addr'][1]}"
        return (
            f"BYE {req_uri} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {self.local_ip}:{self.sip_port};branch=z9hG4bK{random.randint(1, 1 << 31):x};rport\r\n"
            "Max-Forwards: 70\r\n"
            f"From: {to_tagged}\r\n"
            f"To: {frm}\r\n"
            f"Call-ID: {vdp.sip_header(t, 'Call-ID')}\r\n"
            "CSeq: 2 BYE\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode()

    def _end_call(self, notify: bool) -> None:
        self._dialog = None
        self._incoming = None
        self._call_established.clear()
        self._call_failed = None
        self._audio_on = False
        self._dev_audio_addr = None
        self._set_video(False)
        for fut in self._pending_acks.values():
            if not fut.done():
                fut.set_exception(ConnectionError("call ended"))
        self._pending_acks.clear()
        if self._proxy_writer is not None:
            self._proxy_writer.close()
            self._proxy_writer = None
        self._logged_in.clear()
        if notify:
            self._emit(EVENT_CALL, "ended")

    async def _stall_loop(self) -> None:
        """After an unlock the intercom sometimes stops sending video without hanging up. Watch for that."""
        while True:
            await asyncio.sleep(0.2)
            try:
                if not (self.rtsp.active and self.call_active and self._video_on and self.last_rtp_at):
                    continue
                gap = time.time() - self.last_rtp_at
                if self._ring_recent():
                    continue
                if self._recover_task is not None and not self._recover_task.done():
                    continue
                if gap < _STALL_AFTER:
                    noidr = time.time() - max(self.last_idr_at, self._video_on_at)
                    if noidr > _NO_KEYFRAME_AFTER:
                        self.stalls += 1
                        _LOGGER.info("doorbell video has had no keyframe for %.1f s (picture dead); recovering (stall #%d)",
                                     noidr, self.stalls)
                        self._recover_task = self._spawn(self._recover_noidr())
                    continue
                self.stalls += 1
                _LOGGER.info("doorbell video stopped %.1f s with the call still up; recovering (stall #%d)", gap, self.stalls)
                self._set_video(False)
                self._recover_task = self._spawn(self._recover_stall())
            except Exception:  # noqa: BLE001
                _LOGGER.exception("stall check failed")

    async def _recover_stall(self) -> None:
        self._recovered_at = time.time()
        # 1) same call, ask for video again (fast, no new call)
        try:
            await asyncio.wait_for(self._send_ctrl(vdp.ctrl_open_video(self.mon_code), timeout=1.5), 2.0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("stall: monitor re-request failed: %s", err)
        for _ in range(15):
            if self._video_on or not self.rtsp.active:
                if self._video_on:
                    _LOGGER.info("stall: video back on the same call")
                return
            await asyncio.sleep(0.1)
        # 2) still nothing: drop this call and redial like after the device's own hang-up
        _LOGGER.info("stall: no video on the same call; hanging up and re-calling")
        await self.hangup()
        self._schedule_redial()

    async def _recover_noidr(self) -> None:
        """Packets keep coming but nothing decodable: ask for video again, then make a new call."""
        t0 = self._recovered_at = time.time()
        try:
            await asyncio.wait_for(self._send_ctrl(vdp.ctrl_open_video(self.mon_code), timeout=1.5), 2.0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("no-keyframe: monitor re-request failed: %s", err)
        for _ in range(15):
            if self.last_idr_at > t0 or not self.rtsp.active:
                if self.last_idr_at > t0:
                    _LOGGER.info("no-keyframe: keyframes back on the same call")
                return
            await asyncio.sleep(0.1)
        _LOGGER.info("no-keyframe: still none; hanging up and re-calling")
        self._video_on_at = time.time()
        await self.hangup()
        self._schedule_redial()

    async def hard_reset(self, why: str = "") -> None:
        """The card reports a picture that has been frozen for 12 s although Home Assistant may see no problem.

        Restart the chain, so the card's own reconnect gets a new RTSP session or a new call. Rate-limited.
        """
        now = time.monotonic()
        if now - self._hard_reset_at < 8 or self._ring_recent():
            return
        idr_age = time.time() - self.last_idr_at if self.last_idr_at else 999.0
        busy = (self._recover_task is not None and not self._recover_task.done()) or \
               (self._redial_task is not None and not self._redial_task.done())
        state = f"rtsp={self.rtsp.diag()} call={self.call_active} video_on={self._video_on} idr_age={idr_age:.1f}"
        if idr_age < 5 and self.call_active:
            # Home Assistant gets good keyframes, so the problem is between HA and the viewer: give it a brand-new RTSP session
            self._hard_reset_at = now
            self.hard_resets += 1
            _LOGGER.info("viewer frozen (%s) but Home Assistant has fresh keyframes; dropping RTSP readers (reset #%d, %s)",
                         why, self.hard_resets, state)
            self.rtsp.drop_clients()
            return
        st = self._sound_task
        if not (self.call_active and self._video_on) or self._play_lock.locked() or (st is not None and not st.done()):
            _LOGGER.info("viewer frozen (%s); call still being set up, leaving it (%s)", why, state)
            return
        if busy or time.time() - self._recovered_at < 10:
            _LOGGER.info("viewer frozen (%s); recovery already running, leaving it (%s)", why, state)
            return
        self._hard_reset_at = now
        self.hard_resets += 1
        _LOGGER.info("viewer frozen (%s); no fresh keyframes in Home Assistant either; new call (reset #%d, %s)", why, self.hard_resets, state)
        self._recovered_at = time.time()
        self._video_on_at = time.time()
        await self.hangup()
        self._schedule_redial()

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            if (self._dialog is None and self._incoming is None) or self._consumers or self.rtsp.active:
                continue
            if time.monotonic() - self._last_activity > self.idle_timeout:
                _LOGGER.debug("idle timeout, hanging up")
                await self.hangup()
