"""Shared firmware update test data and protocol helpers."""

import asyncio
from collections.abc import Awaitable, Callable
import struct

from mysensors.ota import FirmwareConfig, FirmwareImage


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
