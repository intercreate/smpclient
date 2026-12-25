"""Tests for `SMPBLETransport`."""

import asyncio
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice

from smpclient import SMPClient
from smpclient.requests.os_management import EchoWrite
from smpclient.transport import SMPTransportDisconnected
from smpclient.transport.ble import (
    MAC_ADDRESS_PATTERN,
    SMP_CHARACTERISTIC_UUID,
    SMP_SERVICE_UUID,
    UUID_PATTERN,
    SMPBLETransport,
    SMPBLETransportDeviceNotFound,
)


class MockBleakClient:
    class Backend: ...

    def __new__(cls, *args, **kwargs) -> "MockBleakClient":  # type: ignore
        client = MagicMock(spec=BleakClient, name="MockBleakClient")
        client._backend = MockBleakClient.Backend()
        return client


def test_constructor() -> None:
    t = SMPBLETransport()
    assert t._buffer == bytearray()
    assert isinstance(t._notify_condition, asyncio.Condition)


def test_MAC_ADDRESS_PATTERN() -> None:
    assert MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00")
    assert MAC_ADDRESS_PATTERN.match("FF:FF:FF:FF:FF:FF")
    assert MAC_ADDRESS_PATTERN.match("00:FF:00:FF:00:FF")
    assert MAC_ADDRESS_PATTERN.match("FF:00:FF:00:FF:00")

    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:00")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:00:00")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:00:00:00")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:0G")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:0G")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:00:0G")
    assert not MAC_ADDRESS_PATTERN.match("00:00:00:00:00:00:00:00:0G")


def test_UUID_PATTERN() -> None:
    assert UUID_PATTERN.match("00000000-0000-4000-8000-000000000000")
    assert UUID_PATTERN.match("FFFFFFFF-FFFF-4FFF-9FFF-FFFFFFFFFFFF")
    assert UUID_PATTERN.match("0000FFFF-0000-4FFF-a000-FFFFFFFFFFFF")
    assert UUID_PATTERN.match("FFFF0000-FFFF-4000-bFFF-000000000000")

    assert UUID_PATTERN.match(UUID("00000000-0000-4000-8000-000000000000").hex)
    assert UUID_PATTERN.match(UUID("FFFFFFFF-FFFF-4FFF-9FFF-FFFFFFFFFFFF").hex)
    assert UUID_PATTERN.match(UUID("0000FFFF-0000-4FFF-a000-FFFFFFFFFFFF").hex)
    assert UUID_PATTERN.match(UUID("FFFF0000-FFFF-4000-bFFF-000000000000").hex)


def test_SMP_gatt_consts() -> None:
    assert SMP_CHARACTERISTIC_UUID == UUID("DA2E7828-FBCE-4E01-AE9E-261174997C48")
    assert SMP_SERVICE_UUID == UUID("8D53DC1D-1DB7-4CD3-868B-8A527460AA84")


