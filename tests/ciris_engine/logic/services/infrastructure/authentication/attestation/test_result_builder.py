"""Tests for attestation result_builder module."""

import pytest

from ciris_engine.logic.services.infrastructure.authentication.attestation.result_builder import (
    _build_file_integrity_fields,
    _build_module_integrity_fields,
    _build_python_integrity_fields,
    _build_self_verification_fields,
    _count_agreeing_sources,
    _extract_file_integrity,
    _extract_key_attestation,
    _extract_module_integrity,
    _extract_sources,
    build_attestation_result,
)
from ciris_engine.logic.services.infrastructure.authentication.attestation.types import VerifyThreadResult


class TestExtractSources:
    """Tests for _extract_sources function."""

    def test_extracts_sources(self):
        """Test extracting sources from attestation."""
        attestation = {"sources": {"dns_us_valid": True}}
        assert _extract_sources(attestation) == {"dns_us_valid": True}

    def test_returns_empty_dict_when_missing(self):
        """Test returning empty dict when sources missing."""
        assert _extract_sources({}) == {}

    def test_returns_empty_dict_when_none(self):
        """Test returning empty dict when sources is None."""
        assert _extract_sources({"sources": None}) == {}


class TestExtractKeyAttestation:
    """Tests for _extract_key_attestation function."""

    def test_extracts_key_attestation(self):
        """Test extracting key attestation."""
        attestation = {"key_attestation": {"key_type": "portal"}}
        assert _extract_key_attestation(attestation) == {"key_type": "portal"}

    def test_returns_empty_dict_when_missing(self):
        """Test returning empty dict when missing."""
        assert _extract_key_attestation({}) == {}


class TestExtractFileIntegrity:
    """Tests for _extract_file_integrity function."""

    def test_extracts_flat_file_integrity(self):
        """Test extracting flat file integrity."""
        attestation = {"file_integrity": {"valid": True}}
        assert _extract_file_integrity(attestation) == {"valid": True}

    def test_extracts_nested_full_key(self):
        """Test extracting nested 'full' key."""
        attestation = {"file_integrity": {"full": {"valid": True}}}
        assert _extract_file_integrity(attestation) == {"valid": True}

    def test_returns_empty_dict_when_missing(self):
        """Test returning empty dict when missing."""
        assert _extract_file_integrity({}) == {}


class TestExtractModuleIntegrity:
    """Tests for _extract_module_integrity function."""

    def test_extracts_module_integrity(self):
        """Test extracting module integrity."""
        attestation = {
            "module_integrity": {
                "valid": True,
                "summary": "OK",
                "cross_validated": ["mod1"],
                "filesystem_verified": ["mod2"],
                "agent_verified": ["mod3"],
            }
        }
        result = _extract_module_integrity(attestation)
        assert result["valid"] is True
        assert result["summary"] == "OK"

    def test_returns_empty_dict_when_missing(self):
        """Test returning empty dict when missing."""
        assert _extract_module_integrity({}) == {}


class TestCountAgreeSources:
    """Tests for _count_agreeing_sources function."""

    @staticmethod
    def _sources(*checks):
        return {
            "sources": [
                {"endpoint": f"https://h{n}", "reachable": r, "verified": v, "bundle_fingerprint": fp}
                for n, (r, v, fp) in enumerate(checks)
            ],
            "trust_root": {"version": 4, "bundle_fingerprint": "sha256:a"},
            "validation_status": "AllSourcesAgree",
        }

    def test_counts_hosts_that_verified_the_selected_root(self):
        sources = self._sources((True, True, "sha256:a"), (True, True, "sha256:a"), (True, False, None))
        assert _count_agreeing_sources(sources) == 2

    def test_a_different_bundle_does_not_agree(self):
        assert _count_agreeing_sources(self._sources((True, True, "sha256:b"))) == 0

    def test_no_selected_root_means_no_agreement(self):
        sources = self._sources((True, True, "sha256:a"))
        del sources["trust_root"]
        assert _count_agreeing_sources(sources) == 0

    def test_counts_none_agreeing(self):
        """Test counting no agreeing sources."""
        sources = {}
        assert _count_agreeing_sources(sources) == 0


