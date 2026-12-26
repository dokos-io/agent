# @dokos: offsite backups are encrypted with age before upload, and decrypted after download
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import MagicMock, PropertyMock, patch

from agent.backup_encryption import (
    DEFAULT_IDENTITY_FILE,
    decrypt_file,
    encrypt_file,
    get_age_recipients,
    get_identity_file,
    prepare_download,
)
from agent.bench import Bench
from agent.exceptions import AgentException
from agent.site import Site
from agent.snapshot_recovery import SnapshotRecovery

OPS_KEY = "age1" + "q" * 58
ESCROW_KEY = "age1" + "p" * 58
BUCKET = "backups"

# Stands in for the age binary: "encrypts" by prefixing a header and reversing the bytes,
# and logs its argv so a test can check the recipients it got.
FAKE_AGE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import os, sys
    args = sys.argv[1:]
    with open(os.environ["FAKE_AGE_LOG"], "a") as log:
        log.write(" ".join(args) + "\\n")
    if os.environ.get("FAKE_AGE_FAIL"):
        sys.stderr.write("age: error: simulated failure\\n")
        sys.exit(1)
    output, source = args[args.index("--output") + 1], args[-1]
    data = open(source, "rb").read()
    header = b"age-encryption.org/v1\\n"
    if "--decrypt" in args:
        if not data.startswith(header):
            sys.exit("age: error: not an age file")
        data = data[len(header):][::-1]
    else:
        data = header + data[::-1]
    open(output, "wb").write(data)
    """
)


class FakeAgeTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        bin_directory = os.path.join(self.directory, "bin")
        os.mkdir(bin_directory)
        age = os.path.join(bin_directory, "age")
        with open(age, "w") as f:
            f.write(FAKE_AGE)
        os.chmod(age, os.stat(age).st_mode | stat.S_IEXEC)
        self.age_log = os.path.join(self.directory, "age.log")
        environment = {
            "PATH": bin_directory + os.pathsep + os.environ["PATH"],
            "FAKE_AGE_LOG": self.age_log,
        }
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.directory)

    def write(self, name, content=b"plain backup content"):
        path = os.path.join(self.directory, name)
        with open(path, "wb") as f:
            f.write(content)
        return path


class TestAgeRecipients(unittest.TestCase):
    def test_no_offsite_or_no_recipients_means_no_encryption(self):
        self.assertEqual(get_age_recipients(None), [])
        self.assertEqual(get_age_recipients({"bucket": BUCKET}), [])
        self.assertEqual(get_age_recipients({"age_recipients": []}), [])

    def test_recipients_come_as_a_list_or_as_lines(self):
        self.assertEqual(get_age_recipients({"age_recipients": [OPS_KEY, ESCROW_KEY]}), [OPS_KEY, ESCROW_KEY])
        self.assertEqual(
            get_age_recipients({"age_recipients": f"{OPS_KEY}\n {ESCROW_KEY}\n"}), [OPS_KEY, ESCROW_KEY]
        )

    def test_a_value_that_is_not_a_public_key_fails_without_showing_it(self):
        private_key = "AGE-SECRET-KEY-1" + "X" * 58
        with self.assertRaises(AgentException) as raised:
            get_age_recipients({"age_recipients": [OPS_KEY, private_key]})
        self.assertNotIn(private_key, str(raised.exception.data))


class TestEncryptAndDecryptFile(FakeAgeTestCase):
    def test_encrypt_writes_an_age_file_for_every_recipient(self):
        source = self.write("site-database.sql.gz")

        encrypted = encrypt_file(source, [OPS_KEY, ESCROW_KEY])

        self.assertEqual(encrypted, source + ".age")
        with open(encrypted, "rb") as f:
            self.assertTrue(f.read().startswith(b"age-encryption.org/v1\n"))
        with open(self.age_log) as f:
            argv = f.read().split()
        self.assertEqual(argv.count("--recipient"), 2)
        self.assertIn(OPS_KEY, argv)
        self.assertIn(ESCROW_KEY, argv)

    def test_encrypt_failure_raises_and_leaves_no_partial_file(self):
        source = self.write("site-database.sql.gz")

        with patch.dict(os.environ, {"FAKE_AGE_FAIL": "1"}), self.assertRaisesRegex(
            AgentException, "could not encrypt"
        ):
            encrypt_file(source, [OPS_KEY])

        self.assertFalse(os.path.exists(source + ".age"))

    def test_encrypt_without_age_binary_fails(self):
        source = self.write("site-database.sql.gz")

        with patch.dict(os.environ, {"PATH": ""}), self.assertRaisesRegex(AgentException, "age binary"):
            encrypt_file(source, [OPS_KEY])

    def test_decrypt_restores_the_plain_file_and_removes_the_age_file(self):
        source = self.write("site-database.sql.gz")
        encrypted = encrypt_file(source, [OPS_KEY])
        os.remove(source)
        identity = self.write("identity.txt", b"identity")

        plain = decrypt_file(encrypted, identity)

        self.assertEqual(plain, source)
        with open(plain, "rb") as f:
            self.assertEqual(f.read(), b"plain backup content")
        self.assertFalse(os.path.exists(encrypted))

    def test_decrypt_leaves_a_plain_file_alone(self):
        source = self.write("site-database.sql.gz")
        self.assertEqual(decrypt_file(source, None), source)

    def test_decrypt_without_identity_file_fails(self):
        encrypted = self.write("site-database.sql.gz.age")
        for identity in (None, os.path.join(self.directory, "missing.txt")):
            with self.subTest(identity=identity), self.assertRaisesRegex(
                AgentException, "backup_age_identity_file"
            ):
                decrypt_file(encrypted, identity)


class FakeS3:
    def __init__(self):
        self.objects = {}

    def upload_fileobj(self, data, bucket, key):
        self.objects[(bucket, key)] = data.read()

    def upload_file(self, path, bucket, key):
        with open(path, "rb") as data:
            self.upload_fileobj(data, bucket, key)


class TestEncryptedOffsiteUpload(FakeAgeTestCase):
    def setUp(self):
        super().setUp()
        self.s3 = FakeS3()
        patcher = patch("agent.site.get_s3_client", return_value=self.s3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.site = Site.__new__(Site)

    def offsite(self, recipients=None):
        auth = {"ACCESS_KEY": "access", "SECRET_KEY": "secret", "REGION": "us-east-1"}
        offsite = {"bucket": BUCKET, "auth": auth, "path": "site.example.com/2026-12-20"}
        if recipients is not None:
            offsite["age_recipients"] = recipients
        return offsite

    def backup_files(self):
        files = {}
        for backup_type, name in (
            ("database", "20261220_site-database.sql.gz"),
            ("site_config", "20261220_site-site_config_backup.json"),
        ):
            path = self.write(name, b'{"db_password": "secret"}')
            files[backup_type] = {"path": path, "file": name, "size": os.path.getsize(path)}
        return files

    def upload(self, backup_files, offsite, keep=False):
        return Site.upload_offsite_backup.__wrapped__(self.site, backup_files, offsite, keep)

    def bucket_objects(self):
        return {key: content for (bucket, key), content in self.s3.objects.items() if bucket == BUCKET}

    def test_only_encrypted_objects_reach_the_bucket(self):
        backup_files = self.backup_files()

        offsite_files = self.upload(backup_files, self.offsite([OPS_KEY, ESCROW_KEY]))

        objects = self.bucket_objects()
        self.assertEqual(
            sorted(objects),
            [
                "site.example.com/2026-12-20/20261220_site-database.sql.gz.age",
                "site.example.com/2026-12-20/20261220_site-site_config_backup.json.age",
            ],
        )
        for content in objects.values():
            self.assertNotIn(b"db_password", content)
        # press keys each Remote File on "file" and looks it up in the offsite map
        for backup in backup_files.values():
            self.assertTrue(backup["file"].endswith(".age"))
            self.assertEqual(backup["encryption"], "age")
            self.assertIn(backup["file"], offsite_files)
        self.assertEqual(sorted(os.listdir(self.directory)), ["age.log", "bin"])

    def test_keep_locally_keeps_the_plain_files_and_drops_the_encrypted_copies(self):
        backup_files = self.backup_files()

        self.upload(backup_files, self.offsite([OPS_KEY]), keep=True)

        for backup in backup_files.values():
            self.assertTrue(os.path.exists(backup["path"]))
            self.assertFalse(os.path.exists(backup["path"] + ".age"))

    def test_encryption_failure_uploads_nothing(self):
        backup_files = self.backup_files()

        with patch.dict(os.environ, {"FAKE_AGE_FAIL": "1"}), self.assertRaises(AgentException):
            self.upload(backup_files, self.offsite([OPS_KEY]))

        self.assertEqual(self.bucket_objects(), {})

    def test_snapshot_backups_are_encrypted_too(self):
        recovery = SnapshotRecovery.__new__(SnapshotRecovery)
        backup_files = self.backup_files()

        with patch("agent.snapshot_recovery.get_s3_client", return_value=self.s3):
            offsite_files = SnapshotRecovery.upload_backup_files_to_s3.__wrapped__(
                recovery, backup_files, self.offsite([OPS_KEY])
            )

        self.assertTrue(all(key.endswith(".age") for key in self.bucket_objects()))
        self.assertTrue(all(name.endswith(".age") for name in offsite_files))
        self.assertFalse(any(name.endswith(".age") for name in os.listdir(self.directory)))

    def test_without_recipients_the_upload_is_unchanged(self):
        backup_files = self.backup_files()

        self.upload(backup_files, self.offsite())

        self.assertEqual(
            sorted(self.bucket_objects()),
            [
                "site.example.com/2026-12-20/20261220_site-database.sql.gz",
                "site.example.com/2026-12-20/20261220_site-site_config_backup.json",
            ],
        )
        self.assertFalse(os.path.exists(self.age_log))


class TestEncryptedBackupIsNotStreamed(unittest.TestCase):
    def test_age_recipients_send_the_backup_through_the_disk(self):
        site = Site.__new__(Site)
        site.backup = MagicMock(return_value={"database": {}})
        site.upload_offsite_backup = MagicMock(return_value={})
        offsite = {"bucket": BUCKET, "auth": {}, "path": "p", "age_recipients": [OPS_KEY]}

        with patch.object(Site, "backup_encryption_enabled", new_callable=PropertyMock, return_value=False):
            Site.backup_job.__wrapped__(site, with_files=False, offsite=offsite, stream=True)

        site.backup.assert_called_once_with(False)
        site.upload_offsite_backup.assert_called_once()


class TestDownloadDecryptsBackups(FakeAgeTestCase):
    def bench(self, config):
        bench = Bench.__new__(Bench)
        bench.sites_directory = self.directory
        bench.server = MagicMock(config=config, directory=self.directory)
        return bench

    def fake_download(self, url, prefix):
        name = os.path.basename(url)
        name = name[: -len(".age")] if name.endswith(".age") else name
        source = self.write("remote-" + name)
        downloaded = encrypt_file(source, [OPS_KEY]) if url.endswith(".age") else source
        target = os.path.join(prefix, os.path.basename(downloaded))
        shutil.move(downloaded, target)
        if os.path.exists(source):
            os.remove(source)
        return target

    def test_encrypted_files_are_decrypted_before_restore(self):
        identity = self.write("identity.txt", b"identity")
        bench = self.bench({"backup_age_identity_file": identity})

        with patch("agent.bench.download_file", side_effect=self.fake_download):
            files = Bench.download_files.__wrapped__(
                bench, "site", "https://s3/x-database.sql.gz.age", "https://s3/x-files.tar", None
            )

        self.assertTrue(files["database"].endswith("database.sql.gz"))
        with open(files["database"], "rb") as f:
            self.assertEqual(f.read(), b"plain backup content")
        self.assertTrue(files["public"].endswith("files.tar"))
        self.assertEqual(files["private"], "")

    def test_encrypted_backup_without_identity_fails(self):
        bench = self.bench({})

        with patch("agent.bench.download_file", side_effect=self.fake_download), self.assertRaisesRegex(
            AgentException, "backup_age_identity_file"
        ):
            Bench.download_files.__wrapped__(bench, "site", "https://s3/x-database.sql.gz.age", None, None)

        self.assertEqual(os.listdir(os.path.join(self.directory, "downloads")), [])

    def test_the_default_identity_file_is_used_when_the_config_has_none(self):
        os.makedirs(os.path.join(self.directory, "secrets"))
        self.write(DEFAULT_IDENTITY_FILE, b"identity")
        bench = self.bench({})

        with patch("agent.bench.download_file", side_effect=self.fake_download):
            files = Bench.download_files.__wrapped__(
                bench, "site", "https://s3/x-database.sql.gz.age", None, None
            )

        self.assertTrue(files["database"].endswith("database.sql.gz"))

    def test_the_config_value_wins_over_the_default_identity_file(self):
        server = MagicMock(config={"backup_age_identity_file": "/etc/age/ops.txt"}, directory="/agent")
        self.assertEqual(get_identity_file(server), "/etc/age/ops.txt")
        server.config = {}
        self.assertEqual(get_identity_file(server), "/agent/secrets/backup-age-identity")

    def test_a_failed_decrypt_removes_the_files_already_decrypted(self):
        identity = self.write("identity.txt", b"identity")
        bench = self.bench({"backup_age_identity_file": identity})
        real_decrypt = decrypt_file

        def decrypt_then_fail(path, identity_file):
            if "files.tar" in path:
                raise AgentException({"traceback": "simulated failure"})
            return real_decrypt(path, identity_file)

        with patch("agent.bench.download_file", side_effect=self.fake_download), patch(
            "agent.bench.decrypt_file", side_effect=decrypt_then_fail
        ), self.assertRaises(AgentException):
            Bench.download_files.__wrapped__(
                bench, "site", "https://s3/x-database.sql.gz.age", "https://s3/x-files.tar.age", None
            )

        self.assertEqual(os.listdir(os.path.join(self.directory, "downloads")), [])


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "the age binaries are not installed")
class TestRealAgeRoundTrip(unittest.TestCase):
    def test_a_file_encrypted_to_two_recipients_opens_with_either_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            identities = []
            recipients = []
            for name in ("ops", "escrow"):
                identity = os.path.join(directory, f"{name}.txt")
                subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
                recipients.append(
                    subprocess.run(
                        ["age-keygen", "-y", identity], check=True, capture_output=True, text=True
                    ).stdout.strip()
                )
                identities.append(identity)
            source = os.path.join(directory, "site-database.sql.gz")
            with open(source, "wb") as f:
                f.write(b"plain backup content")

            encrypted = encrypt_file(source, recipients)
            os.remove(source)
            for identity in identities:
                shutil.copy(encrypted, encrypted + ".copy")
                plain = decrypt_file(encrypted, identity)
                with open(plain, "rb") as f:
                    self.assertEqual(f.read(), b"plain backup content")
                os.remove(plain)
                shutil.move(encrypted + ".copy", encrypted)


class TestEncryptedConfigBackup(FakeAgeTestCase):
    def bench(self, config):
        bench = Bench.__new__(Bench)
        bench.sites_directory = self.directory
        bench.server = MagicMock(config=config, directory=self.directory)
        return bench

    def fake_config_download(self, url, prefix):
        source = os.path.join(prefix, "config.json")
        with open(source, "w") as f:
            json.dump({"db_name": "_abc", "db_user": "_abc", "encryption_key": "k", "maintenance_mode": 1}, f)
        encrypted = encrypt_file(source, [OPS_KEY])
        os.remove(source)
        return encrypted

    def test_the_config_is_decrypted_and_cleaned_like_press_does(self):
        identity = self.write("identity.txt", b"identity")
        bench = self.bench({"backup_age_identity_file": identity})

        with patch("agent.bench.download_file", side_effect=self.fake_config_download):
            config = bench.load_backup_config("https://s3/x-site_config_backup.json.age", ["db_name"])

        self.assertEqual(config, {"encryption_key": "k", "maintenance_mode": 0})
        self.assertEqual(os.listdir(os.path.join(self.directory, "downloads")), [])

    def test_no_link_means_no_config(self):
        self.assertIsNone(self.bench({}).load_backup_config(None))

    def test_a_config_that_cannot_be_decrypted_leaves_nothing_on_disk(self):
        bench = self.bench({})

        with patch(
            "agent.bench.download_file", side_effect=self.fake_config_download
        ), self.assertRaisesRegex(AgentException, "backup_age_identity_file"):
            bench.load_backup_config("https://s3/x-site_config_backup.json.age")

        self.assertEqual(os.listdir(os.path.join(self.directory, "downloads")), [])

    def test_restore_applies_the_decrypted_config_over_the_one_press_sent(self):
        site = Site.__new__(Site)
        site.name = "site.example.com"
        site.bench = MagicMock()
        site.bench.load_backup_config.return_value = {"encryption_key": "k", "maintenance_mode": 0}
        site.bench.download_files.side_effect = RuntimeError("stop after the config")
        site.update_config = MagicMock()

        with self.assertRaisesRegex(RuntimeError, "stop after the config"):
            Site.restore_job.__wrapped__(
                site,
                [],
                "root",
                "admin",
                "db-url",
                None,
                None,
                {"host_name": "x"},
                False,
                "https://s3/config.json.age",
                ["db_name"],
            )

        site.bench.load_backup_config.assert_called_once_with("https://s3/config.json.age", ["db_name"])


class TestPrepareBackupDownload(FakeAgeTestCase):
    def setUp(self):
        super().setUp()
        self.s3 = FakeS3()
        patcher = patch("agent.offsite.get_s3_client", return_value=self.s3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.identity = self.write("identity.txt", b"identity")
        self.work = os.path.join(self.directory, "downloads")
        os.mkdir(self.work)
        self.destination = {"bucket": "downloads", "auth": {"ACCESS_KEY": "a", "SECRET_KEY": "s"}}

    def fake_download(self, url, prefix):
        if "broken" in url:
            raise OSError("download failed")
        source = self.write("remote", b"plain backup content")
        encrypted = encrypt_file(source, [OPS_KEY])
        os.remove(source)
        target = os.path.join(prefix, os.path.basename(url))
        shutil.move(encrypted, target)
        return target

    def prepare(self, files):
        with patch("agent.utils.download_file", side_effect=self.fake_download):
            return prepare_download(files, self.destination, self.identity, self.work)

    def test_plain_copies_reach_the_download_bucket(self):
        files = [
            {"url": "https://s3/x-database.sql.gz.age", "key": "site/b1/x-database.sql.gz"},
            {"url": "https://s3/x-files.tar.age", "key": "site/b1/x-files.tar"},
        ]

        prepared = self.prepare(files)

        self.assertEqual([file["key"] for file in prepared], [file["key"] for file in files])
        self.assertEqual(prepared[0]["size"], len(b"plain backup content"))
        self.assertEqual(self.s3.objects[("downloads", "site/b1/x-files.tar")], b"plain backup content")

    def test_no_decrypted_file_stays_on_the_server(self):
        self.prepare([{"url": "https://s3/x-database.sql.gz.age", "key": "k"}])
        self.assertEqual(os.listdir(self.work), [])

    def test_a_failure_removes_the_files_already_decrypted(self):
        files = [
            {"url": "https://s3/x-database.sql.gz.age", "key": "k1"},
            {"url": "https://s3/broken-files.tar.age", "key": "k2"},
        ]
        with self.assertRaises(OSError):
            self.prepare(files)
        self.assertEqual(os.listdir(self.work), [])

    def test_the_site_step_uses_the_server_identity_and_the_bench_downloads(self):
        site = Site.__new__(Site)
        site.bench = MagicMock(sites_directory=self.directory)
        site.bench.server = MagicMock(config={"backup_age_identity_file": self.identity})
        with patch("agent.site.prepare_download", return_value=[{"key": "k", "size": 1}]) as prepare:
            result = Site.prepare_backup_download.__wrapped__(
                site, [{"url": "u", "key": "k"}], self.destination
            )

        self.assertEqual(result, {"files": [{"key": "k", "size": 1}]})
        prepare.assert_called_once_with(
            [{"url": "u", "key": "k"}], self.destination, self.identity, self.work
        )
