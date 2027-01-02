import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional, Tuple, cast

from ciris_engine.logic.config.db_paths import get_sqlite_db_full_path
from ciris_engine.logic.persistence.db import store_before_persist

logger = logging.getLogger(__name__)


# Test database path override — retained as a fixture seam only. The legacy
# SQLite connection layer that consumed this (get_db_connection and friends)
# was deleted in 2.9.7 (#896): all reads + writes route through ciris-persist's
# Engine, wired per-test via `set_persist_engine()`. A handful of older test
# fixtures still save/restore this attribute; it is otherwise inert.
_test_db_path: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────
# #937: the opening of the store is bounded and says what it does.
#
# The engine's constructor opens the store and brings it up to date, and
# blocks the event loop while it does. An agent once stood 15 minutes in
# it without a line in the log. So it runs on a thread of its own, a line
# is written every few seconds, and after this long the start fails.
#
# What takes long is a full store on a slow phone after an update: that is
# minutes, and giving up there leaves an app that does not start. Hence
# half an hour. The number is judgement, not a measurement.
DB_INIT_TIMEOUT_ENV = "CIRIS_DB_INIT_TIMEOUT_SECONDS"
DB_INIT_TIMEOUT_SECONDS = 1800.0
DB_INIT_PROGRESS_INTERVAL_SECONDS = 15.0


class DatabaseInitializationTimeout(TimeoutError):
    """The persist Engine bootstrap exceeded its wall-clock budget.

    Raised out of `initialize_database` so the DATABASE initialization
    phase fails visibly. A bounded loud failure beats an unbounded
    silent hang (#937).
    """


IDENTITY_TTL_ENV = "CIRIS_NODE_IDENTITY_TTL_S"
IDENTITY_TTL_MIN_SECONDS = 600
#: The store refuses an ``agent`` record that ends later than this, and gives this end when none is passed.
IDENTITY_TTL_MAX_SECONDS = 365 * 24 * 3600


def _identity_end(raw: Optional[str], now: datetime) -> Optional[str]:
    """``now`` + ``raw`` seconds as the ``.sssZ`` text a key record takes; None means the store's own end (a year).

    The same rules as the server's node key (CIRISServer ``src/identity_ttl.rs``): blank or not a whole number
    means no end, the floor is 600 s, and the end is never on a whole second (the fraction would be dropped from
    the signed text and the record refused). A year or more also means no end: passing it would be refused, and
    the agent would run without a key record.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit()):
        logger.warning("[AGENT-KEY] %s=%r is not a whole number of seconds; the key gets no end", IDENTITY_TTL_ENV, raw)
        return None
    # Compared as text length first: int() refuses very long digit strings.
    seconds = int(text) if len(text) <= 12 else IDENTITY_TTL_MAX_SECONDS
    if seconds >= IDENTITY_TTL_MAX_SECONDS:
        return None
    end = now.astimezone(timezone.utc) + timedelta(seconds=max(seconds, IDENTITY_TTL_MIN_SECONDS))
    end = end.replace(microsecond=(end.microsecond // 1000 or 1) * 1000)
    return end.strftime("%Y-%m-%dT%H:%M:%S.") + f"{end.microsecond // 1000:03d}Z"


@lru_cache(maxsize=1)
def _agent_key_valid_until() -> Optional[str]:
    """This process's agent key end when a harness asked for one. Worked out once; unset in production."""
    end = _identity_end(os.environ.get(IDENTITY_TTL_ENV), datetime.now(timezone.utc))
    if end:
        logger.warning("[AGENT-KEY] %s is set: the agent's key record ends %s (test runs only)", IDENTITY_TTL_ENV, end)
    return end


#: The pauses before a second and a third try to write the agent's key record, in seconds.
AGENT_KEY_RETRY_PAUSES: Tuple[float, ...] = (0.25, 1.0)


