"""Checks the MT7922 bring-up against the Linux driver's observed USB traffic."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil

import pytest

from ms01_bt.mediatek import MediatekDriver, PacketFlag, chunk_flags
from tests.usbmon import Bringup, bring_up

CAPTURES = pathlib.Path(__file__).parent.parent / 'usb-proto'
DEVNUM = 3  # The controller's USB address on k8s-1 in every capture.


class FakeUsb:
    """Answers like the chip in a capture, and records what the chip receives."""

    def __init__(self, outbound: list, capture: Bringup) -> None:
        self.outbound = outbound
        self.registers = capture.registers
        # Each WMT reply follows one empty poll, so polling is exercised.
        self.wmt_polls = [poll for event in capture.wmt_events for poll in (b'', event)]

    def controlRead(self, request_type, request, value, index, length, timeout):
        if (request_type, request, value) == (0xC0, 0x01, 0x30):
            return self.wmt_polls.pop(0) if self.wmt_polls else b''
        self.outbound.append(('read', request_type, request, value, index, length))
        return self.registers[(value, index)]

    def controlWrite(self, request_type, request, value, index, data, timeout):
        self.outbound.append(('write', request_type, request, value, index, bytes(data)))


class FakeHost:
    def __init__(self, outbound: list) -> None:
        self.outbound = outbound
        self.ready = False
        self.sync_commands = []

    def send_hci_packet(self, packet) -> None:
        self.outbound.append(('hci', bytes(packet)[1:]))  # Drop the H4 packet type.

    async def send_sync_command(self, command):
        self.sync_commands.append(command)


@pytest.fixture
def firmware_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    source = os.environ.get('MT7922_FIRMWARE')
    if not source:
        pytest.skip('MT7922_FIRMWARE is not set; run inside nix develop')
    (tmp_path / 'mediatek').mkdir()
    shutil.copy(source, tmp_path / 'mediatek' / 'BT_RAM_CODE_MT7922_1_1_hdr.bin')
    return tmp_path


@pytest.mark.parametrize(
    'capture',
    [
        # Linux btusb rebinding a chip that already held its firmware.
        'mt7922-warm-rebind.pcap',
        # Linux btusb downloading the firmware after a subsystem reset.
        'mt7922-cold-kernel.pcap',
    ],
)
def test_bring_up_matches_linux(firmware_dir: pathlib.Path, capture: str) -> None:
    kernel = bring_up(CAPTURES / capture, DEVNUM)
    outbound: list = []
    host = FakeHost(outbound)

    asyncio.run(MediatekDriver(host, FakeUsb(outbound, kernel), firmware_dir).init_controller())

    assert outbound == kernel.operations
    assert [command.op_code for command in host.sync_commands] == [0x0C03]  # HCI_Reset
    assert host.ready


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
