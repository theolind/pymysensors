"""Organize MySensors transports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import threading
from typing import TYPE_CHECKING

import serial.threaded

if TYPE_CHECKING:
    from . import Gateway

_LOGGER = logging.getLogger(__name__)


TRANSPORT_KWARGS = ("timeout", "reconnect_timeout")


def pop_transport_kwargs(kwargs):
    """Remove and return the transport keyword arguments from kwargs."""
    return {key: kwargs.pop(key) for key in TRANSPORT_KWARGS if key in kwargs}


class Transport:
    """Handle gateway transport.

    I/O is allowed in this class. This class should host methods that
    are related to the gateway transport type.
    """

    # pylint: disable=unused-argument

    def __init__(self, gateway, connect, timeout=1.0, reconnect_timeout=10.0, **kwargs):
        """Set up transport."""
        self._connect = connect
        self.can_log = False
        self.connect_task = None
        self.gateway = gateway
        self.protocol = None
        self.reconnect_timeout = reconnect_timeout
        self.timeout = timeout

    def disconnect(self) -> None:
        """Disconnect from the transport."""
        self.gateway.notify_connection_lost(recoverable=False)
        protocol, self.protocol = self.protocol, None
        if protocol is not None and protocol.transport is not None:
            _LOGGER.info("Disconnecting from gateway")
            protocol.close()

    def send(self, message: str | None) -> None:
        """Write a message to the gateway."""
        if not message:
            return
        if not self.protocol or not self.protocol.transport:
            self.gateway.notify_connection_lost()
            return
        if not self.can_log:
            _LOGGER.debug("Sending %s", message.strip())
        try:
            self.protocol.transport.write(message.encode())
        except OSError as exc:
            _LOGGER.error(
                "Failed writing to transport %s: %s", self.protocol.transport, exc
            )
            self.gateway.notify_connection_lost(recoverable=False)
            self.protocol.close(reconnect=True)


class SyncTransport(Transport):
    """Sync version of transport class."""

    def __init__(self, *args, **kwargs):
        """Set up transport."""
        super().__init__(*args, **kwargs)
        self._lock = threading.Lock()
        self.protocol = BaseMySensorsProtocol(self.gateway, self.connect)

    def connect(self):
        """Connect to the transport."""
        connect_thread = threading.Thread(target=self._connect, args=(self,))
        connect_thread.start()

    def send(self, message: str | None) -> None:
        """Write a message to the gateway."""
        with self._lock:
            super().send(message)


class AsyncTransport(Transport):
    """Async version of transport class."""

    def __init__(self, *args, protocol=None, **kwargs):
        """Set up transport."""
        super().__init__(*args, **kwargs)

        def conn_lost() -> None:
            """Handle connection_lost in protocol class."""
            if self.protocol is not None:
                loop = asyncio.get_running_loop()
                self.connect_task = loop.create_task(self.connect())

        if not protocol:
            protocol = AsyncMySensorsProtocol
        self.protocol = protocol(self.gateway, conn_lost)

    async def connect(self):
        """Connect to the transport."""
        await self._connect(self)


class BaseMySensorsProtocol(serial.threaded.LineReader):
    """MySensors base protocol class."""

    TERMINATOR = b"\n"

    def __init__(
        self, gateway: Gateway, conn_lost_callback: Callable[[], None]
    ) -> None:
        """Set up base protocol."""
        super().__init__()
        self.gateway = gateway
        self.conn_lost_callback = conn_lost_callback
        self._reconnect_on_close: bool | None = None

    def __repr__(self):
        """Return the representation."""
        return f"<{self.__class__.__name__}>"

    def connection_made(
        self, transport: asyncio.Transport | serial.threaded.ReaderThread
    ) -> None:
        """Handle created connection."""
        super().connection_made(transport)
        # A reused protocol can hold a partial line from the previous connection.
        self.buffer = bytearray()
        self._reconnect_on_close = None
        if hasattr(self.transport, "serial"):
            _LOGGER.info("Connected to %s", self.transport.serial)
        else:
            _LOGGER.info("Connected to %s", self.transport)
        self._connection_made()

    def close(self, *, reconnect: bool = False) -> None:
        """Close the connection and let the loss callback handle any reconnect."""
        self._reconnect_on_close = reconnect
        self.transport.close()

    def handle_line(self, line):
        """Handle incoming string data one line at a time."""
        if not self.gateway.tasks.transport.can_log:
            _LOGGER.debug("Receiving %s", line)
        self.gateway.tasks.add_job(self.gateway.logic, line)

    def connection_lost(self, exc):
        """Handle lost connection."""
        _LOGGER.debug("Connection lost with %s", self.transport.serial)
        if exc:
            self.transport.serial.close()
        self._connection_lost(exc)

    def _connection_made(self):
        """Call connection made callbacks."""
        if self.gateway.on_conn_made is not None:
            self.gateway.on_conn_made(self.gateway)

    def _connection_lost(self, exc: Exception | None) -> None:
        """Call connection lost callbacks."""
        reconnect = self._reconnect_on_close
        if reconnect is None:
            self.gateway.notify_connection_lost()
            reconnect = bool(exc) or self.gateway.needs_reconnect
        if self.gateway.on_conn_lost is not None:
            self.gateway.on_conn_lost(self.gateway, exc)
        if exc:
            _LOGGER.error(exc)
        self.transport = None
        if reconnect:
            self.conn_lost_callback()


class AsyncMySensorsProtocol(BaseMySensorsProtocol, asyncio.Protocol):
    """Async serial protocol class."""

    def connection_lost(self, exc):
        """Handle lost connection."""
        _LOGGER.debug("Connection lost with %s", self.transport)
        self._connection_lost(exc)
