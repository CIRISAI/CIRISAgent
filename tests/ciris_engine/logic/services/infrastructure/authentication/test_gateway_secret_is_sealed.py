"""The gateway secret is sealed by the secrets store's master key, where the hardware holds that key.

Until 3.1.6 the secret's file was locked with a key made from the machine's id and its host name, and both lie on the
same disk. On a machine with a TPM or a keystore the secrets master key is held by it, so a file sealed with that key
opens on this machine only.

On a machine WITHOUT a key store the master key lives in the memory of one process and is a new one at every start. A
file sealed with it opens until the next restart and never again, so there the older file stays. The first form of
this change sealed everywhere; a home started twice with the real substrate showed it, and
`test_a_machine_without_a_key_store_keeps_its_secret_over_a_restart` is that case.

The substrate is stood in for by `Substrate`, which keeps its rules: an envelope opens only under the master key that
is active, the envelope does not say which key locked it, a software master key is new at every start, and the move to
the hardware gives the same key every time.
"""

import asyncio
import base64
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Callable, Dict, List, Tuple

import pytest

from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.secrets import service as secrets_module
from ciris_engine.logic.secrets.service import SecretsService
from ciris_engine.logic.services.infrastructure.authentication import service as auth_module
from ciris_engine.logic.services.infrastructure.authentication.service import (
    OLDER_GATEWAY_SECRET,
    PLAIN_GATEWAY_SECRET,
    SEALED_GATEWAY_SECRET,
    AuthenticationService,
)
from ciris_engine.logic.services.lifecycle.time import TimeService


class Substrate:
    """The substrate's secrets surface, as far as the gateway secret uses it."""

    def __init__(self) -> None:
        self.hardware = ""  # the key the machine's TPM or keystore gives; none: a machine without a key store
        self.answers = True  # False: the hardware is there, and can't be reached in this start
        self.works = True  # False: this process has no master key at all (a tool beside the running agent)
        self.seals = True
        self.moves = 0  # of the whole store under the hardware's key
        self._starts = 0
        self.key = ""
        self._made: Dict[str, Tuple[str, str]] = {}
        self.restart()

    def restart(self) -> None:
        """What a start finds: the hardware's key if the store moved to it before, else a new key in memory."""
        self._starts += 1
        if not (self.hardware and self.key == self.hardware):
            self.key = f"in memory, start {self._starts}"

    def _reachable(self) -> bool:
        return self.answers or self.key != self.hardware

    def secrets_test_encryption(self) -> bool:
        if not self._reachable():
            raise RuntimeError("hardware key path unavailable: secure storage init failed")
        return self.works

    def secrets_get_service_stats(self) -> str:
        held = bool(self.hardware) and self.key == self.hardware and self._reachable()
        return json.dumps({"hardware_key_active": held})

    def secrets_rotate_master_key(self, _bytes: None, _who: str) -> str:
        return f"in memory, start {self._starts}"

    def secrets_reencrypt_all(self, key: str, _who: str) -> None:
        self.key = key

    def secrets_encrypt(self, plaintext: str) -> str:
        if not self.seals:
            raise RuntimeError("secrets_encrypt: the master key is not there")
        envelope = secrets.token_urlsafe(24)
        self._made[envelope] = (self.key, plaintext)
        return envelope

    def secrets_decrypt(self, envelope: str) -> str:
        key, plaintext = self._made.get(envelope, ("", ""))
        if key != self.key:
            raise ValueError("Permanent: the envelope does not open under the active master key")
        return plaintext

    def secrets_migrate_to_hardware_key(self, actor: str) -> None:
        if not self.hardware or not self.answers:
            raise RuntimeError("Permanent: hardware key path unavailable: no hardware-backed secure storage")
        self.key = self.hardware
        self.moves += 1

    def secrets_list_stored(self, limit: int, query: str) -> str:
        return "[]"


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Substrate:
    substrate = Substrate()
    monkeypatch.setattr(graph, "get_persist_engine", lambda: substrate)
    monkeypatch.setattr(secrets_module, "_get_engine", lambda: substrate)
    return substrate


@pytest.fixture
def start(engine: Substrate, tmp_path: Path) -> Callable[[], AuthenticationService]:
    """A start of the agent on the same home, as the initializer wires it: the secrets service, the authentication
    service, and then the store's try to move to the hardware key."""
    keys = tmp_path / "keys"
    keys.mkdir()
    started: List[AuthenticationService] = []

    def once() -> AuthenticationService:
        if started:
            engine.restart()
        secrets_service = SecretsService(time_service=TimeService())
        service = AuthenticationService(str(tmp_path / "auth.db"), TimeService(), str(keys))
        secrets_service.while_hardware_holds_the_key(service.seal_gateway_secret)
        asyncio.run(secrets_service.migrate_to_hardware_key())
        started.append(service)
        return service

    return once


