"""Polling the Veeam Backup for Microsoft 365 REST API.

Error handling, in one place:

* ``AuthError`` — the password login was refused. The SDK has already fallen
  back from the refresh grant to the password. A server that is still starting refuses
  good credentials too, so this fails the poll until refusals have lasted
  ``auth_grace.AUTH_GRACE``; only then does ``ConfigEntryAuthFailed`` start reauth.
* ``SessionError`` — the server rejected the session mid-use. The SDK has dropped it and
  the next call logs in again, so the poll is retried once straight away (every call here
  is a read, so retrying is safe). A second rejection fails the update; the next poll
  starts from a fresh login again.
* Transport errors and timeouts — the server is unreachable: ``UpdateFailed``.
* An endpoint that answers with an error, or with something that does not parse — that
  endpoint is marked failed in ``data["fetch_ok"]`` and keeps its previous data, so its
  entities go unavailable instead of silently reporting an empty collection, and nothing is
  pruned on its account. When the jobs endpoint fails, or every endpoint does, the update
  fails as a whole.
* One item that does not parse is skipped and logged; the rest of its endpoint survives.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from enum import Enum
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .auth_grace import auth_accepted, auth_refusal_is_final
from .const import (
    DOMAIN,
    EVENTS_WAIT_SECONDS,
    JOB_SESSIONS_LOOKBACK_HOURS,
    JOB_SESSIONS_OVERLAP_MINUTES,
    MAX_PAGES,
    PAGE_LIMIT,
    PROTECTED_COUNT_INTERVAL,
    PROTECTED_COUNT_TIMEOUT,
    UPDATE_INTERVAL,
    UPDATE_TIMEOUT,
)
from .display import humanize
from .licensing import (
    LICENSE_EXPIRED,
    LICENSE_EXPIRING,
    describe_license,
    license_expiration,
    unsupported_license_reason,
)
from .sdk import AuthError, Error, Model, SessionError, TransportError, VeeamError, VeeamSdk, wrap

_LOGGER = logging.getLogger(__name__)

# Coordinator data keys for each endpoint, and what an endpoint holds when it has never
# been fetched successfully
ENDPOINT_DEFAULTS: dict[str, Any] = {
    "jobs": [],
    "copy_jobs": [],
    "server_info": None,
    "license_info": None,
    "repositories": [],
    "proxies": [],
    "proxy_pools": [],
    "organizations": [],
    "organization_sync": {},
    "repository_maintenance": {},
    "job_sessions": {},
    "health": None,
}

# The server's own health report (NATS and the configuration database). API v8 only; on
# older versions it is not fetched at all rather than reported as a failing endpoint.
HEALTH_OPERATION = "health.health_get"

ORGANIZATIONS_OPERATION = "organization.organization_get"

# Backup proxy pools (v8). A pool reports only its name and description; which proxies are
# in it, and so how it is doing, comes from each proxy's proxyPoolId.
PROXY_POOLS_OPERATION = "proxy_pool.proxy_pool_get_proxy_pools"

# Organization cache synchronization state: every organization in one call from v8, one
# call per organization on v7, not at all on v6
SYNC_STATES_OPERATION = "organization_sync.organization_sync_get_states"
SYNC_STATE_OPERATION = "organization_sync.organization_sync_get_state"
LICENSING_OPERATION = (
    "organization_licensing_information.organization_licensing_information_get_license_count"
)


# What an organization protects, by the kind reported and the operation listing it (v8)
PROTECTED_OPERATIONS: dict[str, str] = {
    "users": "protected_data.protected_data_get_protected_users",
    "groups": "protected_data.protected_data_get_protected_groups",
    "sites": "protected_data.protected_data_get_protected_sites",
    "teams": "protected_data.protected_data_get_protected_teams",
}


# Repository maintenance sessions: VB365 suspends every operation on the repositories a
# session names while it is active. In the v8 API, but only served by VB365 8.6 and later —
# an older 8.x server answers the same API version without them.
MAINTENANCE_SESSIONS_OPERATION = (
    "repository_maintenance_session.repository_maintenance_sessions_get"
)
MAINTENANCE_MIN_SERVER_VERSION = (8, 6)
ACTIVE_MAINTENANCE_STATUSES = frozenset(
    {"Initialized", "Preparing", "Running", "Finishing", "Canceling", "Failing"}
)


# How recently the event feed must have answered for job sessions to be taken from it: a
# request it holds open, plus the time to the next one
EVENTS_HEALTHY_SECONDS = EVENTS_WAIT_SECONDS * 2 + 30

# Job sessions (v8). Every version lists them, but only v8 says which job a session belongs
# to and filters by status, which is what makes finding each job's latest session cheap.
JOB_SESSIONS_OPERATION = "job_session.job_session_get"
JOB_SESSION_OPERATION = "job_session.job_session_get_by_id"
RUNNING_SESSION_STATUSES = frozenset({"Running", "Queued"})


def supports_job_sessions(sdk: VeeamSdk) -> bool:
    return sdk.accepts(JOB_SESSIONS_OPERATION, "status")


def parse_version(text: str | None) -> tuple[int, ...] | None:
    """A product version such as "8.6.0.1004" as a tuple of numbers; None if unreadable."""
    if not text:
        return None
    parts: list[int] = []
    for part in str(text).strip().split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or None


def supports_repository_maintenance(sdk: VeeamSdk, server_version: tuple[int, ...] | None) -> bool:
    """Whether the API has maintenance sessions and the server is new enough to serve them.

    An unknown server version counts as too old: guessing wrong the other way would poll an
    endpoint that is not there on every update, and show entities that never work.
    """
    return (
        sdk.has_operation(MAINTENANCE_SESSIONS_OPERATION)
        and server_version is not None
        and server_version >= MAINTENANCE_MIN_SERVER_VERSION
    )


def supports_protected_counts(sdk: VeeamSdk) -> bool:
    """Whether this API version lists protected objects (v8)."""
    return all(sdk.has_operation(operation) for operation in PROTECTED_OPERATIONS.values())


def supports_proxy_pools(sdk: VeeamSdk) -> bool:
    """Whether this API version has proxy pools at all (v8)."""
    return sdk.has_operation(PROXY_POOLS_OPERATION)


def supports_organization_sync(sdk: VeeamSdk) -> bool:
    """Whether this API version reports organization sync state at all (v7 and later)."""
    return sdk.has_operation(SYNC_STATES_OPERATION) or sdk.has_operation(SYNC_STATE_OPERATION)


def reports_sync_progress(sdk: VeeamSdk) -> bool:
    """Whether it also reports the sync in progress or queued, and each part (v8)."""
    return sdk.has_operation(SYNC_STATES_OPERATION)


# Collections whose items become devices, keyed by data key
COLLECTIONS = ("jobs", "copy_jobs", "repositories", "proxies", "proxy_pools", "organizations")

# Errors that mean the server could not be reached or did not answer in time
TRANSPORT_ERRORS = (TransportError, OSError, TimeoutError)

# Errors raised while parsing a response or an item of one. JSONDecodeError is a
# ValueError, but the SDK reports a body it cannot decode as a VeeamError.
PARSE_ERRORS = (TypeError, ValueError, KeyError, AttributeError)

BYTES_PER_GIB = 1024**3


class EndpointError(Exception):
    """An endpoint answered, but with an error or something that is not its data."""


class EndpointUnsupported(Exception):
    """This server does not serve the endpoint, so it is not asked and nothing is failing."""


# ---------------------------------------------------------------------------
# Reading generated models
# ---------------------------------------------------------------------------


def is_missing(value: Any) -> bool:
    """Whether a model field is absent: None, or the generated UNSET sentinel."""
    return value is None or type(value).__name__ == "Unset"


def clean(value: Any, default: Any = None) -> Any:
    """A model field as a plain value: enums to their value, None/UNSET to ``default``.

    getattr(obj, name, default) does not do this: an absent field is UNSET, not missing, so
    the default never applies and UNSET leaks into sensor states.
    """
    if is_missing(value):
        return default
    if isinstance(value, Enum):
        return value.value
    return value


def field(obj: Any, name: str, default: Any = None) -> Any:
    """``clean(getattr(obj, name))`` — tolerant of fields an API version does not have."""
    return clean(getattr(obj, name, None), default)


def text_field(obj: Any, name: str, default: str | None = None) -> str | None:
    value = field(obj, name)
    if value is None:
        return default
    return str(value)


def id_field(obj: Any, name: str = "id") -> str | None:
    """An ID as a string. The SDK parses IDs as uuid.UUID, which never equals a string."""
    value = field(obj, name)
    if value is None or value == "":
        return None
    return str(value)


def bool_field(obj: Any, name: str) -> bool | None:
    value = field(obj, name)
    return None if value is None else bool(value)


def int_field(obj: Any, name: str) -> int | None:
    value = field(obj, name)
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def first_field(obj: Any, *names: str) -> Any:
    """The first of several field names that is present — names differ between versions."""
    for name in names:
        value = field(obj, name)
        if value is not None:
            return value
    return None


def is_error_response(response: Any) -> bool:
    """Whether an operation returned the server's error model instead of data."""
    return isinstance(response, Error)


