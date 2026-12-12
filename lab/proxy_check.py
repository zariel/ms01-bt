"""Plays matterjs-server against the proxy on hardware, up to the BTP handshake.

    python -m lab.proxy_check [--port 8765] [--wait SECONDS]

Run the proxy as `python -m ms01_bt.proxy ws://127.0.0.1:8765/ble`. The check
scans for a commissionable Matter device, connects, discovers the Matter
service, reads C3 when the advertisement announces additional data, and runs
the BTP handshake as matter.js does. It then unsubscribes C2, which ends the
BTP session, and disconnects, so the device is never commissioned.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import struct
import time

import websockets
from bumble.core import UUID

MATTER_SERVICE = UUID('FFF6')
C1 = UUID('18EE2EF5-263D-4559-959F-4F9C429F9D11')
C2 = UUID('18EE2EF5-263D-4559-959F-4F9C429F9D12')
# matter.js's C3; the protocol document's table gives 18EE2EF5-…-9D13 instead.
C3 = UUID('64630238-8772-45F2-B87D-748A83218F04')
TIMEOUT = 10.0
# Matter core specification 4.19: BTP version 4, and the handshake response timeout.
BTP_VERSION = 4
BTP_CONN_RSP_TIMEOUT = 5.0
BTP_WINDOW = 6


class FakeServer:
    """The server side of the `/ble` handshake; each accepted proxy is put on `connected`."""

    def __init__(self) -> None:
        self.connected: asyncio.Queue[Client] = asyncio.Queue()
        self.next_id = 0

    async def handler(self, websocket) -> None:
        hello = json.loads(await websocket.recv())
        assert hello == {'type': 'hello', 'version': 1}, hello
        await websocket.send(json.dumps({'type': 'hello_response', 'version': 1}))
        client = Client(websocket, self)
        reader = asyncio.create_task(client.read())
        await self.connected.put(client)
        await websocket.wait_closed()
        reader.cancel()


class Client:
    """One proxy as the server sees it: commands out, responses, events and frames in."""

    def __init__(self, websocket, server: FakeServer) -> None:
        self.websocket = websocket
        self.server = server
        self.responses: dict[int, asyncio.Future] = {}
        self.events: asyncio.Queue = asyncio.Queue()
        self.frames: asyncio.Queue = asyncio.Queue()
        self.order: list[str] = []

    async def read(self) -> None:
        async for message in self.websocket:
            if isinstance(message, bytes):
                self.order.append('frame')
                await self.frames.put(message)
                continue
            message = json.loads(message)
            if 'event' in message:
                self.order.append(message['event'])
                await self.events.put(message)
            else:
                self.order.append(f'response {message["id"]}')
                self.responses[message['id']].set_result(message)

    async def command(self, command: str, timeout: float = TIMEOUT, **args) -> dict:
        command_id = self.server.next_id
        self.server.next_id += 1
        self.responses[command_id] = asyncio.get_running_loop().create_future()
        await self.websocket.send(json.dumps({'id': command_id, 'command': command, 'args': args}))
        return await asyncio.wait_for(self.responses[command_id], timeout)

    async def ok(self, command: str, timeout: float = TIMEOUT, **args) -> dict:
        response = await self.command(command, timeout, **args)
        assert response['success'], response
        return response.get('result', {})

    async def event(self, name: str, timeout: float = TIMEOUT) -> dict:
        async with asyncio.timeout(timeout):
            while True:
                message = await self.events.get()
                if message['event'] == name:
                    return message['data']

    async def frame(self, timeout: float = TIMEOUT) -> tuple[int, int, bytes]:
        frame = await asyncio.wait_for(self.frames.get(), timeout)
        opcode, handle = struct.unpack_from('>BH', frame)
        return opcode, handle, frame[3:]


def handshake_request(segment_size: int) -> bytes:
    # Flags H|M|E|B, management opcode 0x6C, supported versions, ATT MTU, window.
    return bytes([0x65, 0x6C, BTP_VERSION, 0, 0, 0]) + struct.pack('<HB', segment_size, BTP_WINDOW)


def matter_service_data(discovered: dict) -> bytes | None:
    for key, value in discovered.get('service_data', {}).items():
        if UUID(key) == MATTER_SERVICE:
            return base64.b64decode(value)
    return None


async def check(port: int, wait: float) -> None:
    server = FakeServer()
    async with websockets.serve(server.handler, '127.0.0.1', port):
        print(f'waiting for the proxy on port {port}', flush=True)
        client = await server.connected.get()
        started = time.monotonic()

        def step(text: str) -> None:
            print(f'{time.monotonic() - started:7.3f}s {text}', flush=True)

        await client.ok('start_scan', service_uuids=['fff6'], allow_duplicates=False)
        step(f'scanning for up to {wait:g}s')
        async with asyncio.timeout(wait):
            while True:
                discovered = await client.event('device_discovered', timeout=wait)
                data = matter_service_data(discovered)
                if discovered['connectable'] and data is not None and len(data) == 8:
                    break
        await client.ok('stop_scan')
        opcode, discriminator, vendor, product, flags = struct.unpack('<BHHHB', data)
        step(
            f'found {discovered["address"]} {discovered.get("name", "")!r} rssi {discovered.get("rssi")}: '
            f'discriminator {discriminator & 0xFFF}, vendor {vendor:#06x}, product {product:#06x}, flags {flags:#04x}'
        )

        connected = await client.ok('connect', timeout=60, address=discovered['address'])
        handle, mtu = connected['connection_handle'], connected['mtu']
        step(f'connected: handle {handle}, ATT MTU {mtu}')
        try:
            services = (await client.ok('discover_services', connection_handle=handle))['services']
            step(f'services: {[s["uuid"] for s in services]}')
            matter = next(s['uuid'] for s in services if UUID(s['uuid']) == MATTER_SERVICE)
            characteristics = (
                await client.ok('discover_characteristics', connection_handle=handle, service_uuid=matter)
            )['characteristics']
            step(f'characteristics: {[(c["uuid"], c["properties"]) for c in characteristics]}')
            uuids = {UUID(c['uuid']): c['uuid'] for c in characteristics}

            if flags & 0x01 and C3 in uuids:
                read = await client.ok('read_characteristic', connection_handle=handle, characteristic_uuid=uuids[C3])
                step(f'C3: {len(base64.b64decode(read["value"]))} bytes')

            segment_size = max(20, min(mtu - 3, 244))
            request = handshake_request(segment_size)
            await client.ok(
                'write_and_subscribe',
                connection_handle=handle,
                write_uuid=uuids[C1],
                write_value=base64.b64encode(request).decode(),
                write_response=True,
                subscribe_uuid=uuids[C2],
            )
            step(f'handshake request {request.hex()} written, C2 subscribed')
            opcode, frame_handle, response = await client.frame(timeout=BTP_CONN_RSP_TIMEOUT)
            assert (opcode, frame_handle) == (0x02, handle), (opcode, frame_handle)
            step(f'handshake response {response.hex()}')
            if len(response) >= 6 and response[1] == 0x6C:
                version, segment, window = response[2], *struct.unpack_from('<HB', response, 3)
                step(f'  version {version}, segment size {segment}, window {window}')

            await client.ok('unsubscribe_characteristic', connection_handle=handle, characteristic_uuid=uuids[C2])
            step('C2 unsubscribed')
        finally:
            response = await client.command('disconnect', connection_handle=handle)
            step(f'disconnect: {response}; message order {client.order}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--wait', type=float, default=120.0, metavar='SECONDS')
    args = parser.parse_args()
    asyncio.run(check(args.port, args.wait))


if __name__ == '__main__':
    main()
