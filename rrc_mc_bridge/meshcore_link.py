"""Minimal async client for the MeshCore companion frame protocol over TCP.

Only the commands the bridge needs: APP_START, DEVICE_QUERY, SET/GET_CHANNEL,
SET/GET_DEFAULT_FLOOD_SCOPE, SET_FLOOD_SCOPE, SYNC_NEXT_MESSAGE and
SEND_CHANNEL_TXT_MSG. No adverts, no contacts, no DMs.

Frames: host -> device '<' + u16 LE length + payload; device -> host '>' + u16 + payload.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

FRAME_TO_DEVICE = 0x3C  # '<'
FRAME_FROM_DEVICE = 0x3E  # '>'

CMD_APP_START = 1
CMD_SEND_CHANNEL_TXT_MSG = 3
CMD_SYNC_NEXT_MESSAGE = 10
CMD_DEVICE_QUERY = 22
CMD_GET_CHANNEL = 31
CMD_SET_CHANNEL = 32
CMD_SET_FLOOD_SCOPE = 54
CMD_SET_PATH_HASH_MODE = 61
CMD_SET_DEFAULT_FLOOD_SCOPE = 63
CMD_GET_DEFAULT_FLOOD_SCOPE = 64

RESP_OK = 0
RESP_ERR = 1
RESP_SELF_INFO = 5
RESP_CONTACT_MSG_RECV = 7
RESP_CHANNEL_MSG_RECV = 8
RESP_NO_MORE_MESSAGES = 10
RESP_DEVICE_INFO = 13
RESP_CONTACT_MSG_RECV_V3 = 16
RESP_CHANNEL_MSG_RECV_V3 = 17
RESP_CHANNEL_INFO = 18
RESP_CHANNEL_DATA_RECV = 27
RESP_DEFAULT_FLOOD_SCOPE = 28
PUSH_MSG_WAITING = 0x83

SELF_INFO_NAME_OFFSET = 58
DEVICE_INFO_PATH_HASH_MODE_OFFSET = 81  # firmware v10+
CHANNEL_NAME_SIZE = 32
SCOPE_NAME_SIZE = 31
CMD_TIMEOUT_S = 10.0
POLL_FALLBACK_S = 30.0
MAX_DRAIN = 2000


class CompanionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChannelMessage:
    slot: int
    raw_text: str  # "Sender: message"
    timestamp: int
    path_len: int
    received_at: float  # monotonic


@dataclass(frozen=True)
class ChannelSpec:
    slot: int
    name: str
    secret: bytes


def frame(payload: bytes) -> bytes:
    return bytes([FRAME_TO_DEVICE]) + struct.pack("<H", len(payload)) + payload


def parse_channel_frame(data: bytes, received_at: float) -> ChannelMessage | None:
    """Parse RESP_CHANNEL_MSG_RECV (v1/v2) or _V3. Returns None for anything else."""
    code = data[0]
    if code == RESP_CHANNEL_MSG_RECV_V3 and len(data) >= 11:
        slot, path_len, txt_type = data[4], data[5], data[6]
        ts = struct.unpack("<I", data[7:11])[0]
        text = data[11:]
    elif code == RESP_CHANNEL_MSG_RECV and len(data) >= 8:
        slot, path_len, txt_type = data[1], data[2], data[3]
        ts = struct.unpack("<I", data[4:8])[0]
        text = data[8:]
    else:
        return None
    if txt_type != 0:
        return None
    return ChannelMessage(slot, text.decode("utf-8", errors="replace").rstrip("\x00"), ts, path_len, received_at)


class CompanionClient:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.node_name: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._responses: asyncio.Queue[bytes] = asyncio.Queue()
        self._msg_waiting = asyncio.Event()
        self._lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None
        self._closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._closed.is_set()

    # ---- connection --------------------------------------------------------

    async def connect(self) -> None:
        self._closed.clear()
        self._responses = asyncio.Queue()
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), CMD_TIMEOUT_S
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name="companion-reader")

    async def close(self) -> None:
        self._closed.set()
        self._msg_waiting.set()
        if self._reader_task:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        if self._writer:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
        self._writer = self._reader = None

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                head = await self._reader.readexactly(3)
                if head[0] != FRAME_FROM_DEVICE:
                    raise CompanionError(f"bad frame prefix 0x{head[0]:02x}")
                (n,) = struct.unpack("<H", head[1:3])
                data = await self._reader.readexactly(n)
                if not data:
                    continue
                if data[0] >= 0x80:
                    if data[0] == PUSH_MSG_WAITING:
                        self._msg_waiting.set()
                    continue  # other pushes are not used by the bridge
                await self._responses.put(data)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
            log.warning("Companion connection lost: %s", e)
        except CompanionError as e:
            log.error("%s", e)
        finally:
            self._closed.set()
            self._msg_waiting.set()

    async def _command(self, payload: bytes, expect: tuple[int, ...]) -> bytes:
        async with self._lock:
            if not self.connected:
                raise CompanionError("not connected")
            while not self._responses.empty():  # stale replies from a timed-out command
                self._responses.get_nowait()
            self._writer.write(frame(payload))
            await self._writer.drain()
            deadline = time.monotonic() + CMD_TIMEOUT_S
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise CompanionError(f"timeout waiting for reply to cmd {payload[0]}")
                data = await asyncio.wait_for(self._responses.get(), left)
                if data[0] in expect:
                    return data
                if data[0] == RESP_ERR:
                    code = data[1] if len(data) > 1 else -1
                    raise CompanionError(f"cmd {payload[0]} failed with error {code}")
                log.debug("Ignoring unexpected reply code %d to cmd %d", data[0], payload[0])

    # ---- setup -------------------------------------------------------------

    async def start(self) -> str:
        info = await self._command(bytes([CMD_APP_START]) + bytes(7) + b"rrc-mc-bridge", (RESP_SELF_INFO,))
        self.node_name = info[SELF_INFO_NAME_OFFSET:].split(b"\x00")[0].decode("utf-8", errors="replace")
        await self._command(bytes([CMD_DEVICE_QUERY, 3]), (RESP_DEVICE_INFO,))
        return self.node_name

    async def set_path_hash_bytes(self, n: int) -> None:
        """Set the per-hop path hash width (1, 2 or 3 bytes) and read it back."""
        if n not in (1, 2, 3):
            raise ValueError("path hash width must be 1, 2 or 3 bytes")
        await self._command(bytes([CMD_SET_PATH_HASH_MODE, 0, n - 1]), (RESP_OK,))
        info = await self._command(bytes([CMD_DEVICE_QUERY, 3]), (RESP_DEVICE_INFO,))
        if len(info) <= DEVICE_INFO_PATH_HASH_MODE_OFFSET:
            raise CompanionError("companion does not report path hash mode; cannot verify width")
        got = info[DEVICE_INFO_PATH_HASH_MODE_OFFSET]
        if got != n - 1:
            raise CompanionError(f"path hash width read-back is {got + 1} bytes, wanted {n}")

    async def set_channel(self, spec: ChannelSpec) -> None:
        name = spec.name.encode("utf-8")[: CHANNEL_NAME_SIZE - 1].ljust(CHANNEL_NAME_SIZE, b"\x00")
        await self._command(bytes([CMD_SET_CHANNEL, spec.slot]) + name + spec.secret[:16], (RESP_OK,))
        info = await self._command(bytes([CMD_GET_CHANNEL, spec.slot]), (RESP_CHANNEL_INFO,))
        got_name = info[2 : 2 + CHANNEL_NAME_SIZE].split(b"\x00")[0].decode("utf-8", errors="replace")
        got_secret = info[2 + CHANNEL_NAME_SIZE : 2 + CHANNEL_NAME_SIZE + 16]
        if info[1] != spec.slot or got_name != spec.name or got_secret != spec.secret[:16]:
            raise CompanionError(f"channel slot {spec.slot} read-back does not match {spec.name!r}")

    async def set_scope(self, name: str, key: bytes) -> None:
        name_b = name.encode("ascii")[: SCOPE_NAME_SIZE - 1].ljust(SCOPE_NAME_SIZE, b"\x00")
        await self._command(bytes([CMD_SET_DEFAULT_FLOOD_SCOPE]) + name_b + key[:16], (RESP_OK,))
        # Also set the session override (mode 0); this cancels any "send unscoped" request.
        await self._command(bytes([CMD_SET_FLOOD_SCOPE, 0]) + key[:16], (RESP_OK,))
        got = await self._command(bytes([CMD_GET_DEFAULT_FLOOD_SCOPE]), (RESP_DEFAULT_FLOOD_SCOPE,))
        if got[1 + SCOPE_NAME_SIZE : 1 + SCOPE_NAME_SIZE + 16] != key[:16]:
            raise CompanionError("flood scope read-back does not match")

    # ---- messages ----------------------------------------------------------

    async def sync_one(self) -> bytes | None:
        """Fetch the next queued message frame, or None when the queue is empty."""
        data = await self._command(
            bytes([CMD_SYNC_NEXT_MESSAGE]),
            (RESP_NO_MORE_MESSAGES, RESP_CHANNEL_MSG_RECV, RESP_CHANNEL_MSG_RECV_V3,
             RESP_CONTACT_MSG_RECV, RESP_CONTACT_MSG_RECV_V3, RESP_CHANNEL_DATA_RECV),
        )
        return None if data[0] == RESP_NO_MORE_MESSAGES else data

    async def drain_backlog(self) -> int:
        """Discard everything queued before we connected. Returns how many."""
        n = 0
        while n < MAX_DRAIN and await self.sync_one() is not None:
            n += 1
        self._msg_waiting.clear()
        return n

    async def receive_loop(self, handler: Callable[[ChannelMessage], Awaitable[None]]) -> None:
        """Deliver channel messages until the connection closes."""
        while self.connected:
            try:
                await asyncio.wait_for(self._msg_waiting.wait(), POLL_FALLBACK_S)
            except asyncio.TimeoutError:
                pass
            if not self.connected:
                break
            self._msg_waiting.clear()
            for _ in range(MAX_DRAIN):
                data = await self.sync_one()
                if data is None:
                    break
                msg = parse_channel_frame(data, time.monotonic())
                if msg is not None:
                    await handler(msg)

    async def send_channel_text(self, slot: int, text: str) -> None:
        payload = bytes([CMD_SEND_CHANNEL_TXT_MSG, 0, slot]) + struct.pack("<I", int(time.time())) + text.encode("utf-8")
        await self._command(payload, (RESP_OK,))
