# VDP Connect intercom for Home Assistant

See, hear, answer and open your building's video intercom from Home Assistant, without the vendor's
cloud. For 2-wire Wi-Fi intercoms that use the **VDP Connect** app (2easy, CDVI and others).

<p align="center"><img src="images/card.png" width="320" alt="The dashboard card: live video, Open door, Speaker and Talk"></p>
<p align="center"><sub>The card, here with a test picture</sub></p>

## What you get

- Live video with sound, and **talk back** to the entrance.
- Open door button.
- Ring event for your own notifications. Opening the card while it rings answers the call.
- A ready dashboard card. It reconnects by itself, because the intercom ends every call after about 36 seconds.
- The intercom's own settings, such as volumes, unlock time and call mode.

> [!WARNING]
> While the intercom points at Home Assistant, **the VDP Connect app stops working**. You change one
> settings file on the intercom, and putting the original back undoes it. At your own risk.

## Will it work with mine?

I have one intercom, a **CDVI / 2easy DX471S**. Others that use the VDP Connect app may work. Check first:

- `ftp <intercom-ip>` lets you in as `root` with an empty password.
- The file `/mnt/nand1-2/Settings/sipcfg.cfg` exists there and mentions `47.91.88.33`.

## Setup

You need Home Assistant 2026.12 or newer, on the same network as the intercom. Give both a fixed IP address.

1. **Save a copy of `sipcfg.cfg`** on your computer. You also need two lines from it: `[account]`
   (starts with `64`) and `[divert]` (starts with `6e`).
2. In HACS, add this page as a custom repository (type: Integration), install it and restart Home Assistant.
3. Under **Settings > Devices & services**, add **VDP Connect Intercom**. Keep the monitor code `0x34`, even if
   `sipcfg.cfg` shows another one.
4. In `sipcfg.cfg`, replace `47.91.88.33` **and** `47.106.104.38` with the IP address of Home Assistant,
   everywhere. Put the file back and restart the intercom. The button **Point intercom at Home
   Assistant** (disabled by default) does the same and keeps a backup on the intercom.
5. Set **Call mode** to **Divert always**, so that a ring reaches Home Assistant at once.
6. Add the card:

   ```yaml
   type: custom:vdp-intercom-card
   camera: camera.intercom_camera
   door: button.intercom_open_door
   ```

For a notification when somebody rings:

```yaml
triggers:
  - trigger: state
    entity_id: event.intercom_doorbell
    not_from: [unavailable, unknown]
    not_to: [unavailable, unknown]
actions:
  - action: notify.mobile_app_my_phone
    data:
      message: Someone is at the door
      data:
        url: /my-dashboard/intercom
```

## If it gets stuck

- **No picture after a Home Assistant restart:** restart the intercom, so that it signs in again.
- **"did not answer":** some units listen on port 5068, not 5069. Change it under **Configure**.
- **No sound:** the intercom mutes a quiet entrance. Try with someone there.
- **They can't hear you:** raise **Talk-back volume** (I use 18) and restart the intercom.
- **No microphone:** browsers allow it only over https. The iPhone app also works without it.

## Good to know

- This is a cleaned-up copy of what I have been running since November 2026.
- The intercom has no password on its FTP and telnet. Keep it off networks you don't trust.

If you try it, please open an issue and tell me your model and what worked.

## How it works

Home Assistant takes the place of the vendor's server. It uses UDP 5068, TCP 8850 and UDP 30000 and 30002. The
protocol is described in [`vdp.py`](custom_components/vdp_intercom/vdp.py).

[MIT](LICENSE). Not connected to CDVI, 2easy or VDP Connect.
