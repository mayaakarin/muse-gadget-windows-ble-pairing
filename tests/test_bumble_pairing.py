import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pair_bumble  # noqa: E402
from musegadget import identity  # noqa: E402
from musegadget.ble_bumble import (  # noqa: E402
    MAX_MTU,
    RX_UUID,
    SERVICE_UUID,
    TX_UUID,
    BumbleTransport,
    advertising_data,
    scan_response_data,
)
from musegadget.ble_framing import ChunkAssembler  # noqa: E402
from musegadget.ble_setup import SetupController  # noqa: E402
from musegadget.pairing import PairingSession  # noqa: E402

DUMMY_SDK_TOKEN = "mgst_" + "A" * 43
DUMMY_MAC = "02:11:22:33:44:55"
BLE_NAME = "MuseGadget334455"


def parse_ad(data: bytes) -> list[tuple[int, bytes]]:
    structures = []
    while data:
        length = data[0]
        structures.append((data[1], data[2:1 + length]))
        data = data[1 + length:]
    return structures


def test_advertising_layout_fits_legacy_packet():
    adv = advertising_data()
    assert len(adv) <= 31
    structures = parse_ad(adv)
    assert [t for t, _ in structures] == [0x01, 0x07, 0xFF]
    assert structures[0][1] == bytes([0x06])  # general discoverable, no BR/EDR
    # 128-bit UUID on the air little-endian (whole value reversed).
    import uuid

    assert structures[1][1] == uuid.UUID(SERVICE_UUID).bytes[::-1]
    assert structures[2][1] == b"\xff\xff\x00"  # company 0xFFFF, not set up

    scan = scan_response_data(BLE_NAME)
    assert len(scan) <= 31
    assert parse_ad(scan) == [(0x09, BLE_NAME.encode())]


def test_mtu_cap_is_256():
    assert MAX_MTU == 256


class FakeTransport:
    def __init__(self):
        self.packets = []

    def send_packets(self, packets):
        self.packets.extend(packets)

    def mtu(self):
        return MAX_MTU

    def disconnect(self, delay):
        pass


class FakeNetwork:
    @staticmethod
    def is_online():
        return True

    @staticmethod
    def current_connection_entry():
        return {"ssid": "Use current connection", "rssi": -40, "secure": False}


def make_controller(transport):
    ident = identity.Identity(DUMMY_MAC)
    pairing = PairingSession(
        node_id=ident.setup_node_id,
        device_id=ident.device_id,
        mac=ident.mac,
        firmware_version="test",
        sdk_token=DUMMY_SDK_TOKEN,
    )
    return SetupController(
        pairing=pairing,
        identity=ident,
        version="test",
        transport=transport,
        network=FakeNetwork(),
        provision=lambda credentials, commit: None,
    )


def test_setup_controller_answers_get_device_info_over_fake_transport():
    transport = FakeTransport()
    controller = make_controller(transport)
    controller.handle_message(b'{"action":"get_device_info"}')
    assembler = ChunkAssembler()
    message = None
    for packet in transport.packets:
        message = assembler.feed(packet) or message
    info = json.loads(message)
    assert info["type"] == "device_info"
    assert info["node_id"] == "gadget-334455"
    assert info["model"] == "hatch_link"
    assert info["pairing_policy"] == "confirm_app"
    assert info["network_ready"] is True


def test_prepare_state_refuses_existing_pairing(tmp_path):
    (tmp_path / "pairing.json").write_text("{}")
    (tmp_path / "sdk_token").write_text(DUMMY_SDK_TOKEN)
    with pytest.raises(pair_bumble.PairingRefusal, match="already exists"):
        pair_bumble.prepare_state(tmp_path)
    assert not (tmp_path / "identity.json").exists()


def test_prepare_state_refuses_missing_sdk_token(tmp_path):
    with pytest.raises(pair_bumble.PairingRefusal, match="sdk_token"):
        pair_bumble.prepare_state(tmp_path)
    assert not (tmp_path / "identity.json").exists()


def test_prepare_state_creates_identity_and_keeps_token(tmp_path):
    (tmp_path / "sdk_token").write_text(DUMMY_SDK_TOKEN)
    prepared = pair_bumble.prepare_state(tmp_path)
    assert prepared.sdk_token == DUMMY_SDK_TOKEN
    assert (tmp_path / "identity.json").is_file()
    assert prepared.identity.ble_name.startswith("MuseGadget")
    assert prepared.identity.setup_node_id.startswith("gadget-")


