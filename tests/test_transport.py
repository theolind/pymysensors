"""Test the gateway transport."""

import asyncio
from collections.abc import Callable
from unittest import mock

import pytest

from mysensors import BaseAsyncGateway, Gateway
from mysensors.ota import FirmwareUpdateError
from mysensors.task import SyncTasks
from mysensors.transport import AsyncTransport, BaseMySensorsProtocol, Transport
from tests.ota_fixtures import (
    CURRENT_CONFIG,
    FINAL_CONFIG,
    IMAGE,
    REBOOT,
    InstallStarter,
    line,
    words,
)

# pylint: disable=redefined-outer-name


@pytest.fixture
def connection_transport():
    """Return a mock connection transport."""
    return mock.MagicMock()


@pytest.fixture
def reconnect_callback():
    """Return a mock reconnect callback."""
    return mock.MagicMock()


@pytest.fixture
def gateway(connection_transport, reconnect_callback):
    """Return gateway instance."""
    _gateway = Gateway()
    protocol = BaseMySensorsProtocol(_gateway, reconnect_callback)

    def connect():
        """Connect to device."""
        protocol.connection_made(connection_transport)

    transport = Transport(_gateway, connect)
    transport.connect = connect
    transport.protocol = protocol
    _gateway.tasks = SyncTasks(_gateway.const, False, None, _gateway.sensors, transport)
    return _gateway


def test_connection_made(gateway, connection_transport):
    """Test connection is made."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport


def test_connection_made_callback(gateway, connection_transport):
    """Test that callbacks are called when connection is made."""
    conn_made = mock.MagicMock()
    gateway.on_conn_made = conn_made
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    assert conn_made.call_count == 1


def test_handle_line(gateway):
    """Test handle line."""
    line = "1;255;0;0;17;1.4.1\n"
    gateway.tasks.transport.protocol.handle_line(line)
    gateway.tasks.run_job()
    assert 1 in gateway.sensors


def test_disconnect(gateway, connection_transport):
    """Test disconnect."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    gateway.tasks.transport.disconnect()
    assert connection_transport.close.call_count == 1
    assert gateway.tasks.transport.protocol is None


def test_disconnect_no_connection(gateway, connection_transport):
    """Test disconnect without active connection."""
    assert gateway.tasks.transport.protocol is not None
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.disconnect()
    assert connection_transport.close.call_count == 0
    assert gateway.tasks.transport.protocol is None


def test_connection_lost(gateway, connection_transport, reconnect_callback):
    """Test connection is lost."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    gateway.tasks.transport.protocol.connection_lost("error")
    assert connection_transport.serial.close.call_count == 1
    assert reconnect_callback.call_count == 1
    assert gateway.tasks.transport.protocol.transport is None


def test_connection_lost_callback(gateway, connection_transport, reconnect_callback):
    """Test connection is lost and that callbacks are called."""
    conn_lost = mock.MagicMock()
    gateway.on_conn_lost = conn_lost
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    gateway.tasks.transport.protocol.connection_lost("error")
    assert connection_transport.serial.close.call_count == 1
    assert conn_lost.call_count == 1
    assert conn_lost.call_args == mock.call(gateway, "error")
    assert reconnect_callback.call_count == 1
    assert gateway.tasks.transport.protocol.transport is None


def test_send(gateway, connection_transport):
    """Test send."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    msg_string = "1;255;3;0;1;123456789\n"
    gateway.tasks.transport.send(msg_string)
    assert connection_transport.write.call_count == 1
    assert connection_transport.write.call_args == mock.call(msg_string.encode())


