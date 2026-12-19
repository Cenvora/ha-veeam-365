"""The SDK's secure defaults (redirects refused, bodies capped) and their opt-outs."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.veeam_365 import sdk as sdk_module
from custom_components.veeam_365.const import DOMAIN, MAX_RESPONSE_BYTES
from custom_components.veeam_365.sdk import SdkClient, create_client

from .conftest import ENTRY_DATA, FakeServer

CONNECTION = {"host": "veeam.example.com", "port": 4443, "username": "admin", "password": "secret"}


def built_kwargs(data: dict[str, Any]) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    stub = SimpleNamespace(
        api_module="v8", client_class=lambda **kwargs: captured.update(kwargs) or object()
    )
    create_client(stub, data)
    return captured


def test_guards_default_to_secure() -> None:
    kwargs = built_kwargs(CONNECTION)

    assert kwargs["follow_redirects"] is False
    assert kwargs["max_response_bytes"] == MAX_RESPONSE_BYTES == 16 * 1024 * 1024


def test_follow_redirects_opt_out() -> None:
    assert built_kwargs({**CONNECTION, "follow_redirects": True})["follow_redirects"] is True


def test_unlimited_response_size_opt_out_is_zero() -> None:
    kwargs = built_kwargs({**CONNECTION, "unlimited_response_size": True})

    assert kwargs["max_response_bytes"] == 0


def test_explicit_false_keeps_the_guards() -> None:
    kwargs = built_kwargs(
        {**CONNECTION, "follow_redirects": False, "unlimited_response_size": False}
    )

    assert kwargs["follow_redirects"] is False
    assert kwargs["max_response_bytes"] == MAX_RESPONSE_BYTES


async def test_sdk_client_passes_guards_to_veeam_client(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class StubVeeamClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        async def connect(self) -> None:
            return None

    monkeypatch.setattr(sdk_module, "VeeamClient", StubVeeamClient)
    client = SdkClient(
        base_url="https://x:4443",
        username="u",
        password="p",
        api_version="v8",
        verify_tls=True,
        timeout=1.0,
        follow_redirects=True,
        max_response_bytes=0,
    )
    await client.connect()

    assert captured["follow_redirects"] is True
    assert captured["max_response_bytes"] == 0


async def test_setup_uses_secure_defaults(hass: HomeAssistant, server: FakeServer) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data=dict(ENTRY_DATA), unique_id="veeam.example.com:4443"
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    kwargs = server.clients[-1].kwargs
    assert kwargs["follow_redirects"] is False
    assert kwargs["max_response_bytes"] == MAX_RESPONSE_BYTES


async def test_setup_reads_entry_data(hass: HomeAssistant, server: FakeServer) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, "follow_redirects": True, "unlimited_response_size": True},
        unique_id="veeam.example.com:4443",
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    kwargs = server.clients[-1].kwargs
    assert kwargs["follow_redirects"] is True
    assert kwargs["max_response_bytes"] == 0


async def test_options_win_over_entry_data(hass: HomeAssistant, server: FakeServer) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, "follow_redirects": False, "unlimited_response_size": False},
        options={"follow_redirects": True, "unlimited_response_size": True},
        unique_id="veeam.example.com:4443",
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    kwargs = server.clients[-1].kwargs
    assert kwargs["follow_redirects"] is True
    assert kwargs["max_response_bytes"] == 0
