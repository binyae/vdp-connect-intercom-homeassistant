"""Setup form and the settings file of the intercom."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vdp_intercom import async_setup_entry
from custom_components.vdp_intercom.const import DOMAIN
from custom_components.vdp_intercom.device_config import SIPCFG_BACKUP, SIPCFG_FILE, DeviceConfig

SETUP = {
    "host": "127.0.0.1", "local_ip": "127.0.0.1", "device_account": "640000000000",
    "phone_account": "6e0000000000", "mon_code": "0x34",
}
SIPCFG = """[server] = 47.91.88.33:5068
[port] = 5069
[VTK_AUTO_REG_SERVER_IPADD1] = 47.106.104.38
[VTK_AUTO_REG_SERVER_IP1] = 47.106.104.38:5068
[VTK_AUTO_REG_SERVER_IP2] = 47.91.88.33:5068
"""


async def test_setup_form(hass, socket_enabled) -> None:
    with (
        patch("homeassistant.config_entries.ConfigEntries.async_setup", return_value=True),
        patch("homeassistant.setup.async_process_deps_reqs", AsyncMock()),
        patch("homeassistant.config_entries.async_process_deps_reqs", AsyncMock()),
        patch("custom_components.vdp_intercom.config_flow._guess_local_ip", return_value="127.0.0.1"),
        patch("custom_components.vdp_intercom.config_flow.DEFAULT_SIP_PORT", 0),
        patch("custom_components.vdp_intercom.config_flow.DEFAULT_PROXY_PORT", 0),
    ):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(form["flow_id"], SETUP | {"device_sip_port": 5068})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["device_sip_port"] == 5068


@pytest.mark.parametrize(("options", "port"), [({}, 5069), ({"device_sip_port": 5068}, 5068)])
async def test_port_reaches_the_session(hass, options, port) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=SETUP, options=options)
    entry.add_to_hass(hass)
    base = "custom_components.vdp_intercom"
    with (
        patch(f"{base}.IntercomSession") as session, patch(f"{base}.DeviceConfig") as config,
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        session.return_value.start = AsyncMock()
        config.return_value.async_refresh = AsyncMock()
        assert await async_setup_entry(hass, entry)
    assert session.call_args.kwargs["device_sip_port"] == port


async def test_server_change_and_way_back() -> None:
    files = {SIPCFG_FILE: SIPCFG.encode()}
    config = DeviceConfig("192.0.2.1")
    config._read, config._write = files.__getitem__, files.__setitem__
    config._exists = files.__contains__
    await config.async_point_sip_server("192.0.2.20")
    text = files[SIPCFG_FILE].decode()
    assert "47." not in text and text.count("192.0.2.20") == 4 and "[port] = 5069" in text
    await config.async_restore_vendor_cloud()
    assert files[SIPCFG_FILE] == files[SIPCFG_BACKUP] == SIPCFG.encode()


async def test_way_back_without_backup_changes_nothing() -> None:
    config = DeviceConfig("192.0.2.1")
    config._exists = lambda path: False
    with pytest.raises(OSError):
        await config.async_restore_vendor_cloud()
