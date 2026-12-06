"""Test the gateway transport."""

import asyncio
from unittest import mock

import pytest

from mysensors import Gateway
from mysensors.task import SyncTasks
from mysensors.transport import AsyncTransport, BaseMySensorsProtocol, Transport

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


def test_connection_lost_handlers(gateway, connection_transport, reconnect_callback):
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
async def test_async_reconnect_is_scheduled_once(gateway):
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
async def test_explicit_disconnect_does_not_reconnect(gateway):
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
async def test_reconnect_after_replacement_connection_is_lost(gateway):
    """A replacement connection can fail before its connect coroutine returns."""
    connection = mock.Mock()
    connect = mock.AsyncMock()
    transport = AsyncTransport(gateway, connect)
    gateway.tasks.transport = transport
    protocol = transport.protocol

    async def connect_then_lose_first_replacement(_):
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