def error_message(response: Any) -> str:
    """Describe an error model for a log line or an exception message."""
    message = text_field(response, "message")
    code = text_field(response, "error_code")
    if message and code:
        return f"{message} ({code})"
    return message or code or "the server returned an error without a message"


def describe_error(err: BaseException) -> str:
    """An exception for a log line. Some (TimeoutError) have no message."""
    text = str(err)
    return f"{type(err).__name__}: {text}" if text else repr(err)


def _first_error(group_error: BaseExceptionGroup) -> BaseException:
    """The error a TaskGroup of fetches stopped on: an AuthError if any, else the first."""
    for err in group_error.exceptions:
        if isinstance(err, AuthError):
            return err
    return group_error.exceptions[0]


# Per-organization and per-session reads run at once, this many at a time, so a server with
# hundreds of organizations is not hit with hundreds of requests in one go
MAX_CONCURRENT_READS = 8

T = TypeVar("T")
R = TypeVar("R")


async def _map_bounded(func: Callable[[T], Awaitable[R]], items: list[T]) -> list[R]:
    """func on every item, MAX_CONCURRENT_READS at a time; results in item order.

    The first error stops the rest and is raised (an AuthError if any), as a sequential loop
    would.
    """
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_READS)

    async def one(item: T) -> R:
        async with semaphore:
            return await func(item)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(one(item)) for item in items]
    except BaseExceptionGroup as group_error:
        raise _first_error(group_error) from None
    return [task.result() for task in tasks]


def collection_items(response: Any) -> list[Any]:
    """The items of a collection response.

    v6 and v7 return a plain list; v8 returns a page object with the items in .results.
    """
    if isinstance(response, list):
        return response
    results = getattr(response, "results", None)
    if isinstance(results, list):
        return results
    raise EndpointError(f"expected a collection, got {type(response).__name__}")


def _gib(value: int | None) -> float | None:
    return None if value is None else round(value / BYTES_PER_GIB, 2)


# ---------------------------------------------------------------------------
# Turning models into coordinator data
# ---------------------------------------------------------------------------


def parse_job(job: Any) -> dict[str, Any] | None:
    job_id = id_field(job)
    if job_id is None:
        return None
    backup_type = text_field(job, "backup_type")
    last_status = text_field(job, "last_status")
    # Both the readable label and the untouched API value: sensors show the first,
    # templates and automations match on the second
    return {
        "id": job_id,
        "name": text_field(job, "name", "Unknown Job"),
        "backup_type": humanize(backup_type, "Unknown"),
        "backup_type_raw": backup_type,
        "last_run": field(job, "last_run"),
        "next_run": field(job, "next_run"),
        # v6 does not report the last backup
        "last_backup": field(job, "last_backup"),
        "is_enabled": bool_field(job, "is_enabled"),
        "last_status": humanize(last_status, "Unknown"),
        "last_status_raw": last_status,
    }


def parse_copy_job(copy_job: Any) -> dict[str, Any] | None:
    copy_job_id = id_field(copy_job)
    if copy_job_id is None:
        return None
    last_status = text_field(copy_job, "last_status")
    return {
        "id": copy_job_id,
        "name": text_field(copy_job, "name", "Unknown Copy Job"),
        "backup_job_id": id_field(copy_job, "backup_job_id"),
        "last_run": field(copy_job, "last_run"),
        "last_backup": field(copy_job, "last_backup"),
        "is_enabled": bool_field(copy_job, "is_enabled"),
        "last_status": humanize(last_status, "Unknown"),
        "last_status_raw": last_status,
    }


