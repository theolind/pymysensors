"""Handle MySensors OTA FW updates."""

from __future__ import annotations

import asyncio
import binascii
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import logging
from io import StringIO
import math
import os
from pathlib import Path
import struct
from types import MappingProxyType, ModuleType
from typing import TypedDict

import crc
from intelhex import IntelHex, IntelHexError

from .const import SYSTEM_CHILD_ID
from .message import Message
from .sensor import Sensor

FIRMWARE_BLOCK_SIZE = 16
FIRMWARE_PAGE_SIZE = 128
MAX_FIRMWARE_SIZE = (
    65535 * FIRMWARE_BLOCK_SIZE // FIRMWARE_PAGE_SIZE * FIRMWARE_PAGE_SIZE
)
_LOGGER = logging.getLogger(__name__)


def fw_hex_to_int(hex_str: str | bytes, words: int) -> tuple[int, ...]:
    """Unpack hex string into integers.

    Use little-endian and unsigned int format. Specify number of words to
    unpack with argument words.
    """
    try:
        return struct.unpack(f"<{words}H", binascii.unhexlify(hex_str))
    except (binascii.Error, struct.error, TypeError, ValueError) as exc:
        raise ValueError("Invalid firmware payload") from exc


def fw_int_to_hex(*args: int) -> str:
    """Pack integers into hex string.

    Use little-endian and unsigned int format.
    """
    return binascii.hexlify(struct.pack(f"<{len(args)}H", *args)).decode("utf-8")


def compute_crc(data: bytes | bytearray) -> int:
    """Compute CRC16 of data and return an int."""
    crc16 = crc.Calculator(crc.Crc16.MODBUS, optimized=True)
    return crc16.checksum(data)


def load_fw(path: str | os.PathLike[str]) -> bytes | None:
    """Open firmware file and return a binary string."""
    fname = os.path.realpath(path)
    exists = os.path.isfile(fname)
    if not exists or not os.access(fname, os.R_OK):
        _LOGGER.error("Firmware path %s does not exist or is not readable", path)
        return None
    try:
        intel_hex = IntelHex()
        with open(path, "r", encoding="utf-8") as file_handle:
            intel_hex.fromfile(file_handle, format="hex")
        return intel_hex.tobinstr()
    except (IntelHexError, TypeError, ValueError) as exc:
        _LOGGER.error("Firmware not valid, check the hex file at %s: %s", path, exc)
        return None


class _PreparedFirmware(TypedDict):
    """Store the data and metadata of an image queued through update_fw."""

    blocks: int
    crc: int
    data: bytes | bytearray


def prepare_fw(bin_string: bytes | bytearray) -> _PreparedFirmware:
    """Check that firmware is valid and return dict with binary data."""
    # Pad with erased flash bytes up to a 128-byte page boundary.
    bin_string += b"\xff" * (-len(bin_string) % FIRMWARE_PAGE_SIZE)
    return {
        "blocks": int(len(bin_string) / FIRMWARE_BLOCK_SIZE),
        "crc": compute_crc(bin_string),
        "data": bin_string,
    }


def _uint16(value: object) -> None:
    """Reject values that cannot be represented by a protocol word."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 65535:
        raise ValueError("Firmware fields must be uint16 integers")


@dataclass(frozen=True)
class FirmwareConfig:
    """A node's five-word, little-endian firmware capability announcement."""

    firmware_type: int
    firmware_version: int
    blocks: int
    crc: int
    bootloader_version: int

    def __post_init__(self) -> None:
        """Validate all five protocol words."""
        for value in (*self.image_words, self.bootloader_version):
            _uint16(value)

    @property
    def image_words(self) -> tuple[int, int, int, int]:
        """Return the four words identifying the running image."""
        return self.firmware_type, self.firmware_version, self.blocks, self.crc

    @property
    def payload(self) -> str:
        """Return the canonical five-word config request payload."""
        return fw_int_to_hex(*self.image_words, self.bootloader_version)

    @classmethod
    def from_payload(cls, payload: str) -> FirmwareConfig:
        """Parse exactly five little-endian uint16 words."""
        return cls(*fw_hex_to_int(payload, 5))


