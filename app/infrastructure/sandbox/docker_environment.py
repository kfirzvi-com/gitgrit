"""The environment the sandbox runner hands to ``docker.from_env``.

The Docker SDK only reads ``DOCKER_HOST`` and otherwise assumes
``/var/run/docker.sock``. The ``docker`` CLI also follows the active Docker
context, which is how Docker Desktop and OrbStack on macOS expose a socket
under the user's home when the default one is missing. Without this, every
standard on such a machine fails with "Error while fetching server API
version" although ``docker ps`` works.
"""

import hashlib
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_SOCKET = Path("/var/run/docker.sock")


class DockerEnvironment:
    """Process environment, plus ``DOCKER_HOST`` from the active Docker
    context when nothing else would let the SDK reach Docker."""

    def __init__(
        self,
        environ: dict[str, str] | None = None,
        default_socket: Path = DEFAULT_SOCKET,
        config_dir: Path | None = None,
    ):
        self.environ = dict(os.environ if environ is None else environ)
        self.default_socket = default_socket
        self.config_dir = config_dir or Path(
            self.environ.get("DOCKER_CONFIG") or Path.home() / ".docker"
        )

    def resolve(self) -> dict[str, str]:
        if self.environ.get("DOCKER_HOST") or self.default_socket.exists():
            return self.environ
        host = self._context_host()
        if host:
            logger.info("Docker: using the active context's endpoint %s", host)
            return {**self.environ, "DOCKER_HOST": host}
        return self.environ

    def _context_host(self) -> str | None:
        name = self.environ.get("DOCKER_CONTEXT") or self._current_context()
        if not name or name == "default":
            return None
        digest = hashlib.sha256(name.encode()).hexdigest()
        meta = self._read_json(self.config_dir / "contexts" / "meta" / digest / "meta.json")
        return meta.get("Endpoints", {}).get("docker", {}).get("Host") or None

    def _current_context(self) -> str | None:
        return self._read_json(self.config_dir / "config.json").get("currentContext")

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