@patch(
    "smpclient.transport.ble.BleakScanner.find_device_by_address",
    return_value=BLEDevice("address", "name", None),
)
@patch(
    "smpclient.transport.ble.BleakScanner.find_device_by_name",
    return_value=BLEDevice("address", "name", None),
)
@patch("smpclient.transport.ble.BleakClient", new=MockBleakClient)
@pytest.mark.asyncio
async def test_connect(
    mock_find_device_by_name: MagicMock,
    mock_find_device_by_address: MagicMock,
) -> None:
    # assert that it searches by name if MAC or UUID is not provided
    await SMPBLETransport().connect("device name", 1.0)
    mock_find_device_by_name.assert_called_once_with("device name", timeout=1.0)
    mock_find_device_by_name.reset_mock()

    # assert that it searches by MAC if MAC is provided
    await SMPBLETransport().connect("00:00:00:00:00:00", 1.0)
    mock_find_device_by_address.assert_called_once_with("00:00:00:00:00:00", timeout=1.0)
    mock_find_device_by_address.reset_mock()

    # assert that it searches by UUID if UUID is provided
    await SMPBLETransport().connect(UUID("00000000-0000-4000-8000-000000000000").hex, 1.0)
    mock_find_device_by_address.assert_called_once_with(
        "00000000000040008000000000000000", timeout=1.0
    )
    mock_find_device_by_address.reset_mock()

    # assert that it raises an exception if the device is not found
    mock_find_device_by_address.return_value = None
    with pytest.raises(SMPBLETransportDeviceNotFound):
        await SMPBLETransport().connect("00:00:00:00:00:00", 1.0)
    mock_find_device_by_address.reset_mock()

    # assert that connect is awaited
    t = SMPBLETransport()
    await t.connect("name", 1.0)
    t._client = cast(MagicMock, t._client)
    t._client.reset_mock()
    await t.connect("name", 1.0)
    t._client.connect.assert_awaited_once_with()

    # these are hard to mock now because the _client is created in the connect method
    # reenable these after the SMPTransport Protocol is updated to take address
    # at initialization rather than in the connect method - a BREAKING CHANGE

    # # assert that the SMP characteristic is checked
    # t._client.services.get_characteristic.assert_called_once_with(SMP_CHARACTERISTIC_UUID)

    # # assert that an exception is raised if the SMP characteristic is not found
    # t._client.services.get_characteristic.return_value = None
    # with pytest.raises(SMPBLETransportNotSMPServer):
    #     await t.connect("name", 1.0)
    # t._client.reset_mock()

    # # assert that the SMP characteristic is saved
    # m = MagicMock()
    # t._client.services.get_characteristic.return_value = m
    # await t.connect("name", 1.0)
    # assert t._smp_characteristic is m

    # assert that SMP characteristic notifications are started
    t._client.start_notify.assert_called_once_with(SMP_CHARACTERISTIC_UUID, t._notify_callback)


@pytest.mark.asyncio
async def test_disconnect() -> None:
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    await t.disconnect()
    t._client.disconnect.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_send() -> None:
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._smp_characteristic = MagicMock(spec=BleakGATTCharacteristic)
    t._smp_characteristic.max_write_without_response_size = 20
    await t.send(b"Hello pytest!")
    t._client.write_gatt_char.assert_awaited_once_with(
        t._smp_characteristic, b"Hello pytest!", response=False
    )


@pytest.mark.asyncio
async def test_receive() -> None:
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._smp_characteristic = MagicMock(spec=BleakGATTCharacteristic)
    t._smp_characteristic.uuid = str(SMP_CHARACTERISTIC_UUID)
    t._disconnected_event.clear()  # pretend t.connect() was successful

    REP = EchoWrite._Response.get_default()(sequence=0, r="Hello pytest!").BYTES  # type: ignore

    b, _ = await asyncio.gather(
        t.receive(),
        t._notify_callback(t._smp_characteristic, REP),
    )

    assert b == REP

    # cool, now try with a fragmented response
    async def fragmented_notifies() -> None:
        await t._notify_callback(t._smp_characteristic, REP[:10])
        await asyncio.sleep(0.001)
        await t._notify_callback(t._smp_characteristic, REP[10:])

    b, _ = await asyncio.gather(
        t.receive(),
        fragmented_notifies(),
    )

    assert b == REP


@pytest.mark.asyncio
async def test_send_and_receive() -> None:
    t = SMPBLETransport()
    t.send = AsyncMock()  # type: ignore
    t.receive = AsyncMock()  # type: ignore
    await t.send_and_receive(b"Hello pytest!")
    t.send.assert_awaited_once_with(b"Hello pytest!")
    t.receive.assert_awaited_once_with()


def test_max_unencoded_size() -> None:
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._max_write_without_response_size = 42
    assert t.max_unencoded_size == 42


def test_max_unencoded_size_mcumgr_param() -> None:
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._smp_server_transport_buffer_size = 9001
    assert t.max_unencoded_size == 9001


