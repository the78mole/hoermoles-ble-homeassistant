"""Passive data plane: the drive's state, read from its BLE advertisement.

No connection and no key needed. The drive splits its advertisement across a
short "status" packet and a long packet (position, maintenance, serial), and
Home Assistant hands us one manufacturer-data payload per advertisement - so
the latest payload of each kind is kept and both are parsed together, exactly
what `AdvertisementInfo.from_scan` expects. An idle drive sends only the long
packet for minutes on end, hence the status flags can be old; see `moving`.

Some scanners (e.g. Shelly BLE scanners) forward the advertisement and its scan
response as one raw blob. Both carry manufacturer data under the same company
id, and the parsed `manufacturer_data` dict then keeps only the last one - so
the packets are taken from the raw AD structures when there are any, see
`hoermann_payloads`.
"""

from __future__ import annotations

import logging
import time

from hoermoles_ble import AdvertisementInfo
from hoermoles_ble.advertisement import LONG_PACKET_MIN_LEN
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.passive_update_coordinator import PassiveBluetoothDataUpdateCoordinator
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later

from .const import (
    CONF_PRODUCT_CLASS,
    CONF_PRODUCT_ID,
    CONF_PRODUCT_NAME,
    CONF_SERIAL_NO,
    DOMAIN,
    MANUFACTURER_ID,
    POSITION_SETTLE_TIME,
    STATUS_PACKET_TTL,
)

_LOGGER = logging.getLogger(__name__)

_AD_TYPE_MANUFACTURER_DATA = 0xFF


def hoermann_payloads(service_info: BluetoothServiceInfoBleak) -> list[bytes]:
    """Every Hoermann manufacturer-data payload of one advertisement, in order.

    Walks the raw AD structures when the scanner provides them, because a
    merged advertisement + scan response carries two payloads under the same
    company id and `manufacturer_data` holds only one of them. Falls back to
    `manufacturer_data` when there is no raw data or it holds no Hoermann payload.
    """
    payloads: list[bytes] = []
    if raw := service_info.raw:
        index = 0
        while index < len(raw):
            length = raw[index]
            end = index + 1 + length
            if length == 0 or end > len(raw):
                break
            if (
                raw[index + 1] == _AD_TYPE_MANUFACTURER_DATA
                and length >= 3
                and int.from_bytes(raw[index + 2 : index + 4], "little") == MANUFACTURER_ID
            ):
                payloads.append(bytes(raw[index + 4 : end]))
            index = end
    if not payloads and (payload := service_info.manufacturer_data.get(MANUFACTURER_ID)) is not None:
        payloads.append(payload)
    return payloads


class HoermolesCoordinator(PassiveBluetoothDataUpdateCoordinator):
    """Accumulates the two advertisement packets of one drive."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        assert entry.unique_id is not None
        super().__init__(
            hass,
            _LOGGER,
            entry.unique_id,
            BluetoothScanningMode.PASSIVE,
            # Advertisements from non-connectable proxies are just as good for
            # the sensors; control looks for a connectable path separately.
            connectable=False,
        )
        self.entry = entry
        self.product_class: int | None = entry.data.get(CONF_PRODUCT_CLASS)
        self.info: AdvertisementInfo | None = None
        self._short_packet: bytes | None = None
        self._short_packet_time = 0.0
        self._long_packet: bytes | None = None
        self._position: float | None = None
        self._position_time = 0.0
        self.direction = 0  # +1 opening, -1 closing, 0 unknown/idle
        self._cancel_recheck: CALLBACK_TYPE | None = None

    @property
    def position(self) -> float | None:
        return self.info.opening_progress_percent if self.info else None

    @property
    def status_fresh(self) -> bool:
        return self._short_packet is not None and time.monotonic() - self._short_packet_time < STATUS_PACKET_TTL

    @property
    def moving(self) -> bool | None:
        """The status packet's `in_action` flag while it is fresh, otherwise
        whether the position changed recently. None until anything is known."""
        if self.info is None:
            return None
        if self.status_fresh and self.info.in_action is not None:
            return self.info.in_action
        if self._position is None:
            return None
        return time.monotonic() - self._position_time < POSITION_SETTLE_TIME

    @callback
    def _async_handle_bluetooth_event(self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange) -> None:
        if payloads := hoermann_payloads(service_info):
            for payload in payloads:
                if len(payload) >= LONG_PACKET_MIN_LEN:
                    self._long_packet = payload
                else:
                    self._short_packet = payload
                    self._short_packet_time = time.monotonic()
            self._update_info(service_info.rssi)
            self._schedule_recheck()
        super()._async_handle_bluetooth_event(service_info, change)

    def _schedule_recheck(self) -> None:
        """Bluetooth only calls back on *changed* advertisements, and a resting
        drive repeats the same long packet - so nothing would ever tell the
        entities that the door stopped. Re-evaluate at the next point where the
        status packet goes stale or the position counts as settled."""
        if self._cancel_recheck is not None:
            self._cancel_recheck()
            self._cancel_recheck = None
        now = time.monotonic()
        deadlines = [
            deadline
            for deadline in (
                self._short_packet_time + STATUS_PACKET_TTL if self._short_packet is not None else 0.0,
                self._position_time + POSITION_SETTLE_TIME if self._position is not None else 0.0,
            )
            if deadline > now
        ]
        if deadlines:
            self._cancel_recheck = async_call_later(self.hass, min(deadlines) - now + 0.1, self._async_recheck)

    @callback
    def _async_recheck(self, _now) -> None:
        self._cancel_recheck = None
        self.async_update_listeners()
        self._schedule_recheck()

    @callback
    def _async_stop(self) -> None:
        if self._cancel_recheck is not None:
            self._cancel_recheck()
            self._cancel_recheck = None
        super()._async_stop()

    def _update_info(self, rssi: int) -> None:
        payloads = [p for p in (self._short_packet, self._long_packet) if p is not None]
        info = AdvertisementInfo.from_scan(self.address, rssi, payloads, product_class=self.product_class)
        self.info = info

        position = info.opening_progress_percent
        if position is not None and position != self._position:
            if self._position is not None:
                self.direction = 1 if position > self._position else -1
            self._position = position
            self._position_time = time.monotonic()

        if info.product_class is not None and info.product_class != self.product_class:
            self.product_class = info.product_class
            self._remember_product(info)

    def _remember_product(self, info: AdvertisementInfo) -> None:
        """Persist product data learned from a full parse, so the long packet
        alone can be parsed after a restart, and fill in the device entry."""
        data = {
            **self.entry.data,
            CONF_PRODUCT_CLASS: info.product_class,
            CONF_PRODUCT_ID: info.product_id,
            CONF_PRODUCT_NAME: info.product_name or self.entry.data.get(CONF_PRODUCT_NAME),
            CONF_SERIAL_NO: str(info.serial_no) if info.serial_no is not None else self.entry.data.get(CONF_SERIAL_NO),
        }
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        registry = dr.async_get(self.hass)
        if device := registry.async_get_device_by_identifier((DOMAIN, self.address), self.entry.entry_id):
            registry.async_update_device(
                device.id,
                model=data[CONF_PRODUCT_NAME],
                serial_number=data[CONF_SERIAL_NO],
            )
