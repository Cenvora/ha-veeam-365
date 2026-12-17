"""The operations the integration calls exist in the API versions it expects them in.

The buttons once named model modules that existed in no version of veeam-365; the
ImportError was swallowed and every button did nothing. These check every operation name in
the integration against the SDK's operation table instead.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from custom_components.veeam_365 import button, sdk
from custom_components.veeam_365.const import API_VERSIONS

MODULES = sorted(API_VERSIONS.values())
COMPONENT = Path(__file__).parent.parent / "custom_components" / "veeam_365"
BUTTONS = (
    *button.JOB_BUTTONS,
    *button.COPY_JOB_BUTTONS,
    *button.REPOSITORY_BUTTONS,
    *button.REPOSITORY_MAINTENANCE_BUTTONS,
    *button.ORGANIZATION_BUTTONS,
)


def _operation_names() -> list[str]:
    """Every "tag.operation" literal in the integration, plus the buttons' operations."""
    found = {
        name
        for path in COMPONENT.glob("*.py")
        for name in re.findall(r'"([a-z_]+\.[a-z_]+)"', path.read_text(encoding="utf-8"))
    }
    found.update(description.operation for description in BUTTONS)
    return sorted(found)


@pytest.mark.parametrize("operation", _operation_names())
def test_every_operation_exists_in_some_version(operation):
    """A typo, or an operation the SDK renamed, would silently disable a feature."""
    assert any(sdk.load_sdk(module).has_operation(operation) for module in MODULES), operation


def test_every_operation_is_found():
    """The scan above must see the calls, or it checks nothing."""
    names = _operation_names()
    assert "job.job_get" in names
    assert "events.events_get" in names
    assert len(names) >= 20


@pytest.mark.parametrize(
    "description",
    [*button.JOB_BUTTONS, *button.COPY_JOB_BUTTONS, *button.REPOSITORY_BUTTONS],
    ids=lambda description: description.operation,
)
def test_unconditional_buttons_exist_in_every_version(description):
    for module in MODULES:
        assert sdk.load_sdk(module).has_operation(description.operation), module


@pytest.mark.parametrize("api_module", MODULES)
def test_button_id_arguments_match_the_operations(api_module):
    """job_* actions take job_id, copy jobs take id, repositories repository_id."""
    loaded = sdk.load_sdk(api_module)
    for description in BUTTONS:
        if not loaded.has_operation(description.operation):
            continue  # a version without it gets no button (see button.async_setup_entry)
        if description.id_param is None:
            # The item goes in the body instead
            assert description.body_fn is not None, description.operation
        else:
            assert loaded.accepts(description.operation, description.id_param), (
                api_module,
                description.operation,
            )
        if loaded.accepts(description.operation, "body"):
            assert (
                description.start_options or description.body_fn
            ), f"{description.operation} needs a body"


def test_only_v8_collections_are_paged():
    assert sdk.load_sdk("v8").accepts("job.job_get", "limit")
    assert not sdk.load_sdk("v7").accepts("job.job_get", "limit")


@pytest.mark.parametrize("api_module", ["v7", "v8"])
def test_the_organization_sync_body_builds_on_each_version(api_module):
    (description,) = button.ORGANIZATION_BUTTONS
    body = description.body_fn("org-1")
    assert body == {"type": "Incremental"}


def test_starting_maintenance_never_force_stops_backups():
    start = next(d for d in button.REPOSITORY_MAINTENANCE_BUTTONS if d.key == "start_maintenance")
    body = start.body_fn("33333333-3333-3333-3333-333333333333")
    assert body == {
        "repositoryIds": ["33333333-3333-3333-3333-333333333333"],
        "waitingConfig": {
            "waitForSessionsTimeout": 60,
            "forceStopSessions": False,
            "forceStopSessionsTimeout": 10,
        },
    }
