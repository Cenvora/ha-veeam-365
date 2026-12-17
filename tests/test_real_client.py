"""End to end through the real veeam-365 VeeamClient, against a local HTTP server.

The other behavioural tests replace the client. These keep it, so they cover what the
integration actually depends on: how the Rust core authenticates, what it raises, and the
live failure: recovering from a session the server rejects mid-use with an empty body,
which used to wedge every poll with "Expecting value: line 1 column 1 (char 0)".
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiohttp import web
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.veeam_365 import sdk as sdk_module
from custom_components.veeam_365.const import DOMAIN

from .conftest import ENTRY_DATA, copy_job_json, job_json, license_json, local_repo_json


def _json(status: int, body: Any) -> web.Response:
    return web.Response(status=status, text=json.dumps(body), content_type="application/json")


class Server:
    """Answers the v8 endpoints the integration polls."""

    def __init__(self) -> None:
        self.tokens_issued = 0
        self.reject_next_jobs = 0
        self.refuse_login = False
        self.requests: list[str] = []

    async def handle(self, request: web.Request) -> web.Response:
        path = request.path
        self.requests.append(f"{request.method} {path}")

        if path == "/v8/token":
            if self.refuse_login:
                return _json(400, {"message": "Invalid credentials"})
            self.tokens_issued += 1
            return _json(
                200,
                {
                    "access_token": f"token-{self.tokens_issued}",
                    "refresh_token": "refresh",
                    "token_type": "bearer",
                    "expires_in": 3600,
                    ".issued": "2026-09-28T00:00:00+00:00",
                    ".expires": "2026-09-28T01:00:00+00:00",
                },
            )

        if path == "/v8/Jobs" and self.reject_next_jobs:
            # How VB365 answers a token it no longer accepts: 401 with an empty body
            self.reject_next_jobs -= 1
            return web.Response(status=401)

        pages = {
            "/v8/Jobs": [job_json()],
            "/v8/CopyJobs": [copy_job_json()],
            "/v8/BackupRepositories": [local_repo_json()],
        }
        if path in pages:
            offset = int(request.query.get("offset", 0))
            limit = int(request.query.get("limit", 30))
            items = pages[path][offset : offset + limit]
            return _json(200, {"offset": offset, "limit": limit, "results": items})
        if path == "/v8/ServiceInstance":
            return _json(200, {"version": "8.1.0.305"})
        if path == "/v8/License":
            return _json(200, license_json())
        if path == "/v8/License/AutoUpdate":
            return _json(200, {"isEnabled": False})
        return _json(404, {"message": "not found"})


@pytest.fixture
async def server(socket_enabled, monkeypatch) -> AsyncIterator[Server]:
    """Serve Server on 127.0.0.1 and point the integration's client at it."""
    server = Server()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]

    def create_client(sdk, data):
        return sdk.client_class(
            base_url=f"http://127.0.0.1:{port}",
            username=data["username"],
            password=data["password"],
            api_version=sdk.api_module,
            verify_tls=True,
            timeout=sdk_module.REQUEST_TIMEOUT,
        )

    monkeypatch.setattr("custom_components.veeam_365.create_client", create_client)
    yield server
    await runner.cleanup()


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), unique_id="veeam:4443")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_polls_through_the_real_client(hass: HomeAssistant, server: Server) -> None:

    entry = await _setup(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.vb365_job_daily_mail_last_status").state == "Success"
    assert "GET /v8/Jobs" in server.requests
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_rejected_session_recovers_within_the_same_poll(
    hass: HomeAssistant, server: Server
) -> None:
    """The live wedge: every poll failed until Home Assistant was restarted."""
    entry = await _setup(hass)
    assert server.tokens_issued == 1

    server.reject_next_jobs = 1
    coordinator = entry.runtime_data["coordinator"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert server.tokens_issued == 2, "the retry should get a fresh token"
    assert hass.states.get("binary_sensor.vb365_server_veeam_example_com_connected").state == (
        STATE_ON
    )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_refused_login_is_retried(hass: HomeAssistant, server: Server) -> None:
    """The first refusal may be a server still starting up, so setup is retried."""
    server.refuse_login = True

    entry = await _setup(hass)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not any(
        flow["context"]["source"] == SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress()
    )
