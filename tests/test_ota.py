"""Test MySensors firmware updates."""

import asyncio
import binascii
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
import struct
import tempfile
from unittest import TestCase, main, mock

import crc
from intelhex import IntelHex
import pytest

from mysensors import BaseAsyncGateway, BaseSyncGateway, Sensor
from mysensors.message import Message
from mysensors.ota import (
    FIRMWARE_BLOCK_SIZE,
    FirmwareConfig,
    FirmwareImage,
    FirmwareUpdateBusy,
    FirmwareUpdateError,
    FirmwareUpdateTimeout,
    MAX_FIRMWARE_SIZE,
    compute_crc,
    load_fw,
    prepare_fw,
)
from tests.ota_fixtures import (
    CURRENT_CONFIG,
    FINAL_CONFIG,
    IMAGE,
    REBOOT,
    InstallStarter,
    line,
    words,
)

FW_TYPE = 1
FW_VER = 1
HEX_FILE_STR = ":100000000C94AC030C9491240C94B8240C94D40359\n:00000001FF"
PADDED_HEX_STR = (
    "0c94ac030c9491240c94b8240c94d403ffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
CRC = 362
BLOCKS = int(len(PADDED_HEX_STR) / (2 * FIRMWARE_BLOCK_SIZE))
BAD_HEX_FILE = "badcontent"


class TestOTA(TestCase):
    """Test the OTA FW logic."""

    def setUp(self):
        """Set up gateway."""
        self.gateway = BaseSyncGateway(None, persistence=False, persistence_file=None)

    def _add_sensor(self, sensorid):
        """Add sensor node. Return sensor node instance."""
        self.gateway.sensors[sensorid] = Sensor(sensorid)
        return self.gateway.sensors[sensorid]

    def _setup_firmware(self, nids, hex_file_str):
        """Add node(s) and call update_fw method."""
        if not isinstance(nids, list):
            nids = [nids]
        sensors = [self._add_sensor(node_id) for node_id in nids]
        with tempfile.NamedTemporaryFile() as file_handle:
            file_handle.write(hex_file_str.encode("utf-8"))
            file_handle.flush()
            fw_bin = load_fw(file_handle.name)
            self.gateway.tasks.ota.make_update(
                [sensor.sensor_id for sensor in sensors], FW_TYPE, FW_VER, fw_bin
            )

    def test_bad_fw(self):
        """Test firmware update with bad firmware."""
        self._setup_firmware(1, BAD_HEX_FILE)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertEqual(ret, None)

    def test_no_fw(self):
        """Test firmware update with no firmware loaded."""
        sensor = self._add_sensor(1)
        self.gateway.tasks.ota.make_update(sensor.sensor_id, FW_TYPE, FW_VER)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertEqual(ret, None)

    def test_bad_fw_type_or_version(self):
        """Test firmware update with bad firmware type or version."""
        sensor = self._add_sensor(1)
        self.gateway.tasks.ota.make_update(sensor.sensor_id, "a", "b")
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertEqual(ret, None)

    def test_update_for_no_node(self):
        """Test firmware update for a not existing node."""
        with tempfile.NamedTemporaryFile() as file_handle:
            file_handle.write(HEX_FILE_STR.encode("utf-8"))
            file_handle.flush()
            fw_bin = load_fw(file_handle.name)
            self.gateway.tasks.ota.make_update(1, FW_TYPE, FW_VER, fw_bin)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertEqual(ret, None)

    def test_respond_fw_config(self):
        """Test respond to firmware config request."""
        self._setup_firmware(1, HEX_FILE_STR)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        payload = binascii.hexlify(
            struct.pack("<4H", FW_TYPE, FW_VER, BLOCKS, CRC)
        ).decode("utf-8")
        self.assertEqual(ret, f"1;255;4;0;1;{payload}\n")

    def test_respond_fw(self):
        """Test respond to firmware request."""
        self._setup_firmware(1, HEX_FILE_STR)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        # Test that firmware config request generates a response.
        # A detailed test of the response is done in another test.
        self.assertIsNotNone(ret)
        for block in reversed(range(BLOCKS)):
            payload = binascii.hexlify(
                struct.pack("<3H", FW_TYPE, FW_VER, block)
            ).decode("utf-8")
            ret = self.gateway.logic(f"1;255;4;0;2;{payload}\n")
            payload = binascii.hexlify(
                struct.pack("<3H", FW_TYPE, FW_VER, block)
            ).decode("utf-8")
            blk_data = binascii.unhexlify(PADDED_HEX_STR.encode("utf-8"))[
                block * FIRMWARE_BLOCK_SIZE : block * FIRMWARE_BLOCK_SIZE
                + FIRMWARE_BLOCK_SIZE
            ]
            payload += binascii.hexlify(blk_data).decode("utf-8")
            self.assertEqual(ret, f"1;255;4;0;3;{payload}\n")
        # Test that firmware config request does not generate a new response.
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertEqual(ret, None)

    def test_restart_fw_update(self):
        """Test response after a new call to update firmware of node."""
        self._setup_firmware(1, HEX_FILE_STR)
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        # Test that firmware config request generates a response.
        # A detailed test of the response is done in another test.
        self.assertIsNotNone(ret)
        block = BLOCKS - 1
        payload = binascii.hexlify(struct.pack("<3H", FW_TYPE, FW_VER, block)).decode(
            "utf-8"
        )
        ret = self.gateway.logic(f"1;255;4;0;2;{payload}\n")
        payload = binascii.hexlify(struct.pack("<3H", FW_TYPE, FW_VER, block)).decode(
            "utf-8"
        )
        blk_data = binascii.unhexlify(PADDED_HEX_STR.encode("utf-8"))[
            block * FIRMWARE_BLOCK_SIZE : block * FIRMWARE_BLOCK_SIZE
            + FIRMWARE_BLOCK_SIZE
        ]
        payload += binascii.hexlify(blk_data).decode("utf-8")
        self.assertEqual(ret, f"1;255;4;0;3;{payload}\n")
        with tempfile.NamedTemporaryFile() as file_handle:
            file_handle.write(HEX_FILE_STR.encode("utf-8"))
            file_handle.flush()
            fw_bin = load_fw(file_handle.name)
            self.gateway.tasks.ota.make_update(1, FW_TYPE, FW_VER, fw_bin)
        payload = binascii.hexlify(
            struct.pack("<3H", FW_TYPE, FW_VER, block - 1)
        ).decode("utf-8")
        ret = self.gateway.logic(f"1;255;4;0;2;{payload}\n")
        # Test that firmware request does not generate a response.
        self.assertEqual(ret, None)
        # Test that firmware config request generates a new response.
        ret = self.gateway.logic("1;255;4;0;0;01000200B00626E80300\n")
        self.assertIsNotNone(ret)
        # Test that firmware request generates all the correct responses.
        for block in reversed(range(BLOCKS)):
            payload = binascii.hexlify(
                struct.pack("<3H", FW_TYPE, FW_VER, block)
            ).decode("utf-8")
            ret = self.gateway.logic(f"1;255;4;0;2;{payload}\n")
            payload = binascii.hexlify(
                struct.pack("<3H", FW_TYPE, FW_VER, block)
            ).decode("utf-8")
            blk_data = binascii.unhexlify(PADDED_HEX_STR.encode("utf-8"))[
                block * FIRMWARE_BLOCK_SIZE : block * FIRMWARE_BLOCK_SIZE
                + FIRMWARE_BLOCK_SIZE
            ]
            payload += binascii.hexlify(blk_data).decode("utf-8")
            self.assertEqual(ret, f"1;255;4;0;3;{payload}\n")

    def test_respond_fw_two_nodes(self):
        """Test respond to firmware request for two different nodes."""
        nodes = [1, 2]
        self._setup_firmware(nodes, HEX_FILE_STR)
        for node_id in nodes:
            ret = self.gateway.logic(f"{node_id};255;4;0;0;01000200B00626E80300\n")
            # Test that firmware config request generates a response.
            # A detailed test of the response is done in another test.
            self.assertIsNotNone(ret)
        for block in reversed(range(BLOCKS)):
            for node_id in nodes:
                payload = binascii.hexlify(
                    struct.pack("<3H", FW_TYPE, FW_VER, block)
                ).decode("utf-8")
                ret = self.gateway.logic(f"{node_id};255;4;0;2;{payload}\n")
                payload = binascii.hexlify(
                    struct.pack("<3H", FW_TYPE, FW_VER, block)
                ).decode("utf-8")
                blk_data = binascii.unhexlify(PADDED_HEX_STR.encode("utf-8"))[
                    block * FIRMWARE_BLOCK_SIZE : block * FIRMWARE_BLOCK_SIZE
                    + FIRMWARE_BLOCK_SIZE
                ]
                payload += binascii.hexlify(blk_data).decode("utf-8")
                self.assertEqual(ret, f"{node_id};255;4;0;3;{payload}\n")

    def test_different_firmware_type(self):
        """Test respond to fw config request for a different firmware type."""
        self._setup_firmware(1, HEX_FILE_STR)
        ret = self.gateway.logic("1;255;4;0;0;02000200B00626E80300\n")
        payload = binascii.hexlify(
            struct.pack("<4H", FW_TYPE, FW_VER, BLOCKS, CRC)
        ).decode("utf-8")
        self.assertEqual(ret, f"1;255;4;0;1;{payload}\n")


def test_config_words() -> None:
    """All five config words are uint16 and bootloader metadata is separate."""
    config = FirmwareConfig(42, 9, 16, 0x1234, 0x0301)
    assert config.payload == "2a000900100034120103"
    assert FirmwareConfig.from_payload(config.payload.upper()) == config
    assert config.image_words == (42, 9, 16, 0x1234)
    with pytest.raises(FrozenInstanceError):
        config.blocks = 1
    for value in (-1, 65536, True, "1"):
        with pytest.raises(ValueError):
            FirmwareConfig(value, 0, 0, 0, 0)
    for payload in ("", "zz" * 10, words(1, 2, 3, 4), words(1, 2, 3, 4, 5, 6)):
        with pytest.raises(ValueError):
            FirmwareConfig.from_payload(payload)


@pytest.mark.parametrize(
    "size,expected", [(1, 128), (128, 128), (129, 256), (256, 256)]
)
def test_image_padding(size: int, expected: int) -> None:
    """Canonical images and update_fw preparation never add an aligned page."""
    raw = bytes(index % 256 for index in range(size))
    image = FirmwareImage.from_bytes(raw, 42, 9)
    assert image.data == raw + b"\xff" * (expected - size)
    assert image.blocks == expected // 16
    assert image.crc == prepare_fw(raw)["crc"]
    assert FirmwareImage.from_bytes(image.data, 42, 9) == image
    assert len(prepare_fw(raw)["data"]) == expected


def test_image_bounds() -> None:
    """Enforce the uint16 block count, including page rounding."""
    image = FirmwareImage.from_bytes(b"\xff" * MAX_FIRMWARE_SIZE, 65535, 0)
    assert image.blocks == 65528
    for raw in (b"", b"\x00" * (MAX_FIRMWARE_SIZE + 1), bytearray(b"a")):
        with pytest.raises(ValueError):
            FirmwareImage.from_bytes(raw, 42, 9)
    for value in (-1, 65536, True, "9"):
        with pytest.raises(ValueError):
            FirmwareImage.from_bytes(b"x", 42, value)


@pytest.mark.parametrize("suffix", [".bin", ".hex", ".ihex", ".HEX"])
def test_image_import(tmp_path: Path, suffix: str) -> None:
    """Binary and IntelHEX files produce identical page bytes and known CRC."""
    path = tmp_path / f"firmware{suffix}"
    raw = bytes.fromhex("0c94ac030c9491240c94b8240c94d403")
    if suffix == ".bin":
        path.write_bytes(raw)
    else:
        IntelHex(dict(enumerate(raw))).write_hex_file(str(path))
    image = FirmwareImage.from_file(path, 1, 1)
    assert image.data == raw + b"\xff" * 112
    assert image.crc == 362
    assert image.blocks == 8


@pytest.mark.parametrize(
    "contents",
    [
        "",
        ":00000001FF",
        "badcontent",
        ":0100000000FE",
        "\udcff",
        ":0100000000FF",
        ":0100000000FF\n:00000001FF\nbadcontent",
        ":0100000000FF\n:00000001FF\n:00000001FF",
    ],
)
def test_malformed_hex(tmp_path: Path, contents: str) -> None:
    """Reject empty, malformed, bad-checksum and non-UTF-8 IntelHEX files."""
    path = tmp_path / "bad.hex"
    path.write_bytes(contents.encode("utf-8", errors="surrogateescape"))
    with pytest.raises(ValueError):
        FirmwareImage.from_file(path, 42, 9)


def test_file_bounds_and_offsets(tmp_path: Path) -> None:
    """Preserve address-zero offsets and reject huge sparse images before allocation."""
    path = tmp_path / "sparse.hex"
    IntelHex({16: 1, 17: 2}).write_hex_file(str(path))
    assert FirmwareImage.from_file(path, 42, 9).data[:18] == b"\xff" * 16 + b"\x01\x02"
    IntelHex({MAX_FIRMWARE_SIZE: 1}).write_hex_file(str(path))
    with pytest.raises(ValueError):
        FirmwareImage.from_file(path, 42, 9)
    path = tmp_path / "large.bin"
    path.write_bytes(b"\x00" * (MAX_FIRMWARE_SIZE + 1))
    with pytest.raises(ValueError):
        FirmwareImage.from_file(path, 42, 9)
    for path in (tmp_path / "missing.bin", tmp_path / "firmware.txt"):
        with pytest.raises(ValueError):
            FirmwareImage.from_file(path, 42, 9)
    path = tmp_path / "empty.bin"
    path.write_bytes(b"")
    with pytest.raises(ValueError):
        FirmwareImage.from_file(path, 42, 9)


@pytest.mark.asyncio
async def test_complete_config_then_fresh_application(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Neither transfer completion nor bootloader config proves running code."""
    task = await ota_arm()
    assert 31 not in ota_gateway.sensors
    ota_offer()
    ota_receive(line(17, "2.3.2", kind=0))
    ota_transfer()
    ota_receive(line(22, "1", kind=3))
    assert not task.done()
    ota_receive(line(0, FINAL_CONFIG.payload))
    assert ota_writes[-1] == line(1, words(*IMAGE.image_words).lower()).encode()
    assert not task.done()
    ota_receive(line(17, "2.3.2", node=32, kind=0))
    ota_receive(line(22, "2", ack=1, kind=3))
    assert not task.done()
    ota_receive(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG
    assert ota_progress[-1] == 100
    assert ota_gateway.firmware_configs[31] == FINAL_CONFIG
    assert ota_writes.count(REBOOT) == 1
    assert not ota_gateway.sensors[31].reboot
    assert not ota_gateway.tasks.ota.firmware


@pytest.mark.asyncio
async def test_discovery_before_presentation(
    ota_events: list[Message],
    ota_gateway: BaseAsyncGateway,
    ota_receive: Callable[[str], None],
) -> None:
    """Expose validated capability announcements through the existing event API."""
    configs = ota_gateway.firmware_configs
    ota_receive(line(0, CURRENT_CONFIG.payload))
    assert configs[31] == CURRENT_CONFIG
    assert 31 not in ota_gateway.sensors
    assert ota_events[-1].node_id == 31
    assert ota_events[-1].payload == CURRENT_CONFIG.payload
    with pytest.raises(TypeError):
        configs[31] = FINAL_CONFIG
    before = len(ota_events)
    for message in (
        line(0, "xx"),
        line(0, words(42, 9, 8, 123)),
        line(0, CURRENT_CONFIG.payload, ack=1),
        line(0, CURRENT_CONFIG.payload, child=1),
        line(0, CURRENT_CONFIG.payload, node=0),
        line(0, CURRENT_CONFIG.payload, node=255),
    ):
        ota_receive(message)
    assert len(ota_events) == before
    assert configs[31] == CURRENT_CONFIG


@pytest.mark.asyncio
async def test_wrong_target_child_and_echo(
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Invalid envelopes cannot arm an offer, serve a block or prove install."""
    task = await ota_arm()
    for message in (
        line(0, CURRENT_CONFIG.payload, node=32),
        line(0, CURRENT_CONFIG.payload, child=1),
        line(0, CURRENT_CONFIG.payload, ack=1),
    ):
        ota_receive(message)
    assert not ota_progress
    ota_offer()
    before = len(ota_writes)
    for message in (
        line(2, words(42, 9, 0), node=32),
        line(2, words(42, 9, 0), child=1),
        line(2, words(42, 9, 0), ack=1),
    ):
        ota_receive(message)
    assert len(ota_writes) == before
    ota_transfer()
    ota_receive(line(0, FINAL_CONFIG.payload))
    ota_receive(line(11, "new sketch", kind=3))
    assert await task == FINAL_CONFIG


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    (
        words(43, 9, 0),
        words(42, 10, 0),
        words(42, 9, IMAGE.blocks),
        words(42, 9, 65535),
        "xx",
        words(42, 9),
        words(42, 9, 0, 1),
    ),
)
async def test_wrong_block_and_malformed_messages(
    payload: str,
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Reject corrupt block requests and requests for another cached image."""
    task = await ota_arm()
    ota_offer()
    before = len(ota_writes)
    ota_receive(line(2, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(ota_writes) == before
    assert 100 not in ota_progress


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    (
        "xx",
        words(42, 9, 1, 2),
        words(43, 8, 8, 123, 1),
        FINAL_CONFIG.payload,
    ),
)
async def test_bad_initial_config(
    payload: str,
    ota_arm: InstallStarter,
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Reject malformed and wrong-type initial announcements without an offer."""
    task = await ota_arm()
    ota_receive(line(0, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert ota_writes == [REBOOT]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", range(4))
async def test_wrong_running_image(
    field: int,
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """A version rollback or changed type, count or CRC fails after full serving."""
    task = await ota_arm()
    ota_offer()
    ota_transfer()
    values = list(FINAL_CONFIG.image_words)
    values[field] ^= 1
    before = len(ota_writes)
    ota_receive(line(0, words(*values, 3)))
    ota_receive(line(17, "2.3.2", kind=0))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(ota_writes) == before
    assert 100 not in ota_progress


@pytest.mark.asyncio
async def test_active_target_defers_discovery_requests(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Avoid provoking a bootloader config restart while discovery is incomplete."""
    task = await ota_arm()
    ota_offer()
    before = len(ota_writes)
    ota_receive(line(11, "starting application", kind=3))
    ota_receive(line(22, "1", kind=3))
    ota_receive(line(1, "state", kind=1, child=19))
    assert len(ota_writes) == before
    assert not ota_gateway.is_sensor(31)
    assert len(ota_writes) == before
    ota_gateway.is_sensor(32)
    assert ota_writes[-1] == b"32;255;3;0;19;\n"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ota_gateway.is_sensor(31)
    assert ota_writes[-1] == b"31;255;3;0;19;\n"


@pytest.mark.asyncio
async def test_missing_config_requests_one_presentation_per_phase(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Recover lost USB announcements without extending deadlines or replaying."""
    task = await ota_arm()
    # pylint: disable=protected-access
    session = ota_gateway.tasks.ota._session
    assert session is not None
    activity, deadline = session._last_activity, session._deadline
    ota_receive(line(11, "another node", node=32, kind=3))
    assert b"31;255;3;0;19;\n" not in ota_writes
    ota_receive(line(11, "running app", kind=3))
    ota_receive(line(12, "v8", kind=3))
    assert ota_writes.count(b"31;255;3;0;19;\n") == 1
    assert (session._last_activity, session._deadline) == (activity, deadline)
    ota_offer()
    ota_receive(line(11, "delayed app", kind=3))
    assert ota_writes.count(b"31;255;3;0;19;\n") == 1
    ota_transfer()
    confirmation_deadline = session._confirmation_deadline
    ota_receive(line(11, "booted app", kind=3))
    ota_receive(line(12, "v9", kind=3))
    assert ota_writes.count(b"31;255;3;0;19;\n") == 2
    assert session._confirmation_deadline == confirmation_deadline
    assert not task.done()
    ota_receive(line(0, FINAL_CONFIG.payload))
    assert not task.done()
    ota_receive(line(11, "confirmed app", kind=3))
    assert await task == FINAL_CONFIG
    assert ota_writes.count(REBOOT) == 1


@pytest.mark.asyncio
async def test_initial_handshake_retransmission(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Identical pre-block handshakes reuse the offer with unchanged deadlines."""
    task = await ota_arm()
    ota_offer()
    # pylint: disable=protected-access
    session = ota_gateway.tasks.ota._session
    assert session is not None
    deadline, activity = session._deadline, session._last_activity
    first_offer = ota_writes[-1]
    ota_offer()
    assert ota_writes[-1] == first_offer
    assert (session._deadline, session._last_activity) == (deadline, activity)
    assert ota_progress == [0]
    ota_transfer()
    ota_receive(line(0, FINAL_CONFIG.payload))
    ota_receive(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,started",
    (
        (words(42, 7, 8, 123, 0x0301), False),
        (CURRENT_CONFIG.payload, True),
    ),
)
async def test_handshake_change_and_post_block_retransmission(
    payload: str,
    started: bool,
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Changed initial config or stale config after first block cannot restart."""
    task = await ota_arm()
    ota_offer()
    if started:
        ota_receive(line(2, words(42, 9, 0)))
    before = len(ota_writes)
    ota_receive(line(0, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(ota_writes) == before


@pytest.mark.asyncio
async def test_config_before_all_blocks(
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
) -> None:
    """Matching config cannot bypass coverage of all blocks."""
    task = await ota_arm()
    ota_offer()
    ota_receive(line(2, words(42, 9, 0)))
    ota_receive(line(0, FINAL_CONFIG.payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert 100 not in ota_progress


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("config", "transfer", "proof"))
async def test_timeouts(
    phase: str,
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
    ota_writes: list[bytes],
) -> None:
    """Initial config, block inactivity and missing app proof are bounded."""
    task = await ota_arm(timeout=0.02, confirmation_timeout=0.02)
    if phase != "config":
        ota_offer()
    if phase == "proof":
        ota_transfer()
        ota_receive(line(0, FINAL_CONFIG.payload))
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert 100 not in ota_progress
    assert ota_writes.count(REBOOT) == 1
    before = len(ota_writes)
    ota_receive(line(2, words(42, 9, 0)))
    assert len(ota_writes) == before


@pytest.mark.asyncio
async def test_duplicates_cannot_extend_whole_deadline(
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
) -> None:
    """Bound incomplete transfers despite repeated valid requests."""
    task = await ota_arm(timeout=0.01)
    ota_offer()
    while not task.done():
        ota_receive(line(2, words(42, 9, 0)))
        await asyncio.sleep(0.001)
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert ota_progress[-1] < 99


@pytest.mark.asyncio
async def test_cancel_busy_and_no_replay(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_receive: Callable[[str], None],
    ota_writes: list[bytes],
) -> None:
    """Clear cancellation without creating update_fw or reboot jobs."""
    task = await ota_arm()
    with pytest.raises(FirmwareUpdateBusy):
        await ota_gateway.install_firmware(32, IMAGE)
    with pytest.raises(FirmwareUpdateBusy):
        await ota_gateway.update_fw(31, 42, 9)
    ota_offer()
    ota_receive(line(2, words(42, 9, 0)))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    before = len(ota_writes)
    ota_receive(line(2, words(42, 9, 0)))
    ota_receive(line(0, CURRENT_CONFIG.payload))
    assert len(ota_writes) == before + 1
    assert (
        ota_writes[-1] == line(1, words(*CURRENT_CONFIG.image_words).lower()).encode()
    )
    ota_writes.clear()
    await ota_arm()


@pytest.mark.asyncio
async def test_invalid_arguments_and_update_fw_conflict(
    ota_gateway: BaseAsyncGateway, ota_writes: list[bytes]
) -> None:
    """Reject invalid inputs before reboot and isolate queued update_fw targets."""
    for node in (0, 255, -1, True, 31.5, "31"):
        with pytest.raises(ValueError):
            await ota_gateway.install_firmware(node, IMAGE)
    for value in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            await ota_gateway.install_firmware(31, IMAGE, timeout=value)
        with pytest.raises(ValueError):
            await ota_gateway.install_firmware(31, IMAGE, confirmation_timeout=value)
    with pytest.raises(ValueError):
        await ota_gateway.install_firmware(31, FINAL_CONFIG, timeout=0.01)
    ota_gateway.tasks.ota.requested[31] = (42, 8)
    with pytest.raises(FirmwareUpdateBusy):
        await ota_gateway.install_firmware(31, IMAGE)
    assert not ota_writes


@pytest.mark.asyncio
async def test_late_proof_cannot_bypass_deadline(
    ota_arm: InstallStarter,
    ota_gateway: BaseAsyncGateway,
    ota_offer: Callable[[], None],
    ota_progress: list[int],
    ota_receive: Callable[[str], None],
    ota_transfer: Callable[[], None],
) -> None:
    """Reject late application messages even before timeout handling runs."""
    task = await ota_arm()
    ota_offer()
    ota_transfer()
    ota_receive(line(0, FINAL_CONFIG.payload))
    # pylint: disable=protected-access
    session = ota_gateway.tasks.ota._session
    assert session is not None
    assert session._confirmation_deadline is not None
    with mock.patch.object(
        asyncio.get_running_loop(),
        "time",
        return_value=session._confirmation_deadline + 1,
    ):
        ota_receive(line(17, "2.3.2", kind=0))
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert 100 not in ota_progress


@pytest.mark.asyncio
async def test_update_fw_import_race(
    ota_gateway: BaseAsyncGateway, ota_start_install: InstallStarter
) -> None:
    """Reserve the original update_fw targets until the file import returns."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def importing(*_args: object, **_kwargs: object) -> None:
        """Pause the file import while another node begins installation."""
        entered.set()
        await release.wait()

    loop = asyncio.get_running_loop()
    with mock.patch.object(loop, "run_in_executor", side_effect=importing):
        nodes = [31]
        update = asyncio.create_task(
            ota_gateway.update_fw(nodes, 42, 9, fw_path="test.hex")
        )
        try:
            await asyncio.wait_for(entered.wait(), 1)
            nodes[:] = [32]
            with pytest.raises(FirmwareUpdateBusy):
                await ota_gateway.install_firmware(31, IMAGE)
            other = asyncio.create_task(ota_gateway.install_firmware(32, IMAGE))
            await asyncio.sleep(0)
            try:
                assert not other.done()
            finally:
                other.cancel()
                await asyncio.gather(other, return_exceptions=True)
        finally:
            release.set()
            await update
    assert not (await ota_start_install(ota_gateway)).done()


def test_update_fw_wrong_blocks() -> None:
    """Reject cached-image selection and invalid block data in update_fw."""
    gateway = BaseSyncGateway(None, protocol_version="2.3")
    gateway.add_sensor(31)
    gateway.tasks.ota.make_update(31, 42, 9, b"x")
    gateway.tasks.ota.firmware[43, 10] = prepare_fw(b"other image")
    gateway.logic(line(0, words(42, 8, 8, 1, 3)))
    for payload in (words(43, 10, 0), words(42, 9, 8), "xx", words(42, 9)):
        assert gateway.logic(line(2, payload)) is None
    assert gateway.logic(line(2, words(42, 9, 0))) is not None
    assert gateway.logic(line(0, "xx")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["1.4", "1.5"])
async def test_missing_config_without_presentation_command(
    protocol: str, ota_start_install: InstallStarter
) -> None:
    """Old protocols still time out cleanly when they cannot solicit a config."""
    transport = mock.Mock()
    gateway = BaseAsyncGateway(transport, protocol_version=protocol)
    task = await ota_start_install(gateway, timeout=0.02)
    gateway.logic(line(17, protocol, kind=0))
    gateway.logic(line(11, "running application", kind=3))
    transport.send.assert_called_once_with(REBOOT.decode())
    with pytest.raises(FirmwareUpdateTimeout):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["requested", "unstarted", "started"])
async def test_other_node_update_fw_during_install(
    phase: str,
    ota_gateway: BaseAsyncGateway,
    ota_arm: InstallStarter,
    ota_offer: Callable[[], None],
    ota_transfer: Callable[[], None],
) -> None:
    """Serve the queued image and the explicit install independently."""
    gateway = ota_gateway
    gateway.add_sensor(32)
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    gateway.tasks.ota.make_update(32, 42, 9, image.data)
    config = line(0, CURRENT_CONFIG.payload, node=32)
    if phase != "requested":
        assert gateway.logic(config)
    if phase == "started":
        assert gateway.logic(line(2, words(42, 9, 0), node=32))
    task = await ota_arm()
    ota_offer()
    if phase == "requested":
        assert gateway.logic(config) == line(
            1, words(*image.image_words).lower(), node=32
        )
    for index in range(image.blocks):
        start = index * FIRMWARE_BLOCK_SIZE
        reply = gateway.logic(line(2, words(42, 9, index), node=32))
        assert reply == line(
            3,
            words(42, 9, index).lower()
            + image.data[start : start + FIRMWARE_BLOCK_SIZE].hex(),
            node=32,
        )
    final = words(*image.image_words, 3)
    assert gateway.logic(line(0, final, node=32))
    gateway.logic(line(17, "2.3.2", node=32, kind=0))
    assert not gateway.tasks.ota.active
    assert not task.done()
    ota_transfer()
    gateway.logic(line(0, FINAL_CONFIG.payload))
    gateway.logic(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG


@pytest.mark.asyncio
async def test_update_fw_during_install(
    ota_gateway: BaseAsyncGateway, ota_arm: InstallStarter, tmp_path: Path
) -> None:
    """Reject the entire batch if it targets the install in progress."""
    ota_gateway.add_sensor(31)
    ota_gateway.add_sensor(32)
    path = tmp_path / "test.hex"
    path.write_text(HEX_FILE_STR, encoding="ascii")
    await ota_arm()
    with pytest.raises(FirmwareUpdateBusy):
        await ota_gateway.update_fw([32, 31], 42, 9, fw_path=path)
    assert not ota_gateway.tasks.ota.requested
    await ota_gateway.update_fw(32, 42, 9, fw_path=path)
    assert ota_gateway.tasks.ota.requested == {32: (42, 9)}


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_type", [BaseSyncGateway, BaseAsyncGateway])
@pytest.mark.parametrize("proof", [(0, 17, "2.3.2"), (3, 11, "app"), (3, 22, "1")])
async def test_completed_update_fw_releases_reservation(
    gateway_type: type[BaseSyncGateway] | type[BaseAsyncGateway],
    proof: tuple[int, int, str],
) -> None:
    """Completion releases ownership but keeps cached firmware reusable."""
    gateway = gateway_type(mock.Mock(), protocol_version="2.3")
    gateway.add_sensor(32)
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    ota = gateway.tasks.ota
    ota.make_update(32, 42, 9, image.data)
    final = words(*image.image_words, 3)
    gateway.logic(line(0, words(42, 8, 8, 123, 3), node=32))
    for index in reversed(range(image.blocks)):
        assert gateway.logic(line(2, words(42, 9, index), node=32))
    # Fresh evidence before final config cannot end the operation.
    kind, subtype, payload = proof
    gateway.logic(line(subtype, payload, node=32, kind=kind))
    assert ota.active
    assert gateway.logic(line(0, final, node=32)) == line(
        1, final[:16].lower(), node=32
    )
    assert ota.active
    gateway.logic(line(subtype, payload, node=31, kind=kind))
    assert ota.active
    gateway.logic(line(subtype, payload, node=32, kind=kind))
    assert not ota.active
    assert not gateway.sensors[32].reboot
    assert (42, 9) in ota.firmware
    assert not ota.requested and not ota.unstarted and not ota.started
    if gateway_type is BaseAsyncGateway:
        for target in (31, 32):
            task = asyncio.create_task(gateway.install_firmware(target, image))
            await asyncio.sleep(0)
            try:
                assert not task.done()
                gateway.tasks.transport.send.assert_called_with(
                    f"{target};255;3;0;13;\n"
                )
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    # A later update_fw call may still reuse the cached image.
    ota.make_update(32, 42, 9)
    assert ota.active
    assert gateway.logic(line(0, words(42, 8, 8, 123, 3), node=32))


@pytest.mark.parametrize("incomplete", [True, False])
def test_update_fw_requires_complete_matching_config(incomplete: bool) -> None:
    """Keep update_fw reserved after missing blocks or a wrong final CRC."""
    gateway = BaseSyncGateway(mock.Mock(), protocol_version="2.3")
    gateway.add_sensor(32)
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    ota = gateway.tasks.ota
    ota.make_update(32, 42, 9, image.data)
    gateway.logic(line(0, words(42, 8, 8, 123, 3), node=32))
    for index in range(image.blocks - int(incomplete)):
        gateway.logic(line(2, words(42, 9, index), node=32))
    final = words(42, 9, image.blocks, image.crc ^ int(not incomplete), 3)
    assert gateway.logic(line(0, final, node=32)) is None
    gateway.logic(line(22, "1", node=32, kind=3))
    assert ota.active


def test_optimized_crc_matches_reference() -> None:
    """The table implementation retains known MySensors and MODBUS checksums."""
    reference = crc.Calculator(crc.Crc16.MODBUS)
    for data in (b"123456789", bytes(range(256)), b"\xff" * 128):
        assert compute_crc(data) == reference.checksum(data)
    assert compute_crc(b"123456789") == 0x4B37


def test_serial_events_expose_validated_configs() -> None:
    """Serial config events remain visible through the existing event callback."""
    event = mock.Mock()
    gateway = BaseAsyncGateway(
        mock.Mock(), protocol_version="2.3", event_callback=event
    )
    gateway.logic(line(0, words(42, 8, 8, 123, 3)))
    assert not hasattr(event.call_args.args[0], "retained")
    assert gateway.firmware_configs[31].firmware_version == 8
    before = event.call_count
    gateway.logic(line(0, "malformed"))
    assert event.call_count == before


if __name__ == "__main__":
    main()
