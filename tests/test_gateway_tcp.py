"""Test mysensors TCP gateway."""

import asyncio
from unittest import mock

import pytest

from mysensors.gateway_tcp import AsyncTCPGateway, TCPGateway, async_connect
from mysensors.ota import FirmwareUpdateError
from tests.ota_fixtures import IMAGE, line, words


def test_async_connect_retry_after_timeout(caplog):
    """Test that async connect retries after a connection timeout."""
    calls = 0

    async def create_connection(protocol_factory, *_args):
        """Hang on the first call and connect on the second."""
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(10)
        return mock.MagicMock(), protocol_factory()

    async def run_connect():
        """Run async connect with a mocked event loop connection."""
        loop = asyncio.get_running_loop()
        transport = mock.MagicMock()
        transport.reconnect_timeout = 0.01
        transport.gateway.server_address = ("127.0.0.1", 5003)
        with mock.patch.object(loop, "create_connection", create_connection):
            await async_connect(transport)
        return transport

    transport = asyncio.run(run_connect())

    assert calls == 2
    assert "Connecting to socket timed out for" in caplog.text
    assert transport.gateway.check_connection.call_count == 1


@pytest.mark.parametrize("gateway_class", [TCPGateway, AsyncTCPGateway])
def test_gateway_keyword_arguments(gateway_class):
    """Test that a TCP gateway passes its keyword arguments on."""

    def event_callback(_):
        """Handle gateway events."""

    gateway = gateway_class(
        "127.0.0.1",
        port=5004,
        timeout=2.0,
        reconnect_timeout=20.0,
        event_callback=event_callback,
        persistence=False,
        persistence_file="mysensors.pickle",
        protocol_version="2.2",
    )

    assert gateway.server_address == ("127.0.0.1", 5004)
    assert gateway.event_callback is event_callback
    assert gateway.protocol_version == "2.2"
    assert gateway.tasks.persistence is None
    assert gateway.tasks.transport.timeout == 2.0
    assert gateway.tasks.transport.reconnect_timeout == 20.0


@pytest.mark.parametrize("gateway_class", [TCPGateway, AsyncTCPGateway])
def test_gateway_unknown_keyword_argument(gateway_class):
    """Test that a TCP gateway rejects an unknown keyword argument."""
    with pytest.raises(TypeError, match="protocol_versoin"):
        gateway_class("127.0.0.1", protocol_versoin="2.2")


@pytest.mark.asyncio
async def test_tcp_connection_lost() -> None:
    """TCP disconnect notifies the session and preserves the public callback."""
    gateway = AsyncTCPGateway("localhost", protocol_version="2.3")
    callback = mock.Mock()
    gateway.on_conn_lost = callback
    gateway.tasks.transport.protocol.connection_made(mock.Mock())
    task = asyncio.create_task(gateway.install_firmware(31, IMAGE))
    try:
        await asyncio.sleep(0)
        gateway.tasks.add_job(gateway.logic, line(0, words(42, 8, 8, 1, 3)))
        gateway.tasks.transport.protocol.connection_lost(None)
        with pytest.raises(FirmwareUpdateError):
            await task
        callback.assert_called_once_with(gateway, None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gateway.stop()
