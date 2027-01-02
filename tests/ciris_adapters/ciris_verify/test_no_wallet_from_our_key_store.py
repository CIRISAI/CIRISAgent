"""The agent ships no wallet backed by its own key store.

The owner, 2027-01-01: wallet support is dropped, and the spending gate (the budget envelope) stays for a wallet of
somebody else's. The Verify bindings still offered eight functions that derived a secp256k1 key from the agent's own
signing key and signed EVM transactions with it. Nothing called them. They are gone (CIRISAgent#1575); this keeps them
gone.
"""

import inspect

from ciris_adapters.ciris_verify.ffi_bindings import client as bindings

GONE = (
    "get_wallet_info",
    "derive_secp256k1_pubkey",
    "get_evm_address",
    "get_evm_address_checksummed",
    "sign_secp256k1",
    "sign_evm_transaction",
    "sign_typed_data",
    "recover_evm_address",
)


def _classes():
    return [cls for _, cls in inspect.getmembers(bindings, inspect.isclass) if cls.__module__ == bindings.__name__]


def test_the_bindings_offer_no_wallet_function() -> None:
    classes = _classes()
    assert any(hasattr(cls, "sign_with_named_key") for cls in classes), "the client class was not found"
    for cls in classes:
        for name in GONE:
            assert not hasattr(cls, name), f"{cls.__name__}.{name}"


def test_the_bindings_ask_the_library_for_no_wallet_function() -> None:
    source = inspect.getsource(bindings).lower()
    for word in ("secp256k1", "evm", "wallet"):
        assert word not in source, word
