"""Checks the ESPHome Bluetooth proxy with aioesphomeapi's own client, as Home Assistant uses it.

The proxy's device, two notifying peripherals and a Matter peripheral share a
Bumble virtual link. The expected values come from outside the proxy: the
peripherals' own ATT recordings and handles, Bumble's controller scan state, and
the displayed addresses that Home Assistant's `bluetooth_data_tools` decodes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Callable

import pytest
import websockets
from aioesphomeapi.core import BluetoothGATTAPIError
from aioesphomeapi import (
    APIClient,
    InvalidEncryptionKeyAPIError,
    RequiresEncryptionAPIError,
    api_pb2,
)
from bluetooth_data_tools import int_to_bluetooth_address, parse_advertisement_data_bytes
from bumble import hci
from bumble.core import AdvertisingData
from bumble.device import AdvertisementDataAccumulator

from ms01_bt import esphome
from ms01_bt.proxy import serve
from ms01_bt.radio import Radio
from tests.matter_server import Client as MatterClient
from tests.matter_server import FakeServer
from tests.virtual import (
    PERIPHERAL_ADDRESS,
    SENSOR_DESCRIPTION,
    SENSOR_SERVICE,
    SENSOR_VALUE,
    NotifyPeripheral,
    Peripheral,
    VirtualController,
    VirtualLink,
    device_on,
)

TIMEOUT = 10.0
CENTRAL_PUBLIC = 'A0:A1:A2:A3:A4:A5'
# Home Assistant's identity for a proxy named test-proxy: the first six bytes of the name's SHA-256, dab01d73cbbc, with
# the first byte's local bit set and multicast bit cleared. A release that changes it orphans every installed proxy.
DEVICE_MAC = 'DA:B0:1D:73:CB:BC'
CENTRAL_RANDOM = 'E0:E1:E2:E3:E4:E5'
FIRST = 'C1:A0:00:00:00:01'
SECOND = 'C1:B0:00:00:00:02'
SILENT = 'C1:EE:00:00:00:99'  # advertises nothing, so a connection to it stays pending
RANDOM = 1
NOISE_KEY = base64.b64encode(bytes(range(32))).decode()
# ESPHome's BluetoothProxyFeature: passive scan, active connections, remote caching, raw advertisements, state and mode.
FEATURES = 1 | 2 | 4 | 32 | 64
# Plaintext frames (0x00, length, type) of ESPHome's PingRequest, type 7, and PingResponse, type 8, which are empty.
PING_REQUEST = b'\x00\x00\x07'
PING_RESPONSE = b'\x00\x00\x08'
# ATT's characteristic properties: read, write without response, write, notify.
PROPERTIES = 0x02 | 0x04 | 0x08 | 0x10


def number(address: str) -> int:
    """ESPHome's integer for a displayed address, the first byte most significant."""
    return int(address.replace(':', ''), 16)


@dataclasses.dataclass
class Environment:
    port: int
    controller: VirtualController
    peripherals: dict[str, NotifyPeripheral]
    matter: Peripheral
    matterjs: MatterClient


@contextlib.asynccontextmanager
async def environment(connections: int = 2, noise_psk: bytes | None = None) -> AsyncIterator[Environment]:
    link = VirtualLink()
    central = device_on(link, 'central', CENTRAL_PUBLIC, CENTRAL_RANDOM)
    peripherals = {FIRST: NotifyPeripheral(link, '00:00:00:00:00:11', FIRST), SECOND: NotifyPeripheral(link, '00:00:00:00:00:12', SECOND)}
    matter = Peripheral(link)
    await central.power_on()
    for peripheral in (*peripherals.values(), matter):
        await peripheral.start()

    radio = Radio(central)
    server = esphome.Server(radio, 'test-proxy', connections, noise_psk)
    matter_server = FakeServer()
    async with (
        await server.listen('127.0.0.1', 0) as listener,
        websockets.serve(matter_server.handler, '127.0.0.1', 0) as matter_listener,
    ):
        url = f'ws://127.0.0.1:{matter_listener.sockets[0].getsockname()[1]}/ble'
        matterjs = asyncio.create_task(serve(radio, url))
        try:
            yield Environment(
                listener.sockets[0].getsockname()[1],
                central.controller,
                peripherals,
                matter,
                await asyncio.wait_for(matter_server.connected.get(), TIMEOUT),
            )
        finally:
            matterjs.cancel()
            await asyncio.gather(matterjs, return_exceptions=True)


