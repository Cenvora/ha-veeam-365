"""The integration's view of veeam-365 1.x.

veeam-365 1.x is one Rust-backed client for every API revision. Its raw calls (``call_raw``)
answer with plain dicts keyed by the wire's camelCase names and raise on an error status. They
skip the SDK's Pydantic models, which declare only each base type's fields, where this adapter
reads every subtype field the server sends. The coordinator and the
platforms were written against the 0.x generated models: snake_case attributes, an ``UNSET``
sentinel for absent fields, parsed timestamps, and an error model returned rather than
raised. This module keeps that shape, so the rest of the integration reads the same.

Operations keep their 0.x names, "<api module>.<operation>" (``job.job_get``); only the part
after the dot reaches the SDK. Which operations and parameters a version has comes from the
SDK's own table (:func:`veeam_365.supports`), so nothing here imports per-version modules and
nothing blocks the event loop.
"""

from __future__ import annotations

import datetime as dt
import enum
import functools
import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from uuid import UUID

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME

from veeam_365 import (
    KNOWN_VERSIONS,
    ApiError,
    AuthError,
    SessionError,
    TransportError,
    VeeamClient,
    VeeamError,
    supports,
)

from .const import (
    CONF_FOLLOW_REDIRECTS,
    CONF_UNLIMITED_RESPONSE,
    CONF_VERIFY_SSL,
    DEFAULT_FOLLOW_REDIRECTS,
    DEFAULT_UNLIMITED_RESPONSE,
    DEFAULT_VERIFY_SSL,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT,
)

__all__ = [
    "KNOWN_VERSIONS",
    "UNSET",
    "AuthError",
    "Error",
    "Model",
    "SdkClient",
    "SessionError",
    "TransportError",
    "Unset",
    "VeeamError",
    "VeeamSdk",
    "create_client",
    "load_sdk",
    "spec",
    "wrap",
]


class Unset:
    """A field the server left out or sent as null. Falsy, like 0.x's ``Unset``."""

    _instance: Unset | None = None

    def __new__(cls) -> Unset:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = Unset()

_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_DATETIME = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@functools.cache
def snake(name: str) -> str:
    """The 0.x attribute name for a wire key: ``lastRun`` -> ``last_run``."""
    return _SPLIT.sub("_", name).replace("-", "_").lower()


def camel(name: str) -> str:
    """The wire key for a snake_case name: ``repository_ids`` -> ``repositoryIds``."""
    head, *rest = name.rstrip("_").split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _parse_time(text: str) -> Any:
    """A timestamp string as a datetime (or a date), as 0.x parsed them; else the string."""
    match = _DATETIME.match(text)
    if match:
        base, fraction, zone = match.groups()
        iso = base.replace(" ", "T")
        if fraction:
            iso += "." + fraction[:6].ljust(6, "0")  # .NET sends 7 digits
        if zone:
            iso += "+00:00" if zone == "Z" else zone
        try:
            return dt.datetime.fromisoformat(iso)
        except ValueError:
            return text
    if _DATE.match(text):
        try:
            return dt.date.fromisoformat(text)
        except ValueError:
            return text
    return text


def wrap(value: Any) -> Any:
    """Turn a decoded JSON value into what the 0.x models gave: objects, datetimes, UNSET."""
    if value is None:
        return UNSET
    if isinstance(value, dict):
        return Model(value)
    if isinstance(value, list):
        return [wrap(item) for item in value]
    if isinstance(value, str):
        return _parse_time(value) if value[:1].isdigit() else value
    return value


class Model:
    """Attribute access to one JSON object.

    ``obj.last_run`` reads ``lastRun``; ``obj.type_`` reads ``type``. A key the server left out
    reads as ``UNSET``, as an unset field did in 0.x.
    """

    __slots__ = ("_index", "_raw")

    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw
        self._index = {snake(key): key for key in raw}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        key = self._index.get(name.rstrip("_"))
        if key is None:
            return UNSET
        return wrap(self._raw[key])

    @property
    def additional_properties(self) -> dict[str, Any]:
        """The raw object, camelCase keys and all (a dict of dicts for a map like entries)."""
        return self._raw

    def to_dict(self) -> dict[str, Any]:
        """The object as the server sent it."""
        return self._raw

    def __iter__(self) -> Iterator[str]:
        return iter(self._index)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Model) and other._raw == self._raw

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"Model({self._raw!r})"


class Error:
    """An error status, returned rather than raised, as 0.x's RESTExceptionInfo was.

    ``body`` is the decoded response body when it was JSON: a 503 from /Health carries the
    Unhealthy report there.
    """

    def __init__(
        self,
        message: str | None,
        *,
        status: int | None = None,
        error_code: str | None = None,
        body: Any = None,
    ) -> None:
        self.message = message
        self.error_code = error_code
        self.status = status
        self.body = body

    @classmethod
    def from_api_error(cls, err: ApiError) -> Error:
        return cls(err.message or str(err), status=err.status, error_code=err.code, body=err.body)

    def __repr__(self) -> str:
        return f"Error({self.status}, {self.error_code!r}, {self.message!r})"


