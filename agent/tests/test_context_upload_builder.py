from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from agent.builder import ImageBuilder
from agent.context_upload_builder import ContextUploadImageBuilder
from agent.web import application


# @dokos
class TestContextUploadBuilder(unittest.TestCase):
    """Press v2025 uploads a build context, then asks for a build of that file."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        # debug skips the access token check
        self.addCleanup(setattr, application, "debug", application.debug)
        application.debug = True
        self.client = application.test_client()

    def upload(self):
        return self.client.post(
            "/builder/upload/abc123",
            data={"build_context_file": (io.BytesIO(b"context"), "context.tar.gz")},
        )

    def builder(self, **kwargs):
        params = {
            "filename": "abc123.tar.gz",
            "image_repository": "registry/group",
            "image_tag": "tag",
            "no_cache": False,
            "no_push": True,
            "registry": {},
            "platform": "linux/amd64",
        }
        return ContextUploadImageBuilder(**{**params, **kwargs})

    def test_upload_saves_the_context(self):
        response = self.upload()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"filename": "abc123.tar.gz"})
        with open("build_context/abc123.tar.gz", "rb") as f:
            self.assertEqual(f.read(), b"context")

    def test_build_with_a_filename_uses_the_uploaded_context(self):
        with patch.object(ContextUploadImageBuilder, "run_remote_builder", return_value=7) as run:
            response = self.client.post("/builder/build", json={"filename": "abc123.tar.gz"})
        self.assertEqual(response.get_json(), {"job": 7})
        run.assert_called_once_with()

    def test_filename_cannot_leave_the_context_directory(self):
        path = self.builder(filename="../../etc/passwd").filepath
        self.assertEqual(path, os.path.join(os.getcwd(), "build_context", "passwd"))

    def test_docker_reads_the_context_and_reports_the_result(self):
        self.upload()
        builder = self.builder()
        for command, failed in (("cat", False), ("false", True)):
            with self.subTest(command=command), patch.object(
                builder, "_get_build_command", return_value=command
            ), patch.object(builder, "publish_data"):
                lines = list(builder._run(command, os.environ.copy(), builder.filepath))
                self.assertEqual(lines, [] if failed else ["context"])
                self.assertEqual(builder.data["build_failed"], failed)

    def test_job_builds_then_removes_the_context(self):
        self.upload()
        builder = self.builder()

        def unwrapped(method):
            return lambda *args, **kwargs: method.__wrapped__(builder, *args, **kwargs)

        with patch.object(builder, "_get_build_command", return_value="cat"), patch.object(
            builder, "publish_data"
        ), patch.object(builder, "_build_image", unwrapped(ImageBuilder._build_image)), patch.object(
            builder, "_cleanup_context", unwrapped(ImageBuilder._cleanup_context)
        ):
            data = ContextUploadImageBuilder.run_remote_builder.__wrapped__(builder)

        self.assertIs(data["build_failed"], False)
        self.assertEqual(builder.output["build"], ["context"])
        self.assertFalse(os.path.exists(builder.filepath))

    def test_job_and_step_records_are_available(self):
        builder = self.builder()
        self.assertIs(builder.job_record, builder.job_record)
        self.assertIs(builder.step_record, builder.step_record)

    def test_build_command(self):
        self.assertEqual(
            self.builder(no_cache=True)._get_build_command(),
            "docker buildx build --platform linux/amd64 -t registry/group:tag --no-cache - ",
        )
