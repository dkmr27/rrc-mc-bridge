"""A tiny fake openHop companion frame server for tests (no radio).

Implements just the commands the bridge uses and records every channel send.
"""

from __future__ import annotations

import asyncio
import struct

from rrc_mc_bridge import meshcore_link as ml


class FakeCompanion:
    def __init__(self, node_name: str = "rrc-bridge"):
        self.node_name = node_name
        self.channels: dict[int, tuple[str, bytes]] = {0: ("Public", bytes(16))}
        self.default_scope: tuple[str, bytes] | None = None
        self.scope_override: bytes | None = None
        self.path_hash_mode = 0
        self.queue: list[bytes] = []
        self.sent: list[tuple[int, str]] = []
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        for w in self._writers:
            w.close()
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def queue_channel_message(self, slot: int, text: str, ts: int = 1_700_000_000) -> None:
        self.queue.append(bytes([ml.RESP_CHANNEL_MSG_RECV_V3, 0, 0, 0, slot, 1, 0])
                          + struct.pack("<I", ts) + text.encode())

    def push_msg_waiting(self) -> None:
        for w in self._writers:
            w.write(self._frame(bytes([ml.PUSH_MSG_WAITING])))

    @staticmethod
    def _frame(data: bytes) -> bytes:
        return bytes([ml.FRAME_FROM_DEVICE]) + struct.pack("<H", len(data)) + data

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            while True:
                head = await reader.readexactly(3)
                (n,) = struct.unpack("<H", head[1:])
                data = await reader.readexactly(n)
                for reply in self._reply(data[0], data[1:]):
                    writer.write(self._frame(reply))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def _reply(self, cmd: int, d: bytes) -> list[bytes]:
        if cmd == ml.CMD_APP_START:
            return [bytes([ml.RESP_SELF_INFO]) + bytes(ml.SELF_INFO_NAME_OFFSET - 1) + self.node_name.encode()]
        if cmd == ml.CMD_DEVICE_QUERY:
            info = bytearray(82)
            info[0], info[1], info[81] = ml.RESP_DEVICE_INFO, 12, self.path_hash_mode
            return [bytes(info)]
        if cmd == ml.CMD_SET_PATH_HASH_MODE:
            if len(d) < 2 or d[0] != 0 or d[1] >= 3:
                return [bytes([ml.RESP_ERR, 6])]
            self.path_hash_mode = d[1]
            return [bytes([ml.RESP_OK])]
        if cmd == ml.CMD_SET_CHANNEL:
            name = d[1:33].split(b"\x00")[0].decode()
            self.channels[d[0]] = (name, d[33:49])
            return [bytes([ml.RESP_OK])]
        if cmd == ml.CMD_GET_CHANNEL:
            name, secret = self.channels.get(d[0], ("", bytes(16)))
            return [bytes([ml.RESP_CHANNEL_INFO, d[0]]) + name.encode().ljust(32, b"\x00") + secret]
        if cmd == ml.CMD_SET_DEFAULT_FLOOD_SCOPE:
            self.default_scope = (d[:31].split(b"\x00")[0].decode(), d[31:47])
            return [bytes([ml.RESP_OK])]
        if cmd == ml.CMD_SET_FLOOD_SCOPE:
            self.scope_override = d[1:17] if d[0] == 0 and len(d) >= 17 else None
            return [bytes([ml.RESP_OK])]
        if cmd == ml.CMD_GET_DEFAULT_FLOOD_SCOPE:
            if not self.default_scope:
                return [bytes([ml.RESP_DEFAULT_FLOOD_SCOPE])]
            name, key = self.default_scope
            return [bytes([ml.RESP_DEFAULT_FLOOD_SCOPE]) + name.encode().ljust(31, b"\x00") + key]
        if cmd == ml.CMD_SYNC_NEXT_MESSAGE:
            return [self.queue.pop(0) if self.queue else bytes([ml.RESP_NO_MORE_MESSAGES])]
        if cmd == ml.CMD_SEND_CHANNEL_TXT_MSG:
            slot = d[1]
            if slot not in self.channels:
                return [bytes([ml.RESP_ERR, 2])]
            self.sent.append((slot, d[6:].decode()))
            return [bytes([ml.RESP_OK])]
        return [bytes([ml.RESP_ERR, 1])]
