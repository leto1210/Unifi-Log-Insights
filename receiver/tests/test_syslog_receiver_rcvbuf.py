"""The receiver must ask for a burst-sized UDP buffer and say when it is capped."""

import logging
import socket
from unittest.mock import MagicMock

import pytest

from service import syslog_receiver as receiver_module

WANTED = receiver_module.UDP_RCVBUF_BYTES


@pytest.mark.parametrize('platform, actual, warns', [
    ('linux', 425984, True),       # default net.core.rmem_max (212992), doubled
    ('linux', WANTED, True),       # rmem_max at half the request, doubled
    ('linux', WANTED * 2, False),  # full request granted, doubled
    ('darwin', WANTED, False),     # other platforms report the plain size
])
def test_warns_only_when_kernel_caps_buffer(monkeypatch, caplog, platform, actual, warns):
    """A capped buffer logs a warning naming the host setting; a full one does not."""
    monkeypatch.setattr(receiver_module, 'get_config', lambda db, key, default=None: default)
    monkeypatch.setattr(receiver_module.sys, 'platform', platform)
    receiver = receiver_module.SyslogReceiver(MagicMock(), MagicMock())
    receiver.sock = MagicMock()
    receiver.sock.getsockopt.return_value = actual

    with caplog.at_level(logging.INFO, logger='receiver'):
        receiver._size_receive_buffer()

    receiver.sock.setsockopt.assert_called_once_with(
        socket.SOL_SOCKET, socket.SO_RCVBUF, WANTED)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert bool(warnings) is warns
    assert all('net.core.rmem_max' in w for w in warnings)
