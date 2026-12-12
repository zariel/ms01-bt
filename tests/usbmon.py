"""Extracts the MediaTek bring-up from a usbmon capture, as the test oracle.

Captures are classic pcap files with the memory-mapped Linux USB header
(LINKTYPE_USB_LINUX_MMAPPED).
"""

from __future__ import annotations

import dataclasses
import pathlib
import struct

PCAP_HEADER_SIZE = 24
RECORD_HEADER_SIZE = 16
USBMON_HEADER = struct.Struct('<QcBBBHccqiiII')
USBMON_HEADER_SIZE = 64
XFER_CONTROL = 2

LEGACY_CHIP_ID_READ = ('read', 0xC0, 0x63, 0x8000, 0x0008, 4)
WMT_OPCODE = b'\x6f\xfc'
WMT_FUNC_CTRL = 0x06


@dataclasses.dataclass(frozen=True)
class Bringup:
    # The chip's view of the host, in order: ('read', bmRequestType, bRequest,
    # wValue, wIndex, wLength), ('write', bmRequestType, bRequest, wValue,
    # wIndex, data) or ('hci', command). WMT event polls are left out, because
    # how often the host polls depends on timing.
    operations: list[tuple]
    registers: dict[tuple[int, int], bytes]  # (wValue, wIndex) -> value read
    wmt_events: list[bytes]


def control_transfers(path: pathlib.Path, devnum: int):
    """Yields (setup, data out, data in) for each completed control transfer."""
    data = path.read_bytes()
    offset = PCAP_HEADER_SIZE
    submitted = {}
    while offset + RECORD_HEADER_SIZE <= len(data):
        (included,) = struct.unpack_from('<I', data, offset + 8)
        packet = data[offset + RECORD_HEADER_SIZE : offset + RECORD_HEADER_SIZE + included]
        offset += RECORD_HEADER_SIZE + included
        urb_id, urb_type, xfer_type, _, device, _, _, _, _, _, status, _, captured = (
            USBMON_HEADER.unpack_from(packet)
        )
        if device != devnum or xfer_type != XFER_CONTROL:
            continue
        payload = packet[USBMON_HEADER_SIZE : USBMON_HEADER_SIZE + captured]
        if urb_type == b'S':
            submitted[urb_id] = (struct.unpack('<BBHHH', packet[40:48]), payload)
        elif urb_id in submitted and status == 0:
            setup, data_out = submitted.pop(urb_id)
            yield setup, data_out, payload


def bring_up(path: pathlib.Path, devnum: int) -> Bringup:
    """Returns the first bring-up: the legacy chip-ID read through WMT FUNC_CTRL
    and its reply."""
    operations, registers, events = [], {}, []
    started = finished = False
    for (request_type, request, value, index, length), data_out, data_in in control_transfers(path, devnum):
        if request_type == 0xC0 and request == 0x01:
            if started and data_in:
                events.append(data_in)
                if finished:
                    return Bringup(operations, registers, events)
            continue
        if finished:
            continue
        if request_type & 0x80:
            operation = ('read', request_type, request, value, index, length)
        elif request_type == 0x20:
            operation = ('hci', data_out)
        else:
            operation = ('write', request_type, request, value, index, data_out)
        started = started or operation == LEGACY_CHIP_ID_READ
        if not started:
            continue
        operations.append(operation)
        if operation[0] == 'read':
            registers[(value, index)] = data_in
        finished = operation[0] == 'hci' and data_out[:2] == WMT_OPCODE and data_out[4] == WMT_FUNC_CTRL
    raise ValueError(f'{path}: no complete bring-up of device {devnum}')