class _HangingBleakClient:
    """A `BleakClient` stand-in whose `start_notify` never returns.

    Reproduces the failure mode reported in intercreate/smpmgr#97: the BlueZ
    `StartNotify` D-Bus call hangs indefinitely when the peer disconnects
    mid-pairing.
    """

    def __new__(cls, *args: object, **kwargs: object) -> "_HangingBleakClient":  # type: ignore[misc] # noqa: E501
        captured_callback = kwargs.get("disconnected_callback")
        client = MagicMock(spec=BleakClient, name="HangingBleakClient")
        client._backend = type("Backend", (), {})()
        client.connect = AsyncMock(name="connect")

        async def _hang(*_a: object, **_kw: object) -> None:
            await asyncio.Event().wait()  # never fires

        client.start_notify = AsyncMock(side_effect=_hang)
        client.disconnect = AsyncMock(name="disconnect")
        client.address = "00:00:00:00:00:00"
        client._captured_disconnected_callback = captured_callback  # type: ignore[attr-defined]
        return client


@patch(
    "smpclient.transport.ble.BleakScanner.find_device_by_address",
    return_value=BLEDevice("00:00:00:00:00:00", "name", None),
)
@patch("smpclient.transport.ble.BleakClient", new=_HangingBleakClient)
@pytest.mark.asyncio
async def test_connect_raises_on_peer_disconnect_during_start_notify(
    _mock_find_device_by_address: MagicMock,
) -> None:
    """Regression test for intercreate/smpmgr#97.

    When the peer disconnects mid-`start_notify` (e.g. failed pairing), `connect()`
    must surface `SMPTransportDisconnected` rather than hang.
    """
    t = SMPBLETransport()

    async def _trip_disconnect_callback() -> None:
        # Wait until the transport reaches start_notify and clears the event,
        # then simulate the bleak `disconnected_callback` firing.
        while t._disconnected_event.is_set():
            await asyncio.sleep(0)
        await asyncio.sleep(0)  # let start_notify await begin
        t._set_disconnected_event(t._client)

    connect_task = asyncio.create_task(t.connect("00:00:00:00:00:00", 5.0))
    trip_task = asyncio.create_task(_trip_disconnect_callback())

    with pytest.raises(SMPTransportDisconnected):
        await connect_task
    await trip_task

    # `_best_effort_disconnect` should have been called to release the client.
    t._client.disconnect.assert_awaited()  # type: ignore[attr-defined]


@patch(
    "smpclient.transport.ble.BleakScanner.find_device_by_address",
    return_value=BLEDevice("00:00:00:00:00:00", "name", None),
)
@patch("smpclient.transport.ble.BleakClient", new=_HangingBleakClient)
@pytest.mark.asyncio
async def test_connect_raises_on_timeout_during_start_notify(
    _mock_find_device_by_address: MagicMock,
) -> None:
    """`connect()` must honor `timeout_s` even when `start_notify` hangs."""
    t = SMPBLETransport()
    with pytest.raises(asyncio.TimeoutError):
        await t.connect("00:00:00:00:00:00", 0.05)
    t._client.disconnect.assert_awaited()  # type: ignore[attr-defined]


@patch(
    "smpclient.transport.ble.BleakScanner.find_device_by_address",
    return_value=BLEDevice("00:00:00:00:00:00", "name", None),
)
@patch("smpclient.transport.ble.BleakClient", new=_HangingBleakClient)
@pytest.mark.asyncio
async def test_connect_does_not_leak_tasks_on_external_cancel(
    _mock_find_device_by_address: MagicMock,
) -> None:
    """Caller-driven cancellation must not leave `_await_or_disconnect` sub-tasks running."""
    t = SMPBLETransport()
    tasks_before = {id(task) for task in asyncio.all_tasks()}

    connect_task = asyncio.create_task(t.connect("00:00:00:00:00:00", 60.0))
    while t._disconnected_event.is_set():
        await asyncio.sleep(0)  # wait until BleakClient.connect() returned
    await asyncio.sleep(0)  # let start_notify await begin

    connect_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connect_task

    # Let any cancellations propagate to the spawned sub-tasks.
    for _ in range(5):
        await asyncio.sleep(0)

    leaked = [
        task for task in asyncio.all_tasks() if id(task) not in tasks_before and not task.done()
    ]
    assert not leaked, f"sub-tasks leaked after external cancel: {leaked}"