def test_virtual_gatt_client_get_device_info_and_mtu_cap():
    bumble = pytest.importorskip("bumble")
    from bumble.controller import Controller
    from bumble.device import Device
    from bumble.hci import Address
    from bumble.host import Host
    from bumble.link import LocalLink

    async def scenario():
        link = LocalLink()

        def make(name, address):
            controller = Controller(name, link=link)
            return Device(
                name=name,
                address=Address(address),
                host=Host(controller_source=controller, controller_sink=controller),
            )

        server_dev = make(BLE_NAME, "F0:F1:F2:F3:F4:F5")
        client_dev = make("phone", "F0:F1:F2:F3:F4:F6")
        controller_holder = {}
        transport = BumbleTransport(
            BLE_NAME,
            on_write=lambda packet: controller_holder["c"].on_write(packet),
            on_disconnect=lambda: controller_holder["c"].on_disconnect(),
            device=server_dev,
        )
        controller = make_controller(transport)
        controller_holder["c"] = controller
        controller.start()
        serve = asyncio.create_task(transport._serve())
        try:
            await asyncio.sleep(0.5)
            assert server_dev.is_advertising
            assert server_dev.gatt_server.max_mtu == MAX_MTU

            await client_dev.power_on()
            advertisements = []
            client_dev.on(
                client_dev.EVENT_ADVERTISEMENT, advertisements.append
            )
            await client_dev.start_scanning()
            await asyncio.sleep(1.0)
            await client_dev.stop_scanning()
            seen = [str(a.data) for a in advertisements]
            assert any(SERVICE_UUID.upper() in s for s in seen)
            assert any("company=0xFFFF" in s for s in seen)
            # The virtual controller copies the advertising data into its
            # scan-response reports, so the scan-response name is checked
            # as bytes above and as the GAP name below instead.

            connection = await client_dev.connect(server_dev.static_address)
            client = connection.gatt_client
            # The Android app asks for 517; the server must cap at 256.
            assert await client.request_mtu(517) == MAX_MTU
            assert transport.mtu() == MAX_MTU

            await client.discover_services()
            for service in client.services:
                await client.discover_characteristics([], service)
            gap_name = client.get_characteristics_by_uuid("2A00")[0]
            assert bytes(await client.read_value(gap_name)) == BLE_NAME.encode()
            rx = client.get_characteristics_by_uuid(RX_UUID)[0]
            tx = client.get_characteristics_by_uuid(TX_UUID)[0]
            notes = []
            await client.subscribe(tx, lambda value: notes.append(bytes(value)))
            await client.write_value(rx, b'{"action":"get_device_info"}')
            for _ in range(50):
                await asyncio.sleep(0.1)
                assembler = ChunkAssembler()
                message = None
                for packet in notes:
                    message = assembler.feed(packet) or message
                if message:
                    break
            info = json.loads(message)
            assert info["type"] == "device_info"
            assert info["node_id"] == "gadget-334455"
            assert info["pairing_policy"] == "confirm_app"
            await connection.disconnect()
        finally:
            transport.stop()
            controller.stop()
            await asyncio.wait_for(serve, timeout=10)

    asyncio.run(scenario())


def test_serve_awaits_open_transport(monkeypatch):
    # Regression: open_transport is a coroutine returning the async
    # context manager; the real-dongle path must await it first. The
    # virtual-device test above injects a device and never opens one.
    pytest.importorskip("bumble")
    import bumble.transport

    opened = {}

    class FakeHciTransport:
        async def __aenter__(self):
            opened["entered"] = True
            return self

        async def __aexit__(self, *exc):
            opened["exited"] = True

    async def fake_open_transport(name):
        opened["name"] = name
        return FakeHciTransport()

    monkeypatch.setattr(bumble.transport, "open_transport", fake_open_transport)
    transport = BumbleTransport(
        BLE_NAME,
        on_write=lambda packet: None,
        on_disconnect=lambda: None,
        transport_name="usb:0a12:0001",
    )
    served = []
    monkeypatch.setattr(transport, "_make_device", lambda hci: "device")

    async def fake_serve_on_device(device):
        served.append(device)

    monkeypatch.setattr(transport, "_serve_on_device", fake_serve_on_device)
    asyncio.run(transport._serve())
    assert opened == {
        "name": "usb:0a12:0001",
        "entered": True,
        "exited": True,
    }
    assert served == ["device"]


def _pairing_state(tmp_path):
    (tmp_path / "sdk_token").write_text(DUMMY_SDK_TOKEN)
    return tmp_path


def test_pair_waits_for_enter_before_advertising(tmp_path, monkeypatch, capsys):
    _pairing_state(tmp_path)
    monkeypatch.setattr(pair_bumble.tls, "client_context", lambda: None)
    created = []

    def factory(*args, **kwargs):
        created.append((args, kwargs))
        raise AssertionError("transport must not start before Enter")

    def cancel(prompt):
        assert "Press Enter" in prompt
        raise KeyboardInterrupt

    assert not pair_bumble.pair(
        "usb:0a12:0001",
        tmp_path,
        transport_factory=factory,
        input_fn=cancel,
    )
    out = capsys.readouterr().out
    assert "Dongle: usb:0a12:0001" in out
    assert "SDK token: found" in out
    assert "Existing pairing.json: none" in out
    assert "Aborted before advertising" in out
    assert created == []


def test_pair_open_failure_points_at_winusb(tmp_path, monkeypatch, capsys):
    _pairing_state(tmp_path)
    monkeypatch.setattr(pair_bumble.tls, "client_context", lambda: None)

    class UnopenableTransport:
        _device = None

        def __init__(self, *args, **kwargs):
            pass

        def send_packets(self, packets):
            pass

        def mtu(self):
            return MAX_MTU

        def disconnect(self, delay):
            pass

        def run(self):
            raise RuntimeError("no such device")

        def stop(self):
            pass

    with pytest.raises(pair_bumble.PairingRefusal, match="WinUSB in Zadig"):
        pair_bumble.pair(
            "usb:0a12:0001",
            tmp_path,
            transport_factory=UnopenableTransport,
            input_fn=lambda prompt: "",
        )
    out = capsys.readouterr().out
    assert "Waiting for pairing: select MuseGadget" in out
    assert "Pairing did not complete" not in out


def test_print_connection_set_reads_files_back(tmp_path, capsys):
    _pairing_state(tmp_path)
    prepared = pair_bumble.prepare_state(tmp_path)
    (tmp_path / "pairing.json").write_text(json.dumps({
        "access_token": "dummy-access",
        "refresh_token": "dummy-refresh",
        "access_token_saved_at": 1,
        "node_id": prepared.identity.setup_node_id,
    }))
    pair_bumble.print_connection_set(prepared)
    out = capsys.readouterr().out
    assert "Pairing complete." in out
    assert f"Connection set ready in {tmp_path}" in out
    assert "identity.json" in out
    assert "pairing.json" in out
    assert "sdk_token" in out
    assert "dummy-access" not in out
