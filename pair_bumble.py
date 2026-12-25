"""Pair this PC with the Muse app over BLE, without an issuer.

The pairing protocol logic is the Linux SDK's (musegadget/pairing.py and
ble_setup.py, confirm_app: no physical button, Wi-Fi fields ignored). Only
the transport differs: Bumble, a Python Bluetooth stack, drives a spare USB
Bluetooth dongle over HCI, so the Windows standard Bluetooth stack and its
name/MTU limits are not involved. The dongle must first be detached from
that stack by assigning it the WinUSB driver (the user's manual step, on
the spare dongle only; see README.md).

Place the SDK token in the pairing state directory first (default
./state-pairing), then run:

    py pair_bumble.py usb:2357:0604

with the dongle's VID:PID. The program shows what it found and waits for
Enter before advertising. identity.json is created in the state directory
if absent; pairing.json is saved there only after the app's credentials
verify, and an existing pairing.json is never overwritten. On success it
reads the connection set back and prints where it is ready.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from musegadget import __version__, config, identity, muse_api, tls  # noqa: E402
from musegadget.ble_bumble import BumbleTransport  # noqa: E402
from musegadget.ble_setup import Credentials, ProvisionFailed, SetupController  # noqa: E402
from musegadget.pairing import PairingSession  # noqa: E402

log = logging.getLogger("windows-gadget-pair")

SETUP_WINDOW_S = 600
BLE_SHUTDOWN_DELAY_S = 1.5
DEFAULT_STATE_DIR = ROOT / "state-pairing"


class PairingRefusal(Exception):
    """A clear refusal before anything is advertised or written."""


@dataclass(frozen=True)
class PreparedState:
    state_dir: Path
    identity: identity.Identity
    sdk_token: str


class PcNetwork:
    """The setup network face, without Linux nmcli.

    The PC is already online through its own connection; Wi-Fi setup is
    not a thing here. The app is offered the one open "current connection"
    entry and whatever Wi-Fi fields come back are ignored by ble_setup.
    """

    @staticmethod
    def is_online(timeout: float = 5.0) -> bool:
        host = urlsplit(muse_api.API_BASE).hostname or "api.muse.ai"
        try:
            with socket.create_connection((host, 443), timeout=timeout):
                return True
        except OSError:
            return False

    @staticmethod
    def current_connection_entry() -> dict:
        return {"ssid": "Use current connection", "rssi": -40, "secure": False}


def prepare_state(state_dir: Path) -> PreparedState:
    """Refuse early, then load-or-create the identity in ``state_dir``.

    Refuses when pairing.json already exists there (the current identity
    set must not be endangered) and when no sdk_token file is placed
    there. The token is read from that file only, never the environment,
    so the set that pairs is the set on disk.
    """
    state_dir = Path(state_dir)
    if (state_dir / config.PAIRING_FILE).exists():
        raise PairingRefusal(
            f"{state_dir / config.PAIRING_FILE} already exists; refusing to "
            "overwrite an existing pairing. Use a fresh --state-dir for a "
            "new pairing set."
        )
    token_path = state_dir / config.SDK_TOKEN_FILE
    if not token_path.is_file():
        raise PairingRefusal(
            f"missing {token_path}; place the SDK token there first "
            "(the file named sdk_token, from gadgets.muse.ai)."
        )
    os.environ.pop(config.SDK_TOKEN_ENV, None)
    try:
        sdk_token = config.sdk_token(state_dir)
    except ValueError as exc:
        raise PairingRefusal(str(exc)) from None
    if not sdk_token:
        raise PairingRefusal(f"{token_path} is empty; place the SDK token there first.")
    ident = identity.load_or_create(state_dir)
    return PreparedState(state_dir=state_dir, identity=ident, sdk_token=sdk_token)


def verify_and_save(
    credentials: Credentials,
    commit: Callable[[Callable[[], bool]], bool],
    *,
    sdk_token: str,
    node_id: str,
    state_dir: Path,
    fetch_vms: Callable = muse_api.fetch_vms_with_status,
) -> None:
    """pair.py's credential check and save, aimed at ``state_dir``."""
    api_url = credentials.api_url if credentials.api_url.startswith("https://") else ""
    api_url_v2 = credentials.api_url_v2 if credentials.api_url_v2.startswith("https://") else ""
    vms, status = fetch_vms(credentials.access_token, muse_api.api_root(api_url_v2))
    if not vms:
        log.warning("device token check failed (HTTP %s, %d VMs)", status, len(vms))
        raise ProvisionFailed("auth_failed")

    record = {
        "access_token": credentials.access_token,
        "refresh_token": credentials.refresh_token,
        "token_type": "device",
        "username": credentials.username,
        "api_url": api_url,
        "api_url_v2": api_url_v2,
        "noise_host": credentials.noise_host,
        "access_token_saved_at": int(time.time()),
        # Muse records the SDK token only at pairing; see Service.
        "sdk_token_hint": config.sdk_token_hint(sdk_token),
        "node_id": node_id,
    }
    if credentials.preferred_vm_id:
        record["preferred_vm_id"] = credentials.preferred_vm_id

    def save() -> bool:
        # A pairing.json appearing since prepare_state() is not ours to
        # replace, even at commit time.
        if (state_dir / config.PAIRING_FILE).exists():
            return False
        config.save_pairing(record, state_dir)
        return True

    if not commit(save):
        raise ProvisionFailed("error_storage")


