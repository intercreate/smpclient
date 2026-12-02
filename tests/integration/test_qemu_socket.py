"""Loopback checks for the QEMU serial fixture's paced writes."""

import asyncio
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest

from smpclient import SMPClient
from smpclient.requests.os_management import EchoWrite
from smpclient.transport import SMPTransportDisconnected
from tests.integration.servers import QemuSocketSerialRawTransport

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        sock.setblocking(False)
        yield sock


@asynccontextmanager
async def raw_socket(
    listener: socket.socket, *, target: str = "mps2_an385", mtu: int = 1024
) -> AsyncIterator[tuple[QemuSocketSerialRawTransport, asyncio.StreamReader]]:
    url = f"socket://127.0.0.1:{listener.getsockname()[1]}"
    transport = QemuSocketSerialRawTransport(url, mtu=mtu, target=target)
    await transport.connect(url, 1)
    try:
        peer, _ = await asyncio.get_running_loop().sock_accept(listener)
        reader, writer = await asyncio.open_connection(sock=peer)
        try:
            yield transport, reader
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await transport.disconnect()


async def test_request_deadline_interrupts_raw_write(listener: socket.socket) -> None:
    async with raw_socket(listener) as (transport, reader):
        request = EchoWrite(d="x" * 1000)
        client = SMPClient(transport, "loopback")
        with pytest.raises(TimeoutError):
            await client.request(request, timeout_s=0.05)
        # EOF bounds the received prefix and rules out any trailing background write.
        received = await asyncio.wait_for(reader.read(), timeout=1)
        assert 0 < len(received) < len(request.BYTES)
        assert request.BYTES.startswith(received)
        with pytest.raises(SMPTransportDisconnected):
            await transport.send(b"next")


async def test_cancelling_a_queued_send_preserves_the_active_frame(listener: socket.socket) -> None:
    async with raw_socket(listener) as (transport, reader):
        first = b"a" * 32
        active = asyncio.create_task(transport.send(first))
        assert await asyncio.wait_for(reader.readexactly(1), timeout=1) == first[:1]
        queued = asyncio.create_task(transport.send(b"discard"))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        await active
        await transport.send(b"b")
        assert await asyncio.wait_for(reader.readexactly(len(first)), timeout=1) == first[1:] + b"b"


async def test_reconnect_retires_an_inflight_send(listener: socket.socket) -> None:
    async with raw_socket(listener) as (transport, reader):
        active = asyncio.create_task(transport.send(b"a" * 128))
        assert await asyncio.wait_for(reader.readexactly(1), timeout=1) == b"a"
        url = f"socket://127.0.0.1:{listener.getsockname()[1]}"
        await transport.connect(url, 1)
        with pytest.raises(SMPTransportDisconnected):
            await asyncio.wait_for(active, timeout=1)
        assert len(await asyncio.wait_for(reader.read(), timeout=1)) < 127

        loop = asyncio.get_running_loop()
        peer, _ = await loop.sock_accept(listener)
        with peer:
            await transport.send(b"b")
            assert await asyncio.wait_for(loop.sock_recv(peer, 128), timeout=1) == b"b"


async def test_other_raw_targets_send_large_frames_without_pacing(listener: socket.socket) -> None:
    data = bytes(range(256)) * 24
    async with raw_socket(listener, target="qemu_cortex_m0", mtu=len(data)) as (transport, reader):
        await asyncio.wait_for(transport.send(data), timeout=2)
        assert await asyncio.wait_for(reader.readexactly(len(data)), timeout=2) == data
