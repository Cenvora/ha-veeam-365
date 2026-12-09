"""Runtime patches making the veeam-365 generated models tolerate null and unknown values.

Ported from the Veeam Backup & Replication integration (ha-veeam-br), whose SDK is generated
the same way by openapi-python-client; keep the two in step.

Veeam's published schema declares many properties non-nullable that the server nonetheless
sends as ``null``. The generated models reproduce the schema faithfully, so each such null
raises while parsing — and because a response is parsed as a whole, one null makes the
entire endpoint's data disappear. The shapes this takes:

* a null timestamp — ``datetime.datetime.fromisoformat(None)`` raises
  ``TypeError: fromisoformat: argument must be str``.
* a null UUID — ``UUID(None)`` raises
  ``TypeError: one of the hex, bytes, bytes_le, fields, or int arguments must be given``.
* a null nested object — ``SomeModel.from_dict(None)`` raises
  ``TypeError: 'NoneType' object is not iterable``, because from_dict starts with
  ``dict(src_dict)``.
* a null enum — ``RESTLicenseType(None)`` raises ``ValueError: None is not a valid
  RESTLicenseType``.

Each patch maps a null onto ``UNSET``, the sentinel the generated code already uses for an
absent field: ``to_dict`` skips it and this integration already reads it as None. Nothing
else changes — a null was previously an exception, never a value, so no payload that parses
today parses differently afterwards.

An enum value the schema does not list — a newer server adding a job status, say — fails the
same way (``ValueError: 'Queued' is not a valid RESTJobLastStatus``) and is handled the same
way: the raw string is kept instead of raising, with a debug log. Callers read enum fields
through ``.value`` when present and ``str()`` otherwise, so a raw string passes through as
the value the server sent.

Deliberately *not* done: stripping nulls from the payload before parsing. That looks
simpler but regresses fields that are required and legitimately nullable, where a null is
valid input and dropping the key raises KeyError instead.

Generated model modules do ``import datetime`` / ``from uuid import UUID`` /
``from ..models.rest_thing import RESTThing`` and call them by those names, so rebinding
the names per module changes only that module's parsing — patching ``datetime``, ``uuid``
or a shared enum class globally would affect every other importer of it.

Deliberately *not* made tolerant: a ``from_dict`` handed something that is not an object at
all. That is not a null, it is a payload of an unexpected shape, and swallowing it would
hide a real protocol mismatch. What is added is a name for it: the generated
``dict(src_dict)`` reports a string or a list as ``ValueError: dictionary update sequence
element #0 has length 1; 2 is required``, which identifies neither the model nor the value.
It is re-raised carrying both.
"""

from __future__ import annotations

import datetime as _datetime
import logging
from collections.abc import Mapping
from enum import Enum
from types import ModuleType
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Marker set on a patched module so re-running is free and idempotent
PATCH_MARKER = "_ha_veeam_365_null_tolerance_patched"

# How much of an unexpected payload to quote when from_dict is handed a non-object. Enough
# to recognize an error string or a HATEOAS link, short enough not to spill a whole
# response — or any credential inside one — into the log.
UNEXPECTED_PAYLOAD_CHARS = 200


def _patch_parsers(module: ModuleType, unset: Any) -> None:
    """Rebind the module's datetime/UUID so a null parses as absent."""
    if getattr(module, "datetime", None) is _datetime:
        setattr(module, "datetime", _TolerantDatetimeModule(unset))

    uuid_type = getattr(module, "UUID", None)
    if uuid_type is not None:

        def tolerant_uuid(value: Any = None, *args: Any, **kwargs: Any) -> Any:
            if value is None and not args and not kwargs:
                return unset
            return uuid_type(value, *args, **kwargs)

        setattr(module, "UUID", tolerant_uuid)


class _TolerantDatetimeMeta(type):
    """Metaclass making a stand-in for ``datetime.datetime`` behave like the real class.

    Only ``fromisoformat`` changes, so that a null reads as absent. Everything else —
    construction, other class attributes, instance and subclass checks — is the real class.
    """

    _unset: Any

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        return _datetime.datetime(*args, **kwargs)

    def __getattr__(cls, name: str) -> Any:
        return getattr(_datetime.datetime, name)

    def __instancecheck__(cls, instance: Any) -> bool:
        return isinstance(instance, _datetime.datetime)

    def __subclasscheck__(cls, subclass: type) -> bool:
        return issubclass(subclass, _datetime.datetime)

    def __repr__(cls) -> str:
        return "<null-tolerant datetime>"

    def fromisoformat(cls, value: Any) -> Any:
        if value is None:
            return cls._unset
        return _datetime.datetime.fromisoformat(value)


class _TolerantDatetimeModule:
    """Stand-in for the ``datetime`` module as one generated model module sees it.

    The models call ``datetime.datetime.fromisoformat(value)`` through their module-level
    ``import datetime``; rebinding that name to this object reaches only that module.
    Every attribute but ``datetime`` is the real module's.
    """

    def __init__(self, unset: Any) -> None:
        self.datetime = _TolerantDatetimeMeta("datetime", (), {"_unset": unset})

    def __getattr__(self, name: str) -> Any:
        return getattr(_datetime, name)

    def __repr__(self) -> str:
        return "<null-tolerant datetime module>"


