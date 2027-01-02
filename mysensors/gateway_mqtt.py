"""Implement an MQTT gateway."""

import logging
from types import ModuleType

from mysensors import BaseAsyncGateway, BaseSyncGateway, Gateway, Message
from .const import SYSTEM_CHILD_ID
from .handler import handle_presentation
from .transport import Transport

_LOGGER = logging.getLogger(__name__)


def _is_firmware_stream(msg: Message, const: ModuleType) -> bool:
    return msg.type == const.MessageType.stream and msg.sub_type in (
        const.Stream.ST_FIRMWARE_CONFIG_REQUEST,
        const.Stream.ST_FIRMWARE_CONFIG_RESPONSE,
        const.Stream.ST_FIRMWARE_REQUEST,
        const.Stream.ST_FIRMWARE_RESPONSE,
    )


class BaseMQTTGateway(Gateway):
    """MySensors MQTT client gateway."""

    _subscribe_node_streams = True

    def __init__(self, **kwargs):
        """Set up MQTT client gateway."""
        super().__init__(**kwargs)
        self.const.MessageType.presentation.set_handler(
            self.handlers, self._handle_presentation
        )

    def init_topics(self) -> None:
        """Set up initial subscription of mysensors topics."""
        _LOGGER.info("Setting up initial MQTT topic subscription")
        init_topics = [
            "/+/+/0/+/+",
            "/+/+/3/+/+",
        ]
        self.tasks.transport.handle_subscription(init_topics)
        if not self.tasks.persistence:
            return
        topics = [
            f"/{sensor.sensor_id}/{child.id}/{msg_type}/+/+"
            for sensor in self.sensors.values()
            for child in sensor.children.values()
            for msg_type in (
                int(self.const.MessageType.set),
                int(self.const.MessageType.req),
            )
        ]
        if self._subscribe_node_streams:
            topics.extend(
                f"/{sensor.sensor_id}/+/{int(self.const.MessageType.stream)}/+/+"
                for sensor in self.sensors.values()
            )
        self.tasks.transport.handle_subscription(topics)

    def _handle_presentation(self, msg):
        """Process a MQTT presentation message."""
        ret_msg = handle_presentation(msg)
        if msg.child_id == 255 or ret_msg is None:
            return
        # this is a presentation of a child sensor
        topics = [
            f"/{msg.node_id}/{msg.child_id}/{msg_type}/+/+"
            for msg_type in (
                int(self.const.MessageType.set),
                int(self.const.MessageType.req),
            )
        ]
        if self._subscribe_node_streams:
            topics.append(f"/{msg.node_id}/+/{int(self.const.MessageType.stream)}/+/+")
        self.tasks.transport.handle_subscription(topics)

    def handle_cached_message(self, data: str) -> str | None:
        """Process MQTT data that the broker has not identified as live."""
        return self._process_message(data, self._handle_cached_message)

    def _handle_cached_message(self, msg: Message) -> Message | None:
        # Cached sensor state is useful, but cannot advance a firmware update.
        if _is_firmware_stream(msg, self.const):
            return None
        return self._handle_message(msg)

    def parse_mqtt_to_message(self, topic, payload, qos):
        """Parse a MQTT topic and payload.

        Return a mysensors command string.
        """
        topic_levels = topic.split("/")
        topic_levels = not_prefix = topic_levels[-5:]
        prefix_end_idx = topic.find("/".join(not_prefix)) - 1
        prefix = topic[:prefix_end_idx]
        if prefix != self.tasks.transport.in_prefix:
            return None
        if qos and qos > 0:
            ack = "1"
        else:
            ack = "0"
        topic_levels[3] = ack
        topic_levels.append(str(payload))
        return ";".join(topic_levels)

    def parse_message_to_mqtt(self, data):
        """Parse a mysensors command string.

        Return a MQTT topic, payload and qos-level as a tuple.
        """
        msg = Message(data, self)
        payload = str(msg.payload)
        msg.payload = ""
        # prefix/node/child/type/ack/subtype : payload
        return f"/{msg.encode('/')}"[:-2], payload, msg.ack

    def _get_gateway_id(self):
        """Return a unique id for the gateway."""
        return (
            self.tasks.transport.in_prefix if self.tasks.transport.in_prefix else None
        )


class MQTTGateway(BaseSyncGateway, BaseMQTTGateway):
    """MySensors MQTT client gateway."""

    def __init__(
        self,
        pub_callback,
        sub_callback,
        in_prefix="",
        out_prefix="",
        retain=True,
        **kwargs,
    ):
        """Set up MQTT gateway."""
        transport = MQTTSyncTransport(
            self,
            pub_callback,
            sub_callback,
            in_prefix=in_prefix,
            out_prefix=out_prefix,
            retain=retain,
        )
        super().__init__(transport, **kwargs)

    def get_gateway_id(self):
        """Return a unique id for the gateway."""
        return self._get_gateway_id()