@contextlib.asynccontextmanager
async def api_client(env: Environment, noise_psk: str | None = None) -> AsyncIterator[APIClient]:
    client = APIClient('127.0.0.1', env.port, None, noise_psk=noise_psk)
    await client.connect(login=False)
    try:
        yield client
    finally:
        await client.disconnect()


def run(coroutine) -> None:
    asyncio.run(asyncio.wait_for(coroutine, 60))


async def until(condition: Callable[[], object], timeout: float = TIMEOUT) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def scan_mode(env: Environment) -> str | None:
    """What the controller is scanning as, which only the controller's own state can say."""
    if not env.controller.le_scan_enable:
        return None
    return 'active' if env.controller.le_scan_type == hci.HCI_LE_Set_Scan_Parameters_Command.ACTIVE_SCANNING else 'passive'


class Link:
    """A client's connection to a peripheral, with the connection states the proxy reported."""

    def __init__(self, client: APIClient, address: str) -> None:
        self.client = client
        self.address = number(address)
        self.states: list[tuple[bool, int, int]] = []

    async def open(self, with_cache: bool = False, timeout: float = TIMEOUT) -> Link:
        await self.client.bluetooth_device_connect(
            self.address,
            lambda *state: self.states.append(state),
            timeout=timeout,
            feature_flags=FEATURES,
            has_cache=with_cache,
            address_type=RANDOM,
        )
        return self


async def connect(client: APIClient, address: str, with_cache: bool = False) -> Link:
    link = await Link(client, address).open(with_cache)
    assert link.states[-1][0], link.states
    return link


async def subscribe_free(client: APIClient) -> list[tuple[int, int, list[int]]]:
    updates: list[tuple[int, int, list[int]]] = []
    client.subscribe_bluetooth_connections_free(lambda free, limit, allocated: updates.append((free, limit, list(allocated))))
    await until(lambda: updates)
    return updates


def test_device_info_reports_a_named_identity_and_exactly_the_supported_features() -> None:
    """The identity comes from the name and the Bluetooth address from the radio, and no unsupported feature is claimed."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            info = await client.device_info()
            assert info.name == 'test-proxy'
            assert info.mac_address == DEVICE_MAC
            assert info.bluetooth_mac_address == CENTRAL_PUBLIC
            assert info.bluetooth_proxy_feature_flags == FEATURES == 103
            assert info.project_name == 'zariel.ms01-bt'
            assert info.project_version
            assert info.esphome_version == ''
            assert info.api_encryption_supported is False
            assert client.api_version.major == 1 and client.api_version.minor >= 9

            capabilities = await client.device_capabilities()
            assert capabilities.bluetooth_proxy.feature_flags == FEATURES
            assert capabilities.bluetooth_proxy.mac_address == CENTRAL_PUBLIC

            entities, services = await client.list_entities_services()
            assert (entities, services) == ([], [])

    run(scenario())


def test_identities_are_locally_administered_unicast_and_never_change() -> None:
    """The deployed name keeps its identity, and the address bits are fixed whatever the hash's first byte."""
    # The first six bytes of each name's SHA-256, from sha256sum, are 0b49fcc042ff, 51f88ad60437 and a4ee519f77da.
    assert esphome.device_mac('ms01-bt') == '0A:49:FC:C0:42:FF'
    assert esphome.device_mac('ms01-bt-1') == '52:F8:8A:D6:04:37'
    assert esphome.device_mac('ms01-bt-0') == 'A6:EE:51:9F:77:DA'


