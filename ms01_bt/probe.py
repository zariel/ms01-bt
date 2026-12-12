"""Brings up the MT7922 with Bumble and scans for Matter commissionable devices.

    python -m ms01_bt.probe [--scan SECONDS] [--snoop FILE]
    python -m ms01_bt.probe --subsys-reset
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import pathlib

import usb1
from bumble import hci
from bumble.core import AdvertisingData
from bumble.device import Advertisement

from ms01_bt.controller import PRODUCT_ID, VENDOR_ID, open_controller
from ms01_bt.mediatek import Registers

MATTER_BLE_UUID = b'\xf6\xff'  # 0xFFF6, little-endian


def is_matter_commissionable(advertisement: Advertisement) -> bool:
    return any(
        ad_type == AdvertisingData.SERVICE_DATA_16_BIT_UUID and data[:2] == MATTER_BLE_UUID
        for ad_type, data in advertisement.data.ad_structures
    )


async def probe(firmware_dir: pathlib.Path, scan_seconds: float, snoop: pathlib.Path | None) -> None:
    async with open_controller(firmware_dir, snoop) as (device, _):
        version = device.host.local_version
        print(
            f'controller up: public address {device.public_address}, '
            f'HCI version {version.hci_version}, LMP subversion {version.lmp_subversion:#06x}'
            if version
            else f'controller up: public address {device.public_address}'
        )

        seen: dict[hci.Address, Advertisement] = {}
        matter: dict[hci.Address, Advertisement] = {}

        def on_advertisement(advertisement: Advertisement) -> None:
            seen[advertisement.address] = advertisement
            if is_matter_commissionable(advertisement):
                matter[advertisement.address] = advertisement

        device.on('advertisement', on_advertisement)
        await device.start_scanning(filter_duplicates=True)
        await asyncio.sleep(scan_seconds)
        await device.stop_scanning()

        print(f'scanned {scan_seconds:g}s: {len(seen)} advertisers, {len(matter)} Matter commissionable')
        for address, advertisement in matter.items():
            print(f'  {address} rssi {advertisement.rssi}')


async def subsys_reset() -> None:
    """Discards the controller's RAM firmware, then resets its USB port."""
    with usb1.USBContext() as context:
        handle = context.openByVendorIDAndProductID(VENDOR_ID, PRODUCT_ID)
        if handle is None:
            raise SystemExit(f'{VENDOR_ID:04x}:{PRODUCT_ID:04x} not found')
        handle.setAutoDetachKernelDriver(True)
        # Reset while the interface is still claimed: releasing it first lets
        # auto-detach rebind btusb, whose setup then races the USB reset.
        handle.claimInterface(0)
        await Registers(handle).subsys_reset()
        try:
            handle.resetDevice()
            handle.releaseInterface(0)
        except usb1.USBErrorNotFound:
            pass  # The device re-enumerated.
    print('subsystem reset done')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--firmware-dir', type=pathlib.Path, default=pathlib.Path('/lib/firmware'))
    parser.add_argument('--scan', type=float, default=10.0, metavar='SECONDS')
    parser.add_argument('--snoop', type=pathlib.Path, metavar='FILE', help='write HCI traffic as btsnoop')
    parser.add_argument('--subsys-reset', action='store_true', help='reset the Bluetooth subsystem and exit')
    parser.add_argument('--log-level', default='INFO')
    args = parser.parse_args()

    logging.basicConfig(level=args.log_level.upper(), format='%(asctime)s %(name)s %(levelname)s %(message)s')
    if args.subsys_reset:
        asyncio.run(subsys_reset())
    else:
        asyncio.run(probe(args.firmware_dir, args.scan, args.snoop))


if __name__ == '__main__':
    main()
