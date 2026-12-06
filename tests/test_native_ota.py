"""Exercise native OTA through the actual parser, scheduler and transport."""

import asyncio
from dataclasses import FrozenInstanceError
import struct
from unittest import mock

from intelhex import IntelHex
import pytest
import pytest_asyncio

from mysensors import BaseAsyncGateway, BaseSyncGateway
from mysensors.gateway_mqtt import AsyncMQTTGateway
from mysensors.gateway_tcp import AsyncTCPGateway
from mysensors.ota import (
    FirmwareConfig,
    FirmwareImage,
    FirmwareUpdateBusy,
    FirmwareUpdateError,
    FirmwareUpdateTimeout,
    MAX_FIRMWARE_SIZE,
    prepare_fw,
)
from mysensors.transport import AsyncTransport

# pylint: disable=redefined-outer-name


def words(*values):
    """Encode independent protocol fixtures without the library serializer."""
    return struct.pack(f"<{len(values)}H", *values).hex().upper()


def line(subtype, payload, node=31, child=255, ack=0, kind=4):
    """Build a serial protocol fixture."""
    return f"{node};{child};{kind};{ack};{subtype};{payload}\n"


def test_config_words():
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
def test_image_padding(size, expected):
    """Canonical images and legacy preparation never add an aligned page."""
    raw = bytes(index % 256 for index in range(size))
    image = FirmwareImage.from_bytes(raw, 42, 9)
    assert image.data == raw + b"\xff" * (expected - size)
    assert image.blocks == expected // 16
    assert image.crc == prepare_fw(raw)["crc"]
    assert FirmwareImage.from_bytes(image.data, 42, 9) == image
    assert len(prepare_fw(raw)["data"]) == expected


def test_image_bounds():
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
def test_image_import(tmp_path, suffix):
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
def test_malformed_hex(tmp_path, contents):
    """Reject empty, malformed, bad-checksum and non-UTF-8 IntelHEX files."""
    path = tmp_path / "bad.hex"
    path.write_bytes(contents.encode("utf-8", errors="surrogateescape"))
    with pytest.raises(ValueError):
        FirmwareImage.from_file(path, 42, 9)


def test_file_bounds_and_offsets(tmp_path):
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


IMAGE = FirmwareImage.from_bytes(bytes(range(129)), 42, 9)
CURRENT_CONFIG = FirmwareConfig(42, 8, 8, 123, 0x0301)
FINAL_CONFIG = FirmwareConfig(42, 9, IMAGE.blocks, IMAGE.crc, 0x0302)
REBOOT = b"31;255;3;0;13;\n"


@pytest.fixture
def events():
    """Record gateway event callbacks."""
    return []


@pytest.fixture
def progress():
    """Record firmware progress callbacks."""
    return []


@pytest.fixture
def writes():
    """Record writes through the connected byte transport."""
    return []


@pytest.fixture
def connection(writes):
    """Provide a byte transport for the real serial protocol."""
    connection = mock.Mock()
    connection.write.side_effect = writes.append
    return connection


@pytest_asyncio.fixture
async def gateway(events, connection):
    """Start a gateway with a serial transport that can reconnect."""
    gateway = BaseAsyncGateway(
        None, protocol_version="2.3", event_callback=events.append
    )

    async def connect(transport):
        """Reattach the serial protocol to the connected byte transport."""
        transport.protocol.connection_made(connection)

    gateway.tasks.transport = AsyncTransport(gateway, connect)
    await gateway.start()
    try:
        yield gateway
    finally:
        await gateway.stop()


@pytest.fixture
def receive(gateway):
    """Feed fragmented bytes through the real serial protocol and async jobs."""

    def receive(message):
        """Send the message in fragments."""
        data = message.encode()
        for offset in range(0, len(data), 3):
            gateway.tasks.transport.protocol.data_received(data[offset : offset + 3])

    return receive


@pytest_asyncio.fixture
async def start_install():
    """Finish or cancel every installation started by a test."""
    tasks = []

    async def start_install(gateway, **kwargs):
        """Launch an install and let it send its reboot."""
        task = asyncio.create_task(gateway.install_firmware(31, IMAGE, **kwargs))
        tasks.append(task)
        await asyncio.sleep(0)
        return task

    yield start_install
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def arm(gateway, progress, writes, start_install):
    """Start an install and verify that it sends one direct reboot."""

    async def arm(**kwargs):
        """Install the fixture image on the target node."""
        progress.clear()
        task = await start_install(gateway, progress_callback=progress.append, **kwargs)
        assert writes == [REBOOT]
        return task

    return arm


