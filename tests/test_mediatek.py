"""Checks the MT7922 driver against Linux btmtk."""

from __future__ import annotations

import asyncio
import pathlib
import struct

import pytest
import usb1

from ms01_bt.mediatek import (
    REG_DEV_ID,
    REG_FW_FLAVOR,
    REG_FW_VERSION,
    REG_LEGACY_CHIP_ID,
    MediatekDriver,
    PacketFlag,
    WmtOp,
    chunk_flags,
)

FIRMWARE_NAME = 'mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin'
PATCH_DONE = 2  # The PATCH_DWNLD flag of a section already loaded.


def wmt_event(op: WmtOp, flag: int) -> bytes:
    """An HCI event 0xE4 carrying struct btmtk_wmt_hdr: dir 0x02 (event), op, dlen, flag."""
    header = struct.pack('<BBHB', 0x02, op, 1, flag)
    return bytes([0xE4, len(header)]) + header


class Chip:
    """An MT7922 already holding its firmware, as the USB handle and HCI host see it.

    Like the chip, it answers each WMT command with one event of the command's
    op, which btmtk_usb_hci_wmt_sync requires, and queues events until they are
    read. ``stalls`` makes the reads after each command fail with a pipe stall
    before the event arrives.
    """

    registers = {REG_LEGACY_CHIP_ID: 0, REG_DEV_ID: 0x7922, REG_FW_VERSION: 0, REG_FW_FLAVOR: 0}

    def __init__(self, pending: list[bytes], stalls: int = 0) -> None:
        self.pending = list(pending)
        self.stalls = stalls
        self.stalls_left = 0
        self.ready = False
        self.sync_commands = []

    # usb1.USBDeviceHandle
    def controlRead(self, request_type, request, value, index, length, timeout):
        if (request_type, request, value) == (0xC0, 0x01, 0x30):
            if self.stalls_left:
                self.stalls_left -= 1
                raise usb1.USBErrorPipe(usb1.libusb1.LIBUSB_ERROR_PIPE)
            return self.pending.pop(0) if self.pending else b''
        return struct.pack('<I', self.registers[value << 16 | index])

    def controlWrite(self, request_type, request, value, index, data, timeout):
        pass

    # bumble.host.Host
    def send_hci_packet(self, packet) -> None:
        payload = bytes(packet)[4:]  # Drop the H4 type, the opcode and the length.
        op = WmtOp(payload[1])
        self.pending.append(wmt_event(op, PATCH_DONE if op is WmtOp.PATCH_DWNLD else 0))
        self.stalls_left = self.stalls

    async def send_sync_command(self, command):
        self.sync_commands.append(command)


@pytest.fixture
def firmware_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    """A one-section patch image, laid out as parse_patch reads btmtk's."""
    payload = b'\xaa' * 10
    header = b'20260724143815'.ljust(32, b'\0')
    global_desc = struct.pack('<12xI48x', 1)
    bin_info = struct.pack('<4xI44x', len(payload))
    section_map = struct.pack('<4xI4x', 32 + 64 + 64) + bin_info
    path = tmp_path / FIRMWARE_NAME
    path.parent.mkdir()
    path.write_bytes(header + global_desc + section_map + payload)
    return tmp_path


def bring_up(chip: Chip, firmware_dir: pathlib.Path) -> None:
    asyncio.run(MediatekDriver(chip, chip, firmware_dir).init_controller())


def test_bring_up_discards_a_reply_left_by_an_earlier_process(firmware_dir: pathlib.Path) -> None:
    # The reply to the FUNC_CTRL that a stopped proxy sent at shutdown and never read.
    chip = Chip(pending=[wmt_event(WmtOp.FUNC_CTRL, 0)])

    bring_up(chip, firmware_dir)

    assert chip.ready
    assert chip.pending == []


def test_bring_up_retries_a_stalled_event_read(firmware_dir: pathlib.Path) -> None:
    chip = Chip(pending=[], stalls=2)

    bring_up(chip, firmware_dir)

    assert chip.ready
    assert chip.pending == []


@pytest.mark.parametrize(
    ('size', 'expected'),
    [
        (1, [(0, 1, PacketFlag.START)]),
        (250, [(0, 250, PacketFlag.START)]),
        (251, [(0, 250, PacketFlag.START), (250, 1, PacketFlag.END)]),
        (500, [(0, 250, PacketFlag.START), (250, 250, PacketFlag.END)]),
        (
            700,
            [(0, 250, PacketFlag.START), (250, 250, PacketFlag.CONTINUE), (500, 200, PacketFlag.END)],
        ),
    ],
)
def test_chunk_flags(size: int, expected: list) -> None:
    assert chunk_flags(size) == expected
