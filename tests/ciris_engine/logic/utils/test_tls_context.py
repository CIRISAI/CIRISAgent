"""The CA bundle is read once, in a thread, and never by the event loop.

A stack dump from a phone on 3.0.9 has the loop thread inside httpx's
`load_ssl_context_verify`, under `TelemetryExportScheduler.start`: every
`httpx.AsyncClient()` reads and parses the whole CA bundle on the thread that
constructs it, and the agent constructs its clients on the loop.

These tests watch the calls that do that reading (`ssl.create_default_context`,
`SSLContext.load_verify_locations` and the two default-path loaders) and note
which thread made each one. The first test is the watcher's own negative: a
client given no context is seen loading roots on the loop, so a silent watcher
cannot pass for a fixed agent.
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import ssl
import threading
from pathlib import Path
from typing import Callable, Iterator, List, Tuple

import httpx
import pytest

from ciris_engine.logic.utils import tls_context
from ciris_engine.logic.utils.tls_context import prepare_in_background, shared_ssl_context

REPO = Path(__file__).resolve().parents[4]
PACKAGES = ("ciris_engine", "ciris_adapters")


@pytest.fixture(autouse=True)
def _fresh_context(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    tls_context.reset_for_tests()
    yield
    tls_context.reset_for_tests()


@pytest.fixture
def root_loads(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, int]]:
    """(what, thread id) for every call that reads trust roots, from now on."""
    seen: List[Tuple[str, int]] = []

    def watch(owner: object, name: str) -> None:
        original: Callable[..., object] = getattr(owner, name)

        def watched(*args: object, **kwargs: object) -> object:
            seen.append((name, threading.get_ident()))
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)

    watch(ssl, "create_default_context")
    for method in ("load_verify_locations", "load_default_certs", "set_default_verify_paths"):
        watch(ssl.SSLContext, method)
    return seen


def _on_this_thread(seen: List[Tuple[str, int]]) -> List[str]:
    return [what for what, thread in seen if thread == threading.get_ident()]


# ── the watcher sees the fault ──────────────────────────────────────────────


def test_a_client_given_no_context_reads_the_roots_on_the_loop(root_loads: List[Tuple[str, int]]) -> None:
    """The negative: this is what every client did before, and the watcher catches it."""

    async def scenario() -> List[str]:
        client = httpx.AsyncClient(timeout=30.0)
        await client.aclose()
        return _on_this_thread(root_loads)

    assert asyncio.run(scenario()), "httpx built a TLS context without reading any roots: the watcher is blind"


# ── the agent's clients do not ──────────────────────────────────────────────


def test_the_startup_clients_read_no_roots_on_the_loop(
    root_loads: List[Tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.adapters.api.routes.telemetry_export_scheduler import TelemetryExportScheduler
    from ciris_engine.logic.services.infrastructure.resource_monitor.ciris_billing_provider import CIRISBillingProvider
    from ciris_engine.logic.services.runtime.llm_service.anthropic_http import AnthropicHTTPClient
    from ciris_engine.logic.services.runtime.llm_service.service import openai_http_client
    from ciris_engine.logic.utils.graphql_context_provider import GraphQLClient

    # The billing provider skips its client under these two; the test wants it built.
    monkeypatch.delenv("CIRIS_IMPORT_MODE", raising=False)
    monkeypatch.delenv("CIRIS_MOCK_LLM", raising=False)
    # aiohttp builds a context of its own when it is first imported, once per
    # process and from the system's roots. That is not a client being built.
    root_loads.clear()

    async def scenario() -> List[str]:
        # What CIRISRuntime does at the start of initialization: a thread reads the bundle.
        thread = prepare_in_background()
        await asyncio.to_thread(thread.join)
        assert root_loads and all(t == thread.ident for _, t in root_loads)

        # The site in the phone's dump: adapter start, on the loop.
        scheduler = TelemetryExportScheduler(telemetry_service=None, config_service=None, check_interval=3600)
        await scheduler.start()
        await scheduler.stop()

        billing = CIRISBillingProvider(api_key="test-key")
        await billing.start()
        await billing.stop()

        llm = openai_http_client(30)
        assert llm is not None
        await llm.aclose()

        await AnthropicHTTPClient("test-key", timeout=30)._client().aclose()
        await GraphQLClient("https://localhost:1/graphql")._client.aclose()
        return _on_this_thread(root_loads)

    assert asyncio.run(scenario()) == []


def test_the_openai_sdk_client_is_given_the_shared_context(root_loads: List[Tuple[str, int]]) -> None:
    """The LLM service's own construction: AsyncOpenAI builds no TLS context of its own."""
    from openai import AsyncOpenAI

    from ciris_engine.logic.services.runtime.llm_service.service import openai_http_client

    shared_ssl_context()
    root_loads.clear()

    async def scenario() -> List[str]:
        http = openai_http_client(30)
        client = AsyncOpenAI(api_key="test-key", base_url="https://llm.invalid/v1", timeout=30, http_client=http)
        assert client._client is http
        # The SDK's own defaults, not httpx's: it follows redirects and has its own pool limits.
        assert http is not None and http.follow_redirects is True
        await client.close()
        return _on_this_thread(root_loads)

    assert asyncio.run(scenario()) == []


