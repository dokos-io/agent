from __future__ import annotations

import os

from agent.base import PUBLISH_INTERVAL_SECONDS, Base, Throttle
from agent.builder import ImageBuilder, JobContext
from agent.job import job


# @dokos
class ContextUploadImageBuilder(ImageBuilder):
    """Build an image from a context that press made and uploaded to /builder/upload.

    Press v2025 clones and validates the apps itself. Newer press versions send build
    instructions instead, and use ImageBuilder. Remove this class when no press uses v2025.
    """

    def __init__(
        self,
        filename: str,
        image_repository: str,
        image_tag: str,
        no_cache: bool,
        no_push: bool,
        registry: dict,
        platform: str,
    ) -> None:
        # ImageBuilder.__init__ needs the build instructions that this press does not send
        Base.__init__(self)
        self._job_context = JobContext()

        self.image_repository = image_repository
        self.image_tag = image_tag
        self.registry = registry
        self.platform = platform
        self.no_cache = no_cache
        self.no_push = no_push

        self.filepath = get_uploaded_context_path(filename)
        self.publish_output = Throttle(self.publish_data, PUBLISH_INTERVAL_SECONDS)
        self.build_failed = False
        self.build_token = None
        self.secret_path = None
        self.asset_store = []
        self.output = {"build": [], "push": []}

        # _cleanup_context removes this directory; an uploaded context has none
        self.build_directory = ""

    @job("Run Remote Builder")
    def run_remote_builder(self):
        try:
            return self._build_and_push(self.filepath)
        finally:
            self._cleanup_context(self.filepath)


def get_uploaded_context_path(filename: str) -> str:
    directory = os.path.join(os.getcwd(), "build_context")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, os.path.basename(filename))
