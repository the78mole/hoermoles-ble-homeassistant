"""Extracting the Hoermann payloads from an advertisement."""

from __future__ import annotations

from custom_components.hoermoles_ble.const import MANUFACTURER_ID
from custom_components.hoermoles_ble.coordinator import hoermann_payloads

from .conftest import long_packet, merged_raw, service_info, short_packet


def test_payload_without_raw_data() -> None:
    assert hoermann_payloads(service_info(long_packet())) == [long_packet()]


def test_both_payloads_from_merged_raw_data() -> None:
    short, long = short_packet(), long_packet()
    # manufacturer_data keeps only the last payload of the company id
    assert hoermann_payloads(service_info(long, raw=merged_raw(short, long))) == [short, long]


def test_raw_data_without_hoermann_payload_falls_back() -> None:
    other_company = bytes([5, 0xFF]) + (MANUFACTURER_ID + 1).to_bytes(2, "little") + b"\x01\x02"
    assert hoermann_payloads(service_info(long_packet(), raw=b"\x02\x01\x06" + other_company)) == [long_packet()]


def test_truncated_raw_data_keeps_complete_structures() -> None:
    short, long = short_packet(), long_packet()
    raw = merged_raw(short, long)
    # cut into the long packet: the short one is complete, the long one is dropped
    assert hoermann_payloads(service_info(long, raw=raw[:-5])) == [short]
    # zero-length padding ends the walk
    assert hoermann_payloads(service_info(long, raw=raw + b"\x00\x00")) == [short, long]
