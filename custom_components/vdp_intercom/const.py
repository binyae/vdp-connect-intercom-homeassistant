"""Constants for the VDP Connect intercom integration."""

from __future__ import annotations

DOMAIN = "vdp_intercom"

# Config entry keys
CONF_HOST = "host"                  # doorbell IP
CONF_LOCAL_IP = "local_ip"          # this Home Assistant host's LAN IP (what the doorbell's [server] points to)
CONF_DEVICE_ACCOUNT = "device_account"   # doorbell SIP account, e.g. 640000000000
CONF_PHONE_ACCOUNT = "phone_account"     # "divert"/phone SIP account, e.g. 6e0000000000
CONF_MON_CODE = "mon_code"          # monitor code sent to start video, e.g. 0x34
CONF_SIP_PORT = "sip_port"          # where Home Assistant listens
CONF_DEVICE_SIP_PORT = "device_sip_port"  # where the intercom listens
CONF_PROXY_PORT = "proxy_port"
CONF_AUDIO_PORT = "audio_port"
CONF_VIDEO_PORT = "video_port"
CONF_IDLE_TIMEOUT = "idle_timeout"
CONF_AUTO_ANSWER = "auto_answer"
CONF_RELAY_COUNT = "relay_count"
CONF_RING_POLL = "ring_poll"
CONF_RING_POLL_INTERVAL = "ring_poll_interval"

# Defaults
DEFAULT_MON_CODE = "0x34"
DEFAULT_SIP_PORT = 5068
DEFAULT_PROXY_PORT = 8850
DEFAULT_AUDIO_PORT = 30000
DEFAULT_VIDEO_PORT = 30002
DEFAULT_IDLE_TIMEOUT = 30
DEFAULT_AUTO_ANSWER = False
DEFAULT_RELAY_COUNT = 1
DEFAULT_RING_POLL = False
DEFAULT_RING_POLL_INTERVAL = 3
DEFAULT_DEVICE_SIP_PORT = 5069

MANUFACTURER = "2easy / CDVI"
MODEL = "VDP Connect intercom"

# Events / signals
EVENT_RING = "ring"
SIGNAL_DOORBELL_EVENT = f"{DOMAIN}_event"
SIGNAL_STATE = f"{DOMAIN}_state"
