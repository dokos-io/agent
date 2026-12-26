from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

import agent


class TestCheckVersion(unittest.TestCase):
    def test_check_version(self):
        from agent.builder import ValidationManager

        cases = [
            # python requires-python (SimpleSpec syntax)
            ("3.11.0", ">=3.10", True),
            ("3.9.0", ">=3.10", False),
            ("3.11", ">=3.10,<3.13", True),
            ("3.13", ">=3.10,<3.13", False),
            # node engines (npm syntax)
            ("18.16.0", ">=18", True),
            ("16.20.0", ">=18", False),
            ("18.16.0", "^18.0.0", True),
            ("20.1.0", "^18.0.0", False),
            ("18.16.0", ">=18 <21", True),
            ("22.0.0", ">=18 <21", False),
            ("18.16.0", "18.x", True),
            ("20.0.0", "18.x", False),
            ("20.0.0", "20 || 22", True),
            ("21.0.0", "20 || 22", False),
            ("18.16.0", "*", True),
        ]

        for actual, expected, want in cases:
            with self.subTest(actual=actual, expected=expected):
                self.assertEqual(ValidationManager.check_version(actual, expected), want)


# @dokos
class TestDodockVersionOffset(unittest.TestCase):
    """Dodock and Dokos ERPNext report a major 11 below the Frappe/ERPNext version apps declare."""

    def check(self, dep_app, actual, expected, app="hrms"):
        from agent.builder import ValidationManager

        manager = ValidationManager.__new__(ValidationManager)
        with patch.object(ValidationManager, "_get_app_version", return_value=actual):
            manager._check_frappe_dependencies(app, {dep_app: expected})

    def test_dodock_matches_the_frappe_range(self):
        self.check("frappe", "6.0.0-dev", ">=17.0.0-dev,<18")
        self.check("frappe", "6.2.1", ">=17.0.0-dev,<18")

    def test_dokos_erpnext_matches_the_erpnext_range(self):
        self.check("erpnext", "6.0.0-dev", ">=17.0.0-dev,<18.0.0")

    def test_plain_frappe_versions_still_match(self):
        self.check("frappe", "17.0.0-dev", ">=17.0.0-dev,<18")

    def test_offset_does_not_hide_a_wrong_major(self):
        with self.assertRaises(Exception) as ctx:
            self.check("frappe", "5.0.0", ">=17.0.0-dev,<18")
        self.assertEqual(ctx.exception.args[0], "Incompatible app version found")

    def test_payments_gets_no_offset(self):
        with self.assertRaises(Exception) as ctx:
            self.check("payments", "6.0.0-dev", ">=17.0.0-dev,<18")
        self.assertEqual(ctx.exception.args[0], "Incompatible app version found")

    def test_lms_accepts_the_dokos_payments_version(self):
        self.check("payments", "3.14.5", ">=0.0.1,<1.0.0", app="lms")

    def test_other_apps_keep_their_payments_range(self):
        with self.assertRaises(Exception) as ctx:
            self.check("payments", "3.14.5", ">=0.0.1,<1.0.0")
        self.assertEqual(ctx.exception.args[0], "Incompatible app version found")


