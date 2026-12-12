"""Simulated peripherals on Bumble's virtual link, shared by the proxy tests.

Each peripheral's GATT server records the ATT traffic it receives, so a test
can observe the BLE side without relying on what a proxy reports.
"""

from __future__ import annotations

import asyncio
import struct

from bumble.att import ATT_WRITE_NOT_PERMITTED_ERROR, ATT_Error, AttributeValue
from bumble.controller import Controller
from bumble.core import AdvertisingData, PhysicalTransport
from bumble.device import Device
from bumble.gatt import (
    GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR,
    GATT_CHARACTERISTIC_USER_DESCRIPTION_DESCRIPTOR,
    Characteristic,
    CharacteristicValue,
    Descriptor,
    Service,
)
from bumble import hci
from bumble.hci import Address
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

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
SENSOR_SERVICE = '4A8F0001-6B1D-4C2E-9A3B-5D7E8F901234'
SENSOR_CHARACTERISTIC = '4A8F0002-6B1D-4C2E-9A3B-5D7E8F901234'
SENSOR_VALUE = b'sensor value'
SENSOR_DESCRIPTION = b'a sensor'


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


class VirtualController(Controller):
    """Bumble's controller, with the behaviour of a real one that Bumble's lacks, and hooks to provoke races.

    It keeps the scan type of extended scan parameters and drops a pending
    connection when asked to cancel it. `holding` delays a connection until the
    controller is asked to cancel it; with `completes_on_cancel` the connection
    then completes, as the specification allows when it was already made.
    `drops_connections` ends each central connection as soon as it exists.
    """

    holding = False
    completes_on_cancel = False
    drops_connections = False

    def on_hci_le_set_extended_scan_parameters_command(self, command):
        self.le_scan_type = command.scan_types[0]
        return super().on_hci_le_set_extended_scan_parameters_command(command)

    def create_le_connection(self, peer_address) -> None:
        if self.holding:
            return
        super().create_le_connection(peer_address)
        if self.drops_connections:
            asyncio.get_running_loop().call_soon(self.on_le_disconnected, self.le_connections[peer_address], 0x13)

    def on_hci_le_create_connection_cancel_command(self, command):
        pending = self.pending_le_connection
        if pending is not None and self.completes_on_cancel:
            self.holding = False
            self.create_le_connection(pending.peer_address)
        elif pending is not None:
            self.send_hci_packet(
                hci.HCI_LE_Connection_Complete_Event(
                    status=hci.HCI_ErrorCode.UNKNOWN_CONNECTION_IDENTIFIER_ERROR,
                    connection_handle=0,
                    role=hci.Role.CENTRAL,
                    peer_address_type=hci.Address.PUBLIC_DEVICE_ADDRESS,
                    peer_address=hci.Address.ANY,
                    connection_interval=0,
                    peripheral_latency=0,
                    supervision_timeout=0,
                    central_clock_accuracy=0,
                )
            )
        self.pending_le_connection = None
        return super().on_hci_le_create_connection_cancel_command(command)


class VirtualDevice(Device):
    """A Bumble device that keeps its virtual controller, whose state a test can read."""

    def __init__(self, name: str, address: Address, controller: VirtualController) -> None:
        super().__init__(name, address=address, host=Host(controller, AsyncPipeSink(controller)))
        self.controller = controller


def device_on(link: LocalLink, name: str, public: str, random: str) -> VirtualDevice:
    """A device whose public and random addresses differ, so the address type matters."""
    return VirtualDevice(name, Address(random), VirtualController(name, link=link, public_address=public))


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


class NotifyPeripheral:
    """A peripheral with one characteristic that reads, writes and notifies, and a second descriptor beside its CCCD."""

    def __init__(self, link: LocalLink, public: str, random: str) -> None:
        self.device = device_on(link, 'notifier', public, random)
        self.address = random
        # (ATT PDU name, handle, value) for every read and write that reaches the characteristic or its descriptors.
        self.received: list[tuple[str, int, bytes]] = []
        # Every ATT PDU in arrival order, and the MTUs that clients asked for.
        self.pdus: list[str] = []
        self.mtu_requests: list[int] = []
        self.connections = []
        self.disconnections = []
        self.characteristic = Characteristic(
            SENSOR_CHARACTERISTIC,
            Characteristic.Properties.READ
            | Characteristic.Properties.WRITE
            | Characteristic.Properties.WRITE_WITHOUT_RESPONSE
            | Characteristic.Properties.NOTIFY,
            Characteristic.READABLE | Characteristic.WRITEABLE,
            SENSOR_VALUE,
            descriptors=[
                Descriptor(
                    GATT_CHARACTERISTIC_USER_DESCRIPTION_DESCRIPTOR,
                    Descriptor.READABLE,
                    AttributeValue(read=lambda connection: SENSOR_DESCRIPTION, write=self.refuse_write),
                )
            ],
        )
        self.service = Service(SENSOR_SERVICE, [self.characteristic])
        self.device.add_service(self.service)
        self.device.on('connection', self.on_connection)
        pdu_handler = self.device.gatt_server.on_gatt_pdu
        handles = {self.characteristic.handle, self.cccd.handle, self.description.handle}

        def record_pdu(connection, pdu):
            self.pdus.append(pdu.name)
            if pdu.name == 'ATT_EXCHANGE_MTU_REQUEST':
                self.mtu_requests.append(pdu.client_rx_mtu)
            if getattr(pdu, 'attribute_handle', None) in handles:
                self.received.append((pdu.name, pdu.attribute_handle, bytes(getattr(pdu, 'attribute_value', b''))))
            pdu_handler(connection, pdu)

        self.device.gatt_server.on_gatt_pdu = record_pdu

    def on_connection(self, connection) -> None:
        self.connections.append(connection)
        connection.on('disconnection', self.disconnections.append)

    @staticmethod
    def refuse_write(connection, value: bytes) -> None:
        raise ATT_Error(error_code=ATT_WRITE_NOT_PERMITTED_ERROR)

    @property
    def cccd(self) -> Descriptor:
        # Bumble's GATT server adds it after the descriptors given to the characteristic.
        return next(
            attribute
            for attribute in self.device.gatt_server.attributes
            if attribute.type == GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR and attribute.handle > self.characteristic.handle
        )

    @property
    def description(self) -> Descriptor:
        return self.characteristic.get_descriptor(GATT_CHARACTERISTIC_USER_DESCRIPTION_DESCRIPTOR)

    async def start(self) -> None:
        await self.device.power_on()
        data = AdvertisingData([(AdvertisingData.COMPLETE_LOCAL_NAME, b'notifier')])
        await self.device.start_advertising(advertising_data=bytes(data), advertising_interval_min=20, auto_restart=True)

    async def notify(self, value: bytes) -> None:
        await self.device.notify_subscribers(self.characteristic, value)
