"""BLE proxies on the MT7922: matterjs-server's `/ble` WebSocket protocol and ESPHome's native API.

    python -m ms01_bt.proxy [ws://matter-server.default.svc/ble] [--esphome-port PORT] [--firmware-dir DIR]

The `/ble` protocol is matterjs-server's `docs/ble-proxy-protocol.md` (v1.6.1). The
server sends commands, which run one at a time in arrival order, so binary
BTP writes reach the peripheral in the order the server sent them. Every
message to the server goes through one queue, so responses, events and
notifications keep the order in which they arose.

Only peripherals this session reported in `device_discovered` can be
connected, so the server's `fff6` scan filter also limits what the proxy will
connect to.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import json
import logging
import os
import pathlib
import signal
import struct
from typing import Any

import websockets
from bumble import core, hci
from bumble.core import UUID, AdvertisingData
from bumble.device import Advertisement, Connection, Peer
from bumble.gatt import GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR, Characteristic
from bumble.gatt_client import CharacteristicProxy

from ms01_bt import esphome
from ms01_bt.controller import open_controller
from ms01_bt.radio import Consumer, Radio, Scan

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
HANDSHAKE_TIMEOUT = 10.0
DEFAULT_CONNECT_TIMEOUT_MS = 30_000
# BTP's largest segment is 244 bytes, which needs an ATT MTU of 247.
REQUESTED_ATT_MTU = 247

OPCODE_WRITE_DATA = 0x01
OPCODE_NOTIFICATION = 0x02
FRAME_HEADER = struct.Struct('>BH')

PROPERTY_NAMES = {
    Characteristic.Properties.READ: 'read',
    Characteristic.Properties.WRITE: 'write',
    Characteristic.Properties.WRITE_WITHOUT_RESPONSE: 'write-without-response',
    Characteristic.Properties.NOTIFY: 'notify',
    Characteristic.Properties.INDICATE: 'indicate',
}
SERVICE_UUID_LISTS = (
    AdvertisingData.COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS,
    AdvertisingData.INCOMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS,
    AdvertisingData.COMPLETE_LIST_OF_32_BIT_SERVICE_CLASS_UUIDS,
    AdvertisingData.INCOMPLETE_LIST_OF_32_BIT_SERVICE_CLASS_UUIDS,
    AdvertisingData.COMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS,
    AdvertisingData.INCOMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS,
)
SERVICE_DATA = (
    AdvertisingData.SERVICE_DATA_16_BIT_UUID,
    AdvertisingData.SERVICE_DATA_32_BIT_UUID,
    AdvertisingData.SERVICE_DATA_128_BIT_UUID,
)


class CommandError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class HandshakeError(Exception):
    """The server refused the handshake; retrying cannot help."""


def uuid_text(uuid: UUID) -> str:
    return uuid.to_hex_str('-')


def parse_uuid(text: str) -> UUID:
    try:
        return UUID(text)
    except Exception as error:
        raise CommandError('internal_error', f'invalid UUID {text!r}') from error


def discovery(advertisement: Advertisement) -> dict[str, Any]:
    """The `device_discovered` data for an advertisement."""
    data = advertisement.data
    name = data.get(AdvertisingData.COMPLETE_LOCAL_NAME) or data.get(AdvertisingData.SHORTENED_LOCAL_NAME)
    event: dict[str, Any] = {
        'address': advertisement.address.to_string(with_type_qualifier=False),
        'connectable': advertisement.is_connectable,
        'service_uuids': [uuid_text(uuid) for kind in SERVICE_UUID_LISTS for uuids in data.get_all(kind) for uuid in uuids],
        'service_data': {
            uuid_text(uuid): base64.b64encode(value).decode()
            for kind in SERVICE_DATA
            for uuid, value in data.get_all(kind)
        },
        'manufacturer_data': {
            str(company): base64.b64encode(value).decode()
            for company, value in data.get_all(AdvertisingData.MANUFACTURER_SPECIFIC_DATA)
        },
    }
    if name:
        event['name'] = name
    if advertisement.rssi != Advertisement.RSSI_NOT_AVAILABLE:
        event['rssi'] = advertisement.rssi
    return event


@dataclasses.dataclass
class Link:
    """One peripheral connection, known to the server by `handle`."""

    handle: int
    address: str
    connection: Connection
    peer: Peer
    # The characteristic that binary WRITE_DATA frames write to.
    write_target: CharacteristicProxy | None = None
    subscriptions: dict[UUID, CharacteristicProxy] = dataclasses.field(default_factory=dict)
    # Set before a disconnect the server asked for, which it is not told about.
    closing: bool = False

    def characteristic(self, uuid: UUID) -> CharacteristicProxy:
        for service in self.peer.services:
            for characteristic in service.characteristics:
                if characteristic.uuid == uuid:
                    return characteristic
        raise CommandError('characteristic_not_found', f'characteristic {uuid_text(uuid)} not discovered')


class Session:
    """Serves one WebSocket connection to matterjs-server."""

    def __init__(self, radio: Radio, websocket: websockets.ClientConnection) -> None:
        self.radio = radio
        self.consumer = Consumer(self.on_advertisement)
        self.websocket = websocket
        self.outbox: asyncio.Queue[str | bytes] = asyncio.Queue()
        self.links: dict[int, Link] = {}
        self.next_handle = 1
        self.scan_filter: frozenset[UUID] | None = None
        self.allow_duplicates = True
        self.reported: dict[str, str] = {}
        # Address types of the peripherals reported to the server, by address.
        self.peripherals: dict[str, hci.Address] = {}

    async def run(self) -> None:
        await self.handshake()
        sender = asyncio.create_task(self.send_outbox())
        self.radio.add(self.consumer)
        try:
            async for message in self.websocket:
                if isinstance(message, bytes):
                    await self.on_frame(message)
                else:
                    await self.on_command(json.loads(message))
        finally:
            self.radio.remove(self.consumer)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            await self.release()

    async def handshake(self) -> None:
        await self.websocket.send(json.dumps({'type': 'hello', 'version': PROTOCOL_VERSION}))
        reply = json.loads(await asyncio.wait_for(self.websocket.recv(), HANDSHAKE_TIMEOUT))
        if reply.get('type') != 'hello_response' or 'error' in reply:
            raise HandshakeError(f'handshake refused: {reply}')
        logger.info('connected to %s, protocol version %s', self.websocket.request.path, reply.get('version'))

    async def send_outbox(self) -> None:
        while True:
            await self.websocket.send(await self.outbox.get())

    def send(self, message: dict[str, Any]) -> None:
        self.outbox.put_nowait(json.dumps(message))

    async def release(self) -> None:
        """Stops scanning and drops every peripheral, as the protocol requires when the socket closes."""
        try:
            await self.radio.want(self.consumer, None)
        except Exception:
            logger.warning('stopping the scan failed', exc_info=True)
        for link in list(self.links.values()):
            link.closing = True
            try:
                await link.connection.disconnect()
            except Exception:
                logger.debug('disconnecting handle %d', link.handle, exc_info=True)
        self.links.clear()

    # Commands

    async def on_command(self, message: dict[str, Any]) -> None:
        command_id, command, args = message.get('id'), message.get('command'), message.get('args') or {}
        logger.debug('command %s %s %s', command_id, command, {k: v for k, v in args.items() if 'value' not in k})
        handler = getattr(self, f'do_{command}', None) if isinstance(command, str) else None
        try:
            if handler is None:
                raise CommandError('internal_error', f'unknown command {command!r}')
            result = await handler(args)
        except CommandError as error:
            self.send({'id': command_id, 'success': False, 'error': error.code, 'message': str(error)})
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            # Bumble cancels a pending GATT request when its link drops.
            self.send({'id': command_id, 'success': False, 'error': 'not_connected', 'message': 'the peripheral disconnected'})
        except Exception as error:
            logger.exception('command %s failed', command)
            self.send({'id': command_id, 'success': False, 'error': 'internal_error', 'message': str(error)})
        else:
            self.send({'id': command_id, 'success': True, 'result': result or {}})

    def link(self, args: dict[str, Any]) -> Link:
        handle = args.get('connection_handle')
        if handle not in self.links:
            raise CommandError('not_connected', f'no connection with handle {handle}')
        return self.links[handle]

    async def do_start_scan(self, args: dict[str, Any]) -> None:
        # Filtering and duplicate suppression happen here rather than in the
        # controller, so new parameters apply without restarting the scan.
        uuids = args.get('service_uuids') or []
        self.scan_filter = frozenset(parse_uuid(uuid) for uuid in uuids) or None
        self.allow_duplicates = bool(args.get('allow_duplicates', True))
        self.reported.clear()
        try:
            await self.radio.want(self.consumer, Scan.ACTIVE)
        except Exception as error:
            raise CommandError('bluetooth_unavailable', f'cannot scan: {error}') from error

    async def do_stop_scan(self, args: dict[str, Any]) -> None:
        if self.consumer.scan is None:
            raise CommandError('not_scanning', 'no scan is active')
        await self.radio.want(self.consumer, None)

    def on_advertisement(self, advertisement: Advertisement) -> None:
        event = discovery(advertisement)
        if self.scan_filter is not None:
            advertised = {UUID(uuid) for uuid in event['service_uuids']} | {UUID(uuid) for uuid in event['service_data']}
            if self.scan_filter.isdisjoint(advertised):
                return
        address = event['address']
        if not self.allow_duplicates:
            # RSSI alone does not make an advertisement new.
            content = json.dumps({k: v for k, v in event.items() if k != 'rssi'}, sort_keys=True)
            if self.reported.get(address) == content:
                return
            self.reported[address] = content
        self.peripherals[address] = advertisement.address
        self.send({'event': 'device_discovered', 'data': event})

    async def do_connect(self, args: dict[str, Any]) -> dict[str, Any]:
        address = str(args.get('address', '')).upper()
        if any(link.address == address for link in self.links.values()):
            raise CommandError('already_connected', f'already connected to {address}')
        target = self.peripherals.get(address)
        if target is None:
            raise CommandError('device_not_found', f'{address} was not discovered in this session')

        timeout = args.get('timeout', DEFAULT_CONNECT_TIMEOUT_MS) / 1000
        lost: list[int] = []
        try:
            connection = await self.radio.connect(target, timeout, lost.append)
        except (TimeoutError, core.TimeoutError) as error:
            raise CommandError('timeout', f'connecting to {address} timed out') from error
        except Exception as error:
            raise CommandError('connection_failed', f'connecting to {address}: {error}') from error

        if lost:
            raise CommandError('connection_failed', f'{address} disconnected: {hci.HCI_Constant.error_name(lost[0])}')
        peer = Peer(connection)
        try:
            await peer.request_mtu(REQUESTED_ATT_MTU)
        except Exception:
            # The default MTU of 23 stays, which the protocol asks to report when unsure.
            logger.warning('MTU exchange with %s failed', address, exc_info=True)
        if lost:
            raise CommandError('connection_failed', f'{address} disconnected: {hci.HCI_Constant.error_name(lost[0])}')

        handle = self.allocate_handle()
        link = Link(handle, address, connection, peer)
        self.links[handle] = link
        connection.on(Connection.EVENT_DISCONNECTION, lambda reason: self.on_disconnection(link, reason))
        logger.info('connected to %s as handle %d, ATT MTU %d', address, handle, connection.att_mtu)
        return {'connection_handle': handle, 'mtu': connection.att_mtu}

    def allocate_handle(self) -> int:
        while self.next_handle in self.links:
            self.next_handle = self.next_handle % 0xFFFF + 1
        handle = self.next_handle
        self.next_handle = self.next_handle % 0xFFFF + 1
        return handle

    def on_disconnection(self, link: Link, reason: int) -> None:
        if link.closing or self.links.get(link.handle) is not link:
            return
        del self.links[link.handle]
        logger.info('handle %d disconnected: %s', link.handle, hci.HCI_Constant.error_name(reason))
        self.send({
            'event': 'disconnected',
            'data': {'connection_handle': link.handle, 'reason': hci.HCI_Constant.error_name(reason)},
        })

    async def do_disconnect(self, args: dict[str, Any]) -> None:
        link = self.link(args)
        del self.links[link.handle]
        link.closing = True
        await link.connection.disconnect()

    async def do_discover_services(self, args: dict[str, Any]) -> dict[str, Any]:
        link = self.link(args)
        try:
            services = await link.peer.discover_services()
        except Exception as error:
            raise CommandError('discovery_failed', f'service discovery: {error}') from error
        return {'services': [{'uuid': uuid_text(service.uuid)} for service in services]}

    async def do_discover_characteristics(self, args: dict[str, Any]) -> dict[str, Any]:
        link = self.link(args)
        uuid = parse_uuid(args.get('service_uuid', ''))
        service = next((service for service in link.peer.services if service.uuid == uuid), None)
        if service is None:
            raise CommandError('service_not_found', f'service {uuid_text(uuid)} not discovered')
        try:
            characteristics = await service.discover_characteristics()
        except Exception as error:
            raise CommandError('discovery_failed', f'characteristic discovery: {error}') from error
        return {
            'characteristics': [
                {
                    'uuid': uuid_text(characteristic.uuid),
                    'properties': [name for flag, name in PROPERTY_NAMES.items() if characteristic.properties & flag],
                }
                for characteristic in characteristics
            ]
        }

    async def do_read_characteristic(self, args: dict[str, Any]) -> dict[str, Any]:
        link = self.link(args)
        characteristic = link.characteristic(parse_uuid(args.get('characteristic_uuid', '')))
        try:
            value = await characteristic.read_value()
        except Exception as error:
            raise CommandError('read_failed', f'read: {error}') from error
        return {'value': base64.b64encode(value).decode()}

    async def write(self, link: Link, uuid: str, value: str, with_response: bool) -> None:
        characteristic = link.characteristic(parse_uuid(uuid))
        try:
            await characteristic.write_value(base64.b64decode(value), with_response=with_response)
        except Exception as error:
            raise CommandError('write_failed', f'write: {error}') from error
        link.write_target = characteristic

    async def subscribe(self, link: Link, uuid: str) -> None:
        uuid = parse_uuid(uuid)
        if uuid in link.subscriptions:
            return
        characteristic = link.characteristic(uuid)
        if not characteristic.properties & (Characteristic.Properties.NOTIFY | Characteristic.Properties.INDICATE):
            raise CommandError('notify_not_supported', f'{uuid_text(uuid)} neither notifies nor indicates')
        try:
            await characteristic.discover_descriptors()
            if not characteristic.get_descriptor(GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR):
                raise CommandError('notify_not_supported', f'{uuid_text(uuid)} has no CCCD')
            await characteristic.subscribe(lambda value: self.notify(link, value), prefer_notify=False)
        except CommandError:
            raise
        except Exception as error:
            raise CommandError('subscribe_failed', f'subscribe: {error}') from error
        link.subscriptions[uuid] = characteristic

    def notify(self, link: Link, value: bytes) -> None:
        if self.links.get(link.handle) is link:
            self.outbox.put_nowait(FRAME_HEADER.pack(OPCODE_NOTIFICATION, link.handle) + bytes(value))

    async def do_write_characteristic(self, args: dict[str, Any]) -> None:
        await self.write(self.link(args), args.get('characteristic_uuid', ''), args.get('value', ''), bool(args.get('response', False)))

    async def do_subscribe_characteristic(self, args: dict[str, Any]) -> None:
        await self.subscribe(self.link(args), args.get('characteristic_uuid', ''))

    async def do_write_and_subscribe(self, args: dict[str, Any]) -> None:
        # The write's response arrives before the CCCD write is sent, which
        # the protocol requires for the BTP handshake.
        link = self.link(args)
        await self.write(link, args.get('write_uuid', ''), args.get('write_value', ''), bool(args.get('write_response', False)))
        await self.subscribe(link, args.get('subscribe_uuid', ''))

    async def do_unsubscribe_characteristic(self, args: dict[str, Any]) -> None:
        link = self.link(args)
        uuid = parse_uuid(args.get('characteristic_uuid', ''))
        characteristic = link.subscriptions.pop(uuid, None)
        if characteristic is None:
            raise CommandError('not_subscribed', f'not subscribed to {uuid_text(uuid)}')
        await characteristic.unsubscribe()

    async def do_request_mtu(self, args: dict[str, Any]) -> dict[str, Any]:
        link = self.link(args)
        try:
            await link.peer.request_mtu(int(args.get('mtu', REQUESTED_ATT_MTU)))
        except Exception as error:
            raise CommandError('mtu_request_failed', f'MTU exchange: {error}') from error
        return {'mtu': link.connection.att_mtu}

    # Binary frames

    async def on_frame(self, frame: bytes) -> None:
        if len(frame) < FRAME_HEADER.size:
            logger.warning('dropped a %d-byte frame', len(frame))
            return
        opcode, handle = FRAME_HEADER.unpack_from(frame)
        link = self.links.get(handle)
        if opcode != OPCODE_WRITE_DATA or link is None or link.write_target is None:
            logger.warning('dropped frame opcode %#x for handle %d', opcode, handle)
            return
        try:
            # BTP writes always need a response: C1 does not accept write without response.
            await link.write_target.write_value(frame[FRAME_HEADER.size :], with_response=True)
        except Exception:
            logger.warning('BTP write to handle %d failed', handle, exc_info=True)


async def serve(radio: Radio, url: str) -> None:
    """Serves matterjs-server at `url`, reconnecting with backoff whenever the socket closes."""
    async for websocket in websockets.connect(url, max_queue=None):
        try:
            await Session(radio, websocket).run()
        except websockets.ConnectionClosed as closed:
            logger.info('connection closed: %s', closed)
        except (TimeoutError, json.JSONDecodeError) as error:
            logger.warning('session ended: %r', error)
        await websocket.close()


async def main_async(args: argparse.Namespace, noise_psk: bytes | None) -> None:
    # SIGTERM, as Kubernetes sends it, cancels this task, so that peripherals are
    # released, the Bluetooth function is disabled and the snoop file is flushed.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    async with open_controller(args.firmware_dir, args.snoop) as (device, transport):
        logger.info('controller up: public address %s', device.public_address)
        radio = Radio(device)
        servers = []
        if args.url:
            servers.append(asyncio.create_task(serve(radio, args.url)))
        if args.esphome_port is not None:
            proxy = esphome.Server(radio, args.name, args.esphome_connections, noise_psk)
            servers.append(asyncio.create_task(proxy.serve(args.esphome_port)))
        lost = asyncio.ensure_future(transport.source.terminated)
        try:
            done, _ = await asyncio.wait({*servers, lost}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for server in servers:
                server.cancel()
            await asyncio.gather(*servers, return_exceptions=True)
        if lost in done:
            raise SystemExit('the controller went away')
        for server in done:
            server.result()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('url', nargs='?', help="matterjs-server's /ble endpoint")
    parser.add_argument('--esphome-port', type=int, metavar='PORT', help="serve ESPHome's native API (Bluetooth proxy) on PORT")
    parser.add_argument('--name', default='ms01-bt', help='the ESPHome device name')
    parser.add_argument(
        '--esphome-connections', type=int, default=2, metavar='N', help='peripheral connections that ESPHome clients may hold'
    )
    parser.add_argument('--firmware-dir', type=pathlib.Path, default=pathlib.Path('/lib/firmware'))
    parser.add_argument('--snoop', type=pathlib.Path, metavar='FILE', help='write HCI traffic as btsnoop')
    parser.add_argument('--log-level', default='INFO')
    args = parser.parse_args()
    if not args.url and args.esphome_port is None:
        parser.error('give a matterjs-server URL, --esphome-port or both')

    logging.basicConfig(level=args.log_level.upper(), format='%(asctime)s %(name)s %(levelname)s %(message)s')
    noise_psk = None
    if encoded := os.environ.get(esphome.NOISE_PSK_ENV):
        try:
            noise_psk = base64.b64decode(encoded, validate=True)
        except ValueError:
            noise_psk = b''
        if len(noise_psk) != 32:
            parser.error(f'{esphome.NOISE_PSK_ENV} must be the base64 of 32 bytes')
    try:
        asyncio.run(main_async(args, noise_psk))
    except asyncio.CancelledError:
        logger.info('stopped')


if __name__ == '__main__':
    main()
