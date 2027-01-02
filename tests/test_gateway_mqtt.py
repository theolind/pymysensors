"""Test mysensors MQTT gateway with unittest."""

import asyncio
from collections.abc import AsyncIterator
import logging
import time
from unittest import mock

from paho.mqtt.client import topic_matches_sub
import pytest
import pytest_asyncio

from mysensors.cli.gateway_mqtt import BaseMQTTClient
from mysensors.gateway_mqtt import AsyncMQTTGateway, MQTTGateway
from mysensors.ota import FirmwareImage
from mysensors.sensor import Sensor
from tests.ota_fixtures import words

# pylint: disable=redefined-outer-name


@pytest.fixture
def mock_pub():
    """Return a mock callback to publish to mqtt broker."""
    return mock.Mock()


@pytest.fixture
def mock_sub():
    """Return a mock callback to subscribe to a mqtt topic."""
    return mock.Mock()


@pytest.fixture
def gateway(mock_pub, mock_sub):
    """Yield gateway instance."""
    _gateway = MQTTGateway(mock_pub, mock_sub)
    yield _gateway
    _gateway.tasks.stop()


def get_gateway(*args, **kwargs):
    """Return a gateway instance."""
    return MQTTGateway(*args, **kwargs)


@pytest.fixture
def add_sensor(gateway):
    """Return function for adding node."""

    def _add_sensor(sensor_id):
        """Add sensor node. Return sensor node instance."""
        gateway.sensors[sensor_id] = Sensor(sensor_id)
        return gateway.sensors[sensor_id]

    return _add_sensor


def get_sensor(sensor_id, gateway):
    """Add sensor on gateway and return sensor instance."""
    gateway.sensors[sensor_id] = Sensor(sensor_id)
    return gateway.sensors[sensor_id]


def test_send(gateway, mock_pub):
    """Test send method."""
    gateway.send("1;1;1;0;1;20\n")
    assert mock_pub.call_count == 1
    assert mock_pub.call_args == mock.call("/1/1/1/0/1", "20", 0, True)


def test_send_empty_string(gateway, mock_pub):
    """Test send method with empty string."""
    gateway.send("")
    assert mock_pub.call_count == 0


def test_send_error(gateway, mock_pub, caplog):
    """Test send method with error on publish."""
    mock_pub.side_effect = ValueError("Publish topic cannot contain wildcards.")
    caplog.set_level(logging.ERROR)
    gateway.send("1;1;1;0;1;20\n")
    assert mock_pub.call_count == 1
    assert mock_pub.call_args == mock.call("/1/1/1/0/1", "20", 0, True)
    assert (
        "Publish to /1/1/1/0/1 failed: "
        "Publish topic cannot contain wildcards." in caplog.text
    )


def test_recv(gateway, add_sensor):
    """Test recv method."""
    sensor = add_sensor(1)
    sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    sensor.children[1].values[gateway.const.SetReq.V_HUM] = "20"
    gateway.tasks.transport.recv("/1/1/2/0/1", "", 0)
    ret = gateway.tasks.run_job()
    assert ret == "1;1;1;0;1;20\n"
    gateway.tasks.transport.recv("/1/1/2/0/1", "", 1)
    ret = gateway.tasks.run_job()
    assert ret == "1;1;1;1;1;20\n"


def test_recv_wrong_prefix(gateway, add_sensor):
    """Test recv method with wrong topic prefix."""
    sensor = add_sensor(1)
    sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    sensor.children[1].values[gateway.const.SetReq.V_HUM] = "20"
    gateway.tasks.transport.recv("wrong/1/1/2/0/1", "", 0)
    ret = gateway.tasks.run_job()
    assert ret is None


def test_presentation(gateway, add_sensor, mock_sub):
    """Test handle presentation message."""
    add_sensor(1)
    gateway.logic("1;1;0;0;7;Humidity Sensor\n")
    calls = [
        mock.call("/1/1/1/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/2/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/+/4/+/+", gateway.tasks.transport.recv, 0),
    ]
    assert mock_sub.call_count == 3
    assert mock_sub.mock_calls == calls