def test_raw_advertisements_decode_to_the_advertiser_address() -> None:
    """Home Assistant's decoding of an advertisement's address, type and data gives what the peripheral advertises."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            received: list[api_pb2.BluetoothLERawAdvertisement] = []
            client.subscribe_bluetooth_le_raw_advertisements(lambda batch: received.extend(batch.advertisements))
            await until(lambda: any(int_to_bluetooth_address(a.address) == FIRST for a in received))

            advertisement = next(a for a in received if int_to_bluetooth_address(a.address) == FIRST)
            assert advertisement.address_type == RANDOM
            assert advertisement.rssi == -50  # Bumble's virtual controller reports -50 dBm
            local_name, *_ = parse_advertisement_data_bytes(bytes(advertisement.data))
            assert local_name == 'notifier'
            # Nothing is reported from the controller's own addresses.
            assert {int_to_bluetooth_address(a.address) for a in received} >= {FIRST, SECOND}
            assert CENTRAL_PUBLIC not in {int_to_bluetooth_address(a.address) for a in received}

    run(scenario())


def test_raw_advertisement_data_is_the_advertisement_with_its_scan_response() -> None:
    """Bumble's `data_bytes` holds only the scan response once the two are merged; the proxy sends both."""
    advertised = bytes(AdvertisingData([(AdvertisingData.COMPLETE_LOCAL_NAME, b'name')]))
    scan_response = bytes(AdvertisingData([(AdvertisingData.SERVICE_DATA_16_BIT_UUID, b'\x0f\x18\x01')]))
    address = hci.Address('C1:22:33:44:55:66')
    accumulator = AdvertisementDataAccumulator(passive=False)

    def report(event_type: int, data: bytes) -> hci.HCI_LE_Advertising_Report_Event.Report:
        return hci.HCI_LE_Advertising_Report_Event.Report(event_type, address.address_type, address, data, -60)

    assert accumulator.update(report(hci.HCI_LE_Advertising_Report_Event.EventType.ADV_IND, advertised)) is None
    merged = accumulator.update(report(hci.HCI_LE_Advertising_Report_Event.EventType.SCAN_RSP, scan_response))

    assert merged.data_bytes == scan_response
    raw = esphome.raw_advertisement(merged)
    assert raw.data == advertised + scan_response
    assert int_to_bluetooth_address(raw.address) == 'C1:22:33:44:55:66'
    assert (raw.address_type, raw.rssi) == (RANDOM, -60)


def test_scan_mode_follows_the_strongest_want_across_both_proxies() -> None:
    """Passive and active make an active scan, matterjs stopping leaves ESPHome's scan running, and each is observed in the controller."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            states: list[tuple[int, int, int]] = []
            client.subscribe_bluetooth_scanner_state(lambda s: states.append((s.state, s.mode, s.configured_mode)))
            client.bluetooth_scanner_set_mode(api_pb2.BLUETOOTH_SCANNER_MODE_PASSIVE)
            received: list[api_pb2.BluetoothLERawAdvertisement] = []
            client.subscribe_bluetooth_le_raw_advertisements(lambda batch: received.extend(batch.advertisements))
            await until(lambda: scan_mode(env) == 'passive' and received)
            running = api_pb2.BLUETOOTH_SCANNER_STATE_RUNNING
            passive = api_pb2.BLUETOOTH_SCANNER_MODE_PASSIVE
            active = api_pb2.BLUETOOTH_SCANNER_MODE_ACTIVE
            await until(lambda: states and states[-1] == (running, passive, passive))

            await env.matterjs.ok('start_scan', service_uuids=['fff6'])
            await until(lambda: scan_mode(env) == 'active')
            await until(lambda: states[-1] == (running, active, passive))

            await env.matterjs.ok('stop_scan')
            await until(lambda: scan_mode(env) == 'passive')
            assert states[-1] == (running, passive, passive)
            # ESPHome's advertisements go on after matterjs stopped scanning.
            before = len(received)
            await until(lambda: len(received) > before + 2)

            client.bluetooth_scanner_set_mode(api_pb2.BLUETOOTH_SCANNER_MODE_ACTIVE)
            await until(lambda: scan_mode(env) == 'active')

    run(scenario())


def test_scan_stops_when_the_last_consumer_goes() -> None:
    """Unsubscribing and closing the connection each clear the client's want, and matterjs's own want holds the scan meanwhile."""

    async def scenario() -> None:
        async with environment() as env:
            async with api_client(env) as client:
                unsubscribe = client.subscribe_bluetooth_le_raw_advertisements(lambda batch: None)
                await until(lambda: scan_mode(env) == 'active')
                await env.matterjs.ok('start_scan', service_uuids=['fff6'])
                unsubscribe()
                await asyncio.sleep(0.2)
                assert scan_mode(env) == 'active'
                await env.matterjs.ok('stop_scan')
                await until(lambda: scan_mode(env) is None)

                client.subscribe_bluetooth_le_raw_advertisements(lambda batch: None)
                await until(lambda: scan_mode(env) == 'active')
            await until(lambda: scan_mode(env) is None)

    run(scenario())


def test_discovery_reports_value_handles_and_exact_descriptors() -> None:
    """Handles are the peripheral's own: the service's first, the characteristic's value handle, each descriptor's own."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            peripheral = env.peripherals[FIRST]
            link = await connect(client, FIRST)
            # The response waited for discovery of services, characteristics and descriptors.
            assert 'ATT_READ_BY_GROUP_TYPE_REQUEST' in peripheral.pdus
            assert 'ATT_READ_BY_TYPE_REQUEST' in peripheral.pdus
            assert 'ATT_FIND_INFORMATION_REQUEST' in peripheral.pdus
            assert peripheral.mtu_requests == [517]
            assert link.states == [(True, peripheral.connections[0].att_mtu, 0)]

            services = (await client.bluetooth_gatt_get_services(link.address)).services
            service = next(s for s in services if s.uuid == SENSOR_SERVICE.lower())
            assert service.handle == peripheral.service.handle
            [characteristic] = service.characteristics
            assert characteristic.uuid == '4a8f0002-6b1d-4c2e-9a3b-5d7e8f901234'
            assert characteristic.handle == peripheral.characteristic.handle
            assert characteristic.properties == PROPERTIES
            assert [(d.uuid, d.handle) for d in characteristic.descriptors] == [
                ('00002901-0000-1000-8000-00805f9b34fb', peripheral.description.handle),
                ('00002902-0000-1000-8000-00805f9b34fb', peripheral.cccd.handle),
            ]

            assert bytes(await client.bluetooth_gatt_read(link.address, characteristic.handle)) == SENSOR_VALUE
            assert bytes(await client.bluetooth_gatt_read_descriptor(link.address, peripheral.description.handle)) == SENSOR_DESCRIPTION

    run(scenario())


