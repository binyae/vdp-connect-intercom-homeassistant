"""Calls, live view, sound, talk-back and recovery, against a simulated intercom."""

from __future__ import annotations

import asyncio
import math

import pytest

from custom_components.vdp_intercom import session as session_module
from custom_components.vdp_intercom import talk_level, vdp

from .conftest import HOST

SPS = b"\x67\x42\x00\x1f\x95\xa8\x28\x0f\x64"
PPS = b"\x68\xce\x3c\x80"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name, value in {"_SOUND_AFTER_VIDEO": 0.05, "_REDIAL_DELAY": 0.05, "_UNLOCK_REFRESH_AFTER": 0.3}.items():
        monkeypatch.setattr(session_module, name, value)


@pytest.fixture
def ready(doorbell):
    """An intercom that sends picture and sound."""
    doorbell.send_picture = doorbell.send_sound = True
    doorbell.session._cache_param(7, SPS)
    doorbell.session._cache_param(8, PPS)
    return doorbell


class Viewer:
    """Minimal RTSP client, the part go2rtc plays."""

    async def open(self, url: str) -> "Viewer":
        self.url, self.cseq, self.packets = url, 0, []
        self.reader, self.writer = await asyncio.open_connection(HOST, int(url.split(":")[2].split("/")[0]))
        return self

    async def request(self, method: str, uri: str = "", headers: str = "") -> tuple[str, str]:
        self.cseq += 1
        self.writer.write(f"{method} {uri or self.url} RTSP/1.0\r\nCSeq: {self.cseq}\r\n{headers}\r\n".encode())
        while (first := await self.reader.readexactly(1)) == b"$":
            await self._packet()
        head = (first + await self.reader.readuntil(b"\r\n\r\n")).decode()
        size = int(head.split("Content-Length: ")[1].split("\r\n")[0])
        return head, (await self.reader.readexactly(size)).decode()

    async def _packet(self) -> None:
        channel, high, low = await self.reader.readexactly(3)
        self.packets.append((channel, await self.reader.readexactly(high << 8 | low)))

    async def play(self) -> str:
        _, sdp = await self.request("DESCRIBE")
        for track in range(3):
            await self.request(
                "SETUP", f"{self.url}/trackID={track}",
                f"Transport: RTP/AVP/TCP;unicast;interleaved={2 * track}-{2 * track + 1}\r\n",
            )
        head, _ = await self.request("PLAY")
        assert " 200 " in head.splitlines()[0]
        return sdp

    async def next(self, channel: int, payload: bytes) -> bytes:
        async with asyncio.timeout(3):
            while True:
                while self.packets:
                    ch, pkt = self.packets.pop(0)
                    if ch == channel and pkt[12:] == payload:
                        return pkt
                assert await self.reader.readexactly(1) == b"$"
                await self._packet()

    def say(self, payload: bytes) -> None:
        pkt = b"\x80\x80\x12\x34" + bytes(8) + payload
        self.writer.write(b"$\x04" + len(pkt).to_bytes(2, "big") + pkt)


@pytest.fixture
async def viewer(ready):
    v = await Viewer().open(ready.session.rtsp.url)
    yield v
    v.writer.close()


async def until(condition) -> None:
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.01)


async def test_picture_and_sound(ready, viewer) -> None:
    sdp = await viewer.play()
    assert "H264/90000" in sdp and "sprop-parameter-sets=" in sdp and "a=sendonly" in sdp
    sound = await viewer.next(2, b"\x55" * 160)
    assert sound[1] & 0x7F == 0  # PCMU instead of the intercom's payload type 49
    ready.picture()
    assert (await viewer.next(0, b"\x41\x00"))[1] & 0x7F == 96
    assert ready.frames == [b"\x02\x000x34#", b"\x04\x009#"]


async def test_talk_goes_back_to_where_the_sound_comes_from(ready, viewer) -> None:
    await viewer.play()
    await viewer.next(2, b"\x55" * 160)
    viewer.say(b"\x10" * 160)
    await until(lambda: ready.voice)
    assert ready.voice[0][:8] == b"\x80" + bytes(7) and len(ready.voice[0]) == 172


async def test_called_again_while_watched(ready, viewer) -> None:
    await viewer.play()
    await viewer.next(2, b"\x55" * 160)
    ready.bye(ready.last_call_id)
    await viewer.next(2, b"\x55" * 160)
    assert len(ready.invites) == 2


async def test_not_called_again_without_viewer(ready, viewer) -> None:
    await viewer.play()
    await viewer.request("TEARDOWN")
    await until(lambda: not ready.session.rtsp.active)
    ready.bye(ready.last_call_id)
    await asyncio.sleep(0.4)
    assert len(ready.invites) == 1


async def test_unlock_is_sent_once_and_the_call_is_renewed(ready, viewer) -> None:
    await viewer.play()
    await ready.session.unlock(1)
    await until(lambda: len(ready.invites) == 2)
    await asyncio.sleep(0.2)
    assert [f for f in ready.frames if f[0] == 1] == [b"\x01\x00\x01\x00"]


@pytest.mark.parametrize("login_first", [True, False])
async def test_viewer_picks_up_a_ring(ready, viewer, login_first) -> None:
    if login_first:
        ready.log_in()
        await until(lambda: ready.session.proxy_logged_in)
    ready.ring()
    await until(lambda: "ring" in ready.events)
    playing = asyncio.create_task(viewer.play())
    await asyncio.sleep(0.05)
    ready._to_session("ACK", "ring-1")
    if not login_first:
        ready.log_in()
    await asyncio.wait_for(playing, 4)
    assert ready.invites == []  # its own call was answered
    assert ready.session.video_active


async def test_frozen_viewer_gets_a_new_stream(ready, viewer) -> None:
    await viewer.play()
    ready.session._saw_idr()
    await ready.session.hard_reset("test")
    assert not ready.session.rtsp.active


def test_final_answer_has_a_valid_to_line() -> None:
    request = "INVITE sip:a SIP/2.0\r\nTo: <sip:a>\r\nCall-ID: 1\r\n\r\n"
    lines = vdp.sip_response(request, 200, "OK").decode().split("\r\n")
    assert any(line.startswith("To: <sip:a>;tag=") for line in lines)
    assert not any("\r" in line or "\n" in line for line in lines)


def _speech(rms: float) -> bytes:
    return bytes(talk_level.lin2ulaw(int(rms * math.sqrt(2) * math.sin(i / 3))) for i in range(160))


@pytest.mark.parametrize("level", [1100, 3000, 9000])
def test_speech_ends_up_above_the_noise_gate(level) -> None:
    talk = talk_level.TalkLevel()
    for _ in range(100):
        out = talk.process(_speech(level))
    assert 5000 < math.sqrt(sum(talk_level.DEC[b] ** 2 for b in out) / len(out)) < 10000


def test_pauses_do_not_change_the_gain() -> None:
    talk = talk_level.TalkLevel()
    for _ in range(100):
        talk.process(_speech(100))
    assert talk.gain == talk.START_GAIN
