"""Checks the proxy against matterjs-server's `/ble` protocol (docs/ble-proxy-protocol.md, v1.6.1).

A test-side WebSocket server plays matterjs-server, following the protocol
document. The proxy's device and a simulated Matter peripheral share a Bumble
virtual link, and the peripheral's GATT server records what reaches it, so the
BLE side is observed independently of the proxy's own replies.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import struct

import websockets
from bumble.controller import Controller
from bumble.core import UUID, AdvertisingData, PhysicalTransport
from bumble.device import Device
from bumble.gatt import Characteristic, CharacteristicValue, Service
from bumble.hci import Address
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

from tests.matter_server import Client, FakeServer
from ms01_bt.proxy import serve

MATTER_SERVICE = '0000FFF6-0000-1000-8000-00805F9B34FB'
C1 = '18EE2EF5-263D-4559-959F-4F9C429F9D11'
C2 = '18EE2EF5-263D-4559-959F-4F9C429F9D12'
C3 = '64630238-8772-45F2-B87D-748A83218F04'  # matter.js's MatterBle.C3_CHARACTERISTIC_UUID
# Discriminator 3840, vendor 0xFFF1, product 0x8001: the advertisement of matter.js's test devices.
MATTER_SERVICE_DATA = bytes.fromhex('00000ff1ff018000')
C3_VALUE = b'additional data'
HANDSHAKE_REQUEST = bytes.fromhex('656c04000000f40008')
HANDSHAKE_RESPONSE = bytes.fromhex('656c0400f40005')
PERIPHERAL_ADDRESS = 'C1:22:33:44:55:66'  # random static
OTHER_ADDRESS = 'C7:88:99:AA:BB:CC'
TIMEOUT = 10.0


class VirtualLink(LocalLink):
    """Bumble's local link, sending LE data from the address the connection uses.

    LocalLink sends LE data from the sender's random address, so a central
    connected with its public address, as the proxy is, never receives replies.
    """

    def send_acl_data(self, sender_controller, destination_address, transport, data) -> None:
        connection = sender_controller.le_connections.get(destination_address)
        destination = self.find_le_controller(destination_address)
        if transport != PhysicalTransport.LE or connection is None or destination is None:
            super().send_acl_data(sender_controller, destination_address, transport, data)
            return
        asyncio.get_running_loop().call_soon(destination.on_link_acl_data, connection.self_address, transport, data)


def device_on(link: LocalLink, name: str, public: str, random: str) -> Device:
    """A device whose public and random addresses differ, so the address type matters."""
    controller = Controller(name, link=link, public_address=public)
    return Device(name, address=Address(random), host=Host(controller, AsyncPipeSink(controller)))


class Peripheral:
    """A Matter commissionable peripheral that records the ATT traffic it receives."""

    def __init__(self, link: LocalLink) -> None:
        self.device = device_on(link, 'peripheral', '00:00:00:00:00:01', PERIPHERAL_ADDRESS)
        # C1 writes as (ATT PDU name, value) and C2 CCCD changes as ('C2 indications', enabled), in arrival order.
        self.received: list[tuple[str, object]] = []
        self.connections = []
        self.disconnections = []
        self.c1 = Characteristic(
            C1, Characteristic.Properties.WRITE, Characteristic.WRITEABLE, CharacteristicValue(write=self.on_c1)
        )
        self.c2 = Characteristic(C2, Characteristic.Properties.INDICATE, Characteristic.READABLE, b'')
        self.c3 = Characteristic(C3, Characteristic.Properties.READ, Characteristic.READABLE, C3_VALUE)
        self.c2.on('subscription', self.on_c2_subscription)
        self.device.add_service(Service(MATTER_SERVICE, [self.c1, self.c2, self.c3]))
        # An ATT request that the peripheral answers by dropping the link instead.
        self.drop_link_on: str | None = None
        self.device.on('connection', self.on_connection)
        pdu_handler = self.device.gatt_server.on_gatt_pdu

        def record_pdu(connection, pdu):
            if pdu.name == self.drop_link_on:
                asyncio.get_running_loop().create_task(connection.disconnect())
                return
            if getattr(pdu, 'attribute_handle', None) == self.c1.handle:
                self.received.append((pdu.name, bytes(pdu.attribute_value)))
            pdu_handler(connection, pdu)

        self.device.gatt_server.on_gatt_pdu = record_pdu

    def on_connection(self, connection) -> None:
        self.connections.append(connection)
        connection.on('disconnection', self.disconnections.append)

    def on_c1(self, connection, value: bytes) -> None:
        # Every BTP packet after the handshake is answered with one indication.
        if value != HANDSHAKE_REQUEST:
            asyncio.get_running_loop().create_task(self.indicate(b'ack:' + value))

    def on_c2_subscription(self, connection, notify: bool, indicate: bool) -> None:
        self.received.append(('C2 indications', indicate))
        if indicate:
            # A real peripheral answers the handshake as soon as C2 indications are enabled.
            asyncio.get_running_loop().create_task(self.indicate(HANDSHAKE_RESPONSE))

    async def indicate(self, value: bytes) -> None:
        await self.device.indicate_subscribers(self.c2, value)

    async def start(self) -> None:
        await self.device.power_on()
        data = AdvertisingData([
            (AdvertisingData.FLAGS, bytes([0x06])),
            (AdvertisingData.SERVICE_DATA_16_BIT_UUID, struct.pack('<H', 0xFFF6) + MATTER_SERVICE_DATA),
        ])
        # Like a commissionable device, it advertises again after a disconnection.
        await self.device.start_advertising(advertising_data=bytes(data), advertising_interval_min=20, auto_restart=True)


async def discover_matter_device(client: Client) -> dict:
    await client.ok('start_scan', service_uuids=['fff6'], allow_duplicates=False)
    while True:
        data = await client.event('device_discovered')
        if data['address'] == PERIPHERAL_ADDRESS:
            return data


@contextlib.asynccontextmanager
async def setup():
    link = VirtualLink()
    proxy_device = device_on(link, 'proxy', 'A0:A1:A2:A3:A4:A5', 'E0:E1:E2:E3:E4:E5')
    peripheral = Peripheral(link)
    other = device_on(link, 'other', '00:00:00:00:00:02', OTHER_ADDRESS)
    await proxy_device.power_on()
    await peripheral.start()
    await other.power_on()
    await other.start_advertising(
        advertising_data=bytes(AdvertisingData([(AdvertisingData.COMPLETE_LOCAL_NAME, b'not matter')])),
        advertising_interval_min=20,
    )

    server = FakeServer()
    async with websockets.serve(server.handler, '127.0.0.1', 0) as ws_server:
        port = ws_server.sockets[0].getsockname()[1]
        proxy = asyncio.create_task(serve(proxy_device, f'ws://127.0.0.1:{port}/ble'))
        try:
            client = await asyncio.wait_for(server.connected.get(), TIMEOUT)
            yield client, peripheral, proxy_device, server
        finally:
            proxy.cancel()
            await asyncio.gather(proxy, return_exceptions=True)


def run(coroutine) -> None:
    asyncio.run(asyncio.wait_for(coroutine, 60))


def test_commissioning_sequence() -> None:
    """The protocol document's Matter commissioning sequence, from scan to teardown."""

    async def scenario() -> None:
        async with setup() as (client, peripheral, _, _):
            discovered = await discover_matter_device(client)
            assert discovered['connectable'] is True
            service_data = {UUID(key): base64.b64decode(value) for key, value in discovered['service_data'].items()}
            assert service_data == {UUID('FFF6'): MATTER_SERVICE_DATA}
            await client.ok('stop_scan')

            connected = await client.ok('connect', address=PERIPHERAL_ADDRESS)
            handle = connected['connection_handle']
            assert len(peripheral.connections) == 1
            assert connected['mtu'] == peripheral.connections[0].att_mtu

            services = (await client.ok('discover_services', connection_handle=handle))['services']
            matter = next(s['uuid'] for s in services if UUID(s['uuid']) == UUID(MATTER_SERVICE))
            characteristics = (
                await client.ok('discover_characteristics', connection_handle=handle, service_uuid=matter)
            )['characteristics']
            properties = {UUID(c['uuid']): set(c['properties']) for c in characteristics}
            assert properties == {UUID(C1): {'write'}, UUID(C2): {'indicate'}, UUID(C3): {'read'}}

            read = await client.ok('read_characteristic', connection_handle=handle, characteristic_uuid=C3)
            assert base64.b64decode(read['value']) == C3_VALUE

            await client.ok(
                'write_and_subscribe',
                connection_handle=handle,
                write_uuid=C1,
                write_value=base64.b64encode(HANDSHAKE_REQUEST).decode(),
                write_response=True,
                subscribe_uuid=C2,
            )
            # The handshake write is acknowledged before C2 is enabled.
            assert peripheral.received == [('ATT_WRITE_REQUEST', HANDSHAKE_REQUEST), ('C2 indications', True)]
            # The indication sent the moment C2 was enabled is forwarded, not lost.
            assert await client.frame() == (0x02, handle, HANDSHAKE_RESPONSE)

            for packet in (b'btp-1', b'btp-2', b'btp-3'):
                await client.websocket.send(struct.pack('>BH', 0x01, handle) + packet)
            replies = [await client.frame() for _ in range(3)]
            assert replies == [(0x02, handle, b'ack:btp-' + n) for n in (b'1', b'2', b'3')]
            # C1 does not offer write without response, so BTP writes need a Write Request.
            assert peripheral.received[2:] == [('ATT_WRITE_REQUEST', b'btp-' + n) for n in (b'1', b'2', b'3')]

            await client.ok('unsubscribe_characteristic', connection_handle=handle, characteristic_uuid=C2)
            assert peripheral.received[-1] == ('C2 indications', False)

            await client.ok('disconnect', connection_handle=handle)
            await asyncio.wait_for(_until(lambda: peripheral.disconnections), TIMEOUT)
            response = await client.command('read_characteristic', connection_handle=handle, characteristic_uuid=C3)
            assert response['error'] == 'not_connected'
            # A disconnect the server asked for is not reported as an event.
            assert 'disconnected' not in client.order

    run(scenario())