def _register_agent_key(engine: Any) -> None:
    """Write this engine's own key record with identity ``agent`` (persist 62 / server 0.6). Never raises.

    Nothing else writes it: the server registers only ``node`` keys. Until the record stands, the agent's own
    signatures read ``verify_unknown_key`` and the trace seal refuses every trace (``trace_signer_not_agent``).
    Self-signed and idempotent; the call returns the key's identity reference. There is no older engine to
    allow for (agent 3.0 runs on server 0.6 only): ANY failure, a missing call included, is logged as an error.

    A write that fails is tried twice more. At the very first start of a home the node comes up after this with
    the same alias, and a key it finds without a record it registers as a ``node`` key: one failed write then makes
    one key both (CIRISAgent#1551). A call that is missing or takes other arguments is not tried again.

    A test run's record ends with ``CIRIS_NODE_IDENTITY_TTL_S``. Every start of that home must carry the variable:
    the store keeps the LATEST end it was given, so one start without it makes the record last a year again.
    """
    failure: Optional[Exception] = None
    pauses = (0.0,) + tuple(AGENT_KEY_RETRY_PAUSES)
    for attempt, pause in enumerate(pauses, start=1):
        if pause:
            time.sleep(pause)
        try:
            valid_until = _agent_key_valid_until()
            if valid_until:
                identity_ref = engine.register_self_federation_key("agent", valid_until)
            else:
                identity_ref = engine.register_self_federation_key("agent")
        except (AttributeError, TypeError) as exc:  # the call is not there, or not this one: trying again mends nothing
            failure = exc
            break
        except Exception as exc:  # noqa: BLE001 - a start must not fail on it; the refusals above name the cause later
            failure = exc
            if attempt < len(pauses):
                logger.warning(
                    "[AGENT-KEY] the agent's key record could not be written (%s), try %d of %d follows",
                    type(exc).__name__,
                    attempt + 1,
                    len(pauses),
                )
            continue
        logger.info("[AGENT-KEY] agent key record in place: %s", identity_ref)
        return
    logger.error("[AGENT-KEY] the agent's key record was NOT written: %s: %s", type(failure).__name__, failure)


def _db_init_timeout_seconds() -> float:
    """How long the opening of the store may take, in seconds. Zero or less: as long as it likes."""
    raw = os.environ.get(DB_INIT_TIMEOUT_ENV, "")
    if not raw:
        return DB_INIT_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number, so it stays at %.0fs", DB_INIT_TIMEOUT_ENV, raw, DB_INIT_TIMEOUT_SECONDS)
        return DB_INIT_TIMEOUT_SECONDS


def initialize_database(db_path: Optional[str] = None) -> None:
    """Open the store, which Persist makes when there is none and brings up to date when it is from an older version.

    The agent makes no tables of its own, and nothing of a 2.x home is carried over: 3.0 begins anew.
    """
    import time
    import traceback

    caller_info = "".join(traceback.format_stack()[-4:-1])
    logger.info(f"[DB_INIT] initialize_database called from:\n{caller_info}")

    started = time.monotonic()
    try:
        if db_path is None:
            db_path = get_sqlite_db_full_path()
        logger.info("[DB_INIT] phase=bootstrap begin target=%s timeout=%.0fs", db_path, _db_init_timeout_seconds())
        _bootstrap_persist_engine(db_path)
        logger.info("[DB_INIT] phase=bootstrap complete target=%s elapsed=%.1fs", db_path, time.monotonic() - started)
    except Exception as e:
        logger.exception(
            "[DB_INIT] phase=bootstrap FAILED target=%s elapsed=%.1fs: %s",
            db_path or "<unresolved>",
            time.monotonic() - started,
            e,
        )
        if _written_by_a_newer_version(e):
            raise RuntimeError(OPENED_BY_A_NEWER_VERSION) from e
        raise


#: Persist's store goes one way: a version that knows fewer of its steps refuses it, and touches nothing.
OPENED_BY_A_NEWER_VERSION = (
    "This data was last used by a newer version of CIRIS, and this version cannot read it. Nothing was changed. "
    "Install the newer version again, or put back the copy of the data you made before the update."
)


