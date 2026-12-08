"""Shared firmware update fixtures for OTA and transport tests."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import struct
from unittest import mock

import pytest
import pytest_asyncio

from mysensors import BaseAsyncGateway
from mysensors.message import Message
from mysensors.ota import FirmwareConfig, FirmwareImage
from mysensors.transport import AsyncTransport

# pylint: disable=redefined-outer-name


def words(*values: int) -> str:
    """Encode independent protocol fixtures without the library serializer."""
    return struct.pack(f"<{len(values)}H", *values).hex().upper()


def line(
    subtype: int,
    payload: str,
    node: int = 31,
    child: int = 255,
    ack: int = 0,
    kind: int = 4,
) -> str:
    """Build a serial protocol fixture."""
    return f"{node};{child};{kind};{ack};{subtype};{payload}\n"


IMAGE = FirmwareImage.from_bytes(bytes(range(129)), 42, 9)
CURRENT_CONFIG = FirmwareConfig(42, 8, 8, 123, 0x0301)
FINAL_CONFIG = FirmwareConfig(42, 9, IMAGE.blocks, IMAGE.crc, 0x0302)
REBOOT = b"31;255;3;0;13;\n"
InstallStarter = Callable[..., Awaitable[asyncio.Task[FirmwareConfig]]]


@pytest.fixture
def ota_events() -> list[Message]:
    """Record gateway event callbacks."""
    return []


@pytest.fixture
def ota_progress() -> list[int]:
    """Record firmware progress callbacks."""
    return []


@pytest.fixture
def ota_writes() -> list[bytes]:
    """Record writes through the connected byte transport."""
    return []


@pytest.fixture
def ota_connection(ota_writes: list[bytes]) -> mock.Mock:
    """Provide a byte transport for the real serial protocol."""
    connection = mock.Mock()
    connection.write.side_effect = ota_writes.append
    return connection


@pytest_asyncio.fixture
async def ota_gateway(
    ota_events: list[Message], ota_connection: mock.Mock
) -> AsyncIterator[BaseAsyncGateway]:
    """Start a gateway with a serial transport that can reconnect."""
    gateway = BaseAsyncGateway(
        None, protocol_version="2.3", event_callback=ota_events.append
    )

    async def connect(transport: AsyncTransport) -> None:
        """Reattach the serial protocol to the connected byte transport."""
        transport.protocol.connection_made(ota_connection)

    gateway.tasks.transport = AsyncTransport(gateway, connect)
    await gateway.start()
    try:
        yield gateway
    finally:
        await gateway.stop()


@pytest.fixture
def ota_receive(ota_gateway: BaseAsyncGateway) -> Callable[[str], None]:
    """Feed fragmented bytes through the real serial protocol and async jobs."""

    def receive(message: str) -> None:
        """Send the message in fragments."""
        data = message.encode()
        for offset in range(0, len(data), 3):
            ota_gateway.tasks.transport.protocol.data_received(
                data[offset : offset + 3]
            )

    return receive


@pytest_asyncio.fixture
async def ota_start_install() -> AsyncIterator[InstallStarter]:
    """Finish or cancel every installation started by a test."""
    tasks: list[asyncio.Task[FirmwareConfig]] = []

    async def start(
        gateway: BaseAsyncGateway,
        *,
        progress_callback: Callable[[int], None] | None = None,
        **kwargs: float,
    ) -> asyncio.Task[FirmwareConfig]:
        """Launch an install and let it send its reboot."""
        task = asyncio.create_task(
            gateway.install_firmware(
                31, IMAGE, progress_callback=progress_callback, **kwargs
            )
        )
        tasks.append(task)
        await asyncio.sleep(0)
        return task

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def ota_arm(
    ota_gateway: BaseAsyncGateway,
    ota_progress: list[int],
    ota_writes: list[bytes],
    ota_start_install: InstallStarter,
) -> InstallStarter:
    """Start an install and verify that it sends one direct reboot."""

    async def install(**kwargs: float) -> asyncio.Task[FirmwareConfig]:
        """Install the fixture image on the target node."""
        ota_progress.clear()
        task = await ota_start_install(
            ota_gateway, progress_callback=ota_progress.append, **kwargs
        )
        assert ota_writes == [REBOOT]
        return task

    return install


@pytest.fixture
def ota_offer(
    ota_receive: Callable[[str], None], ota_writes: list[bytes]
) -> Callable[[], None]:
    """Present the initial bootloader config and check the four-word offer."""

    def offer() -> None:
        """Send a valid config request for the running image."""
        ota_receive(line(0, CURRENT_CONFIG.payload))
        assert ota_writes[-1] == line(1, words(*IMAGE.image_words).lower()).encode()

    return offer


@pytest.fixture
def ota_transfer(
    ota_receive: Callable[[str], None], ota_writes: list[bytes], ota_progress: list[int]
) -> Callable[[], None]:
    """Request descending blocks and an initial duplicate."""

    def transfer() -> None:
        """Transfer and verify the image bytes and progress."""
        order = list(reversed(range(IMAGE.blocks)))
        order.insert(1, order[0])
        for index in order:
            ota_receive(line(2, words(42, 9, index)))
            expected = words(42, 9, index).lower()
            expected += IMAGE.data[index * 16 : (index + 1) * 16].hex()
            assert ota_writes[-1] == line(3, expected).encode()
        assert ota_progress[-1] == 99
        assert ota_progress == sorted(set(ota_progress))

    return transfer