class TestCloneCache(unittest.TestCase):
    """Builds that run at the same time share the clones of the apps."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.clone_dir = os.path.join(self.directory, "clones")

        repo = os.path.join(self.directory, "repo")
        os.makedirs(repo)
        with open(os.path.join(repo, "pyproject.toml"), "w") as f:
            f.write("[project]\n")
        self.git(repo, "init", "-q")
        self.git(repo, "add", ".")
        self.git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")

        commit_hash = self.git(repo, "rev-parse", "HEAD")
        self.app = {"app": "frappe", "url": repo, "source": "src", "hash": commit_hash, "branch": "v5"}
        self.clone_path = os.path.join(self.clone_dir, "src", commit_hash[:10])

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    def get_manager(self):
        from agent.builder import ContextManager

        return ContextManager.__new__(ContextManager)

    def assert_complete_clone(self):
        self.assertTrue(os.path.exists(os.path.join(self.clone_path, "pyproject.toml")))
        self.assertFalse(os.path.exists(f"{self.clone_path}.partial"))

    def test_second_build_waits_for_the_clone_of_the_first(self):
        first, second = self.get_manager(), self.get_manager()
        fetching, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        run_git_command = first._run_git_command
        results = {}

        def slow_git_command(command, cwd):
            if command.startswith("git fetch"):
                fetching.set()
                resume.wait(5)
            return run_git_command(command, cwd)

        def clone(name, manager):
            output = manager._clone_repository(self.app, self.clone_dir)
            has_files = os.path.exists(os.path.join(self.clone_path, "pyproject.toml"))
            results[name] = (output, has_files)

        first._run_git_command = slow_git_command
        threads = [
            threading.Thread(target=clone, args=("first", first), daemon=True),
            threading.Thread(target=clone, args=("second", second), daemon=True),
        ]
        threads[0].start()
        self.assertTrue(fetching.wait(5))
        threads[1].start()
        threads[1].join(0.5)
        self.assertNotIn("second", results, "The second build used a clone that was not complete")

        resume.set()
        for thread in threads:
            thread.join(5)

        self.assertNotIn("CACHED", results["first"][0])
        self.assertEqual(results["second"], ("git clone frappe CACHED\n", True))
        self.assert_complete_clone()

    def test_failed_clone_is_not_cached(self):
        from agent.builder import CloneError

        with self.assertRaises(CloneError):
            self.get_manager()._clone_repository({**self.app, "url": "/does/not/exist"}, self.clone_dir)
        self.assertFalse(os.path.exists(self.clone_path))

        self.get_manager()._clone_repository(self.app, self.clone_dir)
        self.assert_complete_clone()

    def test_partial_clone_of_a_killed_job_is_replaced(self):
        os.makedirs(os.path.join(f"{self.clone_path}.partial", ".git"))

        output = self.get_manager()._clone_repository(self.app, self.clone_dir)

        self.assertNotIn("CACHED", output)
        self.assert_complete_clone()


class TestOptionalFrappeDependencies(unittest.TestCase):
    def validate(self, whatsapp_version: str | None):
        from agent.builder import ValidationManager

        manager = ValidationManager.__new__(ValidationManager)
        helpdesk = {"tool": {"bench": {"optional-frappe-dependencies": {"whatsapp": ">=1.7.0,<2.0.0"}}}}
        manager.pmf = {"helpdesk": {"repo_path": "", "pyproject": helpdesk, "packagejsons": []}}
        if whatsapp_version:
            whatsapp = {"project": {"version": whatsapp_version}}
            manager.pmf["whatsapp"] = {"repo_path": "", "pyproject": whatsapp, "packagejsons": []}
        manager._validate_frappe_dependencies()

    def test_optional_app_in_range_or_not_on_the_bench_passes(self):
        self.validate("1.8.0")
        self.validate(None)

    def test_optional_app_out_of_range_fails_the_build(self):
        for version in ("1.6.1", "2.0.0"):
            with self.subTest(version=version), self.assertRaises(Exception) as raised:
                self.validate(version)
            self.assertEqual(
                raised.exception.args,
                ("Incompatible app version found", "helpdesk", "whatsapp", version, ">=1.7.0,<2.0.0"),
            )


class TestBuildContext(unittest.TestCase):
    def test_build_context_includes_the_asset_store_script(self):
        from agent.builder import ContextManager

        build_config_path = os.path.join(os.path.dirname(agent.__file__), "build_configs")
        with tempfile.TemporaryDirectory() as build_directory:
            context = SimpleNamespace(build_config_path=build_config_path, build_directory=build_directory)
            ContextManager._copy_build_config_files(context)
            self.assertTrue(os.path.isfile(os.path.join(build_directory, "get_cached_app.py")))
            self.assertTrue(os.path.isfile(os.path.join(build_directory, "run_hooks.py")))


class TestStoredAssetsInBuildContext(unittest.TestCase):
    def test_stored_assets_are_downloaded_into_the_build_context(self):
        from agent.builder import ContextManager

        def download(url, path):
            with open(path, "wb") as f:
                f.write(b"partial")
            if url == "https://store/insights":
                raise requests.ConnectionError("store unreachable")

        with tempfile.TemporaryDirectory() as build_directory:
            context = SimpleNamespace(
                build_directory=build_directory,
                clone_instructions=[{"app": "frappe"}, {"app": "builder"}, {"app": "insights"}],
                asset_store=[
                    {"app": "builder", "hash": "a", "download_url": "https://store/builder"},
                    {"app": "insights", "hash": "b", "download_url": "https://store/insights"},
                ],
            )
            with patch("agent.builder.download_file", side_effect=download):
                ContextManager._add_stored_assets(context)

            stored = os.path.join(build_directory, "stored_assets")
            self.assertEqual(sorted(os.listdir(stored)), ["builder", "frappe", "insights"])
            self.assertTrue(os.path.isfile(os.path.join(stored, "builder", "assets.tar.gz")))
            # A failed download leaves nothing behind, so the build builds the assets itself
            self.assertEqual(os.listdir(os.path.join(stored, "insights")), [])


class TestAssetUploadAfterBuild(unittest.TestCase):
    def get_builder(self, asset_store: list[dict]) -> SimpleNamespace:
        return SimpleNamespace(asset_store=asset_store, data={}, _get_image_name=lambda: "repo:tag")

    def test_failed_build_uploads_nothing(self):
        from agent.builder import ImageBuilder

        builder = SimpleNamespace(
            _build_image=lambda context_tar_filepath: None,
            build_failed=True,
            data={},
            _upload_built_assets=MagicMock(),
        )
        ImageBuilder._build_and_push(builder, "context.tar.gz")
        builder._upload_built_assets.assert_not_called()

    def test_only_assets_with_an_upload_url_are_uploaded_from_the_image(self):
        from agent.builder import ImageBuilder

        builder = self.get_builder(
            [
                {"app": "builder", "hash": "a", "upload_url": "https://store/put/builder"},
                {"app": "insights", "hash": "b", "upload_url": "https://store/put/insights"},
                {"app": "crm", "hash": "c", "download_url": "https://store/get/crm"},
            ]
        )

        def upload(container, app, upload_url):
            if app == "insights":
                raise requests.ConnectionError("store unreachable")

        client = MagicMock()
        with patch("agent.builder.docker.from_env", return_value=client), patch(
            "agent.builder.upload_app_assets", side_effect=upload
        ) as upload_app_assets:
            ImageBuilder._upload_built_assets(builder)

        client.containers.create.assert_called_once_with("repo:tag", command="true")
        self.assertEqual([c.args[1] for c in upload_app_assets.call_args_list], ["builder", "insights"])
        self.assertEqual(builder.data["asset_store"]["builder"], "Uploaded")
        self.assertTrue(builder.data["asset_store"]["insights"].startswith("Failed"))
        client.containers.create.return_value.remove.assert_called_once_with(force=True)


def import_get_cached_app():
    """Import the build script without bench installed or build arguments."""
    bench_cli = ModuleType("bench.cli")
    bench_cli.change_working_directory = lambda: None
    stubs = {"bench": ModuleType("bench"), "bench.cli": bench_cli}
    argv = ["get_cached_app.py", "builder", "hash"]
    with patch.dict(sys.modules, stubs), patch.object(sys, "argv", argv):
        return importlib.import_module("agent.build_configs.get_cached_app")


class TestGetCachedApp(unittest.TestCase):
    def setUp(self):
        self.script = import_get_cached_app()
        self.bench = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.bench)
        # extract_assets changes into the bench, which is deleted after the test
        self.addCleanup(os.chdir, os.getcwd())
        os.makedirs(os.path.join(self.bench, "sites", "assets"))
        self.app_node_modules = os.path.join(self.bench, "apps", "builder", "node_modules")
        os.makedirs(os.path.join(self.app_node_modules, "vue"))
        self.public = os.path.join(self.bench, "apps", "builder", "builder", "public")
        self.write(os.path.join(self.public, "frontend", "index.html"), "old")
        self.assets = os.path.join(self.bench, "sites", "assets", "builder")
        os.symlink(self.public, self.assets)

    def write(self, path: str, content: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def make_tarball(self, files: dict[str, str]) -> str:
        source = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, source)
        tarball = os.path.join(source, "assets.tar.gz")
        with tarfile.open(tarball, "w:gz") as tar:
            for name, content in files.items():
                path = os.path.join(source, "files", name.replace("/", "_"))
                self.write(path, content)
                tar.add(path, arcname=name)
        return tarball

    def extract(self, tarball: str):
        with patch.object(self.script, "change_working_directory", lambda: os.chdir(self.bench)):
            self.script.extract_assets("builder", tarball)

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "needs tarfile extraction filters")
    def test_stored_assets_replace_the_app_public_folder(self):
        # The build packs changed files relative to apps/<app>
        self.extract(self.make_tarball({"builder/public/frontend/index.html": "stored"}))

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "stored")
        self.assertEqual(os.readlink(self.assets), self.public)
        self.assertEqual(os.readlink(os.path.join(self.public, "node_modules")), self.app_node_modules)

    def test_truncated_stored_assets_are_refused(self):
        tarball = self.make_tarball({"builder/frontend/index.html": "stored" * 10000})
        with open(tarball, "r+b") as f:
            f.truncate(os.path.getsize(tarball) // 2)

        with self.assertRaises(self.script.UNUSABLE_ARCHIVE_ERRORS):
            self.extract(tarball)

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "old")

    def test_stored_assets_that_write_outside_their_folder_are_refused(self):
        tarball = self.make_tarball(
            {"builder/frontend/index.html": "stored", "../../apps/builder/hooks.py": "x"}
        )

        with self.assertRaises(self.script.UNUSABLE_ARCHIVE_ERRORS):
            self.extract(tarball)

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "old")
        self.assertFalse(os.path.exists(os.path.join(self.bench, "apps", "builder", "hooks.py")))


class TestParseAdditionalPackages(unittest.TestCase):
    def test_reads_legacy_and_tool_frappe_cloud_keys(self):
        from agent.builder import ContextManager

        pyproject = """
[tool.frappe-cloud]
apt-dependencies = ["poppler-utils", "libmagic1"]

[deploy.dependencies.apt]
packages = ["libmagic1", " ffmpeg "]
"""
        with tempfile.TemporaryDirectory() as build_directory:
            app_path = os.path.join(build_directory, "apps", "my_app")
            os.makedirs(app_path)
            with open(os.path.join(app_path, "pyproject.toml"), "w") as f:
                f.write(pyproject)

            context = SimpleNamespace(
                build_directory=build_directory,
                clone_instructions=[{"app": "my_app"}],
            )
            packages = ContextManager._parse_additional_packages(context)

        self.assertEqual(packages, ["libmagic1", "ffmpeg", "poppler-utils"])