def spec(**fields: Any) -> dict[str, Any]:
    """A request body from snake_case fields: ``spec(repository_ids=[...])``."""
    return {camel(name): value for name, value in fields.items() if value is not UNSET}


def _to_wire(value: Any) -> Any:
    """Make an argument JSON-ready: enums by value, UUIDs and timestamps as strings."""
    if value is None or value is UNSET:
        return None
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Model):
        return value.to_dict()
    if isinstance(value, dict):
        return {key: _to_wire(item) for key, item in value.items() if item is not UNSET}
    if isinstance(value, (list, tuple, set)):
        return [_to_wire(item) for item in value]
    return value


def _sdk_name(operation: str) -> str:
    """The SDK's name for an integration operation name: ``job.job_get`` -> ``job_get``."""
    return operation.rsplit(".", 1)[-1]


class VeeamSdk:
    """What one API version offers, answered from the SDK's operation table."""

    def __init__(self, api_module: str) -> None:
        self.api_module = api_module
        # What create_client builds; the tests swap in a fake server's client
        self.client_class: Callable[..., Any] = SdkClient

    def operation(self, name: str) -> str:
        """The operation to pass to :meth:`SdkClient.call`, e.g. ``operation("job.job_get")``.

        Raises KeyError for an operation this API version does not have.
        """
        if not self.has_operation(name):
            raise KeyError(name)
        return name

    def has_operation(self, name: str) -> bool:
        return supports(self.api_module, _sdk_name(name))

    def accepts(self, name: str, parameter: str) -> bool:
        """Whether an operation takes a parameter (or ``"body"``): v8 collections page."""
        return supports(self.api_module, _sdk_name(name), parameter.rstrip("_"))


def load_sdk(api_module: str) -> VeeamSdk:
    """The SDK for one API version. Raises ImportError when veeam-365 does not know it."""
    if api_module not in KNOWN_VERSIONS:
        raise ImportError(f"veeam-365 has no API {api_module}")
    return VeeamSdk(api_module)


class SdkClient:
    """One VB365 session, created by :meth:`connect`.

    ``call(operation, **kwargs)`` returns :class:`Model` objects (or a list of them) and an
    :class:`Error` for an error status. Transport, authentication and session failures still
    raise: :class:`TransportError`, :class:`AuthError`, :class:`SessionError`.
    """

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        api_version: str,
        verify_tls: bool,
        timeout: float,
        follow_redirects: bool = DEFAULT_FOLLOW_REDIRECTS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._base_url = base_url
        self._username = username
        self._password = password
        self.api_version = api_version
        self._verify_tls = verify_tls
        self._timeout = timeout
        self._follow_redirects = follow_redirects
        self._max_response_bytes = max_response_bytes
        self._client: VeeamClient | None = None

    async def connect(self) -> None:
        client = VeeamClient(
            self._base_url,
            self._username,
            self._password,
            api_version=self.api_version,
            verify_ssl=self._verify_tls,
            timeout=self._timeout,
            follow_redirects=self._follow_redirects,
            max_response_bytes=self._max_response_bytes,
        )
        await client.connect()
        self._client = client

    async def call(self, operation: str, **kwargs: Any) -> Any:
        if self._client is None:
            raise SessionError("not connected")
        params = {
            name.rstrip("_"): _to_wire(value)
            for name, value in kwargs.items()
            if name != "body" and value is not None and value is not UNSET
        }
        body = _to_wire(kwargs.get("body"))
        try:
            result = await self._client.call_raw(_sdk_name(operation), params or None, body)
        except ApiError as err:
            return Error.from_api_error(err)
        return wrap(result)

    async def close(self) -> None:
        """Log out. Never raises: it runs on unload and after a failed setup."""
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.logout()
        except Exception:  # noqa: BLE001 - the session is gone either way
            return


def create_client(sdk: VeeamSdk, data: Mapping[str, Any]) -> SdkClient:
    """A client for a config entry's (or a flow's) connection details."""
    return sdk.client_class(
        base_url=f"https://{data[CONF_HOST]}:{data[CONF_PORT]}",
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        api_version=sdk.api_module,
        verify_tls=bool(data.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL)),
        timeout=REQUEST_TIMEOUT,
        follow_redirects=bool(data.get(CONF_FOLLOW_REDIRECTS, DEFAULT_FOLLOW_REDIRECTS)),
        max_response_bytes=(
            0
            if data.get(CONF_UNLIMITED_RESPONSE, DEFAULT_UNLIMITED_RESPONSE)
            else MAX_RESPONSE_BYTES
        ),
    )