#: What Persist says of a store that a newer version wrote. Up to 63.x the words of its migration tool ("migration
#: V318__... is missing from the filesystem"); from 64.0.0 on its own sentence, which a test of Persist's holds in place.
_A_NEWER_VERSION_WROTE_IT = re.compile(
    r"migration V\d+__\w+ is missing from the filesystem|a newer version wrote this store"
)


def _written_by_a_newer_version(error: Exception) -> bool:
    """The store was written by a newer version. Persist's own words for it are nothing that somebody who went back to
    an older CIRIS can make anything of."""
    return _A_NEWER_VERSION_WROTE_IT.search(str(error)) is not None


def _persist_dsn(db_path: str) -> str:
    """Persist's address of a store: `sqlite:///` and the absolute path. What is such an address already stays as it is.

    Everybody gets it from here. The engine is one per process, and Persist refuses a second one under another address.
    """
    if db_path.startswith("sqlite:"):
        return db_path
    return f"sqlite:///{Path(db_path).resolve()}"


def _construct_engine_bounded(construct: Callable[[], Any], dsn: str, bump_stack: bool = False) -> Any:
    """Run Persist's blocking constructor on a thread of its own, for so long and no longer (#937).

    While it runs, a line every `DB_INIT_PROGRESS_INTERVAL_SECONDS` says so. When the time is up, this raises
    `DatabaseInitializationTimeout`. The thread is a daemon: a call that hangs inside Persist can't be ended from
    Python, so it is left behind and doesn't keep the process from ending.

    `bump_stack` gives the thread 8 MB of stack. The 512 KB it gets on iOS are too few for Persist (see the caller).
    """
    import time

    result: dict[str, object] = {}

    def _worker() -> None:
        # Exception and not BaseException: a KeyboardInterrupt or SystemExit goes its own way.
        try:
            result["engine"] = construct()
        except Exception as we:
            result["error"] = we

    budget = _db_init_timeout_seconds()
    started = time.monotonic()

    prev_stack = threading.stack_size()
    try:
        if bump_stack:
            threading.stack_size(8 * 1024 * 1024)
        worker = threading.Thread(target=_worker, name="persist-engine-init", daemon=True)
        worker.start()
    finally:
        threading.stack_size(prev_stack)

    while True:
        worker.join(DB_INIT_PROGRESS_INTERVAL_SECONDS)
        elapsed = time.monotonic() - started
        if not worker.is_alive():
            break
        logger.warning(
            "[DB_INIT] phase=engine-construct still running after %.0fs (target=%s, budget=%s). Persist is opening the "
            "store and brings it up to date. After an update that takes minutes when the store is full.",
            elapsed,
            dsn,
            f"{budget:.0f}s" if budget > 0 else "unbounded",
        )
        if budget > 0 and elapsed >= budget:
            raise DatabaseInitializationTimeout(
                f"persist Engine construction exceeded {budget:.0f}s (elapsed {elapsed:.0f}s) for target={dsn}. "
                f"The agent can't start without its store. If this one needs longer, raise {DB_INIT_TIMEOUT_ENV}."
            )

    if "error" in result:
        raise cast(BaseException, result["error"])
    # cast through Any: ciris-persist's Engine has no Python type stubs (the
    # `from ciris_persist import Engine` is `type: ignore[import-untyped]`),
    # so mypy infers `result["engine"]` as `object` from the `dict[str,
    # object]` declaration above and we lose attribute resolution downstream
    # (e.g. `engine.task_list`).
    return cast(Any, result["engine"])


