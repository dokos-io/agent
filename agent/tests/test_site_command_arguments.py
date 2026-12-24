from __future__ import annotations

import shlex
import unittest
from unittest.mock import MagicMock

from agent.site import Site

VALUE = "a b;c 'd' $(e) `f` | g"


class TestSiteCommandArguments(unittest.TestCase):
    """Each value must reach the command as one shell word."""

    def setUp(self):
        self.site = Site.__new__(Site)
        self.site.name = "test.local"
        self.site.database = "_test"
        self.site.bench = MagicMock()
        self.site.bench.config = {"redis_cache": "redis://localhost:13000"}
        self.site.bench.docker_execute.return_value = {"output": ""}

    def call(self, method, *args):
        # Skip the step decorator, which needs a job record
        getattr(Site, method).__wrapped__(self.site, *args)
        return [shlex.split(call.args[0]) for call in self.site.bench.docker_execute.call_args_list]

    def test_values_stay_one_argument(self):
        for method, args in (
            ("install_app", (VALUE,)),
            ("uninstall_app", (VALUE,)),
            ("update_plan", (VALUE,)),
            ("set_admin_password", (VALUE,)),
            ("create_user", (VALUE, "First", "Last")),
            ("_add_database_index", (VALUE, [VALUE])),
        ):
            with self.subTest(method=method):
                self.site.bench.docker_execute.reset_mock()
                self.assertIn(VALUE, self.call(method, *args)[0])

    def test_redis_keys_stay_one_argument(self):
        self.site.bench.docker_execute.return_value = {"output": VALUE}
        _, get, delete = self.call("reset_site_usage")
        self.assertEqual(get[-2:], ["GET", VALUE])
        self.assertEqual(delete[-2:], ["DEL", VALUE])
