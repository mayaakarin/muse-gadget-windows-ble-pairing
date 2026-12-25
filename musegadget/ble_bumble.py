# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Bumble GATT peripheral for Muse Gadget setup on Windows.

The BlueZ transport (ble_server.py in the Linux SDK) replaced with Bumble, a
Python Bluetooth stack, driving a dedicated USB dongle over HCI. The dongle
is detached from the Windows standard Bluetooth stack (WinUSB driver), so
the advertised name and the ATT MTU are this program's, not Windows'.

Implements the same Transport face ble_setup.SetupController expects:
``send_packets`` / ``mtu`` / ``disconnect``, called from the controller's
worker thread, while Bumble runs its asyncio loop on the calling thread
of :meth:`BumbleTransport.run`.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Callable

from musegadget.ble_framing import CHUNK_STAGGER_S

log = logging.getLogger(__name__)

SERVICE_UUID = "7fdd3d1c-38ea-46cf-8b46-314ecf5f240c"
RX_UUID = "4d593029-28a2-4a6e-a1f0-3c2d5e8f9b01"
TX_UUID = "d75dc4ca-7b2b-4e9c-8f0a-1d2e3f4a5b6c"

# Manufacturer data the apps read as the device's paired flag. 0xFFFF is the
# unassigned company id; the value is informational, not authenticated.
# 0x00: not set up yet (the ESP32's LINK_ADV flags byte before setup).
PAIRED_FLAG_COMPANY_ID = 0xFFFF
PAIRED_FLAG_VALUE = 0x00

# Server ATT MTU cap, the BlueZ ExchangeMTU = 256 equivalent. The Android
# app writes negotiatedMtu - 3 bytes with no cap and Android rejects writes
# over 512 bytes, so the server must not agree to 517.
MAX_MTU = 256

# Advertising flags: LE general discoverable, BR/EDR not supported (the
# ESP32's BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP).
_AD_FLAGS = 0x06


def _ad_structure(ad_type: int, data: bytes) -> bytes:
    return bytes([len(data) + 1, ad_type]) + data


def advertising_data() -> bytes:
    """Legacy advertising packet: flags + service UUID + manufacturer data.

    The ESP32 split: the name goes in the scan response, so this fits the
    31-byte legacy limit (3 + 18 + 5 = 26 bytes).
    """
    return (
        _ad_structure(0x01, bytes([_AD_FLAGS]))
        # 128-bit UUIDs go on the air little-endian: the whole value reversed.
        + _ad_structure(0x07, uuid.UUID(SERVICE_UUID).bytes[::-1])
        + _ad_structure(
            0xFF,
            PAIRED_FLAG_COMPANY_ID.to_bytes(2, "little") + bytes([PAIRED_FLAG_VALUE]),
        )
    )


def scan_response_data(local_name: str) -> bytes:
    """Scan response: the complete local name, as the ESP32 sends it."""
    return _ad_structure(0x09, local_name.encode("utf-8"))