def parse_repository(repo: Any, *, v8: bool = True) -> dict[str, Any] | None:
    repo_id = id_field(repo)
    if repo_id is None:
        return None

    # v8 nests the object storage; v6 and v7 only say whether there is one
    object_storage = field(repo, "object_storage")
    is_object_storage = (
        object_storage is not None or id_field(repo, "object_storage_id") is not None
    )

    capacity = int_field(repo, "capacity_bytes")
    free = int_field(repo, "free_space_bytes")
    used: int | None = None
    is_immutable = False
    immutability_days = None

    if object_storage is not None:
        storage_type = text_field(object_storage, "type_", "ObjectStorage")
        used = int_field(object_storage, "used_space_bytes")
        is_immutable = bool(field(object_storage, "enable_immutability", False))
        immutability_days = int_field(object_storage, "immutability_period_days")
    elif is_object_storage:
        storage_type = "ObjectStorage"
    else:
        storage_type = "Local"
        # A local (JET-based) repository reports its size and free space, not its usage
        if capacity is not None and free is not None:
            used = max(capacity - free, 0)

    retention_type = text_field(repo, "retention_type")
    is_out_of_sync = bool_field(repo, "is_out_of_sync")
    # Only v8 reports whether a repository is in the Invalid state
    is_out_of_order = bool_field(repo, "is_out_of_order") if v8 else None

    return {
        "id": repo_id,
        "name": text_field(repo, "name", "Unknown Repository"),
        "description": text_field(repo, "description", ""),
        "path": text_field(repo, "path", ""),
        "type": humanize(storage_type, "Unknown"),
        "type_raw": storage_type,
        "retention_type": humanize(retention_type, "Unknown"),
        "retention_type_raw": retention_type,
        "used_space_bytes": used,
        "used_space_gib": _gib(used),
        # For an object storage repository these describe its local cache
        "capacity_bytes": capacity,
        "free_space_bytes": free,
        "is_long_term": bool(field(repo, "is_long_term", False)),
        "is_immutable": is_immutable,
        "immutability_days": immutability_days,
        # Fields only v8 reports are None on older versions, so their sensors read unknown
        # rather than a guess
        "is_outdated": bool_field(repo, "is_outdated"),
        "is_out_of_sync": is_out_of_sync,
        "is_indexed": bool_field(repo, "is_indexed"),
        "is_out_of_order": is_out_of_order,
        "out_of_order_reason": text_field(repo, "out_of_order_reason"),
        # Derived for the binary sensors. "Cache in sync" is what is_out_of_sync reports —
        # it used to be presented as "Online". "Accessible" is the repository not being in
        # the Invalid state.
        "is_cache_in_sync": None if is_out_of_sync is None else not is_out_of_sync,
        "is_accessible": None if is_out_of_order is None else not is_out_of_order,
        # The pool whose proxies serve it (v8), if any
        "proxy_pool_id": id_field(repo, "proxy_pool_id"),
    }


def _percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def parse_proxy(proxy: Any, *, v8: bool = True) -> dict[str, Any] | None:
    proxy_id = id_field(proxy)
    if proxy_id is None:
        return None
    status = text_field(proxy, "status")
    maintenance = text_field(proxy, "maintenance_mode_state")
    operating_system = text_field(proxy, "operating_system")
    roles = field(proxy, "role") or []
    return {
        "id": proxy_id,
        # v7 and later also report the FQDN; the host name is what the console shows
        "name": first_field(proxy, "host_name", "fqdn") or "Unknown Proxy",
        "fqdn": text_field(proxy, "fqdn"),
        "description": text_field(proxy, "description", ""),
        "port": int_field(proxy, "port"),
        "is_online": None if status is None else status == "Online",
        "status_raw": status,
        # Whether this API version reports maintenance mode, usage and version at all (v8).
        # Decided by the API version rather than the values, so a v8 proxy that is offline
        # and reports none of them still gets its sensors, and older versions get none.
        "reports_details": v8,
        "maintenance_mode": humanize(maintenance, "Unknown"),
        "maintenance_mode_raw": maintenance,
        "cpu_usage_percent": _percent(field(proxy, "cpu_usage_percent")),
        "memory_usage_percent": _percent(field(proxy, "memory_usage_percent")),
        "version": text_field(proxy, "version"),
        "operating_system": humanize(operating_system, "Unknown"),
        "operating_system_raw": operating_system,
        "proxy_pool_id": id_field(proxy, "proxy_pool_id"),
        "roles": [str(clean(role)) for role in roles if not is_missing(role)],
    }


def parse_proxy_pool(pool: Any) -> dict[str, Any] | None:
    pool_id = id_field(pool)
    if pool_id is None:
        return None
    return {
        "id": pool_id,
        "name": text_field(pool, "name", "Unknown Proxy Pool"),
        "description": text_field(pool, "description", ""),
    }


def proxy_pool_status(
    pool: dict[str, Any], proxies: list[dict[str, Any]], repositories: list[dict[str, Any]]
) -> dict[str, Any]:
    """A pool with what its proxies report, and the repositories it serves.

    Online while any of its proxies is; degraded while any is offline. A proxy whose status is
    not reported makes either unknown rather than a guess, unless another proxy already
    settles it. A pool with no proxies can process nothing, so it reads offline.
    """
    members = sorted(
        (proxy for proxy in proxies if proxy.get("proxy_pool_id") == pool["id"]),
        key=lambda proxy: str(proxy.get("name")),
    )
    online = [proxy["name"] for proxy in members if proxy.get("is_online") is True]
    offline = [proxy["name"] for proxy in members if proxy.get("is_online") is False]
    unknown = len(members) - len(online) - len(offline)
    return {
        **pool,
        "proxy_count": len(members),
        "online_count": len(online),
        "proxies": [proxy["name"] for proxy in members],
        "offline_proxies": offline,
        "is_online": True if online else (None if unknown else False),
        "is_degraded": True if offline else (None if unknown else False),
        "repositories": sorted(
            str(repo.get("name"))
            for repo in repositories
            if repo.get("proxy_pool_id") == pool["id"]
        ),
    }


def parse_organization(org: Any, licensing: Any = None) -> dict[str, Any] | None:
    org_id = id_field(org)
    if org_id is None:
        return None
    org_type = text_field(org, "type_")
    region = text_field(org, "region")
    services = [
        service
        for service, flags in (
            ("Exchange", ("is_exchange_online", "is_exchange")),
            ("SharePoint", ("is_share_point_online", "is_sharepoint")),
            ("Teams", ("is_teams_online",)),
            ("Teams Chats", ("is_teams_chats_online",)),
        )
        if any(field(org, flag) for flag in flags)
    ]
    return {
        "id": org_id,
        "name": text_field(org, "name") or text_field(org, "office_name") or "Unknown Organization",
        "office_name": text_field(org, "office_name"),
        "description": text_field(org, "description", ""),
        "type": humanize(org_type, "Unknown"),
        "type_raw": org_type,
        "region": humanize(region, "Unknown"),
        "region_raw": region,
        "services": services,
        "is_backed_up": bool_field(org, "is_backedup"),
        "first_backup": field(org, "first_backuptime"),
        "last_backup": field(org, "last_backuptime"),
        # From the organization's licensing information; None when it could not be read
        "licensed_users": int_field(licensing, "licensed_users") if licensing else None,
        "new_users": int_field(licensing, "new_users") if licensing else None,
    }


def _sync_result(value: str | None) -> str | None:
    # v7 reports "None" for an organization that has never been synchronized
    return None if value in (None, "None") else value