def test_connect_with_a_cache_answers_when_the_link_is_up() -> None:
    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            peripheral = env.peripherals[FIRST]
            await connect(client, FIRST, with_cache=True)
            assert 'ATT_READ_BY_GROUP_TYPE_REQUEST' not in peripheral.pdus

    run(scenario())


def test_writes_arrive_as_the_requested_att_pdus_and_errors_pass_through() -> None:
    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            peripheral = env.peripherals[FIRST]
            handle = peripheral.characteristic.handle
            link = await connect(client, FIRST)

            await client.bluetooth_gatt_write(link.address, handle, b'with', response=True)
            await client.bluetooth_gatt_write(link.address, handle, b'without', response=False)
            await until(lambda: ('ATT_WRITE_COMMAND', handle, b'without') in peripheral.received)
            assert peripheral.received == [('ATT_WRITE_REQUEST', handle, b'with'), ('ATT_WRITE_COMMAND', handle, b'without')]

            # The description is read-only, and the peripheral's ATT error comes back unchanged.
            with pytest.raises(BluetoothGATTAPIError) as raised:
                await client.bluetooth_gatt_write_descriptor(link.address, peripheral.description.handle, b'x')
            assert raised.value.error.error == 0x03
            with pytest.raises(BluetoothGATTAPIError) as raised:
                await client.bluetooth_gatt_read(link.address, 0x0FFF)
            assert raised.value.error.error == 0x01

    run(scenario())