@pytest.fixture
def offer(receive, writes):
    """Present the initial bootloader config and check the four-word offer."""

    def offer():
        """Send a valid config request for the running image."""
        receive(line(0, CURRENT_CONFIG.payload))
        assert writes[-1] == line(1, words(*IMAGE.image_words).lower()).encode()

    return offer


@pytest.fixture
def transfer(receive, writes, progress):
    """Request descending blocks and an initial duplicate."""

    def transfer():
        """Transfer and verify the image bytes and progress."""
        order = list(reversed(range(IMAGE.blocks)))
        order.insert(1, order[0])
        for index in order:
            receive(line(2, words(42, 9, index)))
            expected = words(42, 9, index).lower()
            expected += IMAGE.data[index * 16 : (index + 1) * 16].hex()
            assert writes[-1] == line(3, expected).encode()
        assert progress[-1] == 99
        assert progress == sorted(set(progress))

    return transfer


@pytest.mark.asyncio
async def test_complete_config_then_fresh_application(
    arm, gateway, offer, progress, receive, transfer, writes
):
    """Neither transfer completion nor bootloader config proves running code."""
    task = await arm()
    assert 31 not in gateway.sensors
    offer()
    receive(line(17, "2.3.2", kind=0))
    transfer()
    receive(line(22, "1", kind=3))
    assert not task.done()
    receive(line(0, FINAL_CONFIG.payload))
    assert writes[-1] == line(1, words(*IMAGE.image_words).lower()).encode()
    assert not task.done()
    receive(line(17, "2.3.2", node=32, kind=0))
    receive(line(22, "2", ack=1, kind=3))
    assert not task.done()
    receive(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG
    assert progress[-1] == 100
    assert gateway.firmware_configs[31] == FINAL_CONFIG
    assert writes.count(REBOOT) == 1
    assert not gateway.sensors[31].reboot
    assert not gateway.tasks.ota.firmware


@pytest.mark.asyncio
async def test_discovery_before_presentation(events, gateway, receive):
    """Expose validated capability announcements through the existing event API."""
    configs = gateway.firmware_configs
    receive(line(0, CURRENT_CONFIG.payload))
    assert configs[31] == CURRENT_CONFIG
    assert 31 not in gateway.sensors
    assert events[-1].node_id == 31
    assert events[-1].payload == CURRENT_CONFIG.payload
    with pytest.raises(TypeError):
        configs[31] = FINAL_CONFIG
    before = len(events)
    for message in (
        line(0, "xx"),
        line(0, words(42, 9, 8, 123)),
        line(0, CURRENT_CONFIG.payload, ack=1),
        line(0, CURRENT_CONFIG.payload, child=1),
        line(0, CURRENT_CONFIG.payload, node=0),
        line(0, CURRENT_CONFIG.payload, node=255),
    ):
        receive(message)
    assert len(events) == before
    assert configs[31] == CURRENT_CONFIG


@pytest.mark.asyncio
async def test_wrong_target_child_and_echo(
    arm, offer, progress, receive, transfer, writes
):
    """Invalid envelopes cannot arm an offer, serve a block or prove install."""
    task = await arm()
    for message in (
        line(0, CURRENT_CONFIG.payload, node=32),
        line(0, CURRENT_CONFIG.payload, child=1),
        line(0, CURRENT_CONFIG.payload, ack=1),
    ):
        receive(message)
    assert not progress
    offer()
    before = len(writes)
    for message in (
        line(2, words(42, 9, 0), node=32),
        line(2, words(42, 9, 0), child=1),
        line(2, words(42, 9, 0), ack=1),
    ):
        receive(message)
    assert len(writes) == before
    transfer()
    receive(line(0, FINAL_CONFIG.payload))
    receive(line(11, "new sketch", kind=3))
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
    payload, arm, offer, progress, receive, writes
):
    """Reject corrupt block requests and requests for another cached image."""
    task = await arm()
    offer()
    before = len(writes)
    receive(line(2, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(writes) == before
    assert 100 not in progress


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
async def test_bad_initial_config(payload, arm, receive, writes):
    """Reject malformed and wrong-type initial announcements without an offer."""
    task = await arm()
    receive(line(0, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert writes == [REBOOT]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", range(4))
async def test_wrong_running_image(
    field, arm, offer, progress, receive, transfer, writes
):
    """A version rollback or changed type, count or CRC fails after full serving."""
    task = await arm()
    offer()
    transfer()
    values = list(FINAL_CONFIG.image_words)
    values[field] ^= 1
    before = len(writes)
    receive(line(0, words(*values, 3)))
    receive(line(17, "2.3.2", kind=0))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(writes) == before
    assert 100 not in progress


@pytest.mark.asyncio
async def test_active_target_defers_discovery_requests(
    arm, gateway, offer, receive, writes
):
    """Avoid provoking a bootloader config restart while discovery is incomplete."""
    task = await arm()
    offer()
    before = len(writes)
    receive(line(11, "starting application", kind=3))
    receive(line(22, "1", kind=3))
    receive(line(1, "state", kind=1, child=19))
    assert len(writes) == before
    assert not gateway.is_sensor(31)
    assert len(writes) == before
    gateway.is_sensor(32)
    assert writes[-1] == b"32;255;3;0;19;\n"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gateway.is_sensor(31)
    assert writes[-1] == b"31;255;3;0;19;\n"


@pytest.mark.asyncio
async def test_missing_config_requests_one_presentation_per_phase(
    arm, gateway, offer, receive, transfer, writes
):
    """Recover lost USB announcements without extending deadlines or replaying."""
    task = await arm()
    session = gateway.tasks.ota.session
    activity, deadline = session.last_activity, session.deadline
    receive(line(11, "another node", node=32, kind=3))
    assert b"31;255;3;0;19;\n" not in writes
    receive(line(11, "running app", kind=3))
    receive(line(12, "v8", kind=3))
    assert writes.count(b"31;255;3;0;19;\n") == 1
    assert (session.last_activity, session.deadline) == (activity, deadline)
    offer()
    receive(line(11, "delayed app", kind=3))
    assert writes.count(b"31;255;3;0;19;\n") == 1
    transfer()
    confirmation_deadline = session.confirmation_deadline
    receive(line(11, "booted app", kind=3))
    receive(line(12, "v9", kind=3))
    assert writes.count(b"31;255;3;0;19;\n") == 2
    assert session.confirmation_deadline == confirmation_deadline
    assert not task.done()
    receive(line(0, FINAL_CONFIG.payload))
    assert not task.done()
    receive(line(11, "confirmed app", kind=3))
    assert await task == FINAL_CONFIG
    assert writes.count(REBOOT) == 1


@pytest.mark.asyncio
async def test_initial_handshake_retransmission(
    arm, gateway, offer, progress, receive, transfer, writes
):
    """Identical pre-block handshakes reuse the offer with unchanged deadlines."""
    task = await arm()
    offer()
    session = gateway.tasks.ota.session
    deadline, activity = session.deadline, session.last_activity
    first_offer = writes[-1]
    offer()
    assert writes[-1] == first_offer
    assert (session.deadline, session.last_activity) == (deadline, activity)
    assert progress == [0]
    transfer()
    receive(line(0, FINAL_CONFIG.payload))
    receive(line(17, "2.3.2", kind=0))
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
    payload, started, arm, offer, receive, writes
):
    """Changed initial config or stale config after first block cannot restart."""
    task = await arm()
    offer()
    if started:
        receive(line(2, words(42, 9, 0)))
    before = len(writes)
    receive(line(0, payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert len(writes) == before


@pytest.mark.asyncio
async def test_config_before_all_blocks(arm, offer, progress, receive):
    """Matching config cannot bypass coverage of all blocks."""
    task = await arm()
    offer()
    receive(line(2, words(42, 9, 0)))
    receive(line(0, FINAL_CONFIG.payload))
    with pytest.raises(FirmwareUpdateError):
        await task
    assert 100 not in progress


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("config", "transfer", "proof"))
async def test_timeouts(phase, arm, offer, progress, receive, transfer, writes):
    """Initial config, block inactivity and missing app proof are bounded."""
    task = await arm(timeout=0.02, confirmation_timeout=0.02)
    if phase != "config":
        offer()
    if phase == "proof":
        transfer()
        receive(line(0, FINAL_CONFIG.payload))
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert 100 not in progress
    assert writes.count(REBOOT) == 1
    before = len(writes)
    receive(line(2, words(42, 9, 0)))
    assert len(writes) == before


@pytest.mark.asyncio
async def test_duplicates_cannot_extend_whole_deadline(arm, offer, progress, receive):
    """Bound incomplete transfers despite repeated valid requests."""
    task = await arm(timeout=0.01)
    offer()
    while not task.done():
        receive(line(2, words(42, 9, 0)))
        await asyncio.sleep(0.001)
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert progress[-1] < 99


@pytest.mark.asyncio
async def test_cancel_busy_and_no_replay(arm, gateway, offer, receive, writes):
    """Clear cancellation without creating legacy resume or reboot jobs."""
    task = await arm()
    with pytest.raises(FirmwareUpdateBusy):
        await gateway.install_firmware(32, IMAGE)
    with pytest.raises(FirmwareUpdateBusy):
        await gateway.update_fw(31, 42, 9)
    offer()
    receive(line(2, words(42, 9, 0)))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    before = len(writes)
    receive(line(2, words(42, 9, 0)))
    receive(line(0, CURRENT_CONFIG.payload))
    assert len(writes) == before + 1
    assert writes[-1] == line(1, words(*CURRENT_CONFIG.image_words).lower()).encode()
    writes.clear()
    await arm()


@pytest.mark.asyncio
async def test_reboot_window_disconnects(
    arm, connection, gateway, offer, receive, transfer, writes
):
    """Preserve the bounded session across both expected USB resets."""
    task = await arm()
    gateway.tasks.transport.protocol.connection_lost(None)
    # Unrelated outgoing traffic is dropped during expected re-enumeration.
    gateway.send("32;255;3;0;18;\n")
    await asyncio.sleep(0)
    # Clean connection loss also reconnects during the expected reboot.
    assert gateway.tasks.transport.protocol.transport is connection
    offer()
    transfer()
    gateway.tasks.transport.protocol.connection_lost(OSError("USB re-enumeration"))
    gateway.send("32;255;3;0;18;\n")
    await asyncio.sleep(0)
    receive(line(0, FINAL_CONFIG.payload))
    receive(line(17, "2.3.2", kind=0))
    assert await task == FINAL_CONFIG
    assert writes.count(REBOOT) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("config", "transfer", "confirm"))
async def test_midtransfer_disconnect_and_stop(
    phase, arm, gateway, offer, receive, transfer, writes
):
    """Transfer disconnect and explicit stop remain terminal in every phase."""
    task = await arm()
    if phase != "config":
        offer()
    if phase == "confirm":
        transfer()
    if phase == "transfer":
        gateway.tasks.transport.protocol.connection_lost(None)
    else:
        await gateway.stop()
    with pytest.raises(FirmwareUpdateError):
        await task
    gateway.tasks.transport = AsyncTransport(
        gateway,
        gateway.tasks.transport._connect,  # pylint: disable=protected-access
    )
    await gateway.start()
    before = len(writes)
    receive(line(2, words(42, 9, 0)))
    assert len(writes) == before


@pytest.mark.asyncio
async def test_install_without_connected_transport(gateway, receive, writes):
    """Reject a reboot that cannot be written; reconnect must not replay it."""
    gateway.tasks.transport.protocol.transport = None
    with pytest.raises(FirmwareUpdateError):
        await gateway.install_firmware(31, IMAGE)
    assert not writes
    await gateway.tasks.transport.connect()
    receive(line(0, CURRENT_CONFIG.payload))
    assert writes == [line(1, words(*CURRENT_CONFIG.image_words).lower()).encode()]


@pytest.mark.asyncio
async def test_send_error_clears_session(connection, gateway):
    """A failed initial write cannot turn into a later replayed install."""
    connection.write.side_effect = OSError("transport write failed")
    with pytest.raises(FirmwareUpdateError):
        await gateway.install_firmware(31, IMAGE)
    assert not gateway.tasks.ota.requested


@pytest.mark.asyncio
async def test_invalid_arguments_and_legacy_conflict(gateway, writes):
    """Reject invalid inputs before reboot and isolate queued legacy updates."""
    for node in (0, 255, -1, True, "31"):
        with pytest.raises(ValueError):
            await gateway.install_firmware(node, IMAGE)
    for value in (0, -1, float("nan"), float("inf"), "1"):
        with pytest.raises(ValueError):
            await gateway.install_firmware(31, IMAGE, timeout=value)
        with pytest.raises(ValueError):
            await gateway.install_firmware(31, IMAGE, confirmation_timeout=value)
    with pytest.raises(ValueError):
        await gateway.install_firmware(31, b"bad")
    gateway.tasks.ota.requested[31] = (42, 8)
    with pytest.raises(FirmwareUpdateBusy):
        await gateway.install_firmware(31, IMAGE)
    assert not writes


@pytest.mark.asyncio
async def test_late_proof_cannot_bypass_deadline(
    arm, gateway, offer, progress, receive, transfer
):
    """Reject late application messages even before timeout handling runs."""
    task = await arm()
    offer()
    transfer()
    receive(line(0, FINAL_CONFIG.payload))
    session = gateway.tasks.ota.session
    with mock.patch.object(
        session.loop, "time", return_value=session.confirmation_deadline + 1
    ):
        receive(line(17, "2.3.2", kind=0))
    with pytest.raises(FirmwareUpdateTimeout):
        await task
    assert 100 not in progress


@pytest.mark.asyncio
async def test_legacy_import_race(gateway, writes):
    """A legacy file import reserves its operation before executor suspension."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def importing(*_args, **_kwargs):
        """Hold legacy work at the file-import suspension point."""
        entered.set()
        await release.wait()

    loop = asyncio.get_running_loop()
    with mock.patch.object(loop, "run_in_executor", side_effect=importing):
        legacy = asyncio.create_task(gateway.update_fw(31, 42, 9, fw_path="test.hex"))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with pytest.raises(FirmwareUpdateBusy):
                await gateway.install_firmware(31, IMAGE)
        finally:
            release.set()
            await legacy
    assert not writes


@pytest_asyncio.fixture
async def mqtt_gateway():
    """Connect an async MQTT gateway to mock broker callbacks."""
    publish, subscribe = mock.Mock(), mock.Mock()
    gateway = AsyncMQTTGateway(publish, subscribe, protocol_version="2.3")
    await gateway.start()
    try:
        yield gateway, publish, subscribe
    finally:
        await gateway.stop()


@pytest.mark.asyncio
async def test_mqtt_pipeline_nonretained(mqtt_gateway, start_install):
    """Subscribe before presentation and send OTA replies without retention."""
    gateway, publish, subscribe = mqtt_gateway
    receive = gateway.tasks.transport.recv
    subscribe.assert_any_call("/+/255/4/+/+", receive, 0)
    task = await start_install(gateway)
    publish.assert_called_with("/31/255/3/0/13", "", 0, False)
    receive("/31/255/4/0/0", words(42, 8, 8, 1, 3), 0, False)
    for index in range(IMAGE.blocks):
        receive("/31/255/4/0/2", words(42, 9, index), 0, False)
    receive("/31/255/4/0/0", words(*IMAGE.image_words, 3), 0, False)
    assert not task.done()
    receive("/31/255/0/0/17", "2.3.2", 0, False)
    assert (await task).image_words == IMAGE.image_words
    assert all(call.args[-1] is False for call in publish.call_args_list)


@pytest.mark.asyncio
async def test_tcp_connection_lost(start_install):
    """TCP disconnect notifies the session and preserves the public callback."""
    gateway = AsyncTCPGateway("localhost", protocol_version="2.3")
    gateway.on_conn_lost = mock.Mock()
    gateway.tasks.transport.protocol.connection_made(mock.Mock())
    try:
        task = await start_install(gateway)
        gateway.tasks.add_job(gateway.logic, line(0, words(42, 8, 8, 1, 3)))
        gateway.tasks.transport.protocol.connection_lost(None)
        with pytest.raises(FirmwareUpdateError):
            await task
        gateway.on_conn_lost.assert_called_once_with(gateway, None)
    finally:
        await gateway.stop()


def test_legacy_wrong_blocks():
    """Reject cached-image selection and invalid block data in legacy OTA."""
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
async def test_missing_config_without_presentation_command(protocol, start_install):
    """Old protocols still time out cleanly when they cannot solicit a config."""
    transport = mock.Mock()
    gateway = BaseAsyncGateway(transport, protocol_version=protocol)
    task = await start_install(gateway, timeout=0.02)
    gateway.logic(line(17, protocol, kind=0))
    gateway.logic(line(11, "running application", kind=3))
    transport.send.assert_called_once_with(REBOOT.decode())
    with pytest.raises(FirmwareUpdateTimeout):
        await task