def parse_sync_state(state: Any, *, v8: bool = True) -> dict[str, Any]:
    """One organization's cache synchronization state, from v7's or v8's shape.

    v7 reports the last run only (type, status, lastSyncTime, error). v8 nests it under
    lastSyncState, adds the run in progress or queued (currentSyncState), and breaks it down
    per part (users, groups, group members, sites).
    """
    if not v8:
        result = _sync_result(text_field(state, "status"))
        sync_type = text_field(state, "type_")
        return {
            "last_result": result,
            "has_sync_error": None if result is None else result == "Error",
            "last_sync": field(state, "last_sync_time"),
            "last_sync_type": humanize(sync_type) if sync_type else None,
            "error": text_field(state, "error"),
            "reports_current": False,
            "current_status": None,
            "current_status_raw": None,
            "next_sync": None,
            "parts": {},
        }

    last = field(state, "last_sync_state")
    result = _sync_result(text_field(last, "result")) if last is not None else None
    sync_type = text_field(last, "type_") if last is not None else None
    current = field(state, "current_sync_state")
    current_status = text_field(current, "status") if current is not None else None
    parts: dict[str, dict[str, Any]] = {}
    parts_model = field(state, "parts")
    for part in ("users", "groups", "group_members", "sites"):
        part_state = field(parts_model, part) if parts_model is not None else None
        if part_state is None:
            continue
        part_last = field(part_state, "last_sync_state")
        parts[part] = {
            "last_successful_sync": field(part_state, "last_successful_sync_time"),
            "last_result": _sync_result(text_field(part_last, "result")) if part_last else None,
        }
    return {
        "last_result": result,
        "has_sync_error": None if result is None else result == "Error",
        "last_sync": field(last, "end_time") if last is not None else None,
        "last_sync_type": humanize(sync_type) if sync_type else None,
        "error": text_field(last, "error") if last is not None else None,
        "reports_current": True,
        # Nothing queued or running reads as Idle rather than unknown
        "current_status": humanize(current_status) if current_status else "Idle",
        "current_status_raw": current_status,
        "next_sync": field(current, "scheduled_time") if current is not None else None,
        "parts": parts,
    }


def parse_job_session(session: Any, now: Any = None) -> dict[str, Any] | None:
    session_id = id_field(session)
    job_id = id_field(session, "job_id")
    if session_id is None or job_id is None:
        return None
    status = text_field(session, "status")
    config_type = text_field(session, "job_session_config_type")
    created = field(session, "creation_time")
    ended = field(session, "end_time")
    is_running = status in RUNNING_SESSION_STATUSES
    # A running session's duration so far; a finished one's in full
    until = ended or (now if is_running else None)
    duration = (until - created).total_seconds() if created and until else None
    statistics = field(session, "statistics")
    return {
        "session_id": session_id,
        "job_id": job_id,
        "status": humanize(status, "Unknown"),
        "status_raw": status,
        "is_running": is_running,
        "type": humanize(config_type) if config_type else None,
        "creation_time": created,
        "end_time": ended,
        "duration_seconds": None if duration is None else max(round(duration), 0),
        "details": text_field(session, "details"),
        "retry_count": int_field(session, "retry_count"),
        "will_retry": bool_field(session, "job_will_be_retried"),
        "transferred_bytes": int_field(statistics, "transferred_data_bytes"),
        "processed_objects": int_field(statistics, "processed_objects"),
        "processing_rate_bytes_per_second": int_field(statistics, "processing_rate_bytes_ps"),
        "bottleneck": text_field(statistics, "bottleneck"),
    }


def _newer(candidate: dict[str, Any], current: dict[str, Any] | None) -> bool:
    """Whether a session should replace the one known for its job."""
    if current is None or candidate["session_id"] == current["session_id"]:
        return True
    new, old = candidate.get("creation_time"), current.get("creation_time")
    return new is not None and (old is None or new > old)


def parse_maintenance_session(session: Any) -> dict[str, Any] | None:
    session_id = id_field(session)
    if session_id is None:
        return None
    status = text_field(session, "status")
    return {
        "session_id": session_id,
        "status": humanize(status, "Unknown"),
        "status_raw": status,
        "is_active": status in ACTIVE_MAINTENANCE_STATUSES,
        "start_time": field(session, "start_time"),
        "end_time": field(session, "end_time"),
        "error": text_field(session, "error_message"),
        "repository_ids": [
            str(repo_id) for repo_id in field(session, "repository_ids") or [] if repo_id
        ],
    }


