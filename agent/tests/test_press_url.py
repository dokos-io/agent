from __future__ import annotations

import json
import unittest
from unittest.mock import PropertyMock, patch

from click.testing import CliRunner

from agent.cli import setup
from agent.server import Server


class TestPressURL(unittest.TestCase):
    """Job callbacks go to press_url, so a wrong default delays every job on a new server."""

    def setup_config(self, *options):
        runner = CliRunner()
        with runner.isolated_filesystem():
            result = runner.invoke(
                setup, ["config", "--name", "f0.example.com", "--user", "frappe", "--workers", "2", *options]
            )
            self.assertEqual(result.exit_code, 0, result.output)
            with open("config.json") as f:
                return json.load(f)

    def test_new_server_calls_back_to_dokos_cloud(self):
        self.assertEqual(self.setup_config()["press_url"], "https://cloud.dokos.io")

    def test_press_url_option_wins_over_the_default(self):
        config = self.setup_config("--press-url", "https://press.example.com")
        self.assertEqual(config["press_url"], "https://press.example.com")

    def test_config_without_press_url_uses_the_default(self):
        with patch.object(Server, "config", new_callable=PropertyMock, return_value={}):
            self.assertEqual(Server.__new__(Server).press_url, "https://cloud.dokos.io")
