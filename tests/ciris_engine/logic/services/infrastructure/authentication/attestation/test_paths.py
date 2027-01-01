"""Tests for attestation paths module."""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import ciris_engine
from ciris_engine.logic.services.infrastructure.authentication.attestation.paths import (
    get_agent_root,
    get_ed25519_fingerprint,
)
from ciris_engine.logic.services.infrastructure.authentication.attestation.tree_verify import resolve_install_root


class TestGetAgentRoot:
    """Tests for get_agent_root function."""

    def test_desktop_uses_env_var(self):
        """Test desktop mode uses CIRIS_AGENT_ROOT env var."""
        env = os.environ.copy()
        env.pop("ANDROID_ROOT", None)
        env.pop("CIRIS_IOS_FRAMEWORK_PATH", None)
        env.pop("CIRIS_IOS_STATIC_LINK", None)
        env["CIRIS_AGENT_ROOT"] = "/custom/agent/root"

        with patch.dict(os.environ, env, clear=True):
            assert get_agent_root() == "/custom/agent/root"

    def test_a_computer_checks_the_installation_and_not_the_folder_it_was_started_in(self, tmp_path, monkeypatch):
        """Outside Docker nobody starts CIRIS in the folder it is installed in: every file was reported missing."""
        for name in ("ANDROID_ROOT", "CIRIS_IOS_FRAMEWORK_PATH", "CIRIS_IOS_STATIC_LINK", "CIRIS_AGENT_ROOT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)

        root = Path(get_agent_root())

        assert (root / "ciris_engine" / "__init__.py").samefile(ciris_engine.__file__)
        assert str(root) == resolve_install_root(), "the same folder as the other check of the same files"

    def test_mobile_uses_package_path(self):
        """Test mobile mode uses Python package path."""
        with patch.dict(os.environ, {"ANDROID_ROOT": "/system"}):
            with patch(
                "ciris_engine.logic.services.infrastructure.authentication.attestation.paths.is_mobile",
                return_value=True,
            ):
                # The actual implementation would use ciris_engine.__file__
                root = get_agent_root()
                # Should not be empty
                assert root


class TestGetEd25519Fingerprint:
    """Tests for get_ed25519_fingerprint function."""

    def test_gets_fingerprint_from_verifier(self):
        """Test getting fingerprint from verifier."""
        mock_verifier = MagicMock()
        mock_verifier.get_ed25519_public_key_sync.return_value = b"test_public_key"

        fingerprint = get_ed25519_fingerprint(mock_verifier)

        assert fingerprint is not None
        assert len(fingerprint) == 64  # SHA256 hex = 64 chars

    def test_returns_none_when_no_key(self):
        """Test returning None when verifier has no key."""
        mock_verifier = MagicMock()
        mock_verifier.get_ed25519_public_key_sync.return_value = None

        fingerprint = get_ed25519_fingerprint(mock_verifier)

        assert fingerprint is None

    def test_returns_none_when_method_missing(self):
        """Test returning None when method doesn't exist."""
        mock_verifier = MagicMock(spec=[])  # No methods

        fingerprint = get_ed25519_fingerprint(mock_verifier)

        assert fingerprint is None

    def test_handles_exception(self):
        """Test handling exception from verifier."""
        mock_verifier = MagicMock()
        mock_verifier.get_ed25519_public_key_sync.side_effect = Exception("FFI error")

        fingerprint = get_ed25519_fingerprint(mock_verifier)

        assert fingerprint is None
