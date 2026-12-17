"""Test mysensors serial gateway."""

import pytest

from mysensors.gateway_serial import AsyncSerialGateway, SerialGateway


@pytest.mark.parametrize("gateway_class", [SerialGateway, AsyncSerialGateway])
def test_gateway_keyword_arguments(gateway_class):
    """Test that a serial gateway passes its keyword arguments on."""

    def event_callback(_):
        """Handle gateway events."""

    gateway = gateway_class(
        "/dev/ttyACM0",
        baud=57600,
        timeout=2.0,
        reconnect_timeout=20.0,
        event_callback=event_callback,
        persistence=False,
        persistence_file="mysensors.pickle",
        protocol_version="2.2",
    )

    assert gateway.port == "/dev/ttyACM0"
    assert gateway.baud == 57600
    assert gateway.event_callback is event_callback
    assert gateway.protocol_version == "2.2"
    assert gateway.tasks.persistence is None
    assert gateway.tasks.transport.timeout == 2.0
    assert gateway.tasks.transport.reconnect_timeout == 20.0


@pytest.mark.parametrize("gateway_class", [SerialGateway, AsyncSerialGateway])
def test_gateway_unknown_keyword_argument(gateway_class):
    """Test that a serial gateway rejects an unknown keyword argument."""
    with pytest.raises(TypeError, match="protocol_versoin"):
        gateway_class("/dev/ttyACM0", protocol_versoin="2.2")
