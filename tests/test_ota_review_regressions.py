"""Regressions for MQTT provenance, legacy ownership and completion."""

import asyncio
from unittest import mock

import crc
import pytest
import pytest_asyncio

from mysensors import BaseAsyncGateway, BaseSyncGateway
from mysensors.cli.gateway_mqtt import BaseMQTTClient
from mysensors.gateway_mqtt import AsyncMQTTGateway, MQTTGateway
from mysensors.ota import FirmwareImage, FirmwareUpdateBusy, compute_crc
from tests.test_native_ota import line, words

# pylint: disable=redefined-outer-name


@pytest_asyncio.fixture
async def mqtt_callbacks():
    """Start an MQTT gateway and expose its broker and event callbacks."""
    publish, subscribe, event = mock.Mock(), mock.Mock(), mock.Mock()
    gateway = AsyncMQTTGateway(
        publish, subscribe, event_callback=event, protocol_version="2.3"
    )
    await gateway.start()
    try:
        yield gateway, publish, subscribe.call_args_list[0].args[1], event
    finally:
        await gateway.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("provenance", [None, True])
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
    mqtt_callbacks, provenance, topic, payload
):
    """Only explicit non-retained messages may advance a native MQTT session."""
    gateway, publish, receive, event = mqtt_callbacks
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
        before = publish.call_count
        final = words(*image.image_words, 3)
        receive("/31/255/4/0/0", final, 0, provenance)
        assert publish.call_count == before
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
        before = event.call_count
        receive(topic, payload, 0, provenance)
        await asyncio.sleep(0)
        assert event.call_count == before + 1
        assert not hasattr(event.call_args.args[0], "retained")
        assert not task.done()
        assert 100 not in progress
        receive(topic, payload, 0, False)
        assert (await task).image_words == image.image_words
        assert progress[-1] == 100
        assert not hasattr(event.call_args.args[0], "retained")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_cli_preserves_broker_retain():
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


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["requested", "unstarted", "started"])
async def test_other_node_legacy_reserves_gateway(phase):
    """A native operation cannot interrupt legacy traffic on another node."""
    gateway = BaseAsyncGateway(mock.Mock(), protocol_version="2.3")
    gateway.add_sensor(32)
    image = FirmwareImage.from_bytes(b"test", 42, 9)
    gateway.tasks.ota.make_update(32, 42, 9, image.data)
    # Clear the legacy reboot flag through ordinary presentation so only
    # the correct activity store can enforce the gateway reservation.
    gateway.logic(line(17, "2.3.2", node=32, kind=0))
    if phase != "requested":
        assert gateway.logic(line(0, words(42, 8, 8, 123, 3), node=32))
    if phase == "started":
        assert gateway.logic(line(2, words(42, 9, 0), node=32))
    with pytest.raises(FirmwareUpdateBusy):
        await gateway.install_firmware(31, image)
    gateway.tasks.transport.send.assert_not_called()
    assert 32 in getattr(gateway.tasks.ota, phase)
    if phase != "requested":
        assert gateway.logic(line(2, words(42, 9, 1), node=32))


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_type", [BaseSyncGateway, BaseAsyncGateway])
@pytest.mark.parametrize("proof", [(0, 17, "2.3.2"), (3, 11, "app"), (3, 22, "1")])
async def test_completed_legacy_releases_reservation(gateway_type, proof):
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
    # An explicit legacy operation may still reuse the cached image.
    ota.make_update(32, 42, 9)
    assert ota.active
    assert gateway.logic(line(0, words(42, 8, 8, 123, 3), node=32))


@pytest.mark.parametrize("gateway_type", [MQTTGateway, AsyncMQTTGateway])
@pytest.mark.parametrize("retain", [True, None])
def test_legacy_mqtt_requires_explicit_freshness(gateway_type, retain):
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

    def receive(topic, payload, retain=False):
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
    gateway_type, retain
):
    """Keep normal sensor state and wait for a live set before rebooting."""
    publish = mock.Mock()
    gateway = gateway_type(publish, mock.Mock(), protocol_version="2.3")
    gateway.logic(line(17, "2.3.2", node=32, kind=0))
    gateway.logic("32;1;0;0;7;Humidity sensor")
    gateway.tasks.ota.make_update(32, 42, 9, b"firmware")

    def receive(topic, payload, retain):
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
    gateway_type, kind, subtype, expected_retain
):
    """Keep the configured retain flag for ordinary messages in either gateway."""
    publish = mock.Mock()
    gateway = gateway_type(publish, mock.Mock(), protocol_version="2.3", retain=True)
    gateway.send(line(subtype, "", kind=kind))
    publish.assert_called_once_with(
        f"/31/255/{kind}/0/{subtype}", "", 0, expected_retain
    )


@pytest.mark.parametrize("incomplete", [True, False])
def test_legacy_requires_complete_matching_config(incomplete):
    """Incomplete coverage or a wrong final CRC cannot release a legacy update."""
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


def test_optimized_crc_matches_reference():
    """The table implementation retains known MySensors and MODBUS checksums."""
    reference = crc.Calculator(crc.Crc16.MODBUS)
    for data in (b"123456789", bytes(range(256)), b"\xff" * 128):
        assert compute_crc(data) == reference.checksum(data)
    assert compute_crc(b"123456789") == 0x4B37


def test_serial_events_expose_validated_configs():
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
