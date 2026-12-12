"""An ESPHome Bluetooth proxy: the native API (version 1.15) over Bumble, for Home Assistant.

The API's messages are `aioesphomeapi.api_pb2`'s. The server answers only what
Home Assistant needs from a Bluetooth proxy: hello, ping, disconnect, device
information, an empty entity list, capabilities and the Bluetooth messages.
It ignores every other message.

A client sends one request at a time per peripheral and expects the responses
in order, so each link has its own worker that runs its GATT requests in
arrival order. Connecting and disconnecting run as tasks beside the read loop,
which keeps answering pings. Every message to a client goes through one queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aioesphomeapi import api_pb2
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO
from aioesphomeapi.model import BluetoothProxyFeature, BluetoothProxySubscriptionFlag
from bumble import att, core, hci
from bumble.device import Advertisement, Connection, Peer
from bumble.gatt_client import CharacteristicProxy, ServiceProxy
from noise.connection import NoiseConnection

from ms01_bt import __version__
from ms01_bt.radio import Consumer, Radio, Scan

logger = logging.getLogger(__name__)

NOISE_PSK_ENV = 'MS01_BT_NOISE_PSK'
API_VERSION = (1, 15)
PROJECT_NAME = 'zariel.ms01-bt'
# What the proxy does. Pairing, cache clearing and connection parameters are not among it.
FEATURES = int(
    BluetoothProxyFeature.PASSIVE_SCAN
    | BluetoothProxyFeature.ACTIVE_CONNECTIONS
    | BluetoothProxyFeature.REMOTE_CACHING
    | BluetoothProxyFeature.RAW_ADVERTISEMENTS
    | BluetoothProxyFeature.FEATURE_STATE_AND_MODE
)
NOISE_PROTOCOL = b'Noise_NNpsk0_25519_ChaChaPoly_SHA256'
NOISE_PROLOGUE = b'NoiseAPIInit\x00\x00'

HANDSHAKE_TIMEOUT = 10.0
# aioesphomeapi pings only when it has received nothing for 20 s, which a proxy streaming advertisements never
# allows, so the proxy pings a client that has sent nothing for an interval and drops it after a second one.
KEEPALIVE_INTERVAL = 60.0
FLUSH_TIMEOUT = 2.0
CONNECT_TIMEOUT = 30.0
ADVERTISEMENT_BATCH_INTERVAL = 0.1
ADVERTISEMENTS_PER_MESSAGE = 16
# Home Assistant caches GATT services per link and does not need more.
REQUESTED_ATT_MTU = 517
# The error of a request for a peripheral that is not connected.
NOT_CONNECTED = -1

MESSAGE_TYPES = {message: number for number, message in MESSAGE_TYPE_TO_PROTO.items()}
UINT64_MASK = (1 << 64) - 1


class ProtocolError(Exception):
    pass


# Framing


def varuint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


async def read_varuint(reader: asyncio.StreamReader) -> int:
    value = shift = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value
        shift += 7
        if shift > 28:
            raise ProtocolError('varuint too long')


def noise_frame(body: bytes) -> bytes:
    return b'\x01' + len(body).to_bytes(2, 'big') + body


class PlainFrames:
    """Plaintext frames: 0x00, varuint length, varuint type, payload."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def read(self) -> tuple[int, bytes]:
        if await self.reader.readexactly(1) != b'\x00':
            raise ProtocolError('not a plaintext frame')
        length = await read_varuint(self.reader)
        number = await read_varuint(self.reader)
        return number, await self.reader.readexactly(length)

    def write(self, number: int, payload: bytes) -> None:
        self.writer.write(b'\x00' + varuint(len(payload)) + varuint(number) + payload)


