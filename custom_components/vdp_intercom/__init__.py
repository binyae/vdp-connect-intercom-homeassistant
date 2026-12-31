"""Video intercoms that use the VDP Connect app, fully local.

Home Assistant takes the place of the vendor cloud: a SIP registrar plus the media proxy the intercom
dials into during calls.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, Unauthorized
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import (
    CONF_AUDIO_PORT,
    CONF_AUTO_ANSWER,
    CONF_DEVICE_ACCOUNT,
    CONF_DEVICE_SIP_PORT,
    CONF_HOST,
    CONF_IDLE_TIMEOUT,
    CONF_LOCAL_IP,
    CONF_MON_CODE,
    CONF_PHONE_ACCOUNT,
    CONF_PROXY_PORT,
    CONF_RING_POLL,
    CONF_RING_POLL_INTERVAL,
    CONF_SIP_PORT,
    CONF_VIDEO_PORT,
    DEFAULT_AUDIO_PORT,
    DEFAULT_AUTO_ANSWER,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_MON_CODE,
    DEFAULT_PROXY_PORT,
    DEFAULT_RING_POLL,
    DEFAULT_RING_POLL_INTERVAL,
    DEFAULT_SIP_PORT,
    DEFAULT_VIDEO_PORT,
    DEFAULT_DEVICE_SIP_PORT,
    DOMAIN,
    MANUFACTURER,
    MODEL,
    SIGNAL_DOORBELL_EVENT,
    SIGNAL_STATE,
)
from .call_poller import CallRecordPoller
from .device_config import DeviceConfig
from .session import EVENT_RING, IntercomSession

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


@dataclass
class IntercomData:
    """Runtime data stored on the config entry."""

    session: IntercomSession
    state: dict[str, Any] = field(default_factory=dict)
    device_config: DeviceConfig | None = None
    notify: Any = None  # callback: push a state refresh to all entities
    call_poller: Any = None


type IntercomConfigEntry = ConfigEntry[IntercomData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard card and let it report a frozen picture."""
    version = (await async_get_integration(hass, DOMAIN)).version
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}", str(Path(__file__).parent / "frontend"), False)]
    )
    add_extra_js_url(hass, f"/{DOMAIN}/intercom-card.js?v={version}")
    websocket_api.async_register_command(hass, _ws_viewer_frozen)
    return True


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/viewer_frozen", vol.Required("entity_id"): cv.entity_id}
)
@websocket_api.async_response
async def _ws_viewer_frozen(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """The card has shown a frozen picture for 12 s: restart whatever is stuck."""
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_READ):
        raise Unauthorized(entity_id=msg["entity_id"], permission=POLICY_READ)
    entity = er.async_get(hass).async_get(msg["entity_id"])
    entry = hass.config_entries.async_get_entry(entity.config_entry_id) if entity and entity.config_entry_id else None
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Not an intercom camera")
        return
    await entry.runtime_data.session.hard_reset("reported by the card")
    connection.send_result(msg["id"])


async def async_setup_entry(hass: HomeAssistant, entry: IntercomConfigEntry) -> bool:
    cfg = {**entry.data, **entry.options}
    state: dict[str, Any] = {"call": "idle", "proxy": "disconnected", "video": "off", "registered": False}

    @callback
    def _fire_ring() -> None:
        state["last_ring"] = time.time()
        async_dispatcher_send(hass, f"{SIGNAL_DOORBELL_EVENT}_{entry.entry_id}", "ring")
        async_dispatcher_send(hass, f"{SIGNAL_STATE}_{entry.entry_id}")

    @callback
    def _on_event(event: str, payload: Any) -> None:
        if event == EVENT_RING:
            _fire_ring()
            return
        if event == "registered":
            state["registered"] = bool(payload)
            # The doorbell just (re)booted and registered: re-read its settings.
            rt = getattr(entry, "runtime_data", None)
            if rt is not None and rt.device_config is not None:
                hass.async_create_task(_refresh_device_config(entry))
        else:
            state[event] = payload
        async_dispatcher_send(hass, f"{SIGNAL_STATE}_{entry.entry_id}")

    session = IntercomSession(
        local_ip=cfg[CONF_LOCAL_IP],
        device_ip=cfg[CONF_HOST],
        device_user=cfg[CONF_DEVICE_ACCOUNT],
        phone_user=cfg[CONF_PHONE_ACCOUNT],
        mon_code=cfg.get(CONF_MON_CODE, DEFAULT_MON_CODE),
        sip_port=cfg.get(CONF_SIP_PORT, DEFAULT_SIP_PORT),
        proxy_port=cfg.get(CONF_PROXY_PORT, DEFAULT_PROXY_PORT),
        audio_port=cfg.get(CONF_AUDIO_PORT, DEFAULT_AUDIO_PORT),
        video_port=cfg.get(CONF_VIDEO_PORT, DEFAULT_VIDEO_PORT),
        device_sip_port=cfg.get(CONF_DEVICE_SIP_PORT, DEFAULT_DEVICE_SIP_PORT),
        idle_timeout=cfg.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT),
        auto_answer=cfg.get(CONF_AUTO_ANSWER, DEFAULT_AUTO_ANSWER),
        on_event=_on_event,
    )
    try:
        await session.start()
    except OSError as err:
        raise ConfigEntryNotReady(f"cannot bind local ports: {err}") from err

    device_config = DeviceConfig(cfg[CONF_HOST])
    try:
        await device_config.async_refresh()
    except (OSError, ValueError) as err:
        _LOGGER.warning("Could not read doorbell settings over FTP (%s); settings entities will retry on reboot", err)

    @callback
    def _notify() -> None:
        async_dispatcher_send(hass, f"{SIGNAL_STATE}_{entry.entry_id}")

    entry.runtime_data = IntercomData(session=session, state=state, device_config=device_config, notify=_notify)

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=MANUFACTURER,
        model=MODEL,
        name=entry.title,
    )

    if cfg.get(CONF_RING_POLL, DEFAULT_RING_POLL):
        poller = CallRecordPoller(
            hass, device_config,
            cfg.get(CONF_RING_POLL_INTERVAL, DEFAULT_RING_POLL_INTERVAL),
            _fire_ring,
        )
        poller.start()
        entry.runtime_data.call_poller = poller

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


async def _refresh_device_config(entry: IntercomConfigEntry) -> None:
    cfg = entry.runtime_data.device_config
    try:
        await cfg.async_refresh()
        cfg.reboot_required = False
    except (OSError, ValueError) as err:
        _LOGGER.debug("settings refresh failed: %s", err)
    if entry.runtime_data.notify:
        entry.runtime_data.notify()


async def async_unload_entry(hass: HomeAssistant, entry: IntercomConfigEntry) -> bool:
    if entry.runtime_data.call_poller is not None:
        await entry.runtime_data.call_poller.stop()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await entry.runtime_data.session.stop()
    return ok


async def _async_update_listener(hass: HomeAssistant, entry: IntercomConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


