from __future__ import annotations

import socket
import unittest
from unittest.mock import patch

from redis.exceptions import ConnectionError as RedisConnectionError

from agent.exporter import get_metrics


def get_closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestExporter(unittest.TestCase):
    def test_stopped_bench_fails_without_retry(self):
        """A retry on each stopped bench makes the scrape of the server time out."""
        with patch("redis.retry.sleep") as sleep, self.assertRaises(RedisConnectionError):
            get_metrics("bench-stopped", get_closed_port())

        sleep.assert_not_called()
