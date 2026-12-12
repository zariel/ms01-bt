"""Opens the MS-01's MT7922 over libusb as a powered-on Bumble device."""

from __future__ import annotations

import contextlib
import pathlib
from collections.abc import AsyncGenerator

from bumble import hci
from bumble.device import Device
from bumble.snoop import BtSnooper
from bumble.transport.common import Transport
from bumble.transport.usb import open_usb_transport

from ms01_bt.mediatek import MediatekDriver

VENDOR_ID = 0x0E8D
PRODUCT_ID = 0xC616


@contextlib.asynccontextmanager
async def open_controller(
    firmware_dir: pathlib.Path, snoop: pathlib.Path | None = None
) -> AsyncGenerator[tuple[Device, Transport]]:
    """Yields the device and its transport, whose source terminates if the chip goes away.

    On exit the chip's Bluetooth function is disabled, as Linux does when it
    closes the device.
    """
    transport = await open_usb_transport(f'{VENDOR_ID:04X}:{PRODUCT_ID:04X}')
    async with transport:
        device = Device.with_hci(
            'ms01-bt', hci.Address('F0:F1:F2:F3:F4:F5'), transport.source, transport.sink
        )
        with contextlib.ExitStack() as files:
            if snoop:
                device.host.snooper = BtSnooper(files.enter_context(snoop.open('wb')))
            driver = MediatekDriver(device.host, transport.device, firmware_dir)
            await driver.init_controller()
            await device.power_on()
            try:
                yield device, transport
            finally:
                await driver.shutdown()