def test_notify_registers_without_writing_the_cccd_and_forwards_notifications() -> None:
    """The client enables notifications itself, so the peripheral sees exactly one CCCD write, and then its notifications arrive."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            peripheral = env.peripherals[FIRST]
            handle, cccd = peripheral.characteristic.handle, peripheral.cccd.handle
            link = await connect(client, FIRST)
            notifications: list[tuple[int, bytes]] = []

            await client.bluetooth_gatt_start_notify(link.address, handle, lambda h, data: notifications.append((h, bytes(data))))
            assert [r for r in peripheral.received if r[1] == cccd] == []

            await client.bluetooth_gatt_write_descriptor(link.address, cccd, b'\x01\x00')
            assert [r for r in peripheral.received if r[1] == cccd] == [('ATT_WRITE_REQUEST', cccd, b'\x01\x00')]

            await peripheral.notify(b'first')
            await peripheral.notify(b'second')
            await until(lambda: len(notifications) == 2)
            assert notifications == [(handle, b'first'), (handle, b'second')]

    run(scenario())


def test_clients_receive_only_their_own_notifications() -> None:
    async def scenario() -> None:
        async with environment() as env, api_client(env) as first, api_client(env) as second:
            seen: dict[str, list[api_pb2.BluetoothGATTNotifyDataResponse]] = {'first': [], 'second': []}
            # Every notification message that reaches a client, whatever its address.
            first._get_connection().add_message_callback(seen['first'].append, (api_pb2.BluetoothGATTNotifyDataResponse,))
            second._get_connection().add_message_callback(seen['second'].append, (api_pb2.BluetoothGATTNotifyDataResponse,))

            for client, address in ((first, FIRST), (second, SECOND)):
                peripheral = env.peripherals[address]
                link = await connect(client, address)
                await client.bluetooth_gatt_start_notify(link.address, peripheral.characteristic.handle, lambda *_: None)
                await client.bluetooth_gatt_write_descriptor(link.address, peripheral.cccd.handle, b'\x01\x00')

            await env.peripherals[FIRST].notify(b'for first')
            await env.peripherals[SECOND].notify(b'for second')
            await until(lambda: seen['first'] and seen['second'])
            await asyncio.sleep(0.2)
            assert [(m.address, m.data) for m in seen['first']] == [(number(FIRST), b'for first')]
            assert [(m.address, m.data) for m in seen['second']] == [(number(SECOND), b'for second')]

    run(scenario())


def test_slots_are_counted_for_esphome_only_and_freed_on_every_end_of_a_link() -> None:
    async def scenario() -> None:
        async with environment(connections=2) as env, api_client(env) as first:
            updates = await subscribe_free(first)
            assert updates == [(2, 2, [])]

            await connect(first, FIRST)
            link = await connect(first, SECOND)
            await until(lambda: updates[-1] == (0, 2, [number(FIRST), number(SECOND)]))
            # The allocated addresses are exactly the held slots.
            assert all(free + len(allocated) == limit for free, limit, allocated in updates)

            # No slot is left: the answer is a failed connection with error 0.
            refused = await Link(first, SILENT).open()
            assert refused.states == [(False, 0, 0)]
            assert updates[-1][0] == 0

            # matterjs's connections do not count against ESPHome's slots, and ESPHome's do not block them.
            await env.matterjs.ok('start_scan', service_uuids=['fff6'])
            while (await env.matterjs.event('device_discovered'))['address'] != PERIPHERAL_ADDRESS:
                pass
            await env.matterjs.ok('stop_scan')
            await env.matterjs.ok('connect', address=PERIPHERAL_ADDRESS)
            assert len(env.matter.connections) == 1
            assert updates[-1] == (0, 2, [number(FIRST), number(SECOND)])

            # The peripheral ends one link.
            await env.peripherals[SECOND].connections[0].disconnect()
            await until(lambda: updates[-1] == (1, 2, [number(FIRST)]))
            assert link.states[-1][0] is False

            async with api_client(env) as second:
                other = await subscribe_free(second)
                assert other[-1] == (1, 2, [number(FIRST)])

                # A closed TCP connection frees its slots, and its links are dropped on the air.
                await first.disconnect()
                await until(lambda: other[-1] == (2, 2, []))
                await until(lambda: env.peripherals[FIRST].disconnections)

    run(scenario())


def test_disconnect_during_a_pending_connect_frees_the_slot_and_the_radio_promptly() -> None:
    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            updates = await subscribe_free(client)
            pending = Link(client, SILENT)
            opening = asyncio.create_task(pending.open(timeout=30))
            await until(lambda: updates[-1] == (1, 2, [number(SILENT)]))

            # The read loop goes on answering while a connect is pending.
            await asyncio.wait_for(client.device_info(), 2)

            await asyncio.wait_for(client.bluetooth_device_disconnect(number(SILENT)), 2)
            await until(lambda: updates[-1] == (2, 2, []))
            await asyncio.wait_for(opening, 2)
            assert pending.states == [(False, 0, 0)]
            # The controller's attempt was cancelled, so the next connection is possible.
            assert env.controller.pending_le_connection is None
            await connect(client, FIRST)

            # A disconnect for an address that has no link is still answered.
            await asyncio.wait_for(client.bluetooth_device_disconnect(number(SECOND)), 2)

    run(scenario())


def test_a_link_lost_before_the_connect_returns_frees_the_slot() -> None:
    """The scan resumes after a connect, so a link can drop before the proxy has the connection; its slot must still come back."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            updates = await subscribe_free(client)
            client.subscribe_bluetooth_le_raw_advertisements(lambda batch: None)
            await until(lambda: scan_mode(env) == 'active')

            env.controller.drops_connections = True
            lost = await Link(client, FIRST).open()
            assert lost.states[-1][0] is False and lost.states[-1][2] == 0x13
            await until(lambda: updates[-1] == (2, 2, []))
            await until(lambda: not env.controller.le_connections)

            # Nothing is left in the way of the next connection, and the scan resumed.
            env.controller.drops_connections = False
            await connect(client, SECOND)
            await until(lambda: scan_mode(env) == 'active')

    run(scenario())