def _bootstrap_persist_engine(db_path: Optional[str]) -> None:
    """Open the store in an engine and hand that to `persistence.models.graph`.

    There is one engine in a process, and the node uses the same one. When the store named is the one that is open,
    nothing happens.
    """
    from ciris_engine.logic.persistence.models import graph as graph_persistence

    dsn = _persist_dsn(str(db_path if db_path is not None else get_sqlite_db_full_path()))

    # In production the second and third call name the same store, and there is nothing to do. A test names a new one.
    if graph_persistence._engine is not None and graph_persistence._engine_dsn == dsn:
        logger.debug("persist engine already wired to %s, skipping re-bootstrap", dsn)
        return

    # Shared with node_fold's `_resolve_key_id()` — this same string is the
    # node's `keystore_alias`, and the sealed keystore keys off (dir, alias).
    from ciris_engine.logic.utils.path_resolution import get_federation_alias

    signing_key_id = get_federation_alias()

    # #937 — safety net. `setup_basic_logging` normally installs this, but
    # not every entry point (tests, tooling, embedded hosts) goes through it,
    # and the migration-phase logs we most need are emitted by the very next
    # call. Idempotent, so the usual double-call costs nothing.
    from ciris_engine.logic.utils.substrate_logging import install_substrate_tracing

    install_substrate_tracing()

    try:
        from ciris_engine.logic.persistence._substrate import Engine  # one-wheel seam (#896)
    except ImportError:
        logger.warning(
            "ciris-persist not importable; 2.9.0 absorption disabled. Pin ciris-persist>=1.6.4 in requirements.txt."
        )
        return

    # ONE federation identity per node (CIRISServer#380 / CIRISPersist#616).
    #
    # We used to mint our own bare Ed25519 + ML-DSA-65 pair under the data dir
    # and hand the paths to `local_key_path` / `local_pqc_key_path`. That was
    # the only shape the Python constructor accepted — and it was a second
    # identity. The node's compose resolves its federation key from the sealed
    # keystore at `<home>/identity`, so the Engine signed as one key while the
    # node published as another: the self identity-occurrence failed its own
    # scrub-signature, no peer could seal to us, KEX never became authoritative,
    # and traces were produced perfectly and delivered nowhere — with ZERO
    # arrivals and ZERO rejections upstream, because nothing was attributable.
    #
    # ciris-server 0.5.161 (persist v30.4.1) closes it: pass `identity_dir` +
    # `keystore_alias` and the Engine resolves the node's own identity — sealed
    # classical half via the keystore, bare `ml_dsa_65.seed` for the PQC half
    # (no TPM does ML-DSA). We hand over no key material at all. The alias must
    # match what node_fold passes to `serve_with_python_adapter`; both read
    # `get_federation_alias()` so they cannot drift.
    #
    # `local_*_path` still exists for tests and harnesses. It must not be used
    # here: 0.5.160+ refuses to boot when the two halves are different keys.
    from ciris_engine.logic.utils.path_resolution import get_identity_dir

    identity_dir = get_identity_dir()
    identity_dir.mkdir(parents=True, exist_ok=True)

    # The PQC half must EXIST BEFORE the Engine is constructed.
    #
    # `create_identity_if_missing=True` mints only the CLASSICAL half — on a
    # virgin identity dir it writes `<alias>.ed25519.seed.blob` + `.master.key`
    # and nothing else. Verified against 0.5.161:
    #
    #     Engine(..., identity_dir=<fresh>, create_identity_if_missing=True)
    #     -> ciris-agent-bootstrap.ed25519.seed.blob   (60 B)
    #        ciris-agent-bootstrap.master.key          (32 B)
    #        ml_dsa_65.seed                            ABSENT
    #
    # Without the PQC half persist cannot make the composite signature the audit
    # chain's sealer (`audit_seal_entry`) needs, and refuses to sign. The agent then cannot write
    # the audit chain, which cascades exactly as it always did: "Failed to add
    # to persist audit chain" -> "Hash chain data not generated for action
    # speak" -> no ACTION_RESULT events -> no traces captured at all.
    #
    # That cascade is invisible on any machine that has booted before, because
    # the node's compose adopts (and on its own path creates) this seed — so a
    # developer's identity dir already has it while a fresh CI checkout does
    # not. It cost a green local run and a red CI.
    #
    # Minting it here is not a second identity: the PQC half is bare BY DESIGN
    # (no TPM does ML-DSA), it lives at the conventional path the node's compose
    # reads, and compose logs `adopted existing ML-DSA-65 federation seed` from
    # exactly this file. One key, written by whichever half starts first.
    pqc_seed_path = identity_dir / "ml_dsa_65.seed"
    if not pqc_seed_path.exists():
        pqc_seed_path.write_bytes(os.urandom(32))
        try:
            pqc_seed_path.chmod(0o600)
        except OSError as e:  # noqa: BLE001 - chmod is best-effort (Windows)
            logger.debug("Could not chmod PQC seed (non-fatal): %s", e)
        logger.info("Minted the node's ML-DSA-65 federation seed at %s", pqc_seed_path)

    # Test isolation only: under pytest, fixtures routinely bootstrap a
    # fresh per-test engine, and a single test may invoke more than one
    # engine-wiring fixture. ciris-persist's process-singleton rejects a
    # second construction with a different config — so un-pin the current
    # engine first via reset_engine() (handle-free; CIRISPersist#88). We
    # only reach here when the idempotent-skip above did NOT fire, i.e. a
    # genuinely different config is being bootstrapped. Gated strictly on
    # PYTEST_CURRENT_TEST: in production a second differing config is a
    # real bug and persist's EngineConfigMismatch guardrail must still
    # fire untouched.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from ciris_engine.logic.persistence._substrate import reset_engine  # one-wheel seam (#896)

            reset_engine()
        except Exception:  # noqa: BLE001 - best-effort test teardown
            pass
        graph_persistence._engine = None
        graph_persistence._engine_dsn = None

    # iOS default thread stack is 512KB; persist's tokio runtime needs ~8MB
    # for its async init. Constructing Engine() directly on the asyncio
    # thread blows the stack and crashes with EXC_BAD_ACCESS / SIGBUS /
    # KERN_PROTECTION_FAILURE "Thread stack size exceeded due to excessive
    # recursion" (CIRISRuntime thread, deep frames into
    # ciris_persist.ciris_persist). Same fix CIRISVerify's iOS service.py
    # applies for the same reason. On non-iOS platforms pthread default is
    # ample (Linux 8MB, macOS-app workers ~512KB but main is large) so we
    # only pay the worker-thread cost on iOS.
    _is_ios = sys.platform == "ios" or (
        sys.platform == "darwin"
        and hasattr(sys, "implementation")
        and "iphoneos" in getattr(sys.implementation, "_multiarch", "").lower()
    )

    def _construct_engine() -> "Engine":
        # SCRUBBER (CIRISServer#418, CIRISAgent#11). `scrubber=None` — the
        # constructor default we used to take — installs persist's NullScrubber,
        # which redacts NOTHING and, since persist v32.1.0, has its full_traces
        # batches REFUSED outright:
        #
        #     ValueError: ('scrub_treatment_mismatch', 'label=full_traces ...')
        #
        # The binding has been on every supported pin since ciris-server 0.5.174
        # and is present in the 0.5.176 we pin (verified against the wheel:
        # `ciris_server.egress_scrub`, and Engine's third parameter is
        # `scrubber`). The crate's scrubber was already wired into both RUST
        # ingest paths; the agent reaches persist through PYTHON, so it alone
        # never saw one. This closes that gap rather than changing the design.
        #
        # Imported defensively: an older pin without the symbol must degrade to
        # the previous behaviour (refused full_traces) rather than fail to boot.
        # HELD OUT OF 2.9.23, deliberately, pending measurement.
        #
        # The wiring itself is correct and verified against the pinned wheel
        # (ciris_server.egress_scrub exists; Engine's third parameter is
        # `scrubber`). It is held because Staged QA (all_1) reproduces four
        # failures on this branch that main does not have, and the one that
        # matters is timing-bound:
        #
        #   accord_metrics::Verb Second Pass Trace — waits up to 60s for trace
        #   files that appear only after a complete_trace envelope ships plus a
        #   5s flush; its own comment records a thought taking ~36s under CI
        #   load. Three agent_mode failures alongside it are 10s READ TIMEOUTS.
        #
        # egress_scrub adds per-trace work at persist and its result tuple
        # carries `ner_ran`, so it may run NER on every trace. That is a
        # plausible latency regression on exactly that path, and shipping one
        # into the fleet this release exists to rescue is the wrong trade.
        #
        # Causation is NOT proven — holding it here is also the A/B that proves
        # or clears it. Re-enable together with _AGENT_INSTALLS_SCRUBBER once
        # the per-trace cost is measured.
        scrubber = None

        return Engine(
            dsn,
            signing_key_id,
            scrubber=scrubber,
            identity_dir=str(identity_dir),
            keystore_alias=signing_key_id,
            # First provisioning mints the node's ONE identity. persist warns
            # that this flag is how CIRISAgent#1009 happened, so it is worth
            # being explicit about why it is safe *here* and not there:
            #
            #  - #1009 minted a SECOND identity beside an existing one, because
            #    the Engine and the node resolved different key material. Now
            #    both resolve the same (identity_dir, alias) — from
            #    get_identity_dir() / get_federation_alias() — so a mint can
            #    only ever produce the identity the node itself will then open.
            #  - We are the node. The Engine is constructed before the node's
            #    compose runs, so on a genuinely unprovisioned home nothing else
            #    can create it first; without this the first boot cannot start.
            #  - If the home moves, both halves move together: the node gets a
            #    new identity, not a split one, and the mesh re-roots it.
            #
            # The two-identity case this cannot cause is still covered by the
            # 0.5.160 boot gate, which compares public key bytes.
            create_identity_if_missing=True,
        )

    # macOS Secure Enclave session gate (CIRISServer#380). The federation
    # keystore is opened here (the Engine) and again by the node's compose in
    # `serve_with_python_adapter`. On a macOS console session whose screen is
    # LOCKED, the Secure Enclave is only intermittently reachable, so those two
    # opens can seal DIFFERENT keys under one alias and the node refuses to boot
    # with "TWO FEDERATION IDENTITIES IN ONE NODE". Block here until SE is
    # deterministically reachable (unlocked session → use SE) or consistently
    # unavailable (headless → software-only is deterministic). No-op off macOS,
    # and on iOS (which reaches its Secure Enclave reliably in the foreground).
    from ciris_engine.logic.runtime.se_session_gate import await_secure_enclave_session

    await_secure_enclave_session()

    def _open() -> Any:
        return _construct_engine_bounded(_construct_engine, dsn, bump_stack=_is_ios)

    try:
        engine = _open()
    except DatabaseInitializationTimeout:
        raise  # a second try would take as long again
    except Exception as e:
        if store_before_persist.AN_AGENT_MADE_IT in str(e) and dsn.startswith("sqlite:///"):
            # A home last used by an agent up to 2.8 (#1447).
            store_before_persist.set_aside(Path(dsn[len("sqlite:///") :]))
        elif _is_ios and ("operation not permitted" in str(e).lower() or "lock" in str(e).lower()):
            # On an iPhone there is one process, so a lock that can't be taken is nobody else's. One more try.
            logger.warning("iOS: the store could not be locked (%s), trying once more", e)
            try:
                from ciris_engine.logic.persistence._substrate import reset_engine  # one-wheel seam (#896)

                reset_engine()
            except Exception as reset_err:
                logger.debug("reset_engine() before retry failed (non-fatal): %s", reset_err)
        else:
            raise
        engine = _open()
    logger.info("ciris-persist Engine constructed (dsn=%s)", dsn)
    _register_agent_key(engine)

    graph_persistence.set_persist_engine(engine, dsn)

    # Before anything decides: the accord manifest's hybrid signature (A1),
    # which needs the engine to verify ML-DSA-65. Raises and stops startup on
    # a signature that fails; returns quietly while none ships yet.
    from ciris_engine.logic.utils.accord_manifest_hybrid import verify_accord_manifest_hybrid

    verify_accord_manifest_hybrid(engine)
