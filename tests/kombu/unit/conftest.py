"""Pytest configuration for kombu unit tests."""

import pytest

from kombu import connection
from tests.kombu.mocks import MockChannel, MockTransport, NetworkMockTransport


@pytest.fixture
def mock_transport():
    """Create a MockTransport instance."""
    return MockTransport()


@pytest.fixture
def mock_channel(mock_transport):
    """Create a MockChannel instance."""
    return MockChannel(transport=mock_transport)


@pytest.fixture
def network_transports(monkeypatch):
    """Serve ``network://`` URLs, and list the transports made for them."""
    made = []

    def make(**kwargs):
        made.append(NetworkMockTransport(**kwargs))
        return made[-1]

    make.connection_errors = NetworkMockTransport.connection_errors
    make.channel_errors = NetworkMockTransport.channel_errors
    connection._get_transport_class("memory")
    monkeypatch.setitem(connection.TRANSPORT_REGISTRY, "network", make)
    return made


@pytest.fixture(autouse=True)
def _reset_transport_state():
    """Start every test with the process-wide transport state empty.

    Memory queues and declared exchanges outlive the connection that made
    them by design, so what a test leaves behind would reach the next one.
    """
    from kombu.transport.filesystem import Transport as FilesystemTransport
    from kombu.transport.memory import Transport as MemoryTransport

    yield
    MemoryTransport.reset_state()
    FilesystemTransport.reset_state()
