"""Python implementation of MySensors API."""

from collections.abc import Callable, Mapping
import logging
from os import PathLike
from pathlib import Path

import voluptuous as vol
from awesomeversion import AwesomeVersion
from voluptuous.humanize import humanize_error

from .const import SYSTEM_CHILD_ID, get_const
from .message import Message
from .ota import FirmwareConfig, FirmwareImage
from .sensor import Sensor
from .task import AsyncTasks, SyncTasks
from .validation import safe_is_version

_LOGGER = logging.getLogger(__name__)
__version__ = (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip()


ConnectionLostHandler = Callable[[], None]


class Gateway:
    """Base implementation for a MySensors Gateway."""

    # pylint: disable=too-many-instance-attributes

    def __init__(self, event_callback=None, protocol_version="1.4"):
        """Set up Gateway."""
        protocol_version = safe_is_version(protocol_version)
        self.const = get_const(protocol_version)
        self.event_callback = event_callback
        self.metric = True  # if true - use metric, if false - use imperial
        handlers = self.const.get_handler_registry()
        # Copy to allow safe modification.
        self.handlers = dict(handlers)
        self.can_log = False
        self.on_conn_made = None
        self.on_conn_lost = None
        self._connection_lost_handlers: list[ConnectionLostHandler] = []
        self.protocol_version = protocol_version
        self.sensors = {}
        self.tasks = None

    def __repr__(self):
        """Return the representation."""
        return f"<{self.__class__.__name__}>"

    def logic(self, data: str) -> str | None:
        """Parse the data and respond to it appropriately.

        Response is returned to the caller and has to be sent
        data as a mysensors command string.
        """
        return self._process_message(data, self._handle_live_message)

    def _process_message(
        self, data: str, dispatch: Callable[[Message], Message | None]
    ) -> str | None:
        try:
            msg = Message(data)
        except ValueError as exc:
            _LOGGER.warning("Not a valid message: %s", exc)
            return None
        try:
            msg.validate(self.protocol_version)
        except vol.Invalid as exc:
            _LOGGER.warning("Invalid %s: %s", msg, humanize_error(msg.__dict__, exc))
            return None

        msg.gateway = self
        reply = self._route_message(dispatch(msg))
        return reply.encode() if reply else None

    def _handle_message(self, msg: Message) -> Message | None:
        message_type = self.const.MessageType(msg.type)
        handler = message_type.get_handler(self.handlers)
        return handler(msg)

    def _handle_live_message(self, msg: Message) -> Message | None:
        # A presentation callback can queue a new reboot for this node.
        if (
            msg.type == self.const.MessageType.presentation
            and msg.child_id == SYSTEM_CHILD_ID
            and msg.node_id in self.sensors
        ):
            self.sensors[msg.node_id].reboot = False
        reply = self._handle_message(msg)
        if self.tasks is None or msg.type == self.const.MessageType.stream:
            return reply
        return self.tasks.ota.after_dispatch(msg, reply)

    def add_connection_lost_handler(self, handler: ConnectionLostHandler) -> None:
        """Register a notification callback for connection loss."""
        self._connection_lost_handlers.append(handler)

    def notify_connection_lost(
        self, *, recoverable: bool = True  # pylint: disable=unused-argument
    ) -> None:
        """Notify listeners when the gateway loses its connection."""
        for handler in self._connection_lost_handlers:
            handler()

    @property
    def needs_reconnect(self) -> bool:
        """Return whether a clean connection loss requires reconnection."""
        return False

    def alert(self, msg):
        """Tell anyone who wants to know that a sensor was updated."""
        if self.event_callback is not None:
            try:
                self.event_callback(msg)
            except Exception as exception:  # pylint: disable=broad-except
                _LOGGER.exception(exception)

        if self.tasks.persistence:
            self.tasks.persistence.need_save = True

    def _get_next_id(self):
        """Return the next available sensor id."""
        if self.sensors:
            next_id = max(self.sensors.keys()) + 1
        else:
            next_id = 1
        if next_id <= self.const.MAX_NODE_ID:
            return next_id
        return None

    def add_sensor(self, sensorid=None):
        """Add a sensor to the gateway."""
        if sensorid is None:
            sensorid = self._get_next_id()
        if sensorid is not None and sensorid not in self.sensors:
            self.sensors[sensorid] = Sensor(sensorid)
        return sensorid if sensorid in self.sensors else None

    def create_message_to_set_sensor_value(
        self, sensor, child_id, value_type, value, **kwargs
    ):
        """Create a message to set specified sensor child value."""
        msg_type = kwargs.get("msg_type", self.const.MessageType.set)
        ack = kwargs.get("ack", 0)

        try:
            value_type = int(value_type)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Invalid value_type provided: {value_type}") from exc

        value = str(value)

        msg = Message(
            node_id=sensor.sensor_id,
            child_id=child_id,
            type=msg_type,
            ack=ack,
            sub_type=value_type,
            payload=value,
        )

        msg_string = msg.encode()

        if msg_string is None:
            raise ValueError(
                f"Unable to encode message: node {sensor.sensor_id}, child {child_id}, "
                "type {msg_type}, ack {ack}, sub_type {value_type}, payload {value}"
            )

        msg.validate(self.protocol_version)

        return msg

    def is_sensor(self, sensorid, child_id=None):
        """Return True if a sensor and its child exist."""
        ret = sensorid in self.sensors
        if not ret:
            _LOGGER.warning("Node %s is unknown", sensorid)
        if ret and child_id is not None:
            ret = child_id in self.sensors[sensorid].children
            if not ret:
                _LOGGER.warning("Child %s is unknown", child_id)
        if (
            not ret
            and self._can_request_presentation(sensorid)
            and AwesomeVersion(self.protocol_version) >= AwesomeVersion("2.0")
        ):
            _LOGGER.info("Requesting new presentation for node %s", sensorid)
            msg = Message(gateway=self).modify(
                node_id=sensorid,
                child_id=SYSTEM_CHILD_ID,
                type=self.const.MessageType.internal,
                sub_type=self.const.Internal.I_PRESENTATION,
            )
            if self._route_message(msg):
                self.tasks.add_job(msg.encode)
        return ret

    def _can_request_presentation(
        self, sensorid: int  # pylint: disable=unused-argument
    ) -> bool:
        """Allow normal discovery except during install_firmware for this node."""
        return True

    def _route_message(self, msg):
        if (
            not isinstance(msg, Message)
            or msg.type == self.const.MessageType.presentation
        ):
            return None

        if (
            msg.node_id not in self.sensors
            or msg.type == self.const.MessageType.stream
            or not self.sensors[msg.node_id].is_smart_sleep_node
        ):
            return msg

        self.sensors[msg.node_id].queue.append(msg.encode())

        return None

    def set_child_value(self, sensor_id, child_id, value_type, value, **kwargs):
        """Add a command to set a sensor value, to the queue.

        A queued command will be sent to the sensor when the gateway
        thread has sent all previously queued commands.

        If the sensor attribute new_state returns True, the command will be
        buffered in a queue on the sensor, and only the internal sensor state
        will be updated. When a smartsleep message is received, the internal
        state will be pushed to the sensor, via _handle_smartsleep method.
        """
        if not self.is_sensor(sensor_id, child_id):
            return

        sensor = self.sensors[sensor_id]

        if sensor.is_smart_sleep_node:
            sensor.set_child_desired_state(child_id, value_type, value)
            return

        msg_to_send = self.create_message_to_set_sensor_value(
            sensor, child_id, value_type, value, **kwargs
        )

        self.tasks.add_job(msg_to_send.encode)

    def send(self, message: str | None) -> None:
        """Write a message to the arduino gateway."""
        self.tasks.transport.send(message)


class BaseSyncGateway(Gateway):
    """MySensors base sync gateway."""

    def __init__(
        self,
        transport,
        *args,
        persistence=False,
        persistence_file="mysensors.pickle",
        **kwargs,
    ):
        """Set up gateway."""
        super().__init__(*args, **kwargs)
        self.tasks = SyncTasks(
            self.const, persistence, persistence_file, self.sensors, transport
        )

    def start(self):
        """Start the gateway and task allow tasks to be scheduled."""
        self.tasks.start()

    def stop(self):
        """Stop the gateway and stop allowing tasks for the scheduler."""
        self.tasks.stop()

    def start_persistence(self):
        """Load persistence file and schedule saving of persistence file."""
        self.tasks.start_persistence()

    def update_fw(self, nids, fw_type, fw_ver, fw_path=None):
        """Update firmware of all node_ids in nids."""
        self.tasks.update_fw(nids, fw_type, fw_ver, fw_path=fw_path)


class BaseAsyncGateway(Gateway):
    """MySensors base async gateway."""

    def __init__(
        self,
        transport,
        *args,
        persistence=False,
        persistence_file="mysensors.pickle",
        **kwargs,
    ):
        """Set up gateway."""
        super().__init__(*args, **kwargs)
        self.tasks = AsyncTasks(
            self.const,
            persistence,
            persistence_file,
            self.sensors,
            transport,
        )
        self.const.Stream.ST_FIRMWARE_CONFIG_REQUEST.set_handler(
            self.handlers, self.tasks.ota.handle_firmware_config
        )
        self.const.Stream.ST_FIRMWARE_REQUEST.set_handler(
            self.handlers, self.tasks.ota.handle_firmware_request
        )

    def notify_connection_lost(self, *, recoverable: bool = True) -> None:
        """Update the session before notifying connection loss listeners."""
        self.tasks.ota.connection_lost(recoverable=recoverable)
        super().notify_connection_lost(recoverable=recoverable)

    @property
    def needs_reconnect(self) -> bool:
        """Keep the connection available during a firmware reboot."""
        return self.tasks.ota.needs_reconnect

    @property
    def firmware_configs(self) -> Mapping[int, FirmwareConfig]:
        """Return validated node configs, including nodes not yet presented."""
        return self.tasks.ota.firmware_configs

    def _can_request_presentation(self, sensorid: int) -> bool:
        return self.tasks.ota.can_request_presentation(sensorid)

    async def install_firmware(
        self,
        node_id: int,
        image: FirmwareImage,
        *,
        progress_callback: Callable[[int], None] | None = None,
        timeout: float = 30.0,
        confirmation_timeout: float = 60.0,
    ) -> FirmwareConfig:
        """Install one image; return only after config and fresh application proof.

        The node must be awake to receive the immediate reboot command.
        Timeout is transfer inactivity. The whole transfer is bounded by the
        smaller of one timeout per block plus config and one hour. Confirmation
        has a separate fixed deadline, starting when all blocks have been served.
        Reboot-window transport loss is tolerated within these deadlines.
        Cancellation, stop or mid-transfer loss clears the session without replay.
        """
        return await self.tasks.ota.install_firmware(
            node_id,
            image,
            send=self.send,
            progress_callback=progress_callback,
            timeout=timeout,
            confirmation_timeout=confirmation_timeout,
        )

    async def start(self):
        """Start the gateway and task allow tasks to be scheduled."""
        await self.tasks.start()

    async def stop(self):
        """Stop the gateway and stop allowing tasks for the scheduler."""
        await self.tasks.stop()

    async def start_persistence(self):
        """Load persistence file and schedule saving of persistence file."""
        await self.tasks.start_persistence()

    async def update_fw(
        self,
        nids: int | list[int],
        fw_type: int | str,
        fw_ver: int | str,
        fw_path: str | PathLike[str] | None = None,
    ) -> None:
        """Update firmware of all node_ids in nids."""
        await self.tasks.update_fw(nids, fw_type, fw_ver, fw_path=fw_path)