def test_scan_reports_only_matching_advertisers() -> None:
    """With the fff6 filter only the Matter peripheral is reported; without it the other device is too."""

    async def scenario() -> None:
        async with setup() as (client, _, _, _):
            await client.ok('start_scan', service_uuids=['fff6'], allow_duplicates=True)
            await asyncio.sleep(1.0)
            # A second start_scan re-arms the running scan with new parameters.
            # Events sent before its response belong to the first scan.
            await client.ok('start_scan', service_uuids=[], allow_duplicates=False)
            filtered = _drain(client.events)
            assert {e['data']['address'] for e in filtered} == {PERIPHERAL_ADDRESS}
            assert len(filtered) > 1  # duplicates allowed

            await asyncio.sleep(1.0)
            unfiltered = _drain(client.events)
            addresses = [e['data']['address'] for e in unfiltered]
            assert sorted(addresses) == sorted({PERIPHERAL_ADDRESS, OTHER_ADDRESS})  # once each

            await client.ok('stop_scan')
            response = await client.command('stop_scan')
            assert response['error'] == 'not_scanning'

    run(scenario())


def test_connect_requires_discovery() -> None:
    """The proxy connects only to a peripheral it reported, even one that is advertising."""

    async def scenario() -> None:
        async with setup() as (client, peripheral, _, _):
            response = await client.command('connect', address=PERIPHERAL_ADDRESS)
            assert response['error'] == 'device_not_found'
            assert peripheral.connections == []

    run(scenario())