def maintenance_by_repository(sessions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each repository's session that matters: an active one, else the latest one."""

    def rank(session: dict[str, Any]) -> tuple[bool, float]:
        start = session.get("start_time")
        return (session["is_active"], start.timestamp() if start else float("-inf"))

    by_repository: dict[str, dict[str, Any]] = {}
    for session in sessions:
        for repo_id in session["repository_ids"]:
            current = by_repository.get(repo_id)
            if current is None or rank(session) > rank(current):
                by_repository[repo_id] = session
    return by_repository


def parse_server_info(service_instance: Any) -> dict[str, Any]:
    return {
        "installation_id": id_field(service_instance, "installation_id"),
        "version": text_field(service_instance, "version"),
    }


def parse_license(license_data: Any, auto_update: Any) -> dict[str, Any]:
    status = text_field(license_data, "status")
    license_type = text_field(license_data, "type_")
    return {
        "status": humanize(status, "Unknown"),
        "status_raw": status,
        "type": humanize(license_type, "Unknown"),
        "type_raw": license_type,
        # v6 calls it expiration_date and has no grace period or package
        "expiration_date": first_field(license_data, "license_expires", "expiration_date"),
        "grace_period_expires": field(license_data, "grace_period_expires"),
        "licensed_to": text_field(license_data, "licensed_to"),
        "email": text_field(license_data, "email"),
        "package": text_field(license_data, "package"),
        "total_number": int_field(license_data, "total_number"),
        "used_number": int_field(license_data, "used_number"),
        "new_number": int_field(license_data, "new_number"),
        "auto_update_enabled": (
            bool_field(auto_update, "is_enabled") if auto_update is not None else None
        ),
    }


def parse_health(report: Any) -> dict[str, Any]:
    """The /Health report: an overall status, and one entry per check (nats, database)."""
    status = text_field(report, "status")
    entries = field(report, "entries")
    checks: dict[str, dict[str, Any]] = {}
    for name, raw in (getattr(entries, "additional_properties", None) or {}).items():
        entry = wrap(raw)
        checks[str(name)] = {
            "status": text_field(entry, "status"),
            "description": text_field(entry, "description"),
        }
    return {
        "status": humanize(status, "Unknown"),
        "status_raw": status,
        # None when the server sends no status, so the binary sensor reads unknown
        "is_healthy": None if status is None else status == "Healthy",
        "checks": checks,
    }


def health_report_from_error(response: Any) -> Any | None:
    """A health report the server sent with an error status code, if that is what it is.

    Health endpoints commonly answer 503 while unhealthy. The SDK raises any non-2xx answer
    as an ApiError that keeps the decoded body, so an Unhealthy report arrives as an Error
    whose body carries status and entries.
    Reading it back keeps the sensor saying "Problem" instead of going unavailable exactly
    when it matters.
    """
    body = getattr(response, "body", None)
    if not isinstance(body, dict) or "status" not in body or body.get("message"):
        return None
    return Model(body)


def parse_items(
    kind: str, items: list[Any], parser: Callable[[Any], dict[str, Any] | None]
) -> list[dict[str, Any]]:
    """Parse each item on its own, so one malformed item does not take the rest with it."""
    parsed: list[dict[str, Any]] = []
    for item in items:
        try:
            result = parser(item)
        except PARSE_ERRORS as err:
            _LOGGER.warning(
                "Skipping one of the %s the server reported: %s", kind, describe_error(err)
            )
            continue
        if result is None:
            _LOGGER.debug("Skipping one of the %s: it has no ID", kind)
            continue
        parsed.append(result)
    return parsed


def current_ids(data: dict[str, Any] | None, key: str) -> set[str]:
    """IDs of the items in one collection, as strings."""
    return {str(item["id"]) for item in (data or {}).get(key) or [] if item.get("id")}


def fetch_succeeded(data: dict[str, Any] | None, key: str) -> bool:
    """Whether the endpoint behind ``key`` answered on the last poll."""
    return bool(((data or {}).get("fetch_ok") or {}).get(key, False))


def is_prunable(data: dict[str, Any] | None, key: str) -> bool:
    """Whether a collection can be trusted to say what no longer exists.

    Only when its fetch succeeded this cycle and returned something: an empty collection
    is indistinguishable from a degraded fetch, so deleting the last object of a kind is
    left to the device's Delete button.
    """
    return fetch_succeeded(data, key) and bool(current_ids(data, key))


# ---------------------------------------------------------------------------
# The coordinator
# ---------------------------------------------------------------------------


def license_issue_id(entry: ConfigEntry) -> str:
    """Repair issue ID for one config entry's license warning."""
    return f"unsupported_license_{entry.entry_id}"


def check_license_support(hass: HomeAssistant, entry: ConfigEntry, data: dict | None) -> None:
    """Warn when the server's license is outside what this integration supports.

    Raised as a repair issue rather than only a log line, so it is visible without digging
    through logs, and cleared automatically once the server reports a supported license.
    Never blocks setup: a Community Edition server that works is not worth refusing.
    """
    license_info = (data or {}).get("license_info")
    reason = unsupported_license_reason(license_info)
    issue_id = license_issue_id(entry)

    if reason is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    _LOGGER.warning(
        "Veeam server %s reports license %s, which this integration does not support (%s). "
        "Setup will continue, but entities may be missing or unreliable. Please include the "
        "license type when reporting problems",
        entry.data.get(CONF_HOST, "unknown"),
        describe_license(license_info),
        reason,
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="unsupported_license",
        translation_placeholders={
            "host": str(entry.data.get(CONF_HOST, "unknown")),
            "license": describe_license(license_info),
        },
    )


def expiration_issue_id(entry: ConfigEntry, state: str) -> str:
    """Repair issue ID for one config entry's expiring or expired license."""
    return f"{state}_{entry.entry_id}"


def check_license_expiration(hass: HomeAssistant, entry: ConfigEntry, data: dict | None) -> None:
    """Raise a repair issue while the license is expired or expires soon.

    Expiring and expired are separate issues, so dismissing the early warning does not also
    hide the expiry itself. Both clear once the server reports a license good for longer.
    """
    now = dt_util.utcnow()
    result = license_expiration((data or {}).get("license_info"), now)
    current = result[0] if result else None
    for state in (LICENSE_EXPIRING, LICENSE_EXPIRED):
        if state != current:
            ir.async_delete_issue(hass, DOMAIN, expiration_issue_id(entry, state))
    if result is None:
        return

    state, expiration = result
    ir.async_create_issue(
        hass,
        DOMAIN,
        expiration_issue_id(entry, state),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR if state == LICENSE_EXPIRED else ir.IssueSeverity.WARNING,
        translation_key=state,
        translation_placeholders={
            "host": str(entry.data.get(CONF_HOST, "unknown")),
            "date": expiration.date().isoformat(),
            "days": str((expiration - now).days),
        },
    )


class _VeeamCalls:
    """Calling operations and paging through collections, shared by both coordinators."""

    client: Any
    sdk: VeeamSdk

    async def _call(self, operation: str, **kwargs: Any) -> Any:
        """Call one operation; raise EndpointError when it answers with an error."""
        response = await self.client.call(self.sdk.operation(operation), **kwargs)
        if response is None:
            raise EndpointError("the server returned no data")
        if is_error_response(response):
            raise EndpointError(error_message(response))
        return response

    async def _pages(self, operation: str, **kwargs: Any) -> AsyncIterator[list[Any]]:
        """Each page of a collection in turn, following v8's pagination."""
        if not self.sdk.accepts(operation, "limit"):
            yield collection_items(await self._call(operation, **kwargs))
            return

        offset = 0
        seen = 0
        for _ in range(MAX_PAGES):
            response = await self._call(operation, limit=PAGE_LIMIT, offset=offset, **kwargs)
            page = collection_items(response)
            seen += len(page)
            yield page
            # The server may cap the page size below what was asked for, and says so
            limit = field(response, "limit") or PAGE_LIMIT
            if not page or len(page) < limit:
                return
            offset += len(page)

        _LOGGER.warning(
            "%s returned more than %d pages; showing the first %d items",
            operation,
            MAX_PAGES,
            seen,
        )

    async def _fetch_collection(self, operation: str, **kwargs: Any) -> list[Any]:
        """Every item of a collection."""
        items: list[Any] = []
        async for page in self._pages(operation, **kwargs):
            items.extend(page)
        return items


class VeeamCoordinator(_VeeamCalls, DataUpdateCoordinator[dict[str, Any]]):
    """Fetches everything the entities show, once a minute."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: Any,
        sdk: VeeamSdk,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.client = client
        self.sdk = sdk
        self._license_reason: str | None | bool = False  # False: not evaluated yet
        # Each job's latest session, kept between polls so that later polls only ask for
        # what is new, and when that last asking ran successfully
        self._job_sessions: dict[str, dict[str, Any]] = {}
        self._job_sessions_since: Any = None
        # Parsed from the last server info that could be read (see server_version)
        self._server_version: tuple[int, ...] | None = None
        # The event feed (events.py), as far as job sessions are concerned: sessions it said
        # changed, when it last answered, when it last started from the latest token, and
        # when the last full listing of job sessions began
        self._changed_sessions: set[str] = set()
        self._feed_ok_at: Any = None
        self._feed_started_at: Any = None
        self._sessions_listed_at: Any = None

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            async with asyncio.timeout(UPDATE_TIMEOUT):
                try:
                    data = await self._fetch_all()
                except SessionError as err:
                    # The SDK dropped the session; the next call logs in again. Every call
                    # in a poll is a read, so trying once more is safe.
                    _LOGGER.debug("Session rejected (%s); retrying the poll once", err)
                    data = await self._fetch_all()
        except AuthError as err:
            placeholders = {"username": str(self.config_entry.data.get(CONF_USERNAME, ""))}
            if not auth_refusal_is_final(self.hass, self.config_entry.entry_id):
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="credentials_refused_retrying",
                    translation_placeholders=placeholders,
                ) from err
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="authentication_failed",
                translation_placeholders=placeholders,
            ) from err
        except SessionError as err:
            raise UpdateFailed(
                f"The server rejected the session twice in a row: {describe_error(err)}"
            ) from err
        except TimeoutError as err:
            raise UpdateFailed(
                f"The server did not answer within {UPDATE_TIMEOUT:.0f} seconds"
            ) from err
        except TRANSPORT_ERRORS as err:
            raise UpdateFailed(f"Could not reach the server: {describe_error(err)}") from err
        except VeeamError as err:
            raise UpdateFailed(
                f"Error communicating with the server: {describe_error(err)}"
            ) from err

        auth_accepted(self.hass, self.config_entry.entry_id)
        self._update_license_issue(data)
        return data

    @property
    def server_version(self) -> tuple[int, ...] | None:
        """The VB365 product version, as last reported; None until it has been read.

        Some endpoints of one API version are only served from a given product version on.
        """
        return self._server_version

    # -- the event feed (see events.py) --------------------------------------

    def event_feed_started(self) -> None:
        """The feed started over from the latest token; what came before it is not in it."""
        self._feed_started_at = dt_util.utcnow()
        self._feed_ok_at = self._feed_started_at

    def event_feed_ok(self) -> None:
        self._feed_ok_at = dt_util.utcnow()

    def event_feed_failed(self) -> None:
        self._feed_ok_at = None

    def job_sessions_changed(self, session_ids: set[str]) -> None:
        """Sessions the feed reported, for the next poll to read by ID."""
        self._changed_sessions |= session_ids

    @property
    def event_feed_covers_job_sessions(self) -> bool:
        """Whether the next poll can take the changed sessions from the feed, not a listing.

        Only while the feed is answering, and once a full listing has run since it last
        started over: that listing covers everything from before the feed's first token.
        """
        if self._feed_ok_at is None or self._feed_started_at is None:
            return False
        if dt_util.utcnow() - self._feed_ok_at > timedelta(seconds=EVENTS_HEALTHY_SECONDS):
            return False
        return (
            self._sessions_listed_at is not None
            and self._sessions_listed_at >= self._feed_started_at
        )

    def _update_license_issue(self, data: dict[str, Any]) -> None:
        """Re-evaluate the license repairs.

        Expiration on every poll, since an unchanged license still moves closer to its date;
        support only when the answer changes, so its log line is not repeated each poll.
        """
        if not fetch_succeeded(data, "license_info"):
            return
        check_license_expiration(self.hass, self.config_entry, data)
        reason = unsupported_license_reason(data.get("license_info"))
        if reason == self._license_reason:
            return
        self._license_reason = reason
        check_license_support(self.hass, self.config_entry, data)

    async def _fetch_all(self) -> dict[str, Any]:
        previous = self.data or {}
        data: dict[str, Any] = {}
        fetchers: dict[str, Callable[[], Awaitable[Any]]] = {
            "jobs": self._fetch_jobs,
            "copy_jobs": self._fetch_copy_jobs,
            "server_info": self._fetch_server_info,
            "license_info": self._fetch_license,
            "repositories": self._fetch_repositories,
            "proxies": self._fetch_proxies,
            "organizations": self._fetch_organizations,
        }
        if supports_proxy_pools(self.sdk):
            fetchers["proxy_pools"] = self._fetch_proxy_pools
        if supports_organization_sync(self.sdk):
            # After the organizations, whose IDs v7 needs: this runs once data holds them
            # (freshly fetched, or the last known ones if that fetch failed)
            fetchers["organization_sync"] = lambda: self._fetch_organization_sync(
                data["organizations"]
            )
        if self.sdk.has_operation(MAINTENANCE_SESSIONS_OPERATION):
            # Decided when it runs, after this poll's server info: see the method
            fetchers["repository_maintenance"] = self._fetch_repository_maintenance
        if supports_job_sessions(self.sdk):
            fetchers["job_sessions"] = self._fetch_job_sessions
        if self.sdk.has_operation(HEALTH_OPERATION):
            fetchers["health"] = self._fetch_health

        fetch_ok: dict[str, bool] = {}
        errors: dict[str, str] = {}

        async def run(key: str) -> None:
            try:
                data[key] = await fetchers[key]()
                fetch_ok[key] = True
                return
            except (AuthError, SessionError, *TRANSPORT_ERRORS):
                raise
            except EndpointUnsupported:
                # Not asked, so neither answered nor failed: no fetch_ok entry
                data[key] = ENDPOINT_DEFAULTS[key]
                return
            except EndpointError as err:
                errors[key] = str(err)
            except VeeamError as err:
                errors[key] = describe_error(err)
            except PARSE_ERRORS as err:
                errors[key] = f"could not parse the response: {describe_error(err)}"

            _LOGGER.warning("Failed to fetch %s: %s", key.replace("_", " "), errors[key])
            fetch_ok[key] = False
            # Keep what was last known, so a failed fetch does not look like an empty
            # collection. The entities go unavailable meanwhile (see entity.py).
            data[key] = previous.get(key, ENDPOINT_DEFAULTS[key])

        async def chain(*keys: str) -> None:
            for key in keys:
                if key in fetchers:
                    await run(key)

        # The endpoints are independent apart from two chains, so they are asked at once: a
        # poll takes as long as its slowest chain rather than the sum of every request. The
        # SDK client serialises token refreshes, so concurrent requests share one login. A
        # TaskGroup cancels the rest when one raises, which only an authentication, session
        # or transport error does.
        chained = {"organizations", "organization_sync", "server_info", "repository_maintenance"}
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(chain("organizations", "organization_sync"))
                group.create_task(chain("server_info", "repository_maintenance"))
                for key in fetchers:
                    if key not in chained:
                        group.create_task(run(key))
        except BaseExceptionGroup as group_error:
            # Re-raise the error itself, so the session retry and reauthentication in
            # _async_update_data see what they expect; an AuthError outranks the rest
            raise _first_error(group_error) from None

        # In the fixed order of fetchers, whatever order the requests finished in
        fetch_ok = {key: fetch_ok[key] for key in fetchers if key in fetch_ok}
        data = {key: data[key] for key in fetchers}

        if not fetch_ok["jobs"] or not any(fetch_ok.values()):
            failed = "; ".join(f"{key}: {errors[key]}" for key in fetchers if key in errors)
            raise UpdateFailed(f"Error fetching data from the server ({failed})")

        data["fetch_ok"] = fetch_ok
        data["diagnostics"] = {
            "connected": True,
            "health_ok": all(fetch_ok.values()),
            "failed_endpoints": sorted(key for key, ok in fetch_ok.items() if not ok),
            "last_successful_poll": dt_util.now(),
        }
        return data

    # -- calls ---------------------------------------------------------------

    async def _fetch_jobs(self) -> list[dict[str, Any]]:
        return parse_items("jobs", await self._fetch_collection("job.job_get"), parse_job)

    async def _fetch_copy_jobs(self) -> list[dict[str, Any]]:
        return parse_items(
            "copy jobs", await self._fetch_collection("copy_job.copy_job_get"), parse_copy_job
        )

    async def _fetch_repositories(self) -> list[dict[str, Any]]:
        items = await self._fetch_collection("backup_repository.backup_repository_get_repositories")
        v8 = self.sdk.api_module == "v8"
        repositories = parse_items(
            "repositories", items, lambda repo: parse_repository(repo, v8=v8)
        )
        _LOGGER.debug("Fetched %d repositories", len(repositories))
        return repositories

    async def _fetch_proxies(self) -> list[dict[str, Any]]:
        return parse_items(
            "proxies",
            await self._fetch_collection("proxy.proxy_get_proxies"),
            lambda proxy: parse_proxy(proxy, v8=self.sdk.api_module == "v8"),
        )

    async def _fetch_proxy_pools(self) -> list[dict[str, Any]]:
        return parse_items(
            "proxy pools", await self._fetch_collection(PROXY_POOLS_OPERATION), parse_proxy_pool
        )

    async def _fetch_organizations(self) -> list[dict[str, Any]]:
        # Only the extended view says whether and when an organization was backed up. v6 shows
        # it by default; v7 and v8 default to the short view, which leaves Backed Up and Last
        # Backup unknown
        extended = {}
        if self.sdk.accepts(ORGANIZATIONS_OPERATION, "extended_view"):
            extended["extended_view"] = True
        items = await self._fetch_collection(ORGANIZATIONS_OPERATION, **extended)
        has_licensing = self.sdk.has_operation(LICENSING_OPERATION)

        async def read_licensing(org: Any) -> Any:
            # Licensing is a pair of counters; failing to read it should not cost the
            # organization, so it reads unknown instead
            org_id = id_field(org)
            if org_id is None or not has_licensing:
                return None
            try:
                return await self._call(LICENSING_OPERATION, organization_id=org_id)
            except (AuthError, SessionError, *TRANSPORT_ERRORS):
                raise
            except (EndpointError, VeeamError, *PARSE_ERRORS) as err:
                _LOGGER.debug(
                    "Could not fetch licensing for organization %s: %s",
                    org_id,
                    describe_error(err),
                )
                return None

        licensings = await _map_bounded(read_licensing, list(items))
        organizations: list[dict[str, Any]] = []
        for org, licensing in zip(items, licensings, strict=True):
            organizations.extend(
                parse_items(
                    "organizations",
                    [org],
                    lambda o, licensing=licensing: parse_organization(o, licensing),
                )
            )
        return organizations

    async def _fetch_organization_sync(
        self, organizations: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Sync state per organization ID."""
        if self.sdk.has_operation(SYNC_STATES_OPERATION):
            response = await self._call(SYNC_STATES_OPERATION)
            if not isinstance(response, list):
                raise EndpointError(f"expected a list, got {type(response).__name__}")
            states: dict[str, dict[str, Any]] = {}
            for state in response:
                org_id = id_field(state, "organization_id")
                if org_id is None:
                    continue
                try:
                    states[org_id] = parse_sync_state(state)
                except PARSE_ERRORS as err:
                    _LOGGER.warning(
                        "Skipping the sync state of organization %s: %s",
                        org_id,
                        describe_error(err),
                    )
            return states

        # v7: one call per organization. One that cannot be read is left out, so its sync
        # entities read unknown; the endpoint only fails when none can be read.
        async def read_state(org: dict[str, Any]) -> dict[str, Any] | str:
            """The organization's sync state, or why it could not be read."""
            try:
                state = await self._call(SYNC_STATE_OPERATION, organization_id=org["id"])
                return parse_sync_state(state, v8=False)
            except (AuthError, SessionError, *TRANSPORT_ERRORS):
                raise
            except (EndpointError, VeeamError, *PARSE_ERRORS) as err:
                error = describe_error(err)
                _LOGGER.debug(
                    "Could not fetch the sync state of organization %s: %s", org["id"], error
                )
                return error

        states = {}
        errors: list[str] = []
        for org, result in zip(
            organizations, await _map_bounded(read_state, organizations), strict=True
        ):
            if isinstance(result, str):
                errors.append(result)
            else:
                states[org["id"]] = result
        if organizations and not states:
            raise EndpointError(errors[0])
        return states

    async def _fetch_job_sessions(self) -> dict[str, dict[str, Any]]:
        """Each job's and copy job's latest session, by job ID.

        Which sessions changed is found without paging through history on every poll. While
        the event feed covers it (see event_feed_covers_job_sessions), the feed names them.
        Otherwise they are listed: the running ones, plus those since the last listing (the
        first after startup looks back a day). endTimeLowerBound is documented as filtering
        on creation time; asking for the running sessions separately covers it filtering on
        the end time instead. Either way, every session last seen running is read by ID too,
        which keeps its figures current and catches one that finished between two polls.
        """
        # Taken now, so sessions the feed reports while this poll runs are for the next one;
        # handed back if the poll fails, so none is lost
        to_read, self._changed_sessions = self._changed_sessions, set()
        try:
            return await self._read_job_sessions(to_read)
        except BaseException:
            self._changed_sessions |= to_read
            raise

    async def _read_job_sessions(self, to_read: set[str]) -> dict[str, dict[str, Any]]:
        started = dt_util.utcnow()
        seen: dict[str, dict[str, Any]] = {}

        if not self.event_feed_covers_job_sessions:
            since = self._job_sessions_since or started - timedelta(
                hours=JOB_SESSIONS_LOOKBACK_HOURS
            )
            since -= timedelta(minutes=JOB_SESSIONS_OVERLAP_MINUTES)
            running_filter = "Running"
            listings = await _map_bounded(
                lambda kwargs: self._fetch_collection(JOB_SESSIONS_OPERATION, **kwargs),
                [{"status": running_filter}, {"end_time_lower_bound": since}],
            )
            for items in listings:
                for session in parse_items(
                    "job sessions", items, lambda item: parse_job_session(item, started)
                ):
                    seen[session["session_id"]] = session
            self._sessions_listed_at = started

        # Read by ID: what the feed said changed, and every session last seen running
        to_read = to_read | {
            s["session_id"] for s in self._job_sessions.values() if s["is_running"]
        }

        async def read_session(session_id: str) -> dict[str, Any] | None:
            try:
                return parse_job_session(
                    await self._call(JOB_SESSION_OPERATION, job_sessions_id=session_id), started
                )
            except (AuthError, SessionError, *TRANSPORT_ERRORS):
                raise
            except (EndpointError, VeeamError, *PARSE_ERRORS) as err:
                _LOGGER.debug("Could not read job session %s: %s", session_id, describe_error(err))
                return None

        for session in await _map_bounded(read_session, sorted(to_read - set(seen))):
            if session is not None:
                seen[session["session_id"]] = session

        for session in sorted(seen.values(), key=lambda s: s["creation_time"] or started):
            if _newer(session, self._job_sessions.get(session["job_id"])):
                self._job_sessions[session["job_id"]] = session
        self._job_sessions_since = started
        return dict(self._job_sessions)

    async def _fetch_repository_maintenance(self) -> dict[str, dict[str, Any]]:
        if not supports_repository_maintenance(self.sdk, self.server_version):
            raise EndpointUnsupported
        sessions = parse_items(
            "maintenance sessions",
            await self._fetch_collection(MAINTENANCE_SESSIONS_OPERATION),
            parse_maintenance_session,
        )
        return maintenance_by_repository(sessions)

    async def _fetch_server_info(self) -> dict[str, Any]:
        server_info = parse_server_info(await self._call("service_instance.service_instance_get"))
        version = parse_version(server_info.get("version"))
        if version is not None:
            self._server_version = version
        return server_info

    async def _fetch_license(self) -> dict[str, Any]:
        license_data = await self._call("license_.license_get")

        # Auto-update is one binary sensor; its failure should not cost the whole license
        auto_update = None
        try:
            auto_update = await self._call("license_.license_get_auto_update")
        except (AuthError, SessionError, *TRANSPORT_ERRORS):
            raise
        except (EndpointError, VeeamError, *PARSE_ERRORS) as err:
            _LOGGER.debug("Could not fetch license auto-update: %s", describe_error(err))

        return parse_license(license_data, auto_update)

    async def _fetch_health(self) -> dict[str, Any]:
        response = await self.client.call(self.sdk.operation(HEALTH_OPERATION))
        if response is None:
            raise EndpointError("the server returned no data")
        if is_error_response(response):
            report = health_report_from_error(response)
            if report is None:
                raise EndpointError(error_message(response))
            response = report
        return parse_health(response)


class VeeamProtectedCountsCoordinator(_VeeamCalls, DataUpdateCoordinator[dict[str, Any]]):
    """Counts each organization's protected users, groups, sites and teams, hourly (v8).

    Its own coordinator, so that paging through a large tenant can neither slow the regular
    poll nor time it out. Each kind is counted on its own: one that fails keeps its last
    counts and reads unavailable, the others carry on. Items are counted page by page and
    not kept.

    Data: ``counts`` (organization ID -> kind -> number), ``fetch_ok`` (kind -> whether it
    was counted on the last run) and ``counted_at``. An organization with nothing of a kind
    is simply absent from that kind's counts: zero, once the kind was counted.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Any, sdk: VeeamSdk):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} protected objects",
            update_interval=timedelta(seconds=PROTECTED_COUNT_INTERVAL),
        )
        self.client = client
        self.sdk = sdk

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            async with asyncio.timeout(PROTECTED_COUNT_TIMEOUT):
                try:
                    return await self._count_all()
                except SessionError as err:
                    _LOGGER.debug("Session rejected (%s); counting once more", err)
                    return await self._count_all()
        except TimeoutError as err:
            raise UpdateFailed(
                f"Counting protected objects took longer than {PROTECTED_COUNT_TIMEOUT:.0f} seconds"
            ) from err
        # Refused credentials are the regular poll's to report (it starts reauth); here
        # they are one more reason the counts could not be refreshed
        except (VeeamError, *TRANSPORT_ERRORS) as err:
            raise UpdateFailed(f"Could not count protected objects: {describe_error(err)}") from err

    async def _count_all(self) -> dict[str, Any]:
        previous = self.data or {}
        previous_counts: dict[str, dict[str, int]] = previous.get("counts") or {}
        counts: dict[str, dict[str, int]] = {}
        fetch_ok: dict[str, bool] = {}
        results: dict[str, dict[str, int]] = {}

        async def count(kind: str, operation: str) -> None:
            try:
                results[kind] = await self._count(operation)
            except (AuthError, SessionError, *TRANSPORT_ERRORS):
                raise
            except (EndpointError, VeeamError, *PARSE_ERRORS) as err:
                _LOGGER.warning("Failed to count protected %s: %s", kind, describe_error(err))
                fetch_ok[kind] = False
                results[kind] = {
                    org_id: org_counts[kind]
                    for org_id, org_counts in previous_counts.items()
                    if kind in org_counts
                }
            else:
                fetch_ok[kind] = True

        # Each kind is counted at once, as the regular poll asks its endpoints
        try:
            async with asyncio.TaskGroup() as group:
                for kind, operation in PROTECTED_OPERATIONS.items():
                    group.create_task(count(kind, operation))
        except BaseExceptionGroup as group_error:
            raise _first_error(group_error) from None

        fetch_ok = {kind: fetch_ok[kind] for kind in PROTECTED_OPERATIONS}
        for kind in PROTECTED_OPERATIONS:
            for org_id, number in results[kind].items():
                counts.setdefault(org_id, {})[kind] = number

        if not any(fetch_ok.values()):
            raise UpdateFailed("Could not count any kind of protected object")

        return {"counts": counts, "fetch_ok": fetch_ok, "counted_at": dt_util.now()}

    async def _count(self, operation: str) -> dict[str, int]:
        """How many items of one kind each organization has."""
        per_organization: dict[str, int] = {}
        async for page in self._pages(operation):
            for item in page:
                org_id = id_field(item, "organization_id")
                if org_id is not None:
                    per_organization[org_id] = per_organization.get(org_id, 0) + 1
        return per_organization
