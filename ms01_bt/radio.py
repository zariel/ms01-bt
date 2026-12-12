"""The controller as several proxies share it: one scan, one connection attempt at a time.

Each consumer declares the scan it wants. The controller scans while any
consumer wants it, and actively if any wants that. Bumble cannot change scan
parameters on a running scan, so a change stops and restarts it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import logging
from collections.abc import Callable

from bumble import hci
from bumble.device import Advertisement, Connection, ConnectionParametersPreferences, Device

logger = logging.getLogger(__name__)

# Bumble's default of 720 ms dropped an Eve Thermo during service discovery on
# k8s-1. Its one radio serves BLE and Thread, so it can miss connection events;
# Android allows about 5 s.
CONNECTION_PARAMETERS = {hci.Phy.LE_1M: ConnectionParametersPreferences(supervision_timeout=5000)}


# How long the controller has to complete an attempt that it was asked to cancel.
CANCEL_TIMEOUT = 5.0


class Scan(enum.IntEnum):
    PASSIVE = 0
    ACTIVE = 1


@dataclasses.dataclass(eq=False)
class Consumer:
    """One user of the radio, with the scan it wants and where it hears about the radio."""

    on_advertisement: Callable[[Advertisement], None]
    on_scan_change: Callable[[], None] = lambda: None
    scan: Scan | None = None


class Radio:
    def __init__(self, device: Device) -> None:
        self.device = device
        # The scan the controller is running.
        self.scan: Scan | None = None
        self.consumers: list[Consumer] = []
        self.scan_lock = asyncio.Lock()
        self.connect_lock = asyncio.Lock()
        self.connecting = False
        # The listener for the attempt in progress, which is attached to its connection when
        # the controller reports it, before anything else can run.
        self.attempt: Callable[[int], None] | None = None
        self.orphans: set[asyncio.Task] = set()
        device.on(Device.EVENT_ADVERTISEMENT, self.on_advertisement)
        device.on(Device.EVENT_CONNECTION, self.on_connection)

    def add(self, consumer: Consumer) -> None:
        self.consumers.append(consumer)

    def remove(self, consumer: Consumer) -> None:
        self.consumers.remove(consumer)

    async def want(self, consumer: Consumer, scan: Scan | None) -> None:
        """Sets the scan that `consumer` wants, and keeps the previous want if the controller cannot scan."""
        previous, consumer.scan = consumer.scan, scan
        try:
            await self.apply_scan()
        except Exception:
            consumer.scan = previous
            raise

    def on_advertisement(self, advertisement: Advertisement) -> None:
        for consumer in list(self.consumers):
            if consumer.scan is not None:
                consumer.on_advertisement(advertisement)

    def on_connection(self, connection: Connection) -> None:
        if self.attempt is not None:
            connection.on(Connection.EVENT_DISCONNECTION, self.attempt)

    def orphan(self, connection: Connection) -> None:
        """Disconnects a connection that no caller will own, so that it does not hold a controller slot."""
        logger.info('dropping the unclaimed connection to %s', connection.peer_address)
        task = asyncio.ensure_future(self.disconnect(connection))
        self.orphans.add(task)
        task.add_done_callback(self.orphans.discard)

    @staticmethod
    async def disconnect(connection: Connection) -> None:
        try:
            await connection.disconnect()
        except Exception:
            # The link may already be down.
            logger.debug('disconnecting %s', connection.peer_address, exc_info=True)

    async def apply_scan(self) -> None:
        async with self.scan_lock:
            wanted = [consumer.scan for consumer in self.consumers if consumer.scan is not None]
            target = None if self.connecting or not wanted else max(wanted)
            if target == self.scan:
                return
            if self.scan is not None:
                self.scan = None
                await self.device.stop_scanning()
            try:
                if target is not None:
                    await self.device.start_scanning(
                        active=target is Scan.ACTIVE,
                        own_address_type=hci.OwnAddressType.PUBLIC,
                        filter_duplicates=False,
                    )
                    self.scan = target
            finally:
                for consumer in list(self.consumers):
                    consumer.on_scan_change()

    async def connect(self, address: hci.Address, timeout: float, on_disconnection: Callable[[int], None]) -> Connection:
        """Connects, with one attempt at a time across consumers and the scan paused, as ESPHome does.

        `on_disconnection` is attached to the connection as it comes up, so it
        also reports a link that drops before this returns.
        """
        async with self.connect_lock:
            connection = None
            self.connecting = True
            self.attempt = on_disconnection
            try:
                await self.apply_scan()
                # A task of its own, so that cancelling the caller does not end Bumble's
                # wait for the controller's answer: Bumble asserts on a connection that
                # completes after it has stopped waiting, and never reports it.
                attempt = asyncio.ensure_future(
                    self.device.connect(
                        address,
                        connection_parameters_preferences=CONNECTION_PARAMETERS,
                        own_address_type=hci.OwnAddressType.PUBLIC,
                        timeout=timeout,
                    )
                )
                try:
                    connection = await asyncio.shield(attempt)
                except asyncio.CancelledError:
                    await self.cancel(attempt)
                    raise
            finally:
                self.attempt = None
                self.connecting = False
                try:
                    # Shielded, so that a cancelled caller does not leave the scan paused.
                    await asyncio.shield(self.apply_scan())
                except asyncio.CancelledError:
                    if connection is not None:
                        self.orphan(connection)
                    raise
                except Exception:
                    logger.warning('resuming the scan failed', exc_info=True)
            return connection

    async def cancel(self, attempt: asyncio.Future[Connection]) -> None:
        """Cancels the controller's attempt, which then completes either way, and drops the link if it was made."""
        try:
            await self.device.send_sync_command(hci.HCI_LE_Create_Connection_Cancel_Command())
        except Exception:
            logger.debug('cancelling the connection attempt failed', exc_info=True)
        await asyncio.wait({attempt}, timeout=CANCEL_TIMEOUT)
        if not attempt.done():
            attempt.cancel()
        elif not attempt.cancelled() and attempt.exception() is None:
            self.orphan(attempt.result())