class NoiseFrames:
    """Noise frames: 0x01, u16 length, ciphertext of u16 type, u16 length, payload."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, noise: NoiseConnection) -> None:
        self.reader = reader
        self.writer = writer
        self.noise = noise

    async def read(self) -> tuple[int, bytes]:
        body = await read_noise_frame(self.reader)
        try:
            plain = self.noise.decrypt(body)
        except Exception as error:
            raise ProtocolError('undecryptable frame') from error
        if len(plain) < 4:
            raise ProtocolError('short frame')
        return int.from_bytes(plain[:2], 'big'), plain[4:]

    def write(self, number: int, payload: bytes) -> None:
        header = number.to_bytes(2, 'big') + len(payload).to_bytes(2, 'big')
        self.writer.write(noise_frame(bytes(self.noise.encrypt(header + payload))))


async def read_noise_frame(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(3)
    if header[0] != 0x01:
        raise ProtocolError('not a Noise frame')
    return await reader.readexactly(int.from_bytes(header[1:], 'big'))


async def accept_noise(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, psk: bytes, name: str, mac: str
) -> NoiseFrames:
    """The server half of ESPHome's handshake, whose failures are frames that begin with 0x01."""
    header = await reader.readexactly(3)
    if header[0] != 0x01:
        # A plaintext client, which Home Assistant answers by asking for the key.
        writer.write(noise_frame(b'\x01Bad indicator byte'))
        raise ProtocolError('plaintext client on an encrypted port')
    await reader.readexactly(int.from_bytes(header[1:], 'big'))
    # The hello's address is twelve hex digits, as ESPHome's firmware sends it: aioesphomeapi cuts it at sixteen
    # characters, and Home Assistant compares it with the device's identity when it rejects a key.
    hello_mac = mac.replace(':', '').lower()
    writer.write(noise_frame(b'\x01' + name.encode() + b'\x00' + hello_mac.encode() + b'\x00'))

    noise = NoiseConnection.from_name(NOISE_PROTOCOL)
    noise.set_as_responder()
    noise.set_psks(psk)
    noise.set_prologue(NOISE_PROLOGUE)
    noise.start_handshake()
    handshake = await read_noise_frame(reader)
    try:
        if handshake[:1] != b'\x00':
            raise ProtocolError('not a handshake frame')
        noise.read_message(handshake[1:])
    except Exception as error:
        writer.write(noise_frame(b'\x01Handshake MAC failure'))
        raise ProtocolError('handshake failed') from error
    writer.write(noise_frame(b'\x00' + bytes(noise.write_message())))
    return NoiseFrames(reader, writer, noise)


# Conversions


def device_mac(name: str) -> str:
    """The device's MAC address: a locally administered unicast address derived from its name.

    Home Assistant keeps this address as the device's identity and refuses a
    device at the same host that reports another. The proxy reports it as its
    Bluetooth address too, which Home Assistant uses only to name the scanner
    and keys its Bluetooth entry and saved advertisements on. Neither may
    depend on the radio the proxy opened. Another name, or any change to this
    derivation, is a different device to Home Assistant.
    """
    octets = bytearray(hashlib.sha256(name.encode()).digest()[:6])
    octets[0] = octets[0] & 0xFC | 0x02
    return ':'.join(f'{octet:02X}' for octet in octets)


def address_to_int(address: hci.Address) -> int:
    """ESPHome's uint64 has the first displayed byte of the address most significant; Bumble stores it last."""
    return int.from_bytes(address.address_bytes, 'little')


def int_to_address(value: int, address_type: int) -> hci.Address:
    return hci.Address(value.to_bytes(6, 'little'), hci.AddressType(address_type))


def split_uuid(uuid: core.UUID) -> list[int]:
    value = int.from_bytes(uuid.to_bytes(force_128=True), 'little')
    return [value >> 64, value & UINT64_MASK]


def raw_advertisement(advertisement: Advertisement) -> api_pb2.BluetoothLERawAdvertisement:
    # `data` holds the advertisement and its scan response together, where
    # `data_bytes` holds only the last report, which is the scan response.
    return api_pb2.BluetoothLERawAdvertisement(
        address=address_to_int(advertisement.address),
        rssi=advertisement.rssi,
        address_type=int(advertisement.address.address_type),
        data=bytes(advertisement.data),
    )