def print_preflight(transport_name: str, prepared: PreparedState) -> None:
    """Show the dongle and state set that are about to be used."""
    ident = prepared.identity
    print(f"Dongle: {transport_name}")
    print(f"State directory: {prepared.state_dir}")
    print("SDK token: found")
    print("Existing pairing.json: none")
    print(f"Device name: {ident.ble_name}")
    print(f"Node ID: {ident.setup_node_id}")


def verify_connection_set(prepared: PreparedState) -> None:
    """Read the finished set back without printing credential values."""
    state_dir = prepared.state_dir
    missing = [
        name
        for name in (config.IDENTITY_FILE, config.PAIRING_FILE, config.SDK_TOKEN_FILE)
        if not (state_dir / name).is_file()
    ]
    if missing:
        raise PairingRefusal(
            "pairing reported complete, but these files are missing in "
            f"{state_dir}: {', '.join(missing)}"
        )
    stored_identity = config.load_json(config.IDENTITY_FILE, state_dir) or {}
    if stored_identity.get("mac") != prepared.identity.mac:
        raise PairingRefusal(
            f"{state_dir / config.IDENTITY_FILE} does not match the paired identity"
        )
    pairing = config.load_json(config.PAIRING_FILE, state_dir)
    problem = config.pairing_problem(pairing)
    if problem:
        raise PairingRefusal(
            f"{state_dir / config.PAIRING_FILE} could not be read back: {problem}"
        )
    if pairing.get("node_id") != prepared.identity.setup_node_id:
        raise PairingRefusal(
            f"{state_dir / config.PAIRING_FILE} is for a different node ID"
        )
    if not config.sdk_token(state_dir):
        raise PairingRefusal(f"{state_dir / config.SDK_TOKEN_FILE} is empty")


def print_connection_set(prepared: PreparedState) -> None:
    verify_connection_set(prepared)
    print("Pairing complete.")
    print(f"Connection set ready in {prepared.state_dir}")
    print(f"  {config.IDENTITY_FILE}")
    print(f"  {config.PAIRING_FILE}")
    print(f"  {config.SDK_TOKEN_FILE}")
    print(f"Node ID: {prepared.identity.setup_node_id}")


