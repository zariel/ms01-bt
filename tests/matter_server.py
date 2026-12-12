"""A test-side matterjs-server: the server half of the `/ble` handshake, and commands to the proxy."""

from __future__ import annotations

import asyncio
import json
import struct

TIMEOUT = 10.0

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
