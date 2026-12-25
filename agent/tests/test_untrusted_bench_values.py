from __future__ import annotations

import json
import os
import shlex
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from agent.bench import Bench, _get_domains
from agent.builder import PatchImageBuilder
from agent.site import Site

VALUE = "a b;c 'd' $(e) `f` | g"
CONFIG = {"db_name": "_0123456789abcdef", "db_password": "secret"}


class BenchTestCase(unittest.TestCase):
    """A bench folder on disk, with a mocked shell."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.bench = Bench.__new__(Bench)
        self.bench.name = "bench-0001"
        self.bench.server = MagicMock()
        self.bench.directory = os.path.join(self.root, "bench-0001")
        self.bench.sites_directory = os.path.join(self.bench.directory, "sites")
        self.bench.host = "localhost"
        self.bench.db_port = 3306
        os.makedirs(self.bench.sites_directory)

    def write_site(self, name="site.test", **config):
        folder = os.path.join(self.bench.sites_directory, name)
        os.makedirs(folder)
        with open(os.path.join(folder, "site_config.json"), "w") as f:
            json.dump({**CONFIG, **config}, f)

    def commands(self, method, *args):
        """The shell words of each command that a job step runs in the container."""
        with patch.object(Bench, "docker_execute", return_value={"output": VALUE, "returncode": 1}) as run:
            function = getattr(Bench, method)
            getattr(function, "__wrapped__", function)(self.bench, *args)
        return [shlex.split(call.args[0]) for call in run.call_args_list]


class TestSiteConfigValues(BenchTestCase):
    def test_a_normal_site_is_read(self):
        self.write_site()
        self.write_site("other.test", db_user="user_1", db_host="10.0.0.2", db_port="3307")
        self.assertEqual(set(self.bench._sites()), {"site.test", "other.test"})

    def test_a_site_with_a_forged_database_value_is_refused(self):
        for key in ("db_name", "db_user", "db_host", "db_port"):
            for value in (VALUE, "x\nDROP DATABASE y", "x.* TO y", "", "-x"):
                with self.subTest(key=key, value=value):
                    name = f"{key}-{abs(hash(value))}.test".replace("_", "-")
                    config = {"db_user": "user_1", key: value}
                    self.write_site(name, **config)
                    if key == "db_user" and not value:
                        continue  # an empty user falls back to db_name
                    with self.assertRaises(ValueError):
                        Site(name, self.bench)
                    self.assertNotIn(name, self.bench._sites())

    def test_a_folder_name_with_shell_characters_is_refused(self):
        self.write_site("a;b $(c)")
        self.assertEqual(self.bench._sites(), {})

    def test_unsafe_domains_do_not_reach_the_nginx_config(self):
        self.write_site(domains=["www.site.test", "a; } server { listen 1; #", "b\nc", "", None])
        self.assertEqual(_get_domains([Site("site.test", self.bench)]), {"www.site.test": "site.test"})


class TestTableNames(BenchTestCase):
    def setUp(self):
        super().setUp()
        self.write_site()
        self.site = Site("site.test", self.bench)
        os.makedirs(self.site.backup_directory)
        self.table = "tab'; touch x; '`y`"

    def run_step(self, method, tables):
        with patch.object(Site, "execute_db_client", return_value={"output": ""}) as run, patch.object(
            Site, "tables", tables
        ):
            function = getattr(Site, method)
            getattr(function, "__wrapped__", function)(self.site)
        return [shlex.split(call.args[0]) for call in run.call_args_list]

    def test_backup_keeps_a_table_name_as_one_word(self):
        (words,) = self.run_step("tablewise_backup", [self.table])
        self.assertIn(self.table, words)
        self.assertEqual(words[-1], os.path.join(self.site.backup_directory, f"{self.table}.sql.gz"))

    def test_drop_keeps_a_table_name_as_one_identifier(self):
        with open(self.site.previous_tables_file, "w") as f:
            json.dump([], f)
        (words,) = self.run_step("drop_new_tables", [self.table])
        self.assertEqual(words[-1], "DROP TABLE `tab'; touch x; '``y```")


class TestAppPatch(BenchTestCase):
    def test_patch_is_written_in_the_bench(self):
        path = self.bench.prepare_app_patch("erpnext", "diff", "fix-1.patch")
        self.assertEqual(path, "/home/frappe/frappe-bench/sites/patches/erpnext/fix-1.patch")
        with open(os.path.join(self.bench.sites_directory, "patches", "erpnext", "fix-1.patch")) as f:
            self.assertEqual(f.read(), "diff")

    def test_unsafe_names_are_refused(self):
        for name in (VALUE, "../x.patch", "/x.patch", "..", "-x", "", "x.patch\n"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.bench.prepare_app_patch("erpnext", "diff", name)
                with self.assertRaises(ValueError):
                    self.bench.prepare_app_patch(name, "diff", "x.patch")

    def test_a_linked_patch_folder_is_refused(self):
        outside = os.path.join(self.root, "outside")
        os.mkdir(outside)
        os.symlink(outside, os.path.join(self.bench.sites_directory, "patches"))
        with self.assertRaises(ValueError):
            self.bench.prepare_app_patch("erpnext", "diff", "x.patch")
        self.assertEqual(os.listdir(outside), [])

    def test_a_linked_patch_file_is_not_followed(self):
        folder = os.path.join(self.bench.sites_directory, "patches", "erpnext")
        os.makedirs(folder)
        outside = os.path.join(self.root, "outside.txt")
        os.symlink(outside, os.path.join(folder, "x.patch"))
        with self.assertRaises(FileExistsError):
            self.bench.prepare_app_patch("erpnext", "diff", "x.patch")
        self.assertFalse(os.path.exists(outside))

    def test_git_apply_keeps_the_path_as_one_word(self):
        self.assertEqual(self.commands("git_apply", "erpnext", False, VALUE), [["git", "apply", VALUE]])


class TestBenchCommands(BenchTestCase):
    def test_values_stay_one_argument(self):
        for method, args in (
            ("run_supervisorctl_command", (VALUE, [VALUE])),
            ("rebuild", ([VALUE],)),
            ("rebuild", ([VALUE], True)),
            ("set_git_remote", ("erpnext", VALUE + "x", "inplace")),
        ):
            with self.subTest(method=method):
                words = self.commands(method, *args)[-1]
                self.assertTrue(any(word.startswith(VALUE) for word in words), words)

    def test_the_commit_of_the_container_stays_one_argument(self):
        app = {"app": "erpnext", "url": "https://example.com/x.git", "hash": "abc"}
        commands = self.commands("_pull_app_change", app)
        self.assertIn(["git", "reset", "--hard", VALUE], commands)
        self.assertIn(["git", "diff", "--name-only", VALUE, "abc"], commands)

    def test_code_server_password_stays_in_the_expression(self):
        with patch.object(Bench, "docker_execute") as run:
            Bench._start_code_server.__wrapped__(self.bench, "a'; b")
        words = shlex.split(run.call_args_list[0].args[0])
        self.assertEqual(words[:3], ["sed", "-i", "s/^password:.*/password: a'; b/"])


class TestPatchBuild(unittest.TestCase):
    def test_values_stay_one_argument(self):
        builder = PatchImageBuilder.__new__(PatchImageBuilder)
        with patch.object(PatchImageBuilder, "_docker_exec", return_value=VALUE) as run:
            builder._pull_app({"app": VALUE, "url": VALUE, "hash": VALUE})
        for call in run.call_args_list:
            words = shlex.split(call.args[0].split(" && ")[-1])
            with self.subTest(words=words):
                self.assertFalse({"$(e)", "|", "b;c"} & set(words))