def test_send_no_message(gateway, connection_transport):
    """Test send with falsy message."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    msg_string = ""
    gateway.tasks.transport.send(msg_string)
    assert connection_transport.write.call_count == 0


def test_send_no_protocol(gateway, connection_transport):
    """Test send with no protocol."""
    gateway.tasks.transport.protocol = None
    msg_string = "1;255;3;0;1;123456789\n"
    gateway.tasks.transport.send(msg_string)
    assert connection_transport.write.call_count == 0


def test_send_no_transport(gateway, connection_transport):
    """Test send with no transport."""
    assert gateway.tasks.transport.protocol.transport is None
    msg_string = "1;255;3;0;1;123456789\n"
    gateway.tasks.transport.send(msg_string)
    assert connection_transport.write.call_count == 0


def test_send_error(gateway, connection_transport, reconnect_callback):
    """Test send raises OSError."""
    assert gateway.tasks.transport.protocol.transport is None
    gateway.tasks.transport.connect()
    assert gateway.tasks.transport.protocol.transport is connection_transport
    msg_string = "1;255;3;0;1;123456789\n"
    connection_transport.write = mock.MagicMock(side_effect=OSError())
    connection_transport.close.side_effect = lambda: (
        gateway.tasks.transport.protocol.connection_lost(None)
    )
    gateway.tasks.transport.send(msg_string)
    assert connection_transport.write.call_count == 1
    assert connection_transport.close.call_count == 1
    assert reconnect_callback.call_count == 1


def test_connection_lost_handlers(
    gateway: Gateway,
    connection_transport: mock.MagicMock,
    reconnect_callback: mock.MagicMock,
) -> None:
    """Call every registered handler even when the first requests reconnect."""
    handlers = [mock.Mock(return_value=True), mock.Mock(return_value=False)]
    for handler in handlers:
        gateway.add_connection_lost_handler(handler)

    transport = gateway.tasks.transport
    transport.connect()
    transport.protocol.connection_lost(None)

    for handler in handlers:
        handler.assert_called_once_with(recoverable=True)
    reconnect_callback.assert_called_once_with()

    transport.connect()
    transport.disconnect()

    for handler in handlers:
        assert handler.call_args_list == [
            mock.call(recoverable=True),
            mock.call(recoverable=False),
        ]
    connection_transport.close.assert_called_once_with()
    reconnect_callback.assert_called_once_with()


@pytest.mark.asyncio
async def test_async_reconnect_is_scheduled_once(gateway: Gateway) -> None:
    """Avoid parallel connections when close and a write failure both reconnect."""
    connect = mock.AsyncMock()
    transport = AsyncTransport(gateway, connect)
    gateway.tasks.transport = transport
    connection = mock.Mock()
    connection.write.side_effect = OSError("write failed")
    connection.close.side_effect = lambda: transport.protocol.connection_lost(
        OSError("connection lost")
    )
    transport.protocol.connection_made(connection)
    transport.send("1;255;3;0;1;123456789\n")
    await transport.connect_task
    connect.assert_awaited_once_with(transport)


@pytest.mark.asyncio
async def test_explicit_disconnect_does_not_reconnect(gateway: Gateway) -> None:
    """Report a deferred protocol close as an explicit disconnect only once."""
    connect = mock.AsyncMock()
    transport = AsyncTransport(gateway, connect)
    gateway.tasks.transport = transport
    protocol = transport.protocol
    connection = mock.Mock()
    loop = asyncio.get_running_loop()
    connection.close.side_effect = lambda: loop.call_soon(
        protocol.connection_lost, None
    )
    protocol.connection_made(connection)
    handler = mock.Mock(return_value=True)
    gateway.add_connection_lost_handler(handler)

    transport.disconnect()
    await asyncio.sleep(0)

    handler.assert_called_once_with(recoverable=False)
    assert transport.connect_task is None


@pytest.mark.asyncio
async def test_reconnect_after_replacement_connection_is_lost(gateway: Gateway) -> None:
    """A replacement connection can fail before its connect coroutine returns."""
    connection = mock.Mock()
    connect = mock.AsyncMock()
    transport = AsyncTransport(gateway, connect)
    gateway.tasks.transport = transport
    protocol = transport.protocol

    async def connect_then_lose_first_replacement(_: AsyncTransport) -> None:
        """Close the first new connection during the connection attempt."""
        protocol.connection_made(connection)
        if connect.await_count == 1:
            asyncio.get_running_loop().call_soon(
                protocol.connection_lost, OSError("replacement connection lost")
            )
            await asyncio.sleep(0)

    connect.side_effect = connect_then_lose_first_replacement
    protocol.connection_made(connection)
    protocol.connection_lost(OSError("original connection lost"))
    await transport.connect_task
    await transport.connect_task

    assert connect.await_count == 2
    assert protocol.transport is connection


@pytest.mark.asyncio
async def test_reboot_window_disconnects(
    ota_arm: InstallStarter,
    ota_connection: mock.Mock,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Preserve the bounded session across both expected USB resets."""
    task = await ota_arm()
    ota_gateway.tasks.transport.protocol.connection_lost(None)
    # Unrelated outgoing traffic is dropped during expected re-enumeration.
    ota_gateway.send("32;255;3;0;18;\n")
    await asyncio.sleep(0)
    # Clean connection loss also reconnects during the expected reboot.
    assert ota_gateway.tasks.transport.protocol.transport is ota_connection
    ota_offer()
    ota_transfer()
    ota_gateway.tasks.transport.protocol.connection_lost(OSError("USB re-enumeration"))
    ota_gateway.send("32;255;3;0;18;\n")
    await asyncio.sleep(0)
    ota_receive(line(0, FINAL_CONFIG.payload))
    ota_receive(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG
    assert ota_writes.count(REBOOT) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("config", "transfer", "confirm"))
async def test_midtransfer_disconnect_and_stop(
    phase: str,
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Transfer disconnect and explicit stop remain terminal in every phase."""
    task = await ota_arm()
    if phase != "config":
        ota_offer()
    if phase == "confirm":
        ota_transfer()
    if phase == "transfer":
        ota_gateway.tasks.transport.protocol.connection_lost(None)
    else:
        await ota_gateway.stop()
    with pytest.raises(FirmwareUpdateError):
        await task
    ota_gateway.tasks.transport = AsyncTransport(
        ota_gateway,
        ota_gateway.tasks.transport._connect,  # pylint: disable=protected-access
    )
    await ota_gateway.start()
    before = len(ota_writes)
    ota_receive(line(2, words(42, 9, 0)))
    assert len(ota_writes) == before


@pytest.mark.asyncio
async def test_install_without_connected_transport(
    ota_gateway: BaseAsyncGateway,
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Reject a reboot that cannot be written; reconnect must not replay it."""
    ota_gateway.tasks.transport.protocol.transport = None
    with pytest.raises(FirmwareUpdateError):
        await ota_gateway.install_firmware(31, IMAGE)
    assert not ota_writes
    await ota_gateway.tasks.transport.connect()
    ota_receive(line(0, CURRENT_CONFIG.payload))
    assert ota_writes == [line(1, words(*CURRENT_CONFIG.image_words).lower()).encode()]


@pytest.mark.asyncio
async def test_send_error_clears_session(
    ota_connection: mock.Mock, ota_gateway: BaseAsyncGateway
) -> None:
    """A failed initial write cannot turn into a later replayed install."""
    ota_connection.write.side_effect = OSError("transport write failed")
    with pytest.raises(FirmwareUpdateError):
        await ota_gateway.install_firmware(31, IMAGE)
    assert not ota_gateway.tasks.ota.requested