def test_presentation_no_sensor(gateway, mock_sub):
    """Test handle presentation message without sensor."""
    gateway.logic("1;1;0;0;7;Humidity Sensor\n")
    assert mock_sub.call_count == 0


def test_subscribe_error(gateway, add_sensor, mock_sub, caplog):
    """Test subscribe throws error."""
    add_sensor(1)
    mock_sub.side_effect = ValueError("No topic specified, or incorrect topic type.")
    caplog.set_level(logging.ERROR)
    gateway.logic("1;1;0;0;7;Humidity Sensor\n")
    calls = [
        mock.call("/1/1/1/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/2/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/+/4/+/+", gateway.tasks.transport.recv, 0),
    ]
    assert mock_sub.call_count == 3
    assert mock_sub.mock_calls == calls
    assert (
        "Subscribe to /1/1/1/+/+ failed: "
        "No topic specified, or incorrect topic type." in caplog.text
    )


@mock.patch("mysensors.persistence.Persistence.safe_load_sensors")
@mock.patch("mysensors.persistence.Persistence.save_sensors")
def test_start_stop_gateway(mock_save, mock_load, mock_pub, mock_sub):
    """Test start and stop of MQTT gateway."""
    gateway = get_gateway(mock_pub, mock_sub, persistence=True)
    mock_schedule_save = mock.MagicMock()
    gateway.tasks.persistence.schedule_save_sensors = mock_schedule_save
    sensor = get_sensor(1, gateway)
    sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    sensor.children[1].values[gateway.const.SetReq.V_HUM] = "20"
    # should generate a publish of 20
    gateway.tasks.transport.recv("/1/1/2/0/1", "", 0)
    gateway.tasks.transport.recv("/1/1/1/0/1", "30", 0)
    # should generate a publish of 30
    gateway.tasks.transport.recv("/1/1/2/0/1", "", 0)
    gateway.start_persistence()
    assert mock_load.call_count == 1
    assert mock_schedule_save.call_count == 1
    gateway.start()
    time.sleep(0.05)
    calls = [
        mock.call("/+/+/0/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/+/+/3/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/1/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/2/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/+/4/+/+", gateway.tasks.transport.recv, 0),
    ]
    assert mock_sub.call_count == 5
    assert mock_sub.mock_calls == calls
    calls = [
        mock.call("/1/1/1/0/1", "20", 0, True),
        mock.call("/1/1/1/0/1", "30", 0, True),
    ]
    assert mock_pub.call_count == 2
    assert mock_pub.mock_calls == calls
    gateway.stop()
    assert mock_save.call_count == 1


def test_mqtt_load_persistence(mock_pub, mock_sub, tmpdir):
    """Test load persistence file for MQTTGateway."""
    gateway = get_gateway(mock_pub, mock_sub, persistence=True)
    sensor = get_sensor(1, gateway)
    sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    sensor.children[1].values[gateway.const.SetReq.V_HUM] = "20"

    persistence_file = tmpdir.join("file.json")
    gateway.tasks.persistence.persistence_file = persistence_file.strpath
    gateway.tasks.persistence.save_sensors()
    del gateway.sensors[1]
    assert 1 not in gateway.sensors
    gateway.tasks.persistence.safe_load_sensors()
    gateway.init_topics()
    assert gateway.sensors[1].children[1].id == sensor.children[1].id
    assert gateway.sensors[1].children[1].type == sensor.children[1].type
    assert gateway.sensors[1].children[1].values == sensor.children[1].values
    calls = [
        mock.call("/+/+/0/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/+/+/3/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/1/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/1/2/+/+", gateway.tasks.transport.recv, 0),
        mock.call("/1/+/4/+/+", gateway.tasks.transport.recv, 0),
    ]
    assert mock_sub.call_count == 5
    assert mock_sub.mock_calls == calls