class BumbleTransport:
    """Owns the dongle while setup is open; implements the setup Transport.

    ``transport_name`` is a Bumble transport spec such as ``usb:2357:0604``
    (VID:PID of the spare dongle) or ``usb:0``. A prebuilt Bumble ``Device``
    may be injected instead (the virtual-link tests do this); then ``run``
    serves on that device and does not open a transport.
    """

    def __init__(
        self,
        local_name: str,
        on_write: Callable[[bytes], None],
        on_disconnect: Callable[[], None],
        transport_name: str | None = None,
        device=None,
    ) -> None:
        self._local_name = local_name
        self._on_write = on_write
        self._on_disconnect = on_disconnect
        self._transport_name = transport_name
        self._device = device
        self._tx = None
        self._connection = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._lock = threading.Lock()

    # -- Transport (called from the SetupController worker thread) -----------

    def mtu(self) -> int:
        with self._lock:
            connection = self._connection
        if connection is None:
            return MAX_MTU
        return max(23, min(connection.att_mtu, MAX_MTU))

    def send_packets(self, packets: list[bytes]) -> None:
        loop = self._loop
        if loop is None or self._device is None or self._tx is None:
            log.warning("send_packets before the BLE server is up; dropped")
            return
        for i, packet in enumerate(packets):
            if i:
                time.sleep(CHUNK_STAGGER_S)
            future = asyncio.run_coroutine_threadsafe(
                self._device.notify_subscribers(self._tx, packet), loop
            )
            try:
                future.result(timeout=10)
            except Exception:
                log.exception("notification failed")

    def disconnect(self, delay: float) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(
                lambda: loop.call_later(delay, self._disconnect_now)
            )

    # -- Lifecycle --------------------------------------------------------------

    def run(self) -> None:
        """Start advertising and serve until :meth:`stop`. Blocks."""
        asyncio.run(self._serve())

    def stop(self) -> None:
        loop, event = self._loop, self._stop_event
        if loop is not None and event is not None:
            loop.call_soon_threadsafe(event.set)

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        if self._device is not None:
            await self._serve_on_device(self._device)
            return
        from bumble.transport import open_transport

        async with await open_transport(self._transport_name) as hci_transport:
            device = self._make_device(hci_transport)
            await self._serve_on_device(device)

    def _make_device(self, hci_transport):
        from bumble.device import Device
        from bumble.hci import Address

        # A fresh static random address: the identity MAC belongs in
        # get_device_info and the pairing transcript, not on the air, and
        # its top bits are not a valid static random address anyway.
        return Device.with_hci(
            self._local_name,
            Address.generate_static_address(),
            hci_transport.source,
            hci_transport.sink,
        )

    def build_service(self):
        """The setup GATT service; also what the tests inspect."""
        from bumble.gatt import Characteristic, Service
        from bumble.att import Attribute, AttributeValue

        def on_rx_write(connection, value: bytes) -> None:
            self._note_connection(connection)
            self._on_write(bytes(value))

        rx = Characteristic(
            RX_UUID,
            Characteristic.Properties.WRITE
            | Characteristic.Properties.WRITE_WITHOUT_RESPONSE,
            Attribute.Permissions.WRITEABLE,
            AttributeValue(write=on_rx_write),
        )
        self._tx = Characteristic(
            TX_UUID,
            Characteristic.Properties.READ | Characteristic.Properties.NOTIFY,
            Attribute.Permissions.READABLE,
            b"",
        )
        return Service(SERVICE_UUID, [rx, self._tx])

    async def _serve_on_device(self, device) -> None:
        self._device = device
        # Device adds the GAP (name = the name it was built with, which
        # _make_device sets to local_name) and GATT services itself.
        device.name = self._local_name
        device.add_service(self.build_service())
        # The MTU cap: gatt_server answers Exchange MTU with max_mtu.
        device.gatt_server.max_mtu = MAX_MTU
        device.on(device.EVENT_CONNECTION, self._note_connection)
        await device.power_on()
        await device.start_advertising(
            advertising_data=advertising_data(),
            scan_response_data=scan_response_data(self._local_name),
            auto_restart=True,
        )
        log.info("advertising as %s (server max MTU %d)", self._local_name, MAX_MTU)
        try:
            await self._stop_event.wait()
        finally:
            try:
                await device.stop_advertising()
            except Exception:
                log.debug("stop_advertising failed", exc_info=True)
            try:
                await device.power_off()
            except Exception:
                log.debug("power_off failed", exc_info=True)

    # -- Internals (Bumble loop thread) -----------------------------------------

    def _note_connection(self, connection) -> None:
        with self._lock:
            first = self._connection is None
            self._connection = connection
        if first:
            log.info("BLE client connected")
            connection.on(
                connection.EVENT_CONNECTION_ATT_MTU_UPDATE,
                lambda: log.info("ATT MTU %d", connection.att_mtu),
            )
            connection.on(connection.EVENT_DISCONNECTION, self._handle_disconnection)

    def _handle_disconnection(self, reason) -> None:
        with self._lock:
            self._connection = None
        log.info("BLE client disconnected (reason %s)", reason)
        self._on_disconnect()

    def _disconnect_now(self) -> None:
        with self._lock:
            connection = self._connection
        if connection is not None:
            asyncio.ensure_future(connection.disconnect())
