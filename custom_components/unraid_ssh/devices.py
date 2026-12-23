"""Stable suffixes shared by device-producing entity platforms."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .model import Snapshot, find_stack, stack_key
from .parse import Container

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceEntry, DeviceInfo


def container_assignment_complete(snapshot: Snapshot, container: Container | None) -> bool:
    """Project members need stack metadata to resolve their stable folder ID."""
    return "docker" not in snapshot.unconfirmed and (
        (container is not None and not container.project)
        or not {"compose", "stacks"} & snapshot.unconfirmed
    )


def container_device_suffix(snapshot: Snapshot, container: Container) -> str:
    """Return the stable child-device suffix for a container."""
    if not container.project:
        return f"container_{container.name}"
    stack = find_stack(snapshot, container.project)
    return f"stack_{stack_key(stack) if stack else container.project}"


def share_device_suffix(name: str) -> str:
    """Keep the complete share name in its child-device suffix."""
    return f"share_{name}"


# Home Assistant 2026.10 and later keep the old ways to read a device or a
# `DeviceInfo` working, but look for the caller in every loaded module each time
# they are used -- milliseconds per device and poll. Read both through these two.


def device_info_fields(info: DeviceInfo) -> dict[str, Any]:
    """The set fields of a device info, a dataclass or (before 2026.12) a dict."""
    return info.as_dict() if hasattr(info, "as_dict") else dict(info)


def device_belongs_only_to(device: DeviceEntry, entry_id: str) -> bool:
    """Whether no other config entry shares the device; from 2026.10 none can."""
    if hasattr(device, "config_entry_id"):
        return device.config_entry_id == entry_id
    return device.config_entries == {entry_id}