class AsyncMQTTGateway(BaseAsyncGateway, BaseMQTTGateway):
    """MySensors async MQTT client gateway."""

    _subscribe_node_streams = False

    def __init__(
        self,
        pub_callback,
        sub_callback,
        in_prefix="",
        out_prefix="",
        retain=True,
        **kwargs,
    ):
        """Set up MQTT gateway."""
        transport = MQTTAsyncTransport(
            self,
            pub_callback,
            sub_callback,
            in_prefix=in_prefix,
            out_prefix=out_prefix,
            retain=retain,
        )
        super().__init__(transport, **kwargs)

    def init_topics(self) -> None:
        """Subscribe once to system-child streams, even before presentation."""
        super().init_topics()
        stream = int(self.const.MessageType.stream)
        self.tasks.transport.handle_subscription(f"/+/{SYSTEM_CHILD_ID}/{stream}/+/+")

    async def get_gateway_id(self):
        """Return a unique id for the gateway."""
        return self._get_gateway_id()


class MQTTTransport(Transport):
    """MySensors MQTT transport."""

    def __init__(
        self,
        gateway,
        pub_callback,
        sub_callback,
        in_prefix="",
        out_prefix="",
        retain=True,
    ):
        """Set up MQTT client gateway."""
        super().__init__(gateway, None)
        # Should accept topic, payload, qos, retain.
        self._pub_callback = pub_callback
        # Should accept topic, function callback for receive and qos.
        self._sub_callback = sub_callback
        self.in_prefix = in_prefix  # prefix for topics gw -> controller
        self.out_prefix = out_prefix  # prefix for topics controller -> gw
        self._retain = retain  # flag to publish with retain
        # topic structure:
        # prefix/node/child/type/ack/subtype : payload
        self.gateway = gateway

    def disconnect(self) -> None:
        """Disconnect from the transport.

        The MQTT gateway doesn't need to disconnect.
        """
        self.gateway.notify_connection_lost(recoverable=False)

    def handle_subscription(self, topics):
        """Handle subscription of topics."""
        if not isinstance(topics, list):
            topics = [topics]
        for topic in topics:
            topic = self.in_prefix + topic
            topic_levels = topic.split("/")
            try:
                qos = int(topic_levels[-2])
            except ValueError:
                qos = 0
            try:
                _LOGGER.debug("Subscribing to: %s, qos: %s", topic, qos)
                self._sub_callback(topic, self.recv, qos)
            except Exception as exception:  # pylint: disable=broad-except
                _LOGGER.exception("Subscribe to %s failed: %s", topic, exception)

    def recv(
        self,
        topic: str,
        payload: object,
        qos: int | None,
        retain: bool | int | None = None,
    ) -> None:
        """Receive a MQTT message.

        Call this method when a message is received from the MQTT broker.
        Pass the broker retain flag. False or 0 identifies a live message.
        """
        data = self.gateway.parse_mqtt_to_message(topic, payload, qos)
        if data is None:
            return
        _LOGGER.debug("Receiving %s", data)
        dispatch = (
            self.gateway.logic
            if retain is not None and not retain
            else self.gateway.handle_cached_message
        )
        self.gateway.tasks.add_job(dispatch, data)

    def send(self, message: str | None) -> None:
        """Publish a command string to the gateway via MQTT."""
        if not message:
            return
        topic, payload, qos = self.gateway.parse_message_to_mqtt(message)
        topic = self.out_prefix + topic
        try:
            _LOGGER.debug("Publishing %s", message.strip())
            # Reboots/offers/blocks must never be replayed as retained commands.
            msg = Message(message)
            const = self.gateway.const
            reboot = (
                msg.type == const.MessageType.internal
                and msg.sub_type == const.Internal.I_REBOOT
            )
            retain = self._retain and not (reboot or _is_firmware_stream(msg, const))
            self._pub_callback(topic, payload, qos, retain)
        except Exception as exception:  # pylint: disable=broad-except
            self.gateway.notify_connection_lost(recoverable=False)
            _LOGGER.exception("Publish to %s failed: %s", topic, exception)


class MQTTSyncTransport(MQTTTransport):
    """TCP sync version of transport class."""

    def connect(self):
        """Connect to the transport."""
        self.gateway.init_topics()


class MQTTAsyncTransport(MQTTTransport):
    """TCP async version of transport class."""

    async def connect(self):
        """Connect to the transport."""
        self.gateway.init_topics()