def test_nested_prefix(mock_pub, mock_sub):
    """Test recv and send method with nested topic prefix."""
    gateway = get_gateway(
        mock_pub, mock_sub, in_prefix="test/test-in", out_prefix="test/test-out"
    )
    sensor = get_sensor(1, gateway)
    sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    sensor.children[1].values[gateway.const.SetReq.V_HUM] = "20"
    gateway.tasks.transport.recv("test/test-in/1/1/2/0/1", "", 0)
    ret = gateway.tasks.run_job()
    assert ret == "1;1;1;0;1;20\n"
    gateway.tasks.transport.send(ret)
    assert mock_pub.call_args == mock.call("test/test-out/1/1/1/0/1", "20", 0, True)
    gateway.tasks.transport.recv("test/test-in/1/1/2/0/1", "", 1)
    ret = gateway.tasks.run_job()
    assert ret == "1;1;1;1;1;20\n"
    gateway.tasks.transport.send(ret)
    assert mock_pub.call_args == mock.call("test/test-out/1/1/1/1/1", "20", 1, True)


def test_get_gateway_id(mock_pub, mock_sub):
    """Test get_gateway_id method."""
    gateway = get_gateway(
        mock_pub, mock_sub, in_prefix="test/test-in", out_prefix="test/test-out"
    )
    gateway_id = gateway.get_gateway_id()
    assert gateway_id == "test/test-in"


@pytest_asyncio.fixture
async def async_mqtt(
    mock_pub: mock.Mock, mock_sub: mock.Mock, mqtt_event: mock.Mock
) -> AsyncIterator[tuple[AsyncMQTTGateway, mock.Mock, mock.Mock]]:
    """Connect an async MQTT gateway to mock broker callbacks."""
    gateway = AsyncMQTTGateway(
        mock_pub, mock_sub, event_callback=mqtt_event, protocol_version="2.3"
    )
    await gateway.start()
    try:
        yield gateway, mock_pub, mock_sub
    finally:
        await gateway.stop()


@pytest.fixture
def mqtt_event() -> mock.Mock:
    """Record MQTT gateway events."""
    return mock.Mock()


