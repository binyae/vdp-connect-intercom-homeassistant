"""Camera: on-demand live view (MJPEG via ffmpeg) and stills from the doorbell's H.264 RTP."""

from __future__ import annotations

import asyncio
import logging

from aiohttp import web
from haffmpeg.camera import CameraMjpeg
from haffmpeg.tools import IMAGE_JPEG, ImageFrame
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import IntercomConfigEntry
from .entity import IntercomEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: IntercomConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([IntercomCamera(entry)])


class IntercomCamera(IntercomEntity, Camera):
    _attr_translation_key = "camera"
    # Video, sound and talk-back go over RTSP to go2rtc (WebRTC); stills and MJPEG use ffmpeg.
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, entry: IntercomConfigEntry) -> None:
        IntercomEntity.__init__(self, entry)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry.entry_id}_camera"
        self._last_image: bytes | None = None

    async def stream_source(self) -> str | None:
        return self.session.rtsp.url

    @property
    def is_streaming(self) -> bool:
        return self.session.video_active

    async def _ensure_video(self) -> None:
        if not self.session.video_active:
            await self.session.start_video()

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        try:
            await self._ensure_video()
            port, src = await self.session.add_consumer()
        except (TimeoutError, ConnectionError, OSError) as err:
            _LOGGER.warning("Snapshot failed: %s", err)
            return self._last_image
        try:
            frame = ImageFrame(get_ffmpeg_manager(self.hass).binary)
            image = await asyncio.wait_for(frame.get_image(src, output_format=IMAGE_JPEG), timeout=20)
        except (asyncio.TimeoutError, OSError) as err:
            _LOGGER.warning("ffmpeg still capture failed: %s", err)
            image = None
        finally:
            self.session.remove_consumer(port)
        if image:
            self._last_image = image
        elif self._last_image is None:
            _LOGGER.warning("No frame decoded from the doorbell stream (rtp packets so far: %d)", self.session.rtp_video_packets)
        return image or self._last_image

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        try:
            await self._ensure_video()
            port, src = await self.session.add_consumer()
        except (TimeoutError, ConnectionError, OSError) as err:
            _LOGGER.warning("Live view failed: %s", err)
            return None
        stream = CameraMjpeg(get_ffmpeg_manager(self.hass).binary)
        await stream.open_camera(src, extra_cmd="-q:v 4")
        try:
            reader = await stream.get_reader()
            return await async_aiohttp_proxy_stream(self.hass, request, reader, get_ffmpeg_manager(self.hass).ffmpeg_stream_content_type)
        finally:
            await stream.close()
            self.session.remove_consumer(port)
