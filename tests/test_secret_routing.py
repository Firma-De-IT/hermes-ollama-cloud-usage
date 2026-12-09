"""Catalog rule 11: credentials come through Hermes's routes, never from files.

The rule is that the plugin must not parse credential files ITSELF. Hermes's own
routes (``agent.secret_scope.get_secret`` / ``hermes_cli.config.get_env_value``)
may read the profile ``.env`` on its behalf — that is the sanctioned path. These
tests therefore isolate OUR code from those routes to prove it never reaches for
a file on its own, and separately prove it delegates to each route in order.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_ROUTE_MODULES = ("agent", "agent.secret_scope", "hermes_cli", "hermes_cli.config")


def _load_client():
    spec = importlib.util.spec_from_file_location(
        "ollama_cloud_usage_secret_client", ROOT / "dashboard" / "ollama_client.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SecretRoutingTests(unittest.TestCase):
    """Every test runs against an empty temp home so the real ~/.hermes/.env is never read."""

    def setUp(self):
        self._saved = {name: sys.modules.get(name) for name in _ROUTE_MODULES}
        for name in _ROUTE_MODULES:
            sys.modules.pop(name, None)
        self._td = tempfile.TemporaryDirectory()
        self.home = Path(self._td.name)
        self._home_patch = patch.object(Path, "home", lambda: self.home)
        self._home_patch.start()
        self._env_patch = patch.dict(os.environ, {}, clear=True)
        self._env_patch.start()
        self.client = _load_client()

    def tearDown(self):
        self._env_patch.stop()
        self._home_patch.stop()
        self._td.cleanup()
        for name, mod in self._saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    def _block_hermes_routes(self):
        """Make both Hermes credential routes unimportable (None in sys.modules)."""
        for name in _ROUTE_MODULES:
            sys.modules[name] = None

    def _install_scope_stub(self, value):
        agent = types.ModuleType("agent")
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: value if name == "OLLAMA_API_KEY" else default
        sys.modules["agent"] = agent
        sys.modules["agent.secret_scope"] = scope

    def _install_config_stub(self, value):
        hermes_cli = types.ModuleType("hermes_cli")
        config = types.ModuleType("hermes_cli.config")
        config.get_env_value = lambda name: value if name == "OLLAMA_API_KEY" else None
        sys.modules["hermes_cli"] = hermes_cli
        sys.modules["hermes_cli.config"] = config

    def test_prefers_hermes_secret_scope(self):
        self._install_scope_stub("from-scope")
        self._install_config_stub("from-config")
        self.assertEqual(self.client.resolve_api_key(), ("from-scope", "hermes secret scope"))

    def test_falls_back_to_hermes_config_env(self):
        self._block_hermes_routes()
        self._install_config_stub("from-config")
        self.assertEqual(self.client.resolve_api_key(), ("from-config", "hermes config env"))

    def test_ignores_process_environment_when_hermes_helpers_miss(self):
        self._install_scope_stub(None)
        self._install_config_stub(None)
        os.environ["OLLAMA_API_KEY"] = "from-ambient-environ"
        self.assertEqual(self.client.resolve_api_key(), (None, "missing"))

    def test_ignores_process_environment_when_scope_is_unavailable(self):
        self._install_scope_stub(None)
        self._install_config_stub(None)
        os.environ["OLLAMA_API_KEY"] = "from-ambient-environ"

        class UnscopedSecretError(Exception):
            pass

        def deny_unscoped_access(name):
            raise UnscopedSecretError(name)

        sys.modules["agent.secret_scope"].get_secret = deny_unscoped_access
        self.assertEqual(self.client.resolve_api_key(), (None, "missing"))

    def test_missing_key_reports_missing(self):
        self._block_hermes_routes()
        self.assertEqual(self.client.resolve_api_key(), (None, "missing"))

    def test_never_parses_env_files_itself(self):
        """With Hermes's routes unavailable, an on-disk .env must NOT be read."""
        self._block_hermes_routes()
        (self.home / ".env").write_text("OLLAMA_API_KEY=from-dotenv-file\n", encoding="utf-8")
        (self.home / ".hermes").mkdir()
        (self.home / ".hermes" / ".env").write_text("OLLAMA_API_KEY=from-dotenv-file\n", encoding="utf-8")
        key, source = self.client.resolve_api_key()
        self.assertIsNone(key, f"a .env file leaked in via {source}")
        # The old implementation parsed the file directly; no file-reading helper may survive.
        self.assertFalse(hasattr(self.client, "_parse_dotenv_key"))
        self.assertFalse(hasattr(self.client, "_read_dotenv"))
        self.assertFalse(hasattr(self.client, "resolve_api_key_from_files"))

    def test_env_files_still_reachable_through_hermes_routes(self):
        """Positive control: Hermes's own route may read .env — that is NOT the plugin reading it."""
        self._block_hermes_routes()
        self._install_config_stub("from-hermes-env-loader")
        (self.home / ".env").write_text("OLLAMA_API_KEY=from-dotenv-file\n", encoding="utf-8")
        self.assertEqual(
            self.client.resolve_api_key(), ("from-hermes-env-loader", "hermes config env")
        )


if __name__ == "__main__":
    unittest.main()