class _NullTolerantEnum:
    """Stand-in for an enum class that reads a null as absent and keeps unknown values.

    Generated code uses the enum name in three ways: as a constructor, to reach a member
    (``RESTJobLastStatus.SUCCESS``), and in annotations — which are strings here, since
    every model module starts with ``from __future__ import annotations``. The first is
    intercepted and the second delegated, so the substitution is invisible to the rest of
    the module.

    ``isinstance`` against the name would break, but no generated model module does that —
    the parsed value is compared against ``Unset``, never against its own enum class.
    """

    def __init__(self, enum_class: type[Enum], unset: Any) -> None:
        self._enum_class = enum_class
        self._unset = unset

    def __call__(self, value: Any = None, *args: Any, **kwargs: Any) -> Any:
        if value is None and not args and not kwargs:
            return self._unset
        try:
            return self._enum_class(value, *args, **kwargs)
        except ValueError:
            if args or kwargs:
                raise
            # A value newer than the schema this SDK was generated from. Keeping it is
            # better than losing the whole response over one field.
            _LOGGER.debug("Keeping %r, which %s does not list", value, self._enum_class.__name__)
            return value

    def __getattr__(self, name: str) -> Any:
        return getattr(self._enum_class, name)

    def __repr__(self) -> str:
        return f"<null-tolerant {self._enum_class.__name__}>"


def _patch_enums(module: ModuleType, unset: Any) -> None:
    """Rebind the enum classes this module parses with so a null parses as absent.

    The enum class itself is left alone: it is shared by every model module that imports
    it, and by the integration's own code, which compares real members against it. Only
    imported names are rebound — an enum's own defining module keeps the real class, so
    anything importing it afterwards still gets the enum rather than the stand-in.
    """
    for name, attribute in list(vars(module).items()):
        if _is_imported_enum(attribute, module):
            setattr(module, name, _NullTolerantEnum(attribute, unset))


def _is_imported_enum(attribute: Any, module: ModuleType) -> bool:
    """Whether this module-level name is an enum class defined somewhere else."""
    return (
        isinstance(attribute, type)
        and issubclass(attribute, Enum)
        and attribute.__module__ != module.__name__
    )


def _patch_from_dict(module: ModuleType, unset: Any) -> None:
    """Make the module's model classes read a null object as absent.

    Only the null case is intercepted; a real payload goes to the generated from_dict
    untouched. A payload that is neither null nor an object still fails, but is named.
    """
    for attribute in list(vars(module).values()):
        if not isinstance(attribute, type) or attribute.__module__ != module.__name__:
            continue

        from_dict = getattr(attribute, "from_dict", None)
        original = getattr(from_dict, "__func__", None)
        if original is None:
            continue

        def tolerant_from_dict(cls: type, src_dict: Any, _original=original) -> Any:
            if src_dict is None:
                return unset
            if not isinstance(src_dict, Mapping):
                raise TypeError(_describe_unexpected_payload(cls, src_dict))
            return _original(cls, src_dict)

        attribute.from_dict = classmethod(tolerant_from_dict)


def _describe_unexpected_payload(cls: type, src_dict: Any) -> str:
    """Explain a from_dict payload that is not a JSON object."""
    quoted = repr(src_dict)
    if len(quoted) > UNEXPECTED_PAYLOAD_CHARS:
        quoted = f"{quoted[:UNEXPECTED_PAYLOAD_CHARS]}..."
    return (
        f"{cls.__name__} expected a JSON object but the server sent "
        f"{type(src_dict).__name__} {quoted}"
    )


def patch_null_values(module: ModuleType, unset: Any) -> bool:
    """Make one generated model module tolerate nulls where the schema promises a value.

    Returns True if the module was patched, False if it was already patched or holds
    nothing to patch.
    """
    if getattr(module, PATCH_MARKER, False):
        return False

    has_parsers = getattr(module, "datetime", None) is _datetime or hasattr(module, "UUID")
    has_enums = any(_is_imported_enum(attribute, module) for attribute in vars(module).values())
    has_models = any(
        isinstance(attribute, type)
        and attribute.__module__ == module.__name__
        and hasattr(attribute, "from_dict")
        for attribute in vars(module).values()
    )
    if not has_parsers and not has_enums and not has_models:
        return False

    _patch_parsers(module, unset)
    _patch_enums(module, unset)
    _patch_from_dict(module, unset)
    setattr(module, PATCH_MARKER, True)
    return True


def patch_models(models_package: str, unset: Any, modules: Mapping[str, ModuleType]) -> int:
    """Patch every already-imported model module of one API version.

    ``modules`` is normally sys.modules, injected so this stays testable. Importing the
    models package imports all of its modules eagerly, so the caller only has to import
    the package itself first — every model is then reachable here.
    """
    prefix = f"{models_package}."
    patched = 0

    for name, module in list(modules.items()):
        if not name.startswith(prefix) or module is None:
            continue
        try:
            if patch_null_values(module, unset):
                patched += 1
        except Exception as err:  # noqa: BLE001 - one odd module must not stop the rest
            _LOGGER.debug("Could not patch %s: %r", name, err)

    return patched
