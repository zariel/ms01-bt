# SPDX-License-Identifier: MIT AND ISC
# Derived from Linux drivers/bluetooth/btmtk.c, Copyright (C) 2021 MediaTek Inc.,
# under the ISC licence in LICENSES/ISC-btmtk.txt.
"""Bumble driver for the MediaTek MT7922 USB Bluetooth controller.

The bring-up follows Linux ``btmtk_usb_setup`` and ``btmtk_setup_firmware_79xx``
(drivers/bluetooth/btmtk.c). It needs USB vendor control transfers besides HCI,
so the driver takes the libusb handle of Bumble's USB transport.

WMT commands are HCI vendor commands that the controller never answers with
Command Complete. Their reply, HCI event 0xE4, is fetched by polling a vendor
control-IN request on EP0, outside Bumble's event path.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import logging
import lzma
import pathlib
import struct
import time

import usb1
from bumble import hci
from bumble.drivers.common import Driver
from bumble.host import Host

logger = logging.getLogger(__name__)

WMT_OPCODE = 0xFC6F
WMT_EVENT_CODE = 0xE4
WMT_CHUNK_SIZE = 250
WMT_TIMEOUT = 10.0  # Linux HCI_INIT_TIMEOUT
WMT_POLL_INTERVAL = 0.0005  # Linux waits 500 us between empty polls.
MAX_STALE_EVENTS = 8

# USB vendor requests: (bmRequestType, bRequest).
REG_READ = (0xC0, 0x63)
UHW_REG_READ = (0xDE, 0x01)
UHW_REG_WRITE = (0x5E, 0x02)
WMT_EVENT_READ = (0xC0, 0x01)
WMT_EVENT_READ_VALUE = 0x30
CONTROL_TIMEOUT_MS = 1000

REG_LEGACY_CHIP_ID = 0x80000008
REG_DEV_ID = 0x70010200
REG_FW_VERSION = 0x80021004
REG_FW_FLAVOR = 0x70010020
REG_EP_RST_OPT = 0x74011890
EP_RST_IN_OUT_OPT = 0x00010001
REG_BT_SUBSYS_RST = 0x70002610
REG_BT_MISC = 0x70002510
BT_RST_DONE = 0x00000100
REG_UDMA_INT_STA_BT = 0x74000024

MT7922 = 0x7922

PATCH_HEADER_SIZE = 32
GLOBAL_DESC_SIZE = 64
SECTION_MAP_SIZE = 64
SECTION_MAP_COMMON_SIZE = 12
BIN_INFO_SIZE = 52


class FirmwareError(RuntimeError):
    pass


class WmtOp(enum.IntEnum):
    PATCH_DWNLD = 0x01
    FUNC_CTRL = 0x06


class PacketFlag(enum.IntEnum):
    """WMT header flag of a firmware chunk."""

    QUERY = 0
    START = 1
    CONTINUE = 2
    END = 3


class PatchStatus(enum.Enum):
    UNDONE = enum.auto()
    PROGRESS = enum.auto()
    DONE = enum.auto()


# -----------------------------------------------------------------------------
# Firmware image
# -----------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Section:
    bin_info: bytes  # Sent verbatim in the download query.
    payload: bytes


@dataclasses.dataclass(frozen=True)
class Patch:
    build_time: str
    sections: tuple[Section, ...]


def parse_patch(image: bytes) -> Patch:
    """Splits a BT_RAM_CODE_*_hdr.bin image into the sections to download.

    Sections with no download size are omitted, as Linux skips them.
    """
    if len(image) < PATCH_HEADER_SIZE + GLOBAL_DESC_SIZE:
        raise FirmwareError(f'firmware too small: {len(image)} bytes')
    (section_count,) = struct.unpack_from('<I', image, PATCH_HEADER_SIZE + 12)
    maps_offset = PATCH_HEADER_SIZE + GLOBAL_DESC_SIZE
    if section_count == 0 or maps_offset + section_count * SECTION_MAP_SIZE > len(image):
        raise FirmwareError(f'invalid section count {section_count}')

    sections = []
    for index in range(section_count):
        map_offset = maps_offset + index * SECTION_MAP_SIZE
        (payload_offset,) = struct.unpack_from('<I', image, map_offset + 4)
        bin_info_offset = map_offset + SECTION_MAP_COMMON_SIZE
        bin_info = image[bin_info_offset : bin_info_offset + BIN_INFO_SIZE]
        (download_size,) = struct.unpack_from('<I', bin_info, 4)
        if download_size == 0:
            continue
        if payload_offset > len(image) or download_size > len(image) - payload_offset:
            raise FirmwareError(f'section {index} lies outside the image')
        payload = image[payload_offset : payload_offset + download_size]
        sections.append(Section(bin_info, payload))

    build_time = image[:16].decode('ascii', 'replace').rstrip('\0')
    return Patch(build_time, tuple(sections))


def chunk_flags(size: int) -> list[tuple[int, int, PacketFlag]]:
    """Returns (offset, length, flag) for each WMT chunk of a section payload.

    The first chunk is always START, even when it is also the last.
    """
    chunks = []
    for offset in range(0, size, WMT_CHUNK_SIZE):
        length = min(WMT_CHUNK_SIZE, size - offset)
        if offset == 0:
            flag = PacketFlag.START
        elif offset + length == size:
            flag = PacketFlag.END
        else:
            flag = PacketFlag.CONTINUE
        chunks.append((offset, length, flag))
    return chunks


def firmware_name(dev_id: int, fw_version: int) -> str:
    if dev_id != MT7922:
        raise FirmwareError(f'unsupported MediaTek chip MT{dev_id:04x}')
    return f'mediatek/BT_RAM_CODE_MT{dev_id:04x}_1_{(fw_version & 0xFF) + 1:x}_hdr.bin'


def load_firmware(firmware_dir: pathlib.Path, name: str) -> bytes:
    """Reads a firmware file stored plain or xz-compressed, as distributions ship it."""
    path = firmware_dir / name
    if path.is_file():
        return path.read_bytes()
    compressed = path.with_name(path.name + '.xz')
    if compressed.is_file():
        return lzma.decompress(compressed.read_bytes())
    raise FirmwareError(f'{name} not found in {firmware_dir}')


# -----------------------------------------------------------------------------
# WMT framing
# -----------------------------------------------------------------------------
def wmt_command(op: WmtOp, flag: int, data: bytes) -> hci.HCI_Command:
    header = struct.pack('<BBHB', 0x01, op, len(data) + 1, flag)
    return hci.HCI_Command(header + data, op_code=WMT_OPCODE)


def parse_wmt_event(op: WmtOp, event: bytes) -> int:
    """Checks a WMT event against its command and returns its header flag."""
    if len(event) < 7 or event[0] != WMT_EVENT_CODE:
        raise FirmwareError(f'unexpected WMT event {event.hex()}')
    event_op, flag = event[3], event[6]
    if event_op != op:
        raise FirmwareError(f'WMT event for op {event_op:#x}, expected {op:#x}')
    return flag


def patch_status(flag: int) -> PatchStatus:
    """Interprets the flag of a PATCH_DWNLD event."""
    return {2: PatchStatus.DONE, 1: PatchStatus.PROGRESS}.get(flag, PatchStatus.UNDONE)


# -----------------------------------------------------------------------------
# USB access
# -----------------------------------------------------------------------------
class Registers:
    """Chip registers, reached through USB vendor control transfers on EP0."""

    def __init__(self, usb: usb1.USBDeviceHandle) -> None:
        self.usb = usb

    async def read(self, reg: int) -> int:
        return await self._read32(REG_READ, reg)

    async def uhw_read(self, reg: int) -> int:
        return await self._read32(UHW_REG_READ, reg)

    async def uhw_write(self, reg: int, value: int) -> None:
        request_type, request = UHW_REG_WRITE
        await asyncio.to_thread(
            self.usb.controlWrite,
            request_type,
            request,
            reg >> 16,
            reg & 0xFFFF,
            struct.pack('<I', value),
            CONTROL_TIMEOUT_MS,
        )

    async def subsys_reset(self) -> None:
        """Resets the Bluetooth subsystem, discarding its RAM firmware.

        This is Linux ``btmtk_usb_subsys_reset`` for MT7922. Linux follows it
        with a USB port reset, which the caller must do and then reopen the
        device.
        """
        value = await self.uhw_read(REG_BT_SUBSYS_RST)
        await self.uhw_write(REG_BT_SUBSYS_RST, value | 0x2020)
        await self.uhw_write(REG_EP_RST_OPT, EP_RST_IN_OUT_OPT)
        value = await self.uhw_read(REG_BT_SUBSYS_RST)
        await self.uhw_write(REG_BT_SUBSYS_RST, value | 0x1)
        await asyncio.sleep(0.1)

        deadline = time.monotonic() + 1.0
        while not await self.uhw_read(REG_BT_MISC) & BT_RST_DONE:
            if time.monotonic() > deadline:
                raise FirmwareError('subsystem reset did not complete')
            await asyncio.sleep(0.02)

        await self.uhw_write(REG_UDMA_INT_STA_BT, 0xFF)
        if not await self.read(REG_DEV_ID):
            raise FirmwareError('no device id after subsystem reset')

    async def _read32(self, vendor_request: tuple[int, int], reg: int) -> int:
        request_type, request = vendor_request
        data = await asyncio.to_thread(
            self.usb.controlRead, request_type, request, reg >> 16, reg & 0xFFFF, 4, CONTROL_TIMEOUT_MS
        )
        if len(data) != 4:
            raise FirmwareError(f'register {reg:#010x}: short read')
        return struct.unpack('<I', data)[0]


# -----------------------------------------------------------------------------
# Driver
# -----------------------------------------------------------------------------
class MediatekDriver(Driver):
    """Loads firmware into an MT7922 and enables its Bluetooth function.

    Bumble cannot select this driver itself, because drivers receive only the
    host. Call ``init_controller`` before ``Device.power_on``; the host's own
    reset then finds no driver and resets the running controller.
    """

    def __init__(self, host: Host, usb: usb1.USBDeviceHandle, firmware_dir: pathlib.Path) -> None:
        self.host = host
        self.usb = usb
        self.registers = Registers(usb)
        self.firmware_dir = firmware_dir

    async def init_controller(self) -> None:
        if await self.registers.read(REG_LEGACY_CHIP_ID) == 0x7663:
            raise FirmwareError('unsupported MediaTek chip MT7663')
        dev_id = await self.registers.read(REG_DEV_ID) & 0xFFFF
        fw_version = await self.registers.read(REG_FW_VERSION)
        # btmtk reads the flavour of every 79xx chip, though only MT7961 firmware
        # names depend on it.
        await self.registers.read(REG_FW_FLAVOR)
        name = firmware_name(dev_id, fw_version)
        patch = parse_patch(load_firmware(self.firmware_dir, name))
        logger.info('MT%04x: %s, build %s', dev_id, name, patch.build_time)

        await asyncio.to_thread(self._discard_stale_events)
        await self.download(patch)
        await self.registers.uhw_write(REG_EP_RST_OPT, EP_RST_IN_OUT_OPT)
        await self.wmt(WmtOp.FUNC_CTRL, 0, b'\x01')

        await self.host.send_sync_command(hci.HCI_Reset_Command())
        self.host.ready = True

    async def download(self, patch: Patch) -> None:
        loaded = False
        for index, section in enumerate(patch.sections):
            if await self.query_section(section) is PatchStatus.DONE:
                logger.info('section %d: already loaded', index)
                continue
            for offset, length, flag in chunk_flags(len(section.payload)):
                chunk = section.payload[offset : offset + length]
                reply = await self.wmt(WmtOp.PATCH_DWNLD, flag, chunk)
                if patch_status(reply) is PatchStatus.PROGRESS:
                    raise FirmwareError(f'section {index}: download interrupted')
            logger.info('section %d: loaded %d bytes', index, len(section.payload))
            loaded = True
        if loaded:
            # Linux waits for the firmware to activate.
            await asyncio.sleep(0.12)

    async def query_section(self, section: Section) -> PatchStatus:
        for _ in range(20):
            reply = await self.wmt(WmtOp.PATCH_DWNLD, PacketFlag.QUERY, b'\x00' + section.bin_info)
            status = patch_status(reply)
            if status is not PatchStatus.PROGRESS:
                return status
            await asyncio.sleep(0.1)
        raise FirmwareError('firmware download stays in progress')

    async def shutdown(self) -> None:
        """Disables the Bluetooth function, as Linux does when closing the device."""
        await self.wmt(WmtOp.FUNC_CTRL, 0, b'\x00')

    async def wmt(self, op: WmtOp, flag: int, data: bytes) -> int:
        self.host.send_hci_packet(wmt_command(op, flag, data))
        event = await asyncio.to_thread(self._poll_wmt_event)
        return parse_wmt_event(op, event)

    def _poll_wmt_event(self) -> bytes:
        # Runs in a worker thread: synchronous libusb transfers are safe
        # alongside the transport's event-handling thread.
        deadline = time.monotonic() + WMT_TIMEOUT
        while time.monotonic() < deadline:
            if event := self._read_wmt_event():
                return event
            time.sleep(WMT_POLL_INTERVAL)
        raise FirmwareError('WMT event timed out')

    def _discard_stale_events(self) -> None:
        """Reads away WMT events that a previous user of the chip never read.

        A process stopped between a WMT command and its reply leaves the reply
        pending in the chip across USB reopens. Every later bring-up would then
        read each reply one command late and fail on the mismatched op.
        """
        for _ in range(MAX_STALE_EVENTS):
            event = self._read_wmt_event()
            if not event:
                return
            logger.warning('discarded a stale WMT event %s', event.hex())
        raise FirmwareError('WMT events keep arriving before any command')

    def _read_wmt_event(self) -> bytes:
        """Reads one pending WMT event, or nothing if none is ready."""
        request_type, request = WMT_EVENT_READ
        try:
            return bytes(
                self.usb.controlRead(request_type, request, WMT_EVENT_READ_VALUE, 0, 64, CONTROL_TIMEOUT_MS)
            )
        except usb1.USBErrorPipe:
            # The chip sometimes stalls the read. Linux btmtk_usb_wmt_recv
            # resubmits after any failed read, so a stall means no event yet.
            return b''
