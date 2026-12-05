"""A refresh revokes the token it was called with (CIRISServer#431, server 0.6): the SDK must switch to the new one."""

from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

from ciris_sdk.resources.auth import AuthResource


class _Store:
    def __init__(self, held: Optional[str]) -> None:
        self.held = held

    def get_api_key(self, base_url: str) -> Optional[str]:
        return self.held

    def store_api_key(self, key: str, base_url: str) -> None:
        self.held = key


class _Transport:
    base_url = "http://node:4243"

    def __init__(self, held: Optional[str]) -> None:
        self.api_key = "old-token"
        self.auth_store = _Store(held)

    def set_api_key(self, api_key: Optional[str], persist: bool = True) -> None:
        self.api_key = api_key
        if persist and api_key:
            self.auth_store.store_api_key(api_key, self.base_url)

    async def request(self, method: str, path: str, json: Dict[str, Any]) -> Dict[str, Any]:
        assert (method, path) == ("POST", "/v1/auth/refresh")
        return {"access_token": "new-token", "token_type": "Bearer", "expires_in": 3600, "user_id": "u", "role": "ADMIN"}


@pytest.mark.asyncio
@pytest.mark.parametrize("held, stored_after", [(None, None), ("old-token", "new-token")])
async def test_refresh_switches_to_the_new_token(held: Optional[str], stored_after: Optional[str]) -> None:
    transport = _Transport(held)
    result = await AuthResource(transport).refresh_token()  # type: ignore[arg-type]
    assert result.access_token == "new-token"
    assert transport.api_key == "new-token", "the old bearer is revoked; keeping it means every later call is a 401"
    assert transport.auth_store.held == stored_after
