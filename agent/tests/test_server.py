from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from agent.base import AgentException
from agent.server import Server


class TestServerNginxAccess(unittest.TestCase):
    """The IP access list only means something with the proxy IP beside it."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.nginx_directory = os.path.join(self.directory, "nginx")
        os.makedirs(self.nginx_directory)

        with open(os.path.join(self.directory, "config.json"), "w") as f:
            json.dump(
                {
                    "name": "u326-mumbai.frappe.cloud",
                    "benches_directory": os.path.join(self.directory, "benches"),
                    "nginx_directory": self.nginx_directory,
                },
                f,
            )

        self.server = Server(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def update_config_ip(self, ip_accept, ip_drop, proxy_ip):
        """Call past the @step decorator, which needs a job record."""
        with patch.object(Server, "update_config_ip", new=Server.update_config_ip.__wrapped__):
            self.server.update_config_ip(ip_accept, ip_drop, proxy_ip)

    def rendered_nginx_config(self):
        self.server._generate_nginx_config()
        with open(os.path.join(self.nginx_directory, "nginx.conf")) as f:
            return f.read()

    def test_update_config_ip_stores_the_proxy_ip_with_the_access_lists(self):
        self.update_config_ip(["183.82.5.84/32"], ["0.0.0.0/0"], "10.3.1.0/24")

        config = self.server.config
        self.assertEqual(config["ip_accept"], ["183.82.5.84/32"])
        self.assertEqual(config["ip_drop"], ["0.0.0.0/0"])
        self.assertEqual(config["proxy_ip"], "10.3.1.0/24")

    def test_update_config_ip_keeps_the_stored_proxy_ip_when_none_is_sent(self):
        """An older Press sends no proxy IP, and dropping it would disarm the rules."""
        self.update_config_ip([], [], "10.3.1.0/24")
        self.update_config_ip(["183.82.5.84/32"], ["0.0.0.0/0"], None)

        self.assertEqual(self.server.config["proxy_ip"], "10.3.1.0/24")

    def test_nginx_reads_the_visitor_ip_off_the_header_when_the_proxy_ip_is_stored(self):
        self.update_config_ip(["183.82.5.84/32"], ["0.0.0.0/0"], "10.3.1.0/24")

        config = self.rendered_nginx_config()

        self.assertIn("real_ip_header X-Real-IP;", config)
        self.assertIn("set_real_ip_from 10.3.1.0/24;", config)
        self.assertIn("allow 183.82.5.84/32;", config)
        self.assertIn("deny 0.0.0.0/0;", config)

    def test_nginx_matches_the_proxy_instead_of_the_visitor_without_a_proxy_ip(self):
        """The state that let every visitor past the deny rules on u326-mumbai."""
        self.update_config_ip(["183.82.5.84/32"], ["0.0.0.0/0"], None)

        config = self.rendered_nginx_config()

        self.assertNotIn("real_ip_header", config)
        self.assertNotIn("set_real_ip_from", config)

    def test_update_config_ip_rejects_a_source_nginx_cannot_parse(self):
        for source in ["1.2.3.4; }", "", "not-an-ip", 3232235777, None]:
            with self.subTest(source=source), self.assertRaises(AgentException):
                self.update_config_ip([source], [], "10.3.1.0/24")

    def test_update_config_ip_rejects_a_proxy_ip_nginx_cannot_parse(self):
        with self.assertRaises(AgentException):
            self.update_config_ip([], [], "10.3.1.0/24; deny all")

    def test_a_rejected_source_leaves_the_stored_config_untouched(self):
        """A persisted bad value would break every later reload, not just this one."""
        self.update_config_ip(["183.82.5.84/32"], ["0.0.0.0/0"], "10.3.1.0/24")

        with self.assertRaises(AgentException):
            self.update_config_ip(["garbage"], [], "10.3.26.0/24")

        config = self.server.config
        self.assertEqual(config["ip_accept"], ["183.82.5.84/32"])
        self.assertEqual(config["proxy_ip"], "10.3.1.0/24")


class TestDockerLogin(unittest.TestCase):
    def test_registry_password_goes_through_stdin_not_the_command(self):
        server = Server.__new__(Server)
        registry = {"url": "registry.test", "username": "bot", "password": "fake-registry-password"}

        with patch.object(Server, "execute") as execute:
            server.docker_login(registry)

        command = execute.call_args.args[0]
        self.assertEqual(command, "docker login -u bot --password-stdin registry.test")
        self.assertEqual(execute.call_args.kwargs["input"], "fake-registry-password")


class TestReclaimableSize(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.benches_directory = os.path.join(self.directory, "benches")
        os.makedirs(self.benches_directory)
        with open(os.path.join(self.directory, "config.json"), "w") as f:
            json.dump(
                {
                    "name": "f1-mumbai.frappe.cloud",
                    "benches_directory": self.benches_directory,
                    "nginx_directory": os.path.join(self.directory, "nginx"),
                },
                f,
            )
        self.server = Server(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    @patch.object(Server, "unused_image_size", return_value=[])
    def test_a_server_without_archived_benches_has_nothing_archived(self, _):
        # Server Cleanup failed with "could not convert string to float" from the du error
        self.assertFalse(os.path.exists(self.server.archived_directory))

        self.assertEqual(self.server.get_reclaimable_size()["archived"], "0.0GB")

    @patch.object(Server, "unused_image_size", return_value=[])
    def test_counts_the_archived_benches(self, _):
        bench = os.path.join(self.server.archived_directory, "bench-0001")
        os.makedirs(bench)
        with open(os.path.join(bench, "file"), "wb") as f:
            f.write(b"0" * (1024**3 // 50))

        self.assertNotEqual(self.server.get_reclaimable_size()["archived"], "0.0GB")


class TestDockerCleanup(unittest.TestCase):
    """The cleanup must never take from a bench its container, or a name of its image."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        self.benches_directory = os.path.join(self.directory, "benches")
        os.makedirs(self.benches_directory)
        with open(os.path.join(self.directory, "config.json"), "w") as f:
            json.dump(
                {
                    "name": "f1.example.com",
                    "benches_directory": self.benches_directory,
                    "nginx_directory": self.directory,
                },
                f,
            )
        self.server = Server(self.directory)
        self.commands = []
        self.failing = set()
        self.stopped = []
        self.containers = {"c1": "sha256:used"}
        self.images = []

    def add_bench(self, name, config):
        os.makedirs(os.path.join(self.benches_directory, name))
        with open(os.path.join(self.benches_directory, name, "config.json"), "w") as f:
            f.write(config)

    def execute(self, command, *args, **kwargs):
        self.commands.append(command)
        if command in self.failing:
            raise AgentException({"output": "conflict"})
        output = []
        if command.startswith("docker ps -a "):
            output = self.stopped
        elif command.startswith("docker ps -aq"):
            output = list(self.containers)
        elif command.startswith("docker inspect"):
            output = [self.containers[c] for c in command.split("'")[2].split()]
        elif command.startswith("docker images"):
            output = self.images
        return {"output": "\n".join(output)}

    def cleanup(self):
        with patch.object(Server, "execute", side_effect=self.execute):
            return Server.remove_unused_docker_artefacts.__wrapped__(self.server)

    def removals(self):
        return [c for c in self.commands if c.startswith(("docker rm ", "docker rmi "))]

    def test_an_image_in_use_keeps_all_its_names(self):
        self.images = ["sha256:used registry/bench:abc", "sha256:used registry/bench:keep-abc"]
        self.cleanup()
        self.assertEqual(self.removals(), [])

    def test_an_unused_image_loses_all_its_names(self):
        self.images = [
            "sha256:old registry/bench:a",
            "sha256:old registry/bench:keep-a",
            "sha256:x <none>:<none>",
        ]
        self.cleanup()
        self.assertEqual(
            self.removals(),
            ["docker rmi registry/bench:a", "docker rmi registry/bench:keep-a", "docker rmi sha256:x"],
        )

    def test_an_image_named_by_a_bench_without_container_is_kept(self):
        self.containers = {}
        self.add_bench("bench-0001-000001-f1", '{"docker_image": "registry/bench:a"}')
        self.images = ["sha256:a registry/bench:a", "sha256:a registry/bench:keep-a"]
        self.cleanup()
        self.assertEqual(self.removals(), [])

    def test_only_the_stopped_containers_of_benches_are_kept(self):
        self.add_bench("custom", "{}")
        self.stopped = ["c1 bench-0001-000001-f1", "c2 custom", "c3 happy_curie"]
        self.cleanup()
        self.assertEqual(self.removals(), ["docker rm c3"])

    def test_no_image_is_removed_when_a_bench_config_cannot_be_read(self):
        self.add_bench("bench-0001-000001-f1", "{")
        self.images = ["sha256:old registry/bench:a"]
        with self.assertRaises(ValueError):
            self.cleanup()
        self.assertEqual(self.removals(), [])

    def test_an_image_that_cannot_be_removed_does_not_stop_the_cleanup(self):
        self.images = ["sha256:a registry/bench:a", "sha256:b registry/bench:b"]
        self.failing = {"docker rmi registry/bench:a"}
        result = self.cleanup()
        self.assertIn("docker rmi registry/bench:b", self.removals())
        self.assertIn("failed: docker rmi registry/bench:a", result["prune"])

    def test_docker_never_prunes_images_by_itself(self):
        self.cleanup()
        self.assertFalse([c for c in self.commands if "system prune" in c or "image prune" in c])
