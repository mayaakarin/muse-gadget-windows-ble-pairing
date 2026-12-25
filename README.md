# Windows BLE pairing only

Pair a Windows PC with the Muse app over BLE, without WSL and without the
Windows Bluetooth stack.

![How it works](windows-ble-pairing-mechanism-en-v3.png)

This tool is only the pairing entrance. It creates a connection set:

- `identity.json`
- `pairing.json`
- `sdk_token`

Normal operation is a separate program. Copy the finished set into that
program; the Bluetooth dongle is only needed while pairing.

The pairing logic is the Linux SDK's. Only the BLE transport is replaced:
[Bumble](https://github.com/google/bumble), a Python Bluetooth stack, drives
a USB Bluetooth dongle directly over HCI. The advertised name and ATT MTU
are therefore this program's, not Windows'.

This is an unofficial community tool. It is not made, endorsed, or supported
by Meta.

## Verified

- Windows PC
- Python 3.15 via the `py` launcher
- CSR8510 Bluetooth dongle, `0a12:0001`
- Bumble 0.0.236 (pinned in `requirements.txt`)
- Pairing completed with the Muse app on 2026-12-26

Other dongles may work, but they have not been verified here. Bumble is
alpha software, so its version is pinned.

## Procedure

### 1. Detach the dongle from the Windows Bluetooth stack

Start [Zadig](https://zadig.akeo.ie/), then choose **Options → List All
Devices**. Select the target dongle and check its USB ID; do not trust the
display name alone. Choose **WinUSB** and press **Replace Driver**.

![Zadig Options with List All Devices and Advanced Mode checked](windows-ble-pairing-zadig-options-v1.png)

![Zadig showing CSR8510 A10 with USB ID 0A12 0001](windows-ble-pairing-zadig-device-v6.png)

In the USB ID row, the left value is the VID and the right value is the PID.
The second screenshot was taken after conversion, so both sides already
show WinUSB and the button reads Reinstall Driver. Before conversion,
choose WinUSB on the right and press Replace Driver.

When the dongle disappears from the Bluetooth list in Device Manager, the
assignment has taken effect.

With two dongles, the daily-use one stays on the Windows Bluetooth stack and
only the target dongle is detached. With one dongle, the mechanism is the
same; that dongle simply stops being a Windows Bluetooth adapter until the
driver is restored.

### 2. Install and place the SDK token

Open PowerShell in this folder and run:

```powershell
py -m pip install -r requirements.txt
mkdir state-pairing
```

Create a file named `sdk_token` in `state-pairing`. The file name is
`sdk_token`, with no extension; watch out for `sdk_token.txt`.

Its contents are only your own SDK token from gadgets.muse.ai, on one line:

```text
<your sdk_token>
```

It is not JSON and not `sdk_token=...`. Do not add quotes.

Never commit `state-pairing`, `sdk_token`, `pairing.json`, or
`identity.json` to Git.

### 3. Pair

```powershell
py pair_bumble.py usb:0a12:0001
```

Use your dongle's VID:PID instead of `0a12:0001`.

The program first shows the dongle, state directory, whether the SDK token
was found, the device name, and the node ID. Press **Enter** to start
advertising, or **Ctrl+C** to cancel.

Then select the shown `MuseGadgetXXXXXX` in the Muse app and confirm. There
is no physical button. At the Wi-Fi step, choose **Use current connection**.
The PC's network settings are not changed, and the Wi-Fi fields are ignored.

On success, the program reads the files back and prints where the connection
set is ready.

## Command

```text
py pair_bumble.py usb:VID:PID [--state-dir PATH] [--timeout SECONDS] [--verbose]
```

| Argument | Meaning | When omitted |
| --- | --- | --- |
| `usb:VID:PID` | Required. The target Bluetooth dongle. | The command does not start. |
| `--state-dir PATH` | Folder holding `sdk_token`; `identity.json` and `pairing.json` are saved there. | `state-pairing` beside `pair_bumble.py` |
| `--timeout SECONDS` | Pairing window in seconds. | `600` |
| `--verbose` | Show Bumble debug logging. | Normal logging only |

`usb:0` opens the first dongle Bumble finds. It may grab the daily-use
radio, so specifying `usb:VID:PID` is recommended.

### Making another connection set

An existing `pairing.json` is never overwritten. To make another set, use a
fresh state directory and place an `sdk_token` there:

```powershell
mkdir state-pairing2
# place the SDK token at state-pairing2\sdk_token
py pair_bumble.py usb:0a12:0001 --state-dir .\state-pairing2
```

## Rollback

The converted dongle is no longer under Bluetooth in Device Manager. Look
under **Universal Serial Bus devices** instead.

1. Right-click the dongle there and choose **Uninstall device**.
2. Check **Attempt to remove the driver for this device**, then uninstall.
3. Choose **Action → Scan for hardware changes**, or unplug and replug it.

Windows then reinstalls its standard Bluetooth driver, and the dongle
returns to the Bluetooth list. If the driver-removal checkbox is left
unchecked, the WinUSB assignment remains and the dongle comes back as a
Universal Serial Bus device.

## License

Apache License 2.0. See `LICENSE`.
