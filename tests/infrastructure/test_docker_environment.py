import hashlib
import json

from django.test import SimpleTestCase

from app.infrastructure.sandbox.docker_environment import DockerEnvironment
from tests.support import TmpPathMixin

CONTEXT_HOST = "unix:///home/dev/.example/run/docker.sock"


class DockerEnvironmentTests(TmpPathMixin, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.config_dir = self.tmp_path / "docker"
        self.missing_socket = self.tmp_path / "no-such.sock"

    def _write_context(self, name, host=CONTEXT_HOST, current=True):
        meta_dir = self.config_dir / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest()
        meta_dir.mkdir(parents=True)
        (meta_dir / "meta.json").write_text(
            json.dumps({"Name": name, "Endpoints": {"docker": {"Host": host}}})
        )
        if current:
            (self.config_dir / "config.json").write_text(json.dumps({"currentContext": name}))

    def _resolve(self, environ=None, socket=None):
        return DockerEnvironment(
            environ=environ or {},
            default_socket=socket or self.missing_socket,
            config_dir=self.config_dir,
        ).resolve()

    def test_uses_active_context_when_default_socket_is_missing(self):
        self._write_context("example")
        self.assertEqual(self._resolve()["DOCKER_HOST"], CONTEXT_HOST)

    def test_docker_context_variable_wins_over_config(self):
        self._write_context("other", host="unix:///other.sock")
        self._write_context("example", current=False)
        env = self._resolve(environ={"DOCKER_CONTEXT": "example"})
        self.assertEqual(env["DOCKER_HOST"], CONTEXT_HOST)

    def test_explicit_docker_host_is_kept(self):
        self._write_context("example")
        env = self._resolve(environ={"DOCKER_HOST": "tcp://docker:2375"})
        self.assertEqual(env["DOCKER_HOST"], "tcp://docker:2375")

    def test_existing_default_socket_needs_no_context(self):
        self._write_context("example")
        socket = self.tmp_path / "docker.sock"
        socket.touch()
        self.assertNotIn("DOCKER_HOST", self._resolve(socket=socket))

    def test_default_context_adds_nothing(self):
        self._write_context("default")
        self.assertNotIn("DOCKER_HOST", self._resolve())

    def test_no_docker_config_adds_nothing(self):
        self.assertNotIn("DOCKER_HOST", self._resolve())

    def test_other_variables_pass_through(self):
        self._write_context("example")
        env = self._resolve(environ={"DOCKER_TLS_VERIFY": "1"})
        self.assertEqual(env["DOCKER_TLS_VERIFY"], "1")