def files(service: AuthenticationService) -> Dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(service.key_dir.iterdir())}


def test_a_machine_without_a_key_store_keeps_its_secret_over_a_restart(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    """A container, a rented server, a computer without a TPM: nobody is signed out by a restart."""
    first = start()
    assert len(first.gateway_secret) == 32
    assert sorted(files(first)) == [OLDER_GATEWAY_SECRET]

    second = start()
    assert second.gateway_secret == first.gateway_secret
    assert start().gateway_secret == first.gateway_secret
    assert sorted(files(second)) == [OLDER_GATEWAY_SECRET]


def test_a_machine_with_a_key_store_seals_the_secret_at_its_first_start(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    engine.hardware = "the TPM's"
    first = start()
    assert sorted(files(first)) == [SEALED_GATEWAY_SECRET]
    sealed = first.key_dir / SEALED_GATEWAY_SECRET
    assert stat.S_IMODE(sealed.stat().st_mode) == 0o600
    assert first.gateway_secret not in sealed.read_bytes()
    assert base64.b64encode(first.gateway_secret) not in sealed.read_bytes()

    second = start()
    assert second.gateway_secret == first.gateway_secret
    assert sorted(files(second)) == [SEALED_GATEWAY_SECRET]


def test_a_home_from_before_keeps_its_secret_when_it_is_sealed(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    before = start()  # as every version before did: the older file
    assert sorted(files(before)) == [OLDER_GATEWAY_SECRET]

    engine.hardware = "the TPM's"
    after = start()
    assert after.gateway_secret == before.gateway_secret  # nobody is signed out by the change
    assert sorted(files(after)) == [SEALED_GATEWAY_SECRET]
    assert start().gateway_secret == before.gateway_secret


@pytest.mark.parametrize("hardware, kept_in", [("", OLDER_GATEWAY_SECRET), ("the TPM's", SEALED_GATEWAY_SECRET)])
def test_a_plain_secret_of_long_ago_is_locked(
    engine: Substrate, start: Callable[[], AuthenticationService], tmp_path: Path, hardware: str, kept_in: str
) -> None:
    kept = os.urandom(32)
    (tmp_path / "keys" / PLAIN_GATEWAY_SECRET).write_bytes(kept)
    engine.hardware = hardware

    service = start()
    assert service.gateway_secret == kept
    assert sorted(files(service)) == [kept_in]


def test_a_home_moved_to_a_machine_without_a_key_store(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    """The sealed file cannot open there. The older form takes over and holds from then on."""
    engine.hardware = "the TPM's"
    first = start()

    engine.hardware = ""
    engine.key = "of another machine"
    second = start()
    assert len(second.gateway_secret) == 32
    assert second.gateway_secret != first.gateway_secret
    assert sorted(files(second)) == [OLDER_GATEWAY_SECRET]  # what does not open is gone, as in the store itself
    assert start().gateway_secret == second.gateway_secret


def test_a_home_moved_to_another_machine_with_a_key_store(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    engine.hardware = "the TPM's"
    first = start()

    engine.hardware = "another machine's TPM"
    engine.key = "of another machine"
    second = start()
    assert second.gateway_secret != first.gateway_secret
    assert sorted(files(second)) == [SEALED_GATEWAY_SECRET]
    assert start().gateway_secret == second.gateway_secret


def test_a_process_without_the_master_key_leaves_a_sealed_secret_alone(
    engine: Substrate, start: Callable[[], AuthenticationService], tmp_path: Path
) -> None:
    engine.hardware = "the TPM's"
    running = start()
    as_it_was = files(running)

    engine.works = False
    tool = AuthenticationService(str(tmp_path / "auth.db"), TimeService(), str(tmp_path / "keys"))
    assert tool.gateway_secret != running.gateway_secret
    tool.seal_gateway_secret()  # nothing to seal with: nothing happens
    assert files(tool) == as_it_was

    engine.works = True
    assert start().gateway_secret == running.gateway_secret


def test_when_sealing_fails_the_older_file_keeps_the_secret(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    engine.hardware = "the TPM's"
    engine.seals = False
    first = start()
    assert sorted(files(first)) == [OLDER_GATEWAY_SECRET]  # and no half-written file beside it
    assert start().gateway_secret == first.gateway_secret

    engine.seals = True
    later = start()
    assert later.gateway_secret == first.gateway_secret
    assert sorted(files(later)) == [SEALED_GATEWAY_SECRET]


def test_one_start_that_cannot_reach_the_hardware_loses_nothing(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    """People sign in again for that one run. The start after it has the secret of before, and so their old sign-ins."""
    engine.hardware = "the TPM's"
    first = start()
    as_it_was = files(first)

    engine.answers = False
    without = start()
    assert without.gateway_secret != first.gateway_secret
    assert files(without) == as_it_was

    engine.answers = True
    assert start().gateway_secret == first.gateway_secret


def test_the_store_moves_and_the_secret_is_sealed_once(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    engine.hardware = "the TPM's"
    as_it_was = files(start())
    assert files(start()) == as_it_was
    assert files(start()) == as_it_was
    assert engine.moves == 1


@pytest.mark.parametrize("damage", [b"", b"not an envelope of this store\n", b"\xff\xfe\x00not text"])
def test_a_sealed_file_that_does_not_open_gives_way(
    engine: Substrate, start: Callable[[], AuthenticationService], damage: bytes
) -> None:
    engine.hardware = "the TPM's"
    first = start()
    (first.key_dir / SEALED_GATEWAY_SECRET).write_bytes(damage)

    second = start()
    assert len(second.gateway_secret) == 32
    assert second.gateway_secret != first.gateway_secret
    assert sorted(files(second)) == [SEALED_GATEWAY_SECRET]  # the new one, sealed after the move
    assert start().gateway_secret == second.gateway_secret


def test_a_sealed_secret_of_another_length_is_not_used(
    engine: Substrate, start: Callable[[], AuthenticationService]
) -> None:
    engine.hardware = "the TPM's"
    first = start()
    short = engine.secrets_encrypt(base64.b64encode(b"sixteen bytes!!!").decode("ascii"))
    (first.key_dir / SEALED_GATEWAY_SECRET).write_text(short + "\n", encoding="ascii")

    assert len(start().gateway_secret) == 32


class TestWhichEngineSeals:
    """`_secrets_engine` itself: an engine only when its master key can lock right now."""

    def given(self, monkeypatch: pytest.MonkeyPatch, engine: object) -> None:
        monkeypatch.setattr(graph, "get_persist_engine", lambda: engine)

    def test_an_engine_whose_master_key_locks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        substrate = Substrate()
        self.given(monkeypatch, substrate)
        assert auth_module._secrets_engine() is substrate

    def test_no_engine_in_this_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.given(monkeypatch, None)
        assert auth_module._secrets_engine() is None

    def test_no_master_key_yet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        substrate = Substrate()
        substrate.works = False
        self.given(monkeypatch, substrate)
        assert auth_module._secrets_engine() is None

    def test_a_store_that_cannot_be_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Broken:
            def secrets_test_encryption(self) -> bool:
                raise RuntimeError("the store is closed")

        self.given(monkeypatch, Broken())
        assert auth_module._secrets_engine() is None


class TestWhileTheHardwareHoldsTheKey:
    """The secrets service tells whoever keeps an envelope of its own, at each start."""

    def test_every_step_runs_in_the_order_given(self, engine: Substrate) -> None:
        engine.hardware = "the TPM's"
        service = SecretsService(time_service=TimeService())
        ran: List[str] = []
        service.while_hardware_holds_the_key(lambda: ran.append(f"first, under {engine.key}"))
        service.while_hardware_holds_the_key(lambda: ran.append("second"))

        assert asyncio.run(service.migrate_to_hardware_key()) is True
        assert ran == ["first, under the TPM's", "second"]  # the first step already sees the hardware's key
        assert asyncio.run(service.migrate_to_hardware_key()) is True
        assert len(ran) == 4, "also in a start that finds the store there already"

    def test_no_step_runs_on_a_machine_without_a_key_store(self, engine: Substrate) -> None:
        service = SecretsService(time_service=TimeService())
        ran: List[str] = []
        service.while_hardware_holds_the_key(lambda: ran.append("ran"))

        assert asyncio.run(service.migrate_to_hardware_key()) is False
        assert ran == []

    def test_a_step_that_fails_stops_neither_the_next_nor_the_move(self, engine: Substrate) -> None:
        engine.hardware = "the TPM's"
        service = SecretsService(time_service=TimeService())
        ran: List[str] = []

        def fails() -> None:
            raise OSError("the disk is full")

        service.while_hardware_holds_the_key(fails)
        service.while_hardware_holds_the_key(lambda: ran.append("the next one"))

        assert asyncio.run(service.migrate_to_hardware_key()) is True
        assert ran == ["the next one"]
