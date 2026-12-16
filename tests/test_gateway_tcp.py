"""Test mysensors TCP gateway."""

import asyncio
from unittest import mock

from mysensors.gateway_tcp import async_connect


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