@dataclass(frozen=True)
class FirmwareImage:
    """An immutable image, padded once to the next flash page boundary."""

    firmware_type: int
    firmware_version: int
    data: bytes
    _crc: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Validate and canonicalize bytes even when constructed directly."""
        _uint16(self.firmware_type)
        _uint16(self.firmware_version)
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("Firmware image must contain nonempty bytes")
        if len(self.data) > MAX_FIRMWARE_SIZE:
            raise ValueError("Firmware image exceeds the uint16 block count")
        # An aligned image already ends at a page boundary and needs no padding.
        data = self.data + b"\xff" * (-len(self.data) % FIRMWARE_PAGE_SIZE)
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "_crc", compute_crc(data))

    @property
    def blocks(self) -> int:
        """Return the count of 16-byte protocol blocks."""
        return len(self.data) // FIRMWARE_BLOCK_SIZE

    @property
    def crc(self) -> int:
        """Return the MySensors CRC16/MODBUS of canonical image bytes."""
        return self._crc

    @property
    def image_words(self) -> tuple[int, int, int, int]:
        """Return the four words identifying this image."""
        return self.firmware_type, self.firmware_version, self.blocks, self.crc

    @classmethod
    def from_bytes(
        cls, data: bytes, firmware_type: int, firmware_version: int
    ) -> FirmwareImage:
        """Import bytes for tests or storage without file I/O."""
        return cls(firmware_type, firmware_version, data)

    @classmethod
    def from_file(
        cls, path: str | os.PathLike[str], firmware_type: int, firmware_version: int
    ) -> FirmwareImage:
        """Import binary or IntelHEX synchronously; use an executor if needed."""
        try:
            path = Path(path)
            if path.suffix.lower() == ".bin":
                with path.open("rb") as firmware_file:
                    data = firmware_file.read(MAX_FIRMWARE_SIZE + 1)
            elif path.suffix.lower() in (".hex", ".ihex"):
                records = path.read_text(encoding="ascii").splitlines()
                records = [record for record in records if record.strip()]
                if not records or records[-1].upper() != ":00000001FF":
                    raise ValueError("IntelHEX must end with its EOF record")
                if any(record.upper() == ":00000001FF" for record in records[:-1]):
                    raise ValueError("IntelHEX has content after EOF")
                intel_hex = IntelHex(StringIO("\n".join(records)))
                if not intel_hex.addresses():
                    raise ValueError("Firmware image is empty")
                if intel_hex.maxaddr() >= MAX_FIRMWARE_SIZE:
                    raise ValueError("Firmware image exceeds the uint16 block count")
                data = intel_hex.tobinstr(start=0)
            else:
                raise ValueError("Firmware file must be .bin, .hex or .ihex")
        except (OSError, IntelHexError, UnicodeError, TypeError) as exc:
            raise ValueError(f"Cannot import firmware: {exc}") from exc
        return cls.from_bytes(data, firmware_type, firmware_version)


class FirmwareUpdateError(RuntimeError):
    """An install failed without proving the requested image is running."""


class FirmwareUpdateBusy(FirmwareUpdateError):
    """A gateway already has an active or conflicting legacy install."""


class FirmwareUpdateTimeout(FirmwareUpdateError):
    """An install exhausted its inactivity or confirmation deadline."""


def _application_evidence(msg: Message) -> bool:
    """Identify a validated non-echo application announcement."""
    const = msg.gateway.const
    internal = {
        const.Internal.I_SKETCH_NAME,
        const.Internal.I_SKETCH_VERSION,
        getattr(const.Internal, "I_HEARTBEAT_RESPONSE", None),
    }
    return not msg.ack and (
        msg.type == const.MessageType.presentation
        or (msg.type == const.MessageType.internal and msg.sub_type in internal)
    )


class _FirmwareSession:
    """Serve one explicitly armed install, then require fresh application proof."""

    # pylint: disable=too-many-instance-attributes

    def __init__(
        self,
        node_id: int,
        image: FirmwareImage,
        progress_callback: Callable[[int], None] | None,
        timeout: float,
        confirmation_timeout: float,
    ) -> None:
        """Arm the session before the gateway sends a single direct reboot."""
        self._node_id = node_id
        self._image = image
        self._progress_callback = progress_callback
        self._timeout = timeout
        self._confirmation_timeout = confirmation_timeout
        self._loop = asyncio.get_running_loop()
        self._result: asyncio.Future[FirmwareConfig] = self._loop.create_future()
        self._changed = asyncio.Event()
        self._served: set[int] = set()
        self._reboot_sent = False
        self._offered = False
        self._initial_config: FirmwareConfig | None = None
        self._confirmed_config: FirmwareConfig | None = None
        self._probed_phases: set[str] = set()
        self._last_activity = self._loop.time()
        self._deadline = self._last_activity + min(3600.0, timeout * (image.blocks + 1))
        self._confirmation_deadline: float | None = None
        self._percent = -1

    @property
    def node_id(self) -> int:
        """Return the node targeted by the session."""
        return self._node_id

    @property
    def pending(self) -> bool:
        """Return whether the installation is still awaiting an outcome."""
        return not self._result.done()

    def can_survive_disconnect(self) -> bool:
        """Allow reconnect only during the initial or final reboot window."""
        return self._reboot_sent and (
            not self._offered or len(self._served) == self._image.blocks
        )

    def fail(self, reason: FirmwareUpdateError) -> None:
        """Terminate without offering or retrying another image."""
        if not self._result.done():
            self._result.set_exception(reason)
            self._changed.set()

    def _progress(self, percent: int) -> None:
        if percent <= self._percent:
            return
        self._percent = percent
        if self._progress_callback is not None:
            try:
                self._progress_callback(percent)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Firmware progress callback failed")

    def _touch(self) -> None:
        self._last_activity = self._loop.time()
        self._changed.set()

    def _expires_at(self) -> float:
        if self._confirmation_deadline is not None:
            return self._confirmation_deadline
        return min(self._last_activity + self._timeout, self._deadline)

    def _is_active(self) -> bool:
        if self._result.done():
            return False
        if self._loop.time() >= self._expires_at():
            self.fail(FirmwareUpdateTimeout("Firmware install timed out"))
            return False
        return True

    def config(self, msg: Message, config: FirmwareConfig) -> Message | None:
        """Offer once, or acknowledge the final image without a second install."""
        if not self._is_active():
            return None
        retransmitted = not self._served and config == self._initial_config
        if not self._offered:
            if config.firmware_type != self._image.firmware_type:
                self.fail(FirmwareUpdateError("Firmware type does not match target"))
                return None
            if config.image_words == self._image.image_words:
                self.fail(FirmwareUpdateError("Requested image is already installed"))
                return None
            self._offered = True
            self._initial_config = config
            self._progress(0)
        elif not retransmitted:
            if len(self._served) != self._image.blocks:
                self.fail(
                    FirmwareUpdateError("Config received before complete transfer")
                )
                return None
            if config.image_words != self._image.image_words:
                self.fail(FirmwareUpdateError("Node reports a different running image"))
                return None
            self._confirmed_config = config
        # Pre-block handshake duplicates reuse the offer without extending either
        # the inactivity or fixed transfer deadline.
        if not retransmitted:
            self._touch()
        return msg.copy(
            sub_type=msg.gateway.const.Stream.ST_FIRMWARE_CONFIG_RESPONSE,
            payload=fw_int_to_hex(*self._image.image_words),
        )

    def block(self, msg: Message) -> Message | None:
        """Serve exact requested blocks, allowing duplicates and descending order."""
        if not self._is_active():
            return None
        try:
            firmware_type, version, index = fw_hex_to_int(msg.payload, 3)
        except ValueError as exc:
            self.fail(FirmwareUpdateError(str(exc)))
            return None
        if (
            not self._offered
            or (firmware_type, version)
            != (self._image.firmware_type, self._image.firmware_version)
            or index >= self._image.blocks
        ):
            self.fail(FirmwareUpdateError("Invalid firmware block request"))
            return None
        start = index * FIRMWARE_BLOCK_SIZE
        payload = fw_int_to_hex(firmware_type, version, index)
        payload += self._image.data[start : start + FIRMWARE_BLOCK_SIZE].hex()
        self._served.add(index)
        self._progress(min(99, len(self._served) * 100 // self._image.blocks))
        if (
            len(self._served) == self._image.blocks
            and self._confirmation_deadline is None
        ):
            self._confirmation_deadline = self._loop.time() + self._confirmation_timeout
        self._touch()
        return msg.copy(
            sub_type=msg.gateway.const.Stream.ST_FIRMWARE_RESPONSE, payload=payload
        )

    def application(self, msg: Message) -> Message | None:
        """Accept application evidence only after a matching final config."""
        if (
            not self._is_active()
            or not self._reboot_sent
            or msg.node_id != self._node_id
            or not _application_evidence(msg)
        ):
            return None
        if self._confirmed_config is None:
            if self._offered and len(self._served) != self._image.blocks:
                return None
            # Opening a USB serial port can discard the startup config while
            # later application announcements survive. Solicit it once per
            # reboot phase, without extending deadlines or restarting transfer.
            phase = "confirmation" if self._offered else "discovery"
            presentation = getattr(msg.gateway.const.Internal, "I_PRESENTATION", None)
            if phase in self._probed_phases or presentation is None:
                return None
            self._probed_phases.add(phase)
            return msg.copy(
                child_id=SYSTEM_CHILD_ID,
                type=msg.gateway.const.MessageType.internal,
                sub_type=presentation,
                ack=0,
                payload="",
            )
        self._result.set_result(self._confirmed_config)
        self._progress(100)
        self._changed.set()
        return None

    async def run(
        self, const: ModuleType, send: Callable[[str | None], None]
    ) -> FirmwareConfig:
        """Send the one reboot and await confirmed installation."""
        try:
            send(
                Message(
                    node_id=self._node_id,
                    child_id=SYSTEM_CHILD_ID,
                    type=const.MessageType.internal,
                    sub_type=const.Internal.I_REBOOT,
                    ack=0,
                    payload="",
                ).encode()
            )
            self._reboot_sent = True
            return await self._wait()
        finally:
            if not self._result.done():
                self._result.cancel()
            elif not self._result.cancelled():
                self._result.exception()

    async def _wait(self) -> FirmwareConfig:
        """Enforce inactivity, a bounded transfer, and a fixed proof deadline."""
        while not self._result.done():
            remaining = self._expires_at() - self._loop.time()
            if remaining <= 0:
                raise FirmwareUpdateTimeout("Firmware install timed out")
            self._changed.clear()
            wakeup = self._loop.create_task(self._changed.wait())
            try:
                # wait_for can swallow external cancellation when its child
                # finishes in the same tick on Python 3.10/3.11.
                done, _ = await asyncio.wait({wakeup}, timeout=remaining)
                if not done:
                    raise FirmwareUpdateTimeout("Firmware install timed out")
            finally:
                wakeup.cancel()
                await asyncio.gather(wakeup, return_exceptions=True)
        return self._result.result()


class OTAFirmware:
    """Organize OTAFirmware updates."""

    def __init__(self, sensors: Mapping[int, Sensor], const: ModuleType) -> None:
        """Set up OTA firmware instance."""
        self._sensors = sensors
        self._const = const
        self.firmware: dict[tuple[int, int], _PreparedFirmware] = {}
        self.requested: dict[int, tuple[int, int]] = {}
        self.started: dict[int, tuple[int, int]] = {}
        self.unstarted: dict[int, tuple[int, int]] = {}
        self._served: dict[int, set[int]] = {}
        self._confirmed: set[int] = set()

    @property
    def active(self) -> bool:
        """Return whether a legacy install is queued or awaiting completion proof."""
        return bool(self.requested or self.unstarted or self.started)

    def handle_message(
        self, msg: Message, dispatch: Callable[[Message], Message | None]
    ) -> Message | None:
        """Dispatch a live message and advance any queued firmware update."""
        sensor = self._sensors.get(msg.node_id)
        if (
            sensor is not None
            and msg.type == self._const.MessageType.presentation
            and msg.child_id == SYSTEM_CHILD_ID
        ):
            sensor.reboot = False

        reply = dispatch(msg)
        self.application(msg)

        if (
            reply is None
            and msg.type == self._const.MessageType.set
            and sensor is not None
            and sensor.reboot
            and msg.child_id in sensor.children
        ):
            return msg.copy(
                child_id=SYSTEM_CHILD_ID,
                type=self._const.MessageType.internal,
                ack=0,
                sub_type=self._const.Internal.I_REBOOT,
                payload="",
            )
        return reply

    def application(self, msg: Message) -> None:
        """Release a completed legacy install after fresh application evidence."""
        if msg.node_id not in self._confirmed or not _application_evidence(msg):
            return
        for store in self.requested, self.unstarted, self.started, self._served:
            store.pop(msg.node_id, None)
        self._confirmed.discard(msg.node_id)
        sensor = self._sensors.get(msg.node_id)
        if sensor is not None:
            sensor.reboot = False

    def _confirm_config(
        self, node_id: int, image_words: tuple[int, int, int, int]
    ) -> bool:
        self._confirmed.discard(node_id)
        fware = self.firmware.get(self.started[node_id])
        if fware is None or len(self._served.get(node_id, ())) != fware["blocks"]:
            return False
        expected = (*self.started[node_id], fware["blocks"], fware["crc"])
        if image_words != expected:
            return False
        self._confirmed.add(node_id)
        return True

    def _get_fw(
        self,
        msg: Message,
        updates: dict[int, tuple[int, int]] | tuple[dict[int, tuple[int, int]], ...],
        req_fw_type: int | None = None,
        req_fw_ver: int | None = None,
    ) -> tuple[int, int, _PreparedFirmware] | None:
        """Get firmware type, version and a dict holding binary data."""
        fw_type = None
        fw_ver = None
        if not isinstance(updates, tuple):
            updates = (updates,)
        for store in updates:
            fw_id = store.pop(msg.node_id, None)
            if fw_id is not None:
                fw_type, fw_ver = fw_id
                updates[-1][msg.node_id] = fw_id
                break
        if fw_type is None or fw_ver is None:
            _LOGGER.debug("Node %s is not set for firmware update", msg.node_id)
            return None
        if req_fw_type is not None and req_fw_ver is not None:
            if (req_fw_type, req_fw_ver) != (fw_type, fw_ver):
                return None
        fware = self.firmware.get((fw_type, fw_ver))
        if fware is None:
            _LOGGER.debug(
                "No firmware of type %s and version %s found", fw_type, fw_ver
            )
            return None
        return fw_type, fw_ver, fware

    def respond_fw(self, msg: Message) -> Message | None:
        """Respond to a firmware request."""
        if msg.ack:
            return None
        try:
            req_fw_type, req_fw_ver, req_blk = fw_hex_to_int(msg.payload, 3)
        except ValueError:
            return None
        _LOGGER.debug(
            "Received firmware request with firmware type %s, "
            "firmware version %s, block index %s",
            req_fw_type,
            req_fw_ver,
            req_blk,
        )
        firmware = self._get_fw(
            msg, (self.unstarted, self.started), req_fw_type, req_fw_ver
        )
        if firmware is None:
            return None
        fw_type, fw_ver, fware = firmware
        if req_blk >= fware["blocks"]:
            return None
        self._served.setdefault(msg.node_id, set()).add(req_blk)
        blk_data = fware["data"][
            req_blk * FIRMWARE_BLOCK_SIZE : req_blk * FIRMWARE_BLOCK_SIZE
            + FIRMWARE_BLOCK_SIZE
        ]
        msg = msg.copy(sub_type=self._const.Stream.ST_FIRMWARE_RESPONSE)
        msg.payload = fw_int_to_hex(fw_type, fw_ver, req_blk)
        # format blk_data into payload format
        msg.payload = msg.payload + binascii.hexlify(blk_data).decode("utf-8")
        return msg

    def respond_fw_config(self, msg: Message) -> Message | None:
        """Respond to a firmware config request."""
        if msg.ack:
            return None
        self._confirmed.discard(msg.node_id)
        try:
            req_fw_type, req_fw_ver, req_blocks, req_crc, bloader_ver = fw_hex_to_int(
                msg.payload, 5
            )
        except ValueError:
            return None
        _LOGGER.debug(
            "Received firmware config request with firmware type %s, "
            "firmware version %s, %s blocks, CRC %s, bootloader %s",
            req_fw_type,
            req_fw_ver,
            req_blocks,
            req_crc,
            bloader_ver,
        )
        if msg.node_id in self.started:
            image_words = (req_fw_type, req_fw_ver, req_blocks, req_crc)
            if not self._confirm_config(msg.node_id, image_words):
                return None
            return msg.copy(
                sub_type=self._const.Stream.ST_FIRMWARE_CONFIG_RESPONSE,
                payload=fw_int_to_hex(*image_words),
            )
        firmware = self._get_fw(msg, (self.requested, self.unstarted))
        if firmware is None:
            return None
        fw_type, fw_ver, fware = firmware
        if fw_type != req_fw_type:
            _LOGGER.warning(
                "Firmware type %s of update is not identical to existing "
                "firmware type %s for node %s",
                fw_type,
                req_fw_type,
                msg.node_id,
            )
        _LOGGER.info(
            "Updating node %s to firmware type %s version %s from type %s "
            "version %s",
            msg.node_id,
            fw_type,
            fw_ver,
            req_fw_type,
            req_fw_ver,
        )
        msg = msg.copy(sub_type=self._const.Stream.ST_FIRMWARE_CONFIG_RESPONSE)
        msg.payload = fw_int_to_hex(fw_type, fw_ver, fware["blocks"], fware["crc"])
        return msg

    def make_update(
        self,
        nids: int | list[int],
        fw_type: int | str,
        fw_ver: int | str,
        fw_bin: bytes | bytearray | None = None,
    ) -> None:
        """Start firmware update process for one or more node_id."""
        try:
            fw_type, fw_ver = int(fw_type), int(fw_ver)
        except ValueError:
            _LOGGER.error(
                "Firmware type %s or version %s not valid, please enter integers",
                fw_type,
                fw_ver,
            )
            return
        if fw_bin is not None:
            fware = prepare_fw(fw_bin)
            self.firmware[fw_type, fw_ver] = fware
        if (fw_type, fw_ver) not in self.firmware:
            _LOGGER.error(
                "No firmware of type %s and version %s found, "
                "please enter path to firmware in call",
                fw_type,
                fw_ver,
            )
            return
        if not isinstance(nids, list):
            nids = [nids]
        for node_id in nids:
            if node_id not in self._sensors:
                continue
            for store in self.unstarted, self.started, self._served:
                store.pop(node_id, None)
            self._confirmed.discard(node_id)
            self.requested[node_id] = fw_type, fw_ver
            self._sensors[node_id].reboot = True


class AsyncOTAFirmware(OTAFirmware):
    """Own both firmware update workflows for an asynchronous gateway."""

    def __init__(self, sensors: Mapping[int, Sensor], const: ModuleType) -> None:
        """Set up asynchronous discovery and session state."""
        super().__init__(sensors, const)
        self._firmware_configs: dict[int, FirmwareConfig] = {}
        self._session: _FirmwareSession | None = None
        self._legacy_firmware_imports = 0

    @property
    def firmware_configs(self) -> Mapping[int, FirmwareConfig]:
        """Return validated node configs, including nodes not yet presented."""
        return MappingProxyType(self._firmware_configs)

    def can_request_presentation(self, sensorid: int) -> bool:
        """Defer normal discovery for the target during an install."""
        session = self._session
        return session is None or session.node_id != sensorid

    def connection_lost(self, *, recoverable: bool) -> bool:
        """End interrupted transfers and tolerate expected reboot disconnects."""
        session = self._session
        if session is not None and (
            not recoverable or not session.can_survive_disconnect()
        ):
            session.fail(FirmwareUpdateError("Gateway disconnected"))
            self._session = None
            return False
        return session is not None and session.pending

    def _handle_firmware_config(
        self, msg: Message, session: _FirmwareSession | None
    ) -> Message | None:
        try:
            config = FirmwareConfig.from_payload(msg.payload)
        except ValueError:
            if session is not None and msg.node_id == session.node_id:
                session.fail(FirmwareUpdateError("Invalid firmware config"))
            return None
        self._firmware_configs[msg.node_id] = config
        if session is not None and msg.node_id == session.node_id:
            reply = session.config(msg, config)
        elif session is None and any(
            msg.node_id in store
            for store in (
                self.requested,
                self.unstarted,
                self.started,
            )
        ):
            reply = self.respond_fw_config(msg)
        else:
            # Acknowledge the running config so AVR bootloaders can boot.
            reply = msg.copy(
                sub_type=self._const.Stream.ST_FIRMWARE_CONFIG_RESPONSE,
                payload=fw_int_to_hex(*config.image_words),
            )
        msg.gateway.alert(msg)
        return reply

    def handle_message(
        self, msg: Message, dispatch: Callable[[Message], Message | None]
    ) -> Message | None:
        """Handle firmware requests even from nodes still in the bootloader."""
        stream = self._const.Stream
        if msg.type != self._const.MessageType.stream or msg.sub_type not in (
            stream.ST_FIRMWARE_CONFIG_REQUEST,
            stream.ST_FIRMWARE_REQUEST,
        ):
            reply = super().handle_message(msg, dispatch)
            if self._session is not None and (probe := self._session.application(msg)):
                msg.gateway.send(probe.encode())
            return reply
        session = self._session
        if msg.ack or not 1 <= msg.node_id <= self._const.MAX_NODE_ID:
            return None
        if msg.sub_type == stream.ST_FIRMWARE_CONFIG_REQUEST:
            return self._handle_firmware_config(msg, session)
        if session is not None:
            reply = session.block(msg) if msg.node_id == session.node_id else None
        else:
            # Ignore unarmed block requests; don't request app presentation.
            reply = self.respond_fw(msg)
        if reply is not None:
            msg.gateway.alert(msg)
        return reply

    async def install_firmware(
        self,
        node_id: int,
        image: FirmwareImage,
        *,
        send: Callable[[str | None], None],
        progress_callback: Callable[[int], None] | None,
        timeout: float,
        confirmation_timeout: float,
    ) -> FirmwareConfig:
        """Reserve the gateway, send a reboot and await installation proof."""
        if (
            not isinstance(node_id, int)
            or isinstance(node_id, bool)
            or not 1 <= node_id <= self._const.MAX_NODE_ID
        ):
            raise ValueError("Invalid firmware target node")
        if not isinstance(image, FirmwareImage):
            raise ValueError("image must be a FirmwareImage")
        if any(
            not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            for value in (timeout, confirmation_timeout)
        ):
            raise ValueError("Firmware timeouts must be positive finite seconds")
        if progress_callback is not None and not callable(progress_callback):
            raise ValueError("progress_callback must be callable")
        if (
            self._session is not None
            or self._legacy_firmware_imports
            or self.active
            or any(sensor.reboot for sensor in self._sensors.values())
        ):
            raise FirmwareUpdateBusy("Gateway has an active or legacy firmware install")
        session = _FirmwareSession(
            node_id, image, progress_callback, timeout, confirmation_timeout
        )
        self._session = session
        try:
            return await session.run(self._const, send)
        finally:
            if self._session is session:
                self._session = None

    async def update_fw(
        self,
        nids: int | list[int],
        fw_type: int | str,
        fw_ver: int | str,
        fw_path: str | os.PathLike[str] | None = None,
    ) -> None:
        """Queue a firmware update without overlapping an explicit install."""
        if self._session is not None:
            raise FirmwareUpdateBusy("Gateway has an active native firmware install")
        self._legacy_firmware_imports += 1
        try:
            fw_bin = None
            if fw_path:
                loop = asyncio.get_running_loop()
                fw_bin = await loop.run_in_executor(None, load_fw, fw_path)
                if not fw_bin:
                    return
            self.make_update(nids, fw_type, fw_ver, fw_bin)
        finally:
            self._legacy_firmware_imports -= 1