@pytest.mark.parametrize("state", ["unpresented", "persisted", "presented"])
def test_async_mqtt_stream_delivery_once(
    state: str, mock_pub: mock.Mock, mock_sub: mock.Mock
) -> None:
    """Use a single stream callback through startup and child presentation."""
    gateway = AsyncMQTTGateway(
        mock_pub, mock_sub, persistence=True, protocol_version="2.3"
    )
    if state == "persisted":
        sensor = get_sensor(31, gateway)
        sensor.add_child_sensor(1, gateway.const.Presentation.S_HUM)
    gateway.init_topics()
    if state == "presented":
        gateway.logic("31;255;0;0;17;2.3.2")
        for child_id in (1, 1, 2):
            gateway.logic(f"31;{child_id};0;0;7;Humidity sensor")

    topic = "/31/255/4/0/0"
    callbacks = [
        callback
        for subscription, callback, _ in (call.args for call in mock_sub.call_args_list)
        if topic_matches_sub(subscription, topic)
    ]
    assert callbacks == [gateway.tasks.transport.recv]
    callbacks[0](topic, words(42, 8, 8, 1, 3), 0, False)
    mock_pub.assert_called_once_with(
        "/31/255/4/0/1", words(42, 8, 8, 1).lower(), 0, False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("live_retain", [False, 0])
async def test_mqtt_pipeline_nonretained(
    async_mqtt: tuple[AsyncMQTTGateway, mock.Mock, mock.Mock], live_retain: bool | int
) -> None:
    """Subscribe before presentation and send OTA replies without retention."""
    gateway, publish, subscribe = async_mqtt
    image = FirmwareImage.from_bytes(bytes(range(129)), 42, 9)
    receive = gateway.tasks.transport.recv
    subscribe.assert_any_call("/+/255/4/+/+", receive, 0)
    task = asyncio.create_task(gateway.install_firmware(31, image))
    await asyncio.sleep(0)
    try:
        publish.assert_called_with("/31/255/3/0/13", "", 0, False)
        receive("/31/255/4/0/0", words(42, 8, 8, 1, 3), 0, live_retain)
        assert publish.call_count == 2
        for index in range(image.blocks):
            receive("/31/255/4/0/2", words(42, 9, index), 0, live_retain)
        receive("/31/255/4/0/0", words(*image.image_words, 3), 0, live_retain)
        assert not task.done()
        receive("/31/255/0/0/17", "2.3.2", 0, live_retain)
        assert (await task).image_words == image.image_words
        assert all(call.args[-1] is False for call in publish.call_args_list)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("provenance", [None, True, 1])
@pytest.mark.parametrize(
    "topic,payload",
    [
        ("/31/255/0/0/17", "2.3.2"),
        ("/31/255/3/0/11", "app"),
        ("/31/255/3/0/12", "v9"),
        ("/31/255/3/0/22", "10"),
    ],
)
async def test_mqtt_requires_explicit_freshness(
    async_mqtt: tuple[AsyncMQTTGateway, mock.Mock, mock.Mock],
    mqtt_event: mock.Mock,
    provenance: bool | int | None,
    topic: str,
    payload: str,
) -> None:
    """Only explicit non-retained messages may advance install_firmware over MQTT."""
    gateway, publish, subscribe = async_mqtt
    receive = subscribe.call_args_list[0].args[1]
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    progress = []
    task = asyncio.create_task(
        gateway.install_firmware(
            31, image, progress_callback=progress.append, timeout=0.5
        )
    )
    await asyncio.sleep(0)
    try:
        config = words(42, 8, 8, 123, 3)
        # The preexisting three-argument adapter has unknown provenance.
        receive("/31/255/4/0/0", config, 0)
        receive("/31/255/4/0/0", config, 0, provenance)
        receive("/31/255/4/0/2", words(42, 9, 0), 0, provenance)
        # Cached application traffic must not trigger the OTA presentation probe.
        receive("/31/255/3/0/11", "cached sketch", 0, provenance)
        assert publish.call_count == 1
        assert not gateway.firmware_configs
        assert not progress
        receive("/31/255/4/0/0", config, 0, False)
        assert publish.call_count == 2
        receive("/31/255/4/0/2", words(42, 9, 0), 0, provenance)
        assert publish.call_count == 2
        for index in range(image.blocks):
            receive("/31/255/4/0/2", words(42, 9, index), 0, False)
        final = words(*image.image_words, 3)
        receive("/31/255/4/0/0", final, 0, provenance)
        # Only the reboot, offer and individual block responses were published.
        assert publish.call_count == 2 + image.blocks
        assert gateway.firmware_configs[31].firmware_version == 8
        # Fresh app data still cannot prove a retained/unknown final config.
        receive("/31/255/0/0/17", "2.3.2", 0, False)
        await asyncio.sleep(0)
        assert not task.done()
        assert 100 not in progress
        receive("/31/255/4/0/0", final, 0, False)
        # Stale metadata cannot overwrite the live final config or revoke it.
        receive("/31/255/4/0/0", config, 0, provenance)
        assert gateway.firmware_configs[31].firmware_version == 9
        mqtt_event.reset_mock()
        receive(topic, payload, 0, provenance)
        await asyncio.sleep(0)
        mqtt_event.assert_called_once()
        assert not hasattr(mqtt_event.call_args.args[0], "retained")
        assert not task.done()
        assert 100 not in progress
        receive(topic, payload, 0, False)
        assert (await task).image_words == image.image_words
        assert progress[-1] == 100
        assert not hasattr(mqtt_event.call_args.args[0], "retained")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_cli_preserves_broker_retain() -> None:
    """The bundled MQTT adapter forwards the actual broker provenance flag."""
    with mock.patch("paho.mqtt.client.Client") as client_type:
        client = BaseMQTTClient("localhost")
        receive = mock.Mock()
        client.subscribe("/+/255/4/+/+", receive, 0)
        on_message = client_type.return_value.message_callback_add.call_args.args[1]
        for retained in (True, False):
            message = mock.Mock(
                topic="/31/255/4/0/0", payload=b"payload", qos=0, retain=retained
            )
            on_message(None, None, message)
            receive.assert_called_with(message.topic, "payload", 0, retained)


@pytest.mark.parametrize("gateway_type", [MQTTGateway, AsyncMQTTGateway])
@pytest.mark.parametrize("retain", [True, None])
def test_update_fw_mqtt_requires_explicit_freshness(
    gateway_type: type[MQTTGateway] | type[AsyncMQTTGateway], retain: bool | None
) -> None:
    """The broker's cached firmware config or app traffic cannot release ownership."""
    publish, subscribe, event = mock.Mock(), mock.Mock(), mock.Mock()
    gateway = gateway_type(
        publish, subscribe, event_callback=event, protocol_version="2.3"
    )
    gateway.add_sensor(32)
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    ota = gateway.tasks.ota
    ota.make_update(32, 42, 9, image.data)
    config = words(42, 8, 8, 123, 3)
    final = words(*image.image_words, 3)

    def receive(topic: str, payload: str, retain: bool | None = False) -> None:
        """Drain sync jobs without starting the background polling thread."""
        gateway.tasks.transport.recv(topic, payload, 0, retain)
        if gateway_type is MQTTGateway:
            gateway.send(gateway.tasks.run_job())

    receive("/32/255/4/0/0", config, retain)
    assert 32 in ota.requested
    publish.assert_not_called()
    receive("/32/255/4/0/0", config)
    for index in range(image.blocks):
        receive("/32/255/4/0/2", words(42, 9, index))
    before = publish.call_count
    receive("/32/255/4/0/0", final, retain)
    assert publish.call_count == before
    receive("/32/255/3/0/11", "old sketch")
    assert ota.active
    receive("/32/255/4/0/0", final)
    publish.assert_called_with("/32/255/4/0/1", final[:16].lower(), 0, False)
    receive("/32/255/3/0/11", "cached sketch", retain)
    assert event.call_args.args[0].payload == "cached sketch"
    assert not hasattr(event.call_args.args[0], "retained")
    assert ota.active
    receive("/32/255/3/0/11", "running sketch")
    assert not ota.active


@pytest.mark.parametrize("gateway_type", [MQTTGateway, AsyncMQTTGateway])
@pytest.mark.parametrize("retain", [True, None])
def test_mqtt_cached_sensor_state_does_not_trigger_or_clear_reboot(
    gateway_type: type[MQTTGateway] | type[AsyncMQTTGateway], retain: bool | None
) -> None:
    """Keep normal sensor state and wait for a live set before rebooting."""
    publish = mock.Mock()
    gateway = gateway_type(publish, mock.Mock(), protocol_version="2.3")
    gateway.logic("32;255;0;0;17;2.3.2\n")
    gateway.logic("32;1;0;0;7;Humidity sensor")
    gateway.tasks.ota.make_update(32, 42, 9, b"firmware")

    def receive(topic: str, payload: str, retain: bool | None) -> None:
        """Dispatch the MQTT message immediately in both gateway modes."""
        gateway.tasks.transport.recv(topic, payload, 0, retain)
        if gateway_type is MQTTGateway:
            gateway.send(gateway.tasks.run_job())

    receive("/32/255/0/0/17", "2.3.1", retain)
    receive("/32/1/1/0/1", "48", retain)
    sensor = gateway.sensors[32]
    assert sensor.protocol_version == "2.3.1"
    assert sensor.children[1].values[gateway.const.SetReq.V_HUM] == "48"
    publish.assert_not_called()
    assert sensor.reboot
    receive("/32/1/1/0/1", "49", False)
    publish.assert_called_once_with("/32/255/3/0/13", "", 0, False)


@pytest.mark.parametrize("gateway_type", [MQTTGateway, AsyncMQTTGateway])
@pytest.mark.parametrize(
    "kind,subtype,expected_retain",
    [
        (4, 0, False),
        (4, 1, False),
        (4, 2, False),
        (4, 3, False),
        (3, 13, False),
        (4, 4, True),
        (3, 11, True),
    ],
)
def test_mqtt_firmware_commands_are_not_retained(
    gateway_type: type[MQTTGateway] | type[AsyncMQTTGateway],
    kind: int,
    subtype: int,
    expected_retain: bool,
) -> None:
    """Keep the configured retain flag for ordinary messages in either gateway."""
    publish = mock.Mock()
    gateway = gateway_type(publish, mock.Mock(), protocol_version="2.3", retain=True)
    gateway.send(f"31;255;{kind};0;{subtype};\n")
    publish.assert_called_once_with(
        f"/31/255/{kind}/0/{subtype}", "", 0, expected_retain
    )