class TestBuildFileIntegrityFields:
    """Tests for _build_file_integrity_fields function."""

    def test_builds_from_valid_data(self):
        """Test building from valid file integrity data."""
        file_integrity = {
            "valid": True,
            "total_files": 100,
            "files_checked": 100,
            "files_passed": 100,
            "files_failed": 0,
        }
        fields = _build_file_integrity_fields(file_integrity, level=4)
        assert fields["file_integrity_ok"] is True
        assert fields["total_files"] == 100

    def test_builds_from_empty_data_with_level(self):
        """Test building from empty data using level."""
        fields = _build_file_integrity_fields({}, level=4)
        assert fields["file_integrity_ok"] is True  # Level >= 4

    def test_builds_from_empty_data_without_level(self):
        """Test building from empty data without level."""
        fields = _build_file_integrity_fields({}, level=3)
        assert fields["file_integrity_ok"] is False  # Level < 4


class TestBuildPythonIntegrityFields:
    """Tests for _build_python_integrity_fields function."""

    def test_builds_from_valid_data(self):
        """Test building from valid Python integrity data."""
        python_integrity = {
            "valid": True,
            "modules_checked": 50,
            "modules_passed": 50,
            "modules_failed": 0,
            "actual_total_hash": "abc123",
            "total_hash_valid": True,
        }
        fields = _build_python_integrity_fields(python_integrity)
        assert fields["python_integrity_ok"] is True
        assert fields["python_modules_checked"] == 50

    def test_builds_from_empty_data(self):
        """Test building from empty data."""
        fields = _build_python_integrity_fields({})
        assert fields["python_integrity_ok"] is False
        assert fields["python_modules_checked"] is None


class TestBuildModuleIntegrityFields:
    """Tests for _build_module_integrity_fields function."""

    def test_builds_from_valid_data(self):
        """Test building from valid module integrity data."""
        module_integrity = {
            "valid": True,
            "summary": "All modules verified",
            "cross_validated": ["mod1", "mod2"],
            "filesystem_verified": ["mod3"],
            "agent_verified": ["mod4"],
        }
        fields = _build_module_integrity_fields(module_integrity)
        assert fields["module_integrity_ok"] is True
        assert fields["module_integrity_summary"] == "All modules verified"

    def test_truncates_to_50_items(self):
        """Test truncating lists to 50 items."""
        module_integrity = {
            "valid": True,
            "cross_validated": [f"mod{i}" for i in range(100)],
            "filesystem_verified": [],
            "agent_verified": [],
        }
        fields = _build_module_integrity_fields(module_integrity)
        assert len(fields["cross_validated_files"]) == 50


class TestBuildSelfVerificationFields:
    """Tests for _build_self_verification_fields function."""

    def test_builds_from_valid_data(self):
        """Test building from valid self verification data."""
        self_verification = {
            "binary_valid": True,
            "binary_hash": "abc123",
            "functions_valid": True,
            "functions_checked": 10,
            "functions_passed": 10,
            "target": "x86_64-unknown-linux-gnu",
        }
        fields = _build_self_verification_fields(self_verification, {})
        assert fields["binary_self_check"] == "verified"
        assert fields["function_self_check"] == "verified"
        assert fields["functions_checked"] == 10

    def test_falls_back_to_python_integrity(self):
        """Test falling back to python_integrity for function counts."""
        self_verification = {}
        python_integrity = {
            "modules_checked": 20,
            "modules_passed": 20,
        }
        fields = _build_self_verification_fields(self_verification, python_integrity)
        assert fields["functions_checked"] == 20
        assert fields["functions_passed"] == 20


class TestTheBoundaryFindingIsVerifys:
    """`boundary_degraded` is carried as Verify wrote it and never worked out here (#816)."""

    @staticmethod
    def _built(key_attestation):
        return build_attestation_result(
            VerifyThreadResult(result={"version": "27.0.0", "attestation": {"key_attestation": key_attestation}}), "full"
        )

    def test_a_yes_is_a_yes_and_a_no_is_a_no(self):
        assert self._built({"hardware_backed": False, "boundary_degraded": True}).boundary_degraded is True
        assert self._built({"hardware_backed": True, "boundary_degraded": False}).boundary_degraded is False

    def test_what_verify_did_not_say_is_not_said(self):
        """A Verify before 5.0.0, or a key in software on a device whose key store failed: no field, no answer."""
        result = self._built({"hardware_backed": False})
        assert result.hardware_backed is False
        assert result.boundary_degraded is None

    def test_something_that_is_no_yes_or_no_is_not_an_answer(self):
        for value in ("true", 1, None, {}):
            assert self._built({"boundary_degraded": value}).boundary_degraded is None

    def test_a_failed_attestation_says_nothing_about_it(self):
        assert build_attestation_result(VerifyThreadResult(error="no library"), "full").boundary_degraded is None


