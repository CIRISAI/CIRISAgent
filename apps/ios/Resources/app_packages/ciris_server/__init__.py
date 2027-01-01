"""CIRIS Server 0.6 — the THIN in-process module CIRISAgent 3.0 imports.

The compiled Rust extension (PyO3 abi3) is built by maturin as the in-package
submodule ``ciris_server._native`` (``[tool.maturin] module-name``). This
``__init__`` re-exports its whole surface:

    from ciris_server import Engine, NotFound      # persist's Engine, unchanged
    import ciris_server; ciris_server.signer_key_id()  # the server's functions

* persist's own pyo3 surface (``Engine`` and its storage methods, the
  exception hierarchy, persist's free functions), also as
  ``ciris_server.persist``;
* the server's functions: ``init_tracing``, ``verify_ffi_path``, 
  ``public_keys``, ``accord_holders``, ``verify_accord_holder_signature``, ``node_owner``, ``canonical_servers``, ``rows_about``,
  ``audit_canonicalize_for_signing``;
* ``check_build(project, version, target, root, walk="listed_directories")``:
  a host's own installed files against its build's record, by the node's own
  code (CIRISServer#1091); returns the members of verify-status's ``manifest``
  with every reported path;
* ``agent_graph_changes(since=0)``: which nodes of the agent's graph another
  place it runs in changed, as JSON (CIRISAgent#840); the writes themselves are
  ``Engine.agent_graph_put_node`` and its siblings;
* ``agent_who_decides(what, asked_ms)`` and ``agent_has_decided(what, asked_ms,
  outcome, why=None)``: what the agent decides once for all those places, its
  wakeup and its shutdown;
* (rev 16) the agent's remaining day-one names: ``resolve_bearer``,
  ``egress_scrub``, ``consent_disclosure``; and ``main`` (the node's command
  line, what the ``ciris-server`` scripts and ``python -m ciris_server`` run);
* the mesh verbs (``signer_key_id``, ``crate_version`` work;
  ``knows_peer``, ``resolve_peer_kex_pubkeys``, ``list_peers``,
  ``metrics_snapshot``, ``close`` raise ``NotImplementedError`` until edge 47's
  MeshHandle lands).

See src/python.rs and FSD/SERVER_0_6_REV1_PARKED.md ("Python module").
"""

# Re-export the compiled extension's surface: persist's Engine + exceptions +
# functions, and the server's functions (src/python.rs).
import sys as _sys
import os as _os

# The TPM plugin ships inside this package (0.7.3; Eric 2026-12-18: device keys
# are hardware-held). The keyring finds it through CIRIS_TPM_PLUGIN or the
# system loader's search path, and the loader does not search beside a Python
# extension, so point the variable at the bundled file before the extension
# loads. A value the user set stands. Where the plugin cannot load (no TPM, or
# no tpm2-tss libraries on the system) the keyring reports it unavailable.
def _point_at_bundled_tpm_plugin():
    if _os.environ.get("CIRIS_TPM_PLUGIN"):
        return
    here = _os.path.dirname(_os.path.abspath(__file__))
    for name in ("libciris_tpm_plugin.so", "ciris_tpm_plugin.dll", "libciris_tpm_plugin.dylib"):
        path = _os.path.join(here, name)
        if _os.path.isfile(path):
            _os.environ["CIRIS_TPM_PLUGIN"] = path
            # Windows: the plugin's own DLLs (tpm2-tss, and the TBS TCTI it
            # loads by name at run time) are found through PATH, not beside
            # the plugin (CIRISVerify, 2026-12-19), so this folder goes first.
            if _sys.platform == "win32":
                _os.environ["PATH"] = here + _os.pathsep + _os.environ.get("PATH", "")
            return


_point_at_bundled_tpm_plugin()

try:
    from ._native import *  # noqa: F401,F403