def pair(
    transport_name: str,
    state_dir: Path = DEFAULT_STATE_DIR,
    timeout_s: int = SETUP_WINDOW_S,
    transport_factory: Callable[..., BumbleTransport] = BumbleTransport,
    *,
    confirm: bool = True,
    input_fn: Callable[[str], str] = input,
    verbose: bool = False,
) -> bool:
    """Open BLE setup until the app pairs or ``timeout_s`` passes.

    Returns True when paired. Raises PairingRefusal before advertising
    when the state directory is not safe to pair into.
    """
    prepared = prepare_state(state_dir)
    tls.client_context()  # raises TrustStoreError before any pairing
    ident = prepared.identity
    pairing = PairingSession(
        node_id=ident.setup_node_id,
        device_id=ident.device_id,
        mac=ident.mac,
        firmware_version=__version__,
        sdk_token=prepared.sdk_token,
    )
    print_preflight(transport_name, prepared)
    if confirm:
        try:
            input_fn("Press Enter to start advertising, or Ctrl+C to cancel: ")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted before advertising. No pairing was created.")
            return False
    completed = threading.Event()
    controller: SetupController | None = None
    transport = transport_factory(
        ident.ble_name,
        on_write=lambda packet: controller.on_write(packet),
        on_disconnect=lambda: controller.on_disconnect(),
        transport_name=transport_name,
    )

    def finish() -> None:
        completed.set()
        threading.Timer(BLE_SHUTDOWN_DELAY_S, transport.stop).start()

    controller = SetupController(
        pairing=pairing,
        identity=ident,
        version=__version__,
        transport=transport,
        network=PcNetwork(),
        provision=lambda credentials, commit: verify_and_save(
            credentials,
            commit,
            sdk_token=prepared.sdk_token,
            node_id=ident.setup_node_id,
            state_dir=prepared.state_dir,
        ),
        on_complete=finish,
    )
    window = threading.Timer(timeout_s, transport.stop)
    window.daemon = True
    print(
        f"Waiting for pairing: select {ident.ble_name} in the Muse app "
        f"({timeout_s}s, Ctrl+C to cancel)"
    )
    controller.start()
    window.start()
    try:
        transport.run()
    except KeyboardInterrupt:
        print("\nAborted.")
    except Exception as exc:
        if completed.is_set():
            raise
        if verbose:
            log.exception("BLE transport failed")
        if getattr(transport, "_device", None) is None:
            raise PairingRefusal(
                f"could not open {transport_name}. Check that this dongle is "
                "assigned to WinUSB in Zadig, that the VID:PID is correct, "
                "and that no other program is using it. "
                f"({type(exc).__name__}: {exc})"
            ) from None
        raise PairingRefusal(
            f"BLE pairing failed ({type(exc).__name__}: {exc}). "
            "Run again with --verbose for details."
        ) from None
    finally:
        window.cancel()
        controller.stop()
    if completed.is_set():
        print_connection_set(prepared)
        return True
    if (prepared.state_dir / config.PAIRING_FILE).exists():
        print(
            "Pairing did not report complete, but pairing.json exists in "
            f"{prepared.state_dir}. Check it before using or replacing it."
        )
    else:
        print(
            "Pairing did not complete. No pairing.json was created in "
            f"{prepared.state_dir}."
        )
    return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pair this PC with the Muse app over a spare USB "
        "Bluetooth dongle (Bumble, no Windows standard Bluetooth stack)"
    )
    parser.add_argument(
        "transport",
        help="Bumble USB transport for the spare dongle, e.g. usb:2357:0604 "
        "(VID:PID; usb:0 picks the first dongle and may open the wrong radio)",
    )
    parser.add_argument(
        "--state-dir",
        default=str(DEFAULT_STATE_DIR),
        help="pairing state directory holding sdk_token; identity.json is "
        "created there and pairing.json saved there (default: ./state-pairing)",
    )
    parser.add_argument("--timeout", type=int, default=SETUP_WINDOW_S,
                        help="setup window seconds (default 600)")
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    args = parser.parse_args()
    if not args.transport.startswith("usb:"):
        parser.error(
            "transport must be a Bumble USB spec such as usb:2357:0604 "
            "(the spare dongle's VID:PID)"
        )
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.transport in ("usb:0", "usb:"):
        print(
            "Warning: usb:0 opens the first dongle. Specify usb:VID:PID so "
            "it does not grab your daily-use radio.",
            file=sys.stderr,
        )
    try:
        paired = pair(
            args.transport,
            Path(args.state_dir),
            timeout_s=args.timeout,
            verbose=args.verbose,
        )
    except PairingRefusal as exc:
        print(f"Aborted: {exc}", file=sys.stderr)
        return 2
    return 0 if paired else 1


if __name__ == "__main__":
    raise SystemExit(main())