class TestBuildAttestationResult:
    """Tests for build_attestation_result function."""

    def test_builds_error_result(self):
        """Test building result from error."""
        verify_result = VerifyThreadResult(error="Test error")
        result = build_attestation_result(verify_result, "full")

        assert result.loaded is False
        assert result.error == "Test error"
        assert result.attestation_status == "failed"

    def test_builds_success_result(self):
        """Test building result from successful verification."""
        verify_result = VerifyThreadResult(
            result={
                "version": "1.0.0",
                "attestation": {
                    "valid": True,
                    "level": 4,
                    "sources": {
                        "sources": [
                            {"endpoint": "https://h", "reachable": True, "verified": True, "bundle_fingerprint": "sha256:a"}
                        ],
                        "trust_root": {"version": 4, "bundle_fingerprint": "sha256:a"},
                        "validation_status": "AllSourcesAgree",
                    },
                    "key_attestation": {"key_type": "portal"},
                    "self_verification": {"binary_valid": True},
                },
            }
        )
        result = build_attestation_result(verify_result, "full")

        assert result.loaded is True
        assert result.version == "1.0.0"
        # An unreachable reading here would skip the tamper check every cycle (#862).
        assert result.registry_reachable is True
        assert result.sources_agreeing == 1
        assert result.https_us_ok is True
        assert result.dns_us_ok is False
        assert [(h.endpoint, h.reachable, h.verified) for h in result.sources] == [("https://h", True, True)]
        assert result.source_validation_status == "AllSourcesAgree"
        assert result.max_level == 4
        assert result.attestation_status == "verified"

    def test_builds_partial_result(self):
        """Test building result when not fully valid."""
        verify_result = VerifyThreadResult(
            result={
                "version": "1.0.0",
                "attestation": {
                    "valid": False,
                    "level": 2,
                },
            }
        )
        result = build_attestation_result(verify_result, "partial")

        assert result.loaded is True
        assert result.attestation_status == "partial"
        assert result.max_level == 2


class TestUnexpectedFilesAreTheAgentsOwn:
    """Verify's built-in check walks the whole install folder; only the agent's own folders count."""

    #: What Verify 25.0.0 named on a pip install of the agent (7,770 in all), and what a stray file would look like.
    NAMED = [
        "aiohappyeyeballs/utils.py",
        "jwt/api_jwt.py",
        "main.py",
        "ciris_adapters/ciris_verify/tests/test_adapter.py",
        "ciris_sdk/examples/wa_example.py",
        "ciris_engine/desktop_app/CIRIS-linux-x64-1.7.0.jar",
        "ciris_engine/README.md",
        "ciris_engine/logic/stray.py",
        "ciris_adapters\\weather\\stray.py",
    ]

    def test_a_dependencys_files_and_exempt_folders_are_not_listed(self):
        fields = _build_file_integrity_fields({"valid": False, "unexpected_files": self.NAMED}, level=3)
        assert fields["files_unexpected_list"] == ["ciris_engine/logic/stray.py", "ciris_adapters\\weather\\stray.py"]

    def test_a_clean_install_lists_nothing(self):
        clean = [p for p in self.NAMED if "stray" not in p]
        assert _build_file_integrity_fields({"valid": True, "unexpected_files": clean}, level=4)["files_unexpected_list"] == []

    def test_the_list_holds_at_most_fifty(self):
        many = [f"ciris_engine/logic/stray_{i}.py" for i in range(80)]
        assert len(_build_file_integrity_fields({"valid": False, "unexpected_files": many}, level=3)["files_unexpected_list"]) == 50

    def test_no_list_from_verify_stays_no_list(self):
        assert _build_file_integrity_fields({"valid": True}, level=4)["files_unexpected_list"] is None

    def test_a_list_worked_out_from_the_per_file_results_is_scoped_too(self):
        per_file = {"aiohttp/client.py": "unexpected", "ciris_engine/logic/stray.py": "unexpected", "ciris_engine/x.py": "passed"}
        fields = _build_file_integrity_fields({"valid": False, "per_file_results": per_file}, level=3)
        assert fields["files_unexpected_list"] == ["ciris_engine/logic/stray.py"]