@pytest.mark.asyncio
async def test_receive_timeout_raises_timeout_and_releases_condition_lock() -> None:
    """Timing out during `receive()` must raise `TimeoutError`, not `RuntimeError`."""
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._client.address = "00:00:00:00:00:00"
    t._smp_characteristic = MagicMock(spec=BleakGATTCharacteristic)
    t._smp_characteristic.uuid = str(SMP_CHARACTERISTIC_UUID)
    t._disconnected_event.clear()
    t.send = AsyncMock()  # type: ignore[method-assign]

    tasks_before = {id(task) for task in asyncio.all_tasks()}
    client = SMPClient(t, "00:00:00:00:00:00")

    with pytest.raises(TimeoutError):
        await client.request(EchoWrite(d="timeout"), timeout_s=0.05)

    for _ in range(5):
        await asyncio.sleep(0)

    assert not t._notify_condition.locked()
    leaked = [
        task for task in asyncio.all_tasks() if id(task) not in tasks_before and not task.done()
    ]
    assert not leaked, f"sub-tasks leaked after receive timeout: {leaked}"

    # Verify the transport remains usable for a subsequent receive.
    rep = EchoWrite._Response.get_default()(sequence=0, r="ok").BYTES  # type: ignore
    received, _ = await asyncio.gather(
        t.receive(),
        t._notify_callback(t._smp_characteristic, bytearray(rep)),
    )
    assert received == rep


@pytest.mark.asyncio
async def test_receive_timeout_after_partial_payload_releases_condition_lock() -> None:
    """Timing out while awaiting remaining fragments must not corrupt `_notify_condition`."""
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._client.address = "00:00:00:00:00:00"
    t._smp_characteristic = MagicMock(spec=BleakGATTCharacteristic)
    t._smp_characteristic.uuid = str(SMP_CHARACTERISTIC_UUID)
    t._disconnected_event.clear()

    rep = EchoWrite._Response.get_default()(sequence=0, r="fragmented payload").BYTES  # type: ignore
    tasks_before = {id(task) for task in asyncio.all_tasks()}

    await t._notify_callback(t._smp_characteristic, bytearray(rep[:10]))

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(t.receive(), timeout=0.05)

    for _ in range(5):
        await asyncio.sleep(0)

    assert not t._notify_condition.locked()
    leaked = [
        task for task in asyncio.all_tasks() if id(task) not in tasks_before and not task.done()
    ]
    assert not leaked, f"sub-tasks leaked after partial receive timeout: {leaked}"


@pytest.mark.asyncio
async def test_receive_raises_on_peer_disconnect() -> None:
    """Peer disconnection during `receive()` must raise `SMPTransportDisconnected` cleanly."""
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._client.address = "00:00:00:00:00:00"
    t._disconnected_event.clear()

    tasks_before = {id(task) for task in asyncio.all_tasks()}
    receive_task = asyncio.create_task(t.receive())
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    t._set_disconnected_event(t._client)

    with pytest.raises(SMPTransportDisconnected):
        await receive_task

    for _ in range(5):
        await asyncio.sleep(0)

    assert not t._notify_condition.locked()
    leaked = [
        task for task in asyncio.all_tasks() if id(task) not in tasks_before and not task.done()
    ]
    assert not leaked, f"sub-tasks leaked after peer disconnect: {leaked}"


@pytest.mark.asyncio
async def test_receive_double_cancel_while_condition_contended_releases_lock() -> None:
    """Repeated cancellation while `_notify_condition` is held must still re-acquire before exit."""
    t = SMPBLETransport()
    t._client = MagicMock(spec=BleakClient)
    t._client.address = "00:00:00:00:00:00"
    t._disconnected_event.clear()

    tasks_before = {id(task) for task in asyncio.all_tasks()}
    receive_task = asyncio.create_task(t.receive())

    # Let `receive()` enter `_notify_condition.wait()` and release the lock.
    for _ in range(5):
        await asyncio.sleep(0)

    # Hold the condition lock so the cancelled wait cannot re-acquire immediately.
    async with t._notify_condition:
        receive_task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        receive_task.cancel()
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await receive_task

    for _ in range(5):
        await asyncio.sleep(0)

    assert not t._notify_condition.locked()
    leaked = [
        task for task in asyncio.all_tasks() if id(task) not in tasks_before and not task.done()
    ]
    assert not leaked, f"sub-tasks leaked after repeated cancel: {leaked}"