def test_a_connection_completed_by_the_controller_after_a_cancel_is_dropped() -> None:
    """A controller may complete an attempt that it was asked to cancel; no link may be left holding a slot."""

    async def scenario() -> None:
        async with environment() as env, api_client(env) as client:
            peripheral = env.peripherals[FIRST]
            updates = await subscribe_free(client)
            env.controller.holding = True
            env.controller.completes_on_cancel = True
            opening = asyncio.create_task(Link(client, FIRST).open())
            await until(lambda: updates[-1] == (1, 2, [number(FIRST)]))
            await until(lambda: env.controller.pending_le_connection is not None)

            await asyncio.wait_for(client.bluetooth_device_disconnect(number(FIRST)), 2)
            await asyncio.wait_for(opening, 2)

            # The controller made the connection after the cancel, and the proxy ended it.
            await until(lambda: peripheral.connections)
            await until(lambda: peripheral.disconnections)
            await until(lambda: not env.controller.le_connections)
            await until(lambda: updates[-1] == (2, 2, []))
            await connect(client, SECOND)

    run(scenario())


def test_a_client_that_sends_nothing_is_kept_by_answering_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    """aioesphomeapi sends nothing while it hears from the proxy, so the proxy's own pings keep it connected."""

    async def scenario() -> None:
        monkeypatch.setattr(esphome, 'KEEPALIVE_INTERVAL', 0.2)
        async with environment() as env, api_client(env) as client:
            # Several intervals, all well inside the client's own 20 s keepalive.
            await asyncio.sleep(1.5)
            assert (await client.device_info()).name == 'test-proxy'

    run(scenario())


def test_a_client_that_does_not_answer_a_ping_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(esphome, 'KEEPALIVE_INTERVAL', 0.3)
        async with environment() as env:
            reader, writer = await asyncio.open_connection('127.0.0.1', env.port)
            assert await asyncio.wait_for(reader.read(), 5) == PING_REQUEST
            writer.close()

    run(scenario())


def test_a_frame_split_across_a_ping_is_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ping sent while half a frame has arrived loses none of it."""

    async def scenario() -> None:
        monkeypatch.setattr(esphome, 'KEEPALIVE_INTERVAL', 0.3)
        async with environment() as env:
            reader, writer = await asyncio.open_connection('127.0.0.1', env.port)
            writer.write(PING_REQUEST[:1])
            assert await asyncio.wait_for(reader.readexactly(len(PING_REQUEST)), 5) == PING_REQUEST
            writer.write(PING_REQUEST[1:])
            assert await asyncio.wait_for(reader.readexactly(len(PING_RESPONSE)), 5) == PING_RESPONSE
            writer.close()

    run(scenario())


def test_noise_accepts_the_right_key() -> None:
    async def scenario() -> None:
        async with environment(noise_psk=base64.b64decode(NOISE_KEY)) as env, api_client(env, NOISE_KEY) as client:
            assert (await client.device_info()).bluetooth_mac_address == CENTRAL_PUBLIC
            received: list[api_pb2.BluetoothLERawAdvertisement] = []
            client.subscribe_bluetooth_le_raw_advertisements(lambda batch: received.extend(batch.advertisements))
            await until(lambda: received)

    run(scenario())


def test_noise_rejects_the_wrong_key_and_a_plaintext_client() -> None:
    async def scenario() -> None:
        async with environment(noise_psk=base64.b64decode(NOISE_KEY)) as env:
            wrong = base64.b64encode(bytes(reversed(range(32)))).decode()
            with pytest.raises(InvalidEncryptionKeyAPIError) as rejected:
                async with api_client(env, wrong):
                    pass
            # Home Assistant compares this address with the device's identity to tell a wrong key from a wrong device.
            # ESPHome's firmware sends it as twelve lowercase hex digits; aioesphomeapi keeps at most sixteen characters.
            assert (rejected.value.received_name, rejected.value.received_mac) == ('test-proxy', 'dab01d73cbbc')
            with pytest.raises(RequiresEncryptionAPIError):
                async with api_client(env):
                    pass

    run(scenario())