def service_message(service: ServiceProxy) -> api_pb2.BluetoothGATTService:
    return api_pb2.BluetoothGATTService(
        uuid=split_uuid(service.uuid),
        handle=service.handle,
        characteristics=[characteristic_message(characteristic) for characteristic in service.characteristics],
    )


def characteristic_message(characteristic: CharacteristicProxy) -> api_pb2.BluetoothGATTCharacteristic:
    return api_pb2.BluetoothGATTCharacteristic(
        uuid=split_uuid(characteristic.uuid),
        handle=characteristic.handle,
        properties=int(characteristic.properties),
        descriptors=[
            api_pb2.BluetoothGATTDescriptor(uuid=split_uuid(descriptor.type), handle=descriptor.handle)
            for descriptor in characteristic.descriptors
        ],
    )


@dataclasses.dataclass(eq=False)
class Link:
    """One peripheral connection of a client, keyed by its address."""

    address: int
    target: hci.Address
    connection: Connection | None = None
    peer: Peer | None = None
    # Set once the client has been told that the link is up.
    ready: bool = False
    discovered: bool = False
    # Set when the client asked for the disconnection, which is reported without an error.
    closing: bool = False
    requests: asyncio.Queue[tuple[Any, Callable[[Link, Any], Awaitable[None]]]] = dataclasses.field(
        default_factory=asyncio.Queue
    )
    tasks: list[asyncio.Task] = dataclasses.field(default_factory=list)
    notifying: dict[int, Callable[[bytes], None]] = dataclasses.field(default_factory=dict)


class Server:
    """Accepts ESPHome API clients; they share `connections` peripheral connection slots."""

    def __init__(self, radio: Radio, name: str, connections: int, noise_psk: bytes | None) -> None:
        self.radio = radio
        self.name = name
        self.connections = connections
        self.noise_psk = noise_psk
        self.mac = device_mac(name)
        self.clients: set[Client] = set()

    async def listen(self, host: str | None, port: int) -> asyncio.Server:
        if self.noise_psk is None:
            logger.warning('%s is not set: the ESPHome API is unencrypted', NOISE_PSK_ENV)
        return await asyncio.start_server(self.handle, host, port)

    async def serve(self, port: int) -> None:
        async with await self.listen(None, port) as listener:
            controller = self.radio.device.public_address.to_string(with_type_qualifier=False)
            logger.info('ESPHome API on port %d as %s (%s, controller %s)', port, self.name, self.mac, controller)
            await listener.serve_forever()

    def allocated(self) -> list[int]:
        return [address for client in self.clients for address in client.links]

    def update_free(self) -> None:
        for client in self.clients:
            client.send_free()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                if self.noise_psk is None:
                    frames = PlainFrames(reader, writer)
                else:
                    frames = await accept_noise(reader, writer, self.noise_psk, self.name, self.mac)
            await Client(self, frames, writer).run()
        except (ProtocolError, asyncio.IncompleteReadError, ConnectionError, TimeoutError) as error:
            logger.info('ESPHome client dropped: %r', error)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()


