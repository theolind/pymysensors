"""Test the TCP gateway."""

import asyncio
from unittest import mock

import pytest

from mysensors.gateway_tcp import AsyncTCPGateway
from mysensors.ota import FirmwareUpdateError
from tests.ota_fixtures import IMAGE, line, words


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