def test_peripheral_disconnect_is_reported() -> None:
    async def scenario() -> None:
        async with setup() as (client, peripheral, _, _):
            await discover_matter_device(client)
            await client.ok('stop_scan')
            handle = (await client.ok('connect', address=PERIPHERAL_ADDRESS))['connection_handle']

            await peripheral.connections[0].disconnect()
            assert (await client.event('disconnected'))['connection_handle'] == handle
            response = await client.command('discover_services', connection_handle=handle)
            assert response['error'] == 'not_connected'

    run(scenario())


def test_link_lost_during_a_command() -> None:
    """A command whose link drops is answered, and the session goes on."""

    async def scenario() -> None:
        async with setup() as (client, peripheral, _, _):
            await discover_matter_device(client)
            await client.ok('stop_scan')
            handle = (await client.ok('connect', address=PERIPHERAL_ADDRESS))['connection_handle']

            peripheral.drop_link_on = 'ATT_READ_BY_GROUP_TYPE_REQUEST'
            response = await client.command('discover_services', connection_handle=handle)
            assert response['error'] == 'not_connected'
            assert (await client.event('disconnected'))['connection_handle'] == handle

            await client.ok('start_scan', service_uuids=['fff6'])

    run(scenario())


def test_socket_close_releases_peripherals_and_reconnects() -> None:
    """Closing the WebSocket drops the BLE connection and the scan; the proxy then reconnects."""

    async def scenario() -> None:
        async with setup() as (client, peripheral, proxy_device, server):
            await discover_matter_device(client)
            await client.ok('connect', address=PERIPHERAL_ADDRESS)

            await client.websocket.close()
            await asyncio.wait_for(_until(lambda: peripheral.disconnections), TIMEOUT)
            await asyncio.wait_for(_until(lambda: not proxy_device.is_scanning), TIMEOUT)

            again = await asyncio.wait_for(server.connected.get(), TIMEOUT)
            await discover_matter_device(again)
            await again.ok('stop_scan')
            await again.ok('connect', address=PERIPHERAL_ADDRESS)
            assert len(peripheral.connections) == 2

    run(scenario())


async def _until(condition) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def _drain(queue: asyncio.Queue) -> list:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items