def test_an_sdk_without_its_default_client_class_still_gets_the_shared_context(
    root_loads: List[Tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """openai 1.12.0, which the Android build pins, has no DefaultAsyncHttpxClient."""
    import openai
    import openai._constants as constants

    from ciris_engine.logic.services.runtime.llm_service.service import openai_http_client

    limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
    monkeypatch.delattr(openai, "DefaultAsyncHttpxClient")
    monkeypatch.setattr(constants, "DEFAULT_LIMITS", limits, raising=False)
    shared_ssl_context()
    root_loads.clear()

    async def scenario() -> List[str]:
        http = openai_http_client(30)
        assert http is not None and http.follow_redirects is True and http.timeout == httpx.Timeout(30)
        await http.aclose()
        return _on_this_thread(root_loads)

    assert asyncio.run(scenario()) == []

    # And with neither readable, the SDK is left to build its own client.
    monkeypatch.delattr(constants, "DEFAULT_LIMITS")
    assert openai_http_client(30) is None


# ── one build ───────────────────────────────────────────────────────────────


def test_many_callers_at_once_cause_one_build(monkeypatch: pytest.MonkeyPatch) -> None:
    builds: List[int] = []
    real_build = tls_context._build
    go = threading.Event()

    def counted() -> ssl.SSLContext:
        builds.append(threading.get_ident())
        go.wait(5)
        return real_build()

    monkeypatch.setattr(tls_context, "_build", counted)
    got: List[ssl.SSLContext] = []
    threads = [threading.Thread(target=lambda: got.append(shared_ssl_context())) for _ in range(8)]
    for t in threads:
        t.start()
    go.set()
    for t in threads:
        t.join(10)
    assert len(builds) == 1
    assert len(got) == 8 and all(c is got[0] for c in got)
    assert shared_ssl_context() is got[0]


# ── trust is unchanged ──────────────────────────────────────────────────────


def _roots(context: ssl.SSLContext) -> set[bytes]:
    return set(context.get_ca_certs(binary_form=True))


def test_the_shared_context_verifies_with_the_roots_httpx_uses_by_default() -> None:
    shared = shared_ssl_context()
    default = httpx.create_ssl_context()
    assert shared.verify_mode == ssl.CERT_REQUIRED and shared.check_hostname is True
    assert _roots(shared) == _roots(default) and len(_roots(shared)) > 50
    assert shared.minimum_version == default.minimum_version
    assert shared.options == default.options


def test_a_trust_variable_set_later_still_takes_effect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx read SSL_CERT_FILE each time a client was built; a .env loaded after startup must still count."""
    import certifi

    first = shared_ssl_context()
    bundle = Path(certifi.where()).read_text()
    one = bundle[bundle.index("-----BEGIN CERTIFICATE-----") : bundle.index("-----END CERTIFICATE-----") + 25]
    only = tmp_path / "one-root.pem"
    only.write_text(one + "\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(only))
    second = shared_ssl_context()
    assert second is not first and len(_roots(second)) == 1
    assert second.verify_mode == ssl.CERT_REQUIRED
    monkeypatch.delenv("SSL_CERT_FILE")
    assert len(_roots(shared_ssl_context())) > 50


def _self_signed(tmp_path: Path) -> Tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


def test_a_server_with_an_untrusted_certificate_is_refused(tmp_path: Path) -> None:
    """Verification is on: a real handshake with a certificate no root signed fails."""
    import socket

    cert_path, key_path = _self_signed(tmp_path)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(str(cert_path), str(key_path))
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                try:
                    server_context.wrap_socket(conn, server_side=True).close()
                except (ssl.SSLError, OSError):
                    pass
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5, verify=shared_ssl_context()) as client:
            with pytest.raises(httpx.ConnectError) as refused:
                client.get(f"https://localhost:{port}/")
        assert "CERTIFICATE_VERIFY_FAILED" in str(refused.value)
    finally:
        listener.close()
        thread.join(5)


# ── every site, not one ─────────────────────────────────────────────────────


def _calls() -> Iterator[Tuple[str, ast.Call]]:
    for package in PACKAGES:
        for path in sorted((REPO / package).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "httpx" not in source and "verify" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call):
                    yield f"{path.relative_to(REPO)}:{node.lineno}", node


def _is_httpx_client(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr in ("AsyncClient", "Client") and isinstance(func.value, ast.Name) and func.value.id == "httpx"
    return isinstance(func, ast.Name) and func.id in ("AsyncClient", "DefaultAsyncHttpxClient")


def test_every_httpx_client_the_agent_builds_is_given_the_shared_context() -> None:
    missing = []
    found = 0
    for where, call in _calls():
        if not _is_httpx_client(call):
            continue
        found += 1
        verify = next((k.value for k in call.keywords if k.arg == "verify"), None)
        shared = isinstance(verify, ast.Call) and getattr(verify.func, "id", "") == "shared_ssl_context"
        named = isinstance(verify, ast.Name) and verify.id == "context"  # openai_http_client's local
        if not (shared or named):
            missing.append(where)
    assert found >= 20, f"only {found} client constructions found: the sweep is not reading the code"
    assert missing == [], "httpx clients built without verify=shared_ssl_context(): " + ", ".join(missing)


def test_no_call_in_the_agent_turns_verification_off() -> None:
    off = [
        where
        for where, call in _calls()
        for k in call.keywords
        if k.arg in ("verify", "verify_ssl", "ssl") and isinstance(k.value, ast.Constant) and k.value.value is False
    ]
    assert off == [], "certificate verification turned off at: " + ", ".join(off)