except ImportError:
    # `python -m ciris_server.upgrade` must run from a broken install: importing
    # a submodule imports this package first, and an interrupted pip can leave
    # the native library unloadable. Nothing else may import past this.
    if "ciris_server.upgrade" not in getattr(_sys, "orig_argv", ()):
        raise

# The TEST-ONLY probe claim (0.6 rev 12): compiled only with the
# `test-anchor` feature, so a release wheel has no ``_test_claim`` and
# ``_test_anchor`` is False. Underscore names are not star-exported.
try:
    from ._native import _test_anchor  # noqa: F401
except ImportError:  # pragma: no cover - an unloadable native library
    _test_anchor = False
if _test_anchor:
    from ._native import _test_claim  # noqa: F401

# ``ciris_server.persist`` is registered in ``sys.modules`` by the extension at
# import (src/python.rs::add_persist_submodule); belt-and-suspenders here.
try:  # pragma: no cover - defensive; submodules are registered by the ext
    from . import _native as _ext  # noqa: F401
except Exception:  # pragma: no cover
    pass

# ``__version__`` is this package's (the extension sets the server's crate
# version; persist's is ``persist_version``). Installed metadata wins.
try:  # pragma: no cover - metadata is always present for an installed wheel
    from importlib.metadata import version as _pkg_version

    __version__ = _pkg_version("ciris-server")
except Exception:  # pragma: no cover
    pass



def verify_ffi_path() -> str:
    """Absolute path to the shared object carrying the verify FFI symbols.

    ciris-server folds ``ciris-verify-ffi`` (CIRISServer#232) directly into the
    compiled ``ciris_server._native`` extension, so the ``ciris_verify_*`` C
    symbols live in *this* wheel's ``.so`` — there is no separate
    ``libciris_verify_ffi.so``. The agent's ``ffi_bindings`` ctypes loader points
    at the path returned here instead of a standalone ``ciris-verify`` wheel, so
    attestation / self_enc / hybrid_kex / key_grant run against
    the SAME verify the substrate uses — version-skew is impossible by construction
    (CIRISAgent#917). JCS is not among them: verify 24 exports none; use
    ``from ciris_server.persist import jcs_canonicalize``. Returns the ``_native`` extension's own file path.
    """
    from . import _native  # the compiled extension carrying the folded FFI

    return _native.__file__


__all__ = [
    "init_tracing",
    "verify_ffi_path",
    "Engine",
    "public_keys",
    "accord_holders",
    "verify_accord_holder_signature",
    "node_owner",
    "owner_standing",
    "signer_standing",
    "canonical_servers",
    "check_build",
    "rows_about",
    "audit_canonicalize_for_signing",
    "signer_key_id",
    "crate_version",
    "finish_pending_reset",
    "knows_peer",
    "resolve_peer_kex_pubkeys",
    "list_peers",
    "metrics_snapshot",
    "close",
    "emit_deferral_request",
    "emit_deferral_response",
    "emit_identity_amendment",
    "deferrals_of",
    "deferral_rows",
    "agent_graph_changes",
    "agent_who_decides",
    "agent_has_decided",
    "reset_engine",
    "engine_teardown_wait",
    "engine_teardowns_in_flight",
    "set_caller_scope",
    "resolve_bearer",
    "egress_scrub",
    "consent_disclosure",
    "main",
    "sign_object",
    "verify_object",
    "enter_background",
    "enter_foreground",
    "lifecycle_phase",
    "calls_joined",
    "calls_ringing",
    "serve_with_python_adapter",
    "shutdown_node",
    "__version__",
]


def routes():
    """The routes this wheel's node mounts on its read API, as ``(verb, path)``
    pairs (``routes.tsv`` beside this module: generated from the route
    declarations and checked against a booted node at build time). A route
    that answers 501 by name (a door not in this cut) is listed: it is mounted.
    """
    import pathlib

    text = (pathlib.Path(__file__).parent / "routes.tsv").read_text()
    return [tuple(line.split("\t", 1)) for line in text.splitlines() if line]