class Client:
    """One ESPHome API client, normally Home Assistant."""

    def __init__(self, server: Server, frames: PlainFrames | NoiseFrames, writer: asyncio.StreamWriter) -> None:
        self.server = server
        self.radio = server.radio
        self.frames = frames
        self.writer = writer
        self.outbox: asyncio.Queue[Any] = asyncio.Queue()
        self.links: dict[int, Link] = {}
        self.tasks: set[asyncio.Task] = set()
        self.consumer = Consumer(self.on_advertisement, self.report_scanner)
        self.mode = Scan.ACTIVE
        self.advertising = False
        self.pending: list[api_pb2.BluetoothLERawAdvertisement] = []
        self.last_scanner_state: bytes | None = None
        self.subscribed_free = False
        self.closing = False

    async def run(self) -> None:
        sender = asyncio.create_task(self.send_outbox())
        self.server.clients.add(self)
        self.radio.add(self.consumer)
        # The keepalive waits on the read rather than cancelling it, which could drop half a frame.
        read: asyncio.Task | None = None
        pinged = False
        try:
            while not self.closing:
                read = read or asyncio.create_task(self.frames.read())
                done, _ = await asyncio.wait({read}, timeout=KEEPALIVE_INTERVAL)
                if not done:
                    if pinged:
                        raise TimeoutError('no answer to a keepalive ping')
                    self.send(api_pb2.PingRequest())
                    pinged = True
                    continue
                number, payload = read.result()
                read, pinged = None, False
                await self.dispatch(number, payload)
        finally:
            if read is not None:
                read.cancel()
            self.server.clients.discard(self)
            self.radio.remove(self.consumer)
            await self.release()
            self.outbox.put_nowait(None)
            await asyncio.wait({sender}, timeout=FLUSH_TIMEOUT)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    async def release(self) -> None:
        """Drops the client's links and its scan, as closing the connection must."""
        for task in list(self.tasks):
            task.cancel()
        links = list(self.links.values())
        for link in links:
            link.closing = True
            self.drop(link)
        await asyncio.gather(*self.tasks, *(link.connection.disconnect() for link in links if link.connection), return_exceptions=True)
        try:
            await self.radio.want(self.consumer, None)
        except Exception:
            logger.warning('stopping the scan failed', exc_info=True)

    async def send_outbox(self) -> None:
        while (message := await self.outbox.get()) is not None:
            self.frames.write(MESSAGE_TYPES[type(message)], message.SerializeToString())
            await self.writer.drain()

    def send(self, message: Any) -> None:
        self.outbox.put_nowait(message)

    def spawn(self, coroutine: Awaitable[None]) -> asyncio.Task:
        task = asyncio.ensure_future(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.finished)
        return task

    def finished(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error('ESPHome task failed', exc_info=task.exception())

    async def dispatch(self, number: int, payload: bytes) -> None:
        message_class = MESSAGE_TYPE_TO_PROTO.get(number)
        handler = getattr(self, f'on_{message_class.__name__}', None) if message_class else None
        if handler is None:
            logger.debug('ignored message type %d', number)
            return
        message = message_class()
        message.ParseFromString(payload)
        await handler(message)

    # Session

    async def on_HelloRequest(self, request: api_pb2.HelloRequest) -> None:
        logger.info('hello from %s', request.client_info)
        self.send(
            api_pb2.HelloResponse(
                api_version_major=API_VERSION[0],
                api_version_minor=API_VERSION[1],
                server_info=f'{PROJECT_NAME} {__version__}',
                name=self.server.name,
            )
        )

    async def on_PingRequest(self, request: api_pb2.PingRequest) -> None:
        self.send(api_pb2.PingResponse())

    async def on_DisconnectRequest(self, request: api_pb2.DisconnectRequest) -> None:
        self.send(api_pb2.DisconnectResponse())
        self.closing = True

    async def on_DeviceInfoRequest(self, request: api_pb2.DeviceInfoRequest) -> None:
        self.send(
            api_pb2.DeviceInfoResponse(
                name=self.server.name,
                mac_address=self.server.mac,
                project_name=PROJECT_NAME,
                project_version=__version__,
                bluetooth_proxy_feature_flags=FEATURES,
                bluetooth_mac_address=self.server.mac,
                api_encryption_supported=False,
            )
        )

    async def on_ListEntitiesRequest(self, request: api_pb2.ListEntitiesRequest) -> None:
        self.send(api_pb2.ListEntitiesDoneResponse())

    async def on_DeviceCapabilitiesRequest(self, request: api_pb2.DeviceCapabilitiesRequest) -> None:
        self.send(
            api_pb2.DeviceCapabilitiesResponse(
                bluetooth_proxy=api_pb2.BluetoothProxyCapabilities(feature_flags=FEATURES, mac_address=self.server.mac)
            )
        )

    # Scanning

    async def on_SubscribeBluetoothLEAdvertisementsRequest(
        self, request: api_pb2.SubscribeBluetoothLEAdvertisementsRequest
    ) -> None:
        if not request.flags & BluetoothProxySubscriptionFlag.RAW_ADVERTISEMENTS:
            logger.warning('only raw advertisements are supported')
            return
        if not self.advertising:
            self.advertising = True
            self.spawn(self.flush_advertisements())
        await self.scan(self.mode)
        self.report_scanner(force=True)

    async def on_UnsubscribeBluetoothLEAdvertisementsRequest(
        self, request: api_pb2.UnsubscribeBluetoothLEAdvertisementsRequest
    ) -> None:
        self.advertising = False
        self.pending.clear()
        await self.scan(None)
        self.report_scanner(force=True)

    async def on_BluetoothScannerSetModeRequest(self, request: api_pb2.BluetoothScannerSetModeRequest) -> None:
        self.mode = Scan(request.mode)
        if self.advertising:
            await self.scan(self.mode)
        self.report_scanner(force=True)

    async def scan(self, mode: Scan | None) -> None:
        try:
            await self.radio.want(self.consumer, mode)
        except Exception:
            logger.warning('scanning failed', exc_info=True)
            self.send(
                api_pb2.BluetoothScannerStateResponse(
                    state=api_pb2.BLUETOOTH_SCANNER_STATE_FAILED, mode=self.mode, configured_mode=self.mode
                )
            )

    def on_advertisement(self, advertisement: Advertisement) -> None:
        if self.advertising:
            self.pending.append(raw_advertisement(advertisement))

    async def flush_advertisements(self) -> None:
        while self.advertising:
            await asyncio.sleep(ADVERTISEMENT_BATCH_INTERVAL)
            batch, self.pending = self.pending, []
            for start in range(0, len(batch), ADVERTISEMENTS_PER_MESSAGE):
                self.send(
                    api_pb2.BluetoothLERawAdvertisementsResponse(
                        advertisements=batch[start : start + ADVERTISEMENTS_PER_MESSAGE]
                    )
                )

    def report_scanner(self, force: bool = False) -> None:
        if not self.advertising and not force:
            return
        running = self.consumer.scan is not None and self.radio.scan is not None
        message = api_pb2.BluetoothScannerStateResponse(
            state=api_pb2.BLUETOOTH_SCANNER_STATE_RUNNING if running else api_pb2.BLUETOOTH_SCANNER_STATE_IDLE,
            mode=self.radio.scan if self.radio.scan is not None else self.mode,
            configured_mode=self.mode,
        )
        if force or message.SerializeToString() != self.last_scanner_state:
            self.last_scanner_state = message.SerializeToString()
            self.send(message)

    # Connections

    async def on_SubscribeBluetoothConnectionsFreeRequest(
        self, request: api_pb2.SubscribeBluetoothConnectionsFreeRequest
    ) -> None:
        self.subscribed_free = True
        self.send_free()

    def send_free(self) -> None:
        if self.subscribed_free:
            allocated = self.server.allocated()
            self.send(
                api_pb2.BluetoothConnectionsFreeResponse(
                    free=self.server.connections - len(allocated), limit=self.server.connections, allocated=allocated
                )
            )

    async def on_BluetoothDeviceRequest(self, request: api_pb2.BluetoothDeviceRequest) -> None:
        link = self.links.get(request.address)
        if request.request_type == api_pb2.BLUETOOTH_DEVICE_REQUEST_TYPE_DISCONNECT:
            if link is None:
                self.send(api_pb2.BluetoothDeviceConnectionResponse(address=request.address, connected=False))
            else:
                link.closing = True
                self.spawn(self.disconnect(link))
        elif request.request_type in (
            api_pb2.BLUETOOTH_DEVICE_REQUEST_TYPE_CONNECT,
            api_pb2.BLUETOOTH_DEVICE_REQUEST_TYPE_CONNECT_V3_WITH_CACHE,
            api_pb2.BLUETOOTH_DEVICE_REQUEST_TYPE_CONNECT_V3_WITHOUT_CACHE,
        ):
            self.connect(request, link)
        else:
            logger.warning('unsupported device request %d', request.request_type)

    def connect(self, request: api_pb2.BluetoothDeviceRequest, link: Link | None) -> None:
        if link is not None:
            # A connect for a link that exists is a repeat of one in progress or finished.
            if link.ready:
                self.respond_connected(link)
            return
        if len(self.server.allocated()) >= self.server.connections:
            self.send(api_pb2.BluetoothDeviceConnectionResponse(address=request.address, connected=False, error=0))
            return

        link = Link(request.address, int_to_address(request.address, request.address_type))
        self.links[link.address] = link
        self.server.update_free()
        link.tasks.append(self.spawn(self.work(link)))
        # With the client's cache the services are not needed before the link is used.
        with_cache = request.request_type == api_pb2.BLUETOOTH_DEVICE_REQUEST_TYPE_CONNECT_V3_WITH_CACHE
        link.tasks.append(self.spawn(self.open(link, discover=not with_cache)))

    def respond_connected(self, link: Link) -> None:
        link.ready = True
        self.send(
            api_pb2.BluetoothDeviceConnectionResponse(address=link.address, connected=True, mtu=link.connection.att_mtu)
        )

    async def open(self, link: Link, discover: bool) -> None:
        try:
            connection = await self.radio.connect(link.target, CONNECT_TIMEOUT, lambda reason: self.drop(link, reason))
        except (TimeoutError, core.TimeoutError):
            self.drop(link, hci.HCI_ErrorCode.CONNECTION_TIMEOUT_ERROR)
            return
        except core.ConnectionError as error:
            self.drop(link, error.error_code)
            return
        except Exception:
            logger.warning('connecting to %s failed', link.target, exc_info=True)
            self.drop(link, hci.HCI_ErrorCode.CONNECTION_FAILED_TO_BE_ESTABLISHED_ERROR)
            return
        if self.links.get(link.address) is not link:
            # The link was dropped while connecting, and may already be down.
            with contextlib.suppress(Exception):
                await connection.disconnect()
            return

        link.connection = connection
        link.peer = Peer(connection)
        try:
            await link.peer.request_mtu(REQUESTED_ATT_MTU)
        except Exception:
            # The default MTU of 23 stays.
            logger.warning('MTU exchange with %s failed', link.target, exc_info=True)
        try:
            if discover:
                await link.peer.discover_all()
                link.discovered = True
        except Exception:
            logger.warning('discovery on %s failed', link.target, exc_info=True)
            link.closing = True
            await connection.disconnect()
            return
        self.respond_connected(link)

    async def disconnect(self, link: Link) -> None:
        if link.connection is None:
            # A pending connect is cancelled, and its slot is free at once.
            self.drop(link)
            return
        try:
            await link.connection.disconnect()
        except Exception:
            logger.debug('disconnecting %s', link.target, exc_info=True)
            self.drop(link)

    def drop(self, link: Link, error: int = 0) -> None:
        """Forgets a link and reports it once, whether it ended or was cancelled."""
        if self.links.get(link.address) is not link:
            return
        del self.links[link.address]
        for task in link.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self.send(
            api_pb2.BluetoothDeviceConnectionResponse(address=link.address, connected=False, error=0 if link.closing else error)
        )
        self.server.update_free()

    # GATT

    def enqueue(self, request: Any, operation: Callable[[Link, Any], Awaitable[None]]) -> None:
        link = self.links.get(request.address)
        if link is None or link.peer is None:
            self.send(api_pb2.BluetoothGATTErrorResponse(address=request.address, handle=getattr(request, 'handle', 0), error=NOT_CONNECTED))
        else:
            link.requests.put_nowait((request, operation))

    async def work(self, link: Link) -> None:
        while True:
            request, operation = await link.requests.get()
            try:
                await operation(link, request)
            except att.ATT_Error as error:
                self.send_gatt_error(request, error.error_code)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                # Bumble cancels a pending GATT request when its link drops.
                self.send_gatt_error(request, NOT_CONNECTED)
            except Exception:
                logger.warning('GATT request failed on %s', link.target, exc_info=True)
                self.send_gatt_error(request, int(att.ErrorCode.UNLIKELY_ERROR))

    def send_gatt_error(self, request: Any, error: int) -> None:
        self.send(api_pb2.BluetoothGATTErrorResponse(address=request.address, handle=getattr(request, 'handle', 0), error=error))

    async def on_BluetoothGATTGetServicesRequest(self, request: api_pb2.BluetoothGATTGetServicesRequest) -> None:
        self.enqueue(request, self.get_services)

    async def get_services(self, link: Link, request: api_pb2.BluetoothGATTGetServicesRequest) -> None:
        if not link.discovered:
            await link.peer.discover_all()
            link.discovered = True
        for service in link.peer.services:
            self.send(api_pb2.BluetoothGATTGetServicesResponse(address=link.address, services=[service_message(service)]))
        self.send(api_pb2.BluetoothGATTGetServicesDoneResponse(address=link.address))

    async def on_BluetoothGATTReadRequest(self, request: api_pb2.BluetoothGATTReadRequest) -> None:
        self.enqueue(request, self.read)

    async def on_BluetoothGATTReadDescriptorRequest(self, request: api_pb2.BluetoothGATTReadDescriptorRequest) -> None:
        self.enqueue(request, self.read)

    async def read(self, link: Link, request: Any) -> None:
        value = await link.peer.gatt_client.read_value(request.handle)
        self.send(api_pb2.BluetoothGATTReadResponse(address=link.address, handle=request.handle, data=bytes(value)))

    async def on_BluetoothGATTWriteRequest(self, request: api_pb2.BluetoothGATTWriteRequest) -> None:
        self.enqueue(request, functools.partial(self.write, response=request.response))

    async def on_BluetoothGATTWriteDescriptorRequest(self, request: api_pb2.BluetoothGATTWriteDescriptorRequest) -> None:
        self.enqueue(request, functools.partial(self.write, response=True))

    async def write(self, link: Link, request: Any, response: bool) -> None:
        await link.peer.gatt_client.write_value(request.handle, bytes(request.data), with_response=response)
        if response:
            self.send(api_pb2.BluetoothGATTWriteResponse(address=link.address, handle=request.handle))

    async def on_BluetoothGATTNotifyRequest(self, request: api_pb2.BluetoothGATTNotifyRequest) -> None:
        self.enqueue(request, self.notify)

    async def notify(self, link: Link, request: api_pb2.BluetoothGATTNotifyRequest) -> None:
        """Routes the handle's notifications and indications to the client, which writes the CCCD itself."""
        client = link.peer.gatt_client
        subscriptions = (client.notification_subscribers, client.indication_subscribers)
        if request.enable:
            callback = link.notifying.setdefault(request.handle, functools.partial(self.on_notification, link, request.handle))
            for subscribers in subscriptions:
                subscribers.setdefault(request.handle, set()).add(callback)
            self.send(api_pb2.BluetoothGATTNotifyResponse(address=link.address, handle=request.handle))
        elif callback := link.notifying.pop(request.handle, None):
            for subscribers in subscriptions:
                subscribers.get(request.handle, set()).discard(callback)

    def on_notification(self, link: Link, handle: int, value: bytes) -> None:
        self.send(api_pb2.BluetoothGATTNotifyDataResponse(address=link.address, handle=handle, data=bytes(value)))
