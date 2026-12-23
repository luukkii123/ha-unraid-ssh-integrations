"""Prune entities after the successful-poll grace period.

Every entity type is judged the same way: absent from every successful poll
for `STALE_GRACE`, and only once the section that would have reported it
parsed. Container controls, updates and restarts were exempt until 0.5.0,
while container identities were migrating. The exemption outlived its reason
and cost half the device list: a one-off `docker run` caught mid-poll left a
switch and a restart button behind for good, and nothing ever removed them.
One exception stays, for a different reason: members of a stack that still
exists are kept while the stack is down (`_container_still_owned`).
The clocks are runtime-only; reloading an entry resets them without removing
anything.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from . import binary_sensor, button, sensor, switch, update
from .const import DOMAIN, STALE_GRACE
from .coordinator import UnraidConfigEntry
from .devices import container_device_suffix, device_belongs_only_to, share_device_suffix
from .entity import recorded_identity
from .model import Snapshot, find_container, find_container_by_key, find_stack_by_key, stack_key
from .parse import container_is_hidden
from .telemetry import docker_internal_interface

_LOGGER = logging.getLogger(__name__)

#: Which sections have to have parsed before a unique id of this shape may be
#: judged at all. A failed section means the server told us nothing about that
#: kind of thing this poll -- not that the thing is gone.
_ENTITY_SECTIONS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("coral_temp_", "coral_status_"), frozenset({"inv_coral"})),
    (("net_rx_", "net_tx_"), frozenset({"dash_interfaces"})),
    (("disk_smart_",), frozenset({"disks", "dash_smart"})),
    # A stack can come from a compose.manager folder, from `docker compose ls`
    # or from a container's project label alone, so all three have to be
    # readable before a missing stack means anything. The spec asks only for
    # `compose` and `stacks`; `docker` is added because a stack that exists
    # purely through its containers' labels would otherwise vanish from the
    # snapshot whenever `docker ps` fails. Listed before the containers because
    # `update_all_stack_` also starts with their `update_`.
    (("stack_", "restart_stack_", "update_all_stack_"), frozenset({"docker", "compose", "stacks"})),
    # Only a limit that was read as "none" may remove the limit sensor.
    (("container_ram_limit_",), frozenset({"docker", "docker_limits"})),
    (("container_", "update_", "restart_container_"), frozenset({"docker"})),
    (("vm_", "vm_state_", "restart_vm_"), frozenset({"vms"})),
    (("disk_temp_", "disk_usage_", "disk_total_", "disk_used_", "disk_free_", "disk_status_", "disk_spundown_"), frozenset({"disks"})),
    (("share_used_", "share_free_"), frozenset({"shares"})),
    (("gpu_util_", "gpu_vram_", "gpu_temp_", "gpu_power_", "gpu_fan_"), frozenset({"gpu"})),
    (("temp_", "fan_"), frozenset({"sensors"})),
)

#: The same question for a device identifier suffix.
_DEVICE_SECTIONS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("disk_",), frozenset({"disks"})),
    (("share_",), frozenset({"shares"})),
    (("stack_",), frozenset({"docker", "compose", "stacks"})),
    (("vm_",), frozenset({"vms"})),
    # Both historic shared devices and individual standalone devices can be
    # removed manually only when the current successful snapshot excludes them.
    (("containers", "container_"), frozenset({"docker"})),
)


def _sections(table: tuple[tuple[tuple[str, ...], frozenset[str]], ...], suffix: str) -> frozenset[str] | None:
    """`None` means: a shape this cleanup does not know, so never a candidate.

    Every server-level entity lands here -- `cpu_percent`, `array_state`,
    `cpu_temp`, `check_updates` -- and so would anything a future version adds
    without a line in the table above. An unknown shape is far more likely to
    be an entity of ours that the table forgot than an orphan worth deleting,
    and the cost of being wrong is asymmetric.
    """
    return next((sections for prefixes, sections in table if suffix.startswith(prefixes)), None)


_CONTAINER_PREFIXES: tuple[str, ...] = ("restart_container_", "container_ram_used_", "container_ram_limit_", "container_cpu_", "container_", "update_")


def _container_still_owned(suffix: str, snapshot: Snapshot, name: str | None) -> bool:
    """Whether a container-shaped key still has an owner, even with no container.

    Switching a stack off runs `docker compose down`, which removes its
    containers outright -- they are gone from `docker ps -a`, not stopped. An
    absent member of a stack that still exists is therefore a stack that is
    down, not an orphan: deleting it would cost its labels, area and entity id
    the next time the stack comes up. The canonical key names its stack, so
    that is checked. A name-shaped key (a standalone container, or a legacy
    alias of a Compose container from before 0.4.0) is owned exactly while a
    container of that name exists -- a deleted standalone container really is
    gone from `docker ps -a`.

    `name` is the container name last recorded for the entity. A hidden one
    (`parse.container_is_hidden`) owns nothing, and neither does a limit sensor
    whose container was read to have no limit.
    """
    if name is not None and container_is_hidden(name):
        return False
    body = next((suffix.removeprefix(p) for p in _CONTAINER_PREFIXES if suffix.startswith(p)), None)
    if body is None:
        return False
    if suffix.startswith("container_ram_limit_"):
        container = find_container_by_key(snapshot, body) or find_container(snapshot, body)
        if container is not None and snapshot.container_limits.get(container.name) == 0:
            return False
    if body.startswith("compose:"):
        try:
            owner = json.loads(body.removeprefix("compose:"))[0]
        except (ValueError, IndexError, TypeError):
            return False
        return find_stack_by_key(snapshot, owner) is not None
    return find_container(snapshot, body) is not None


def expected_keys(entry: UnraidConfigEntry, snapshot: Snapshot) -> set[str]:
    """Every unique-id suffix the platforms stand behind for this snapshot.

    Each platform answers from the same walk it builds its entities from
    (`_plan`), so expectation and creation cannot drift apart. Where they
    differ on purpose -- a container whose device is not yet decidable, a
    stack without a compose file, a temperature channel out of range -- the
    walk still yields the key, and the entity survives.
    """
    fast = entry.runtime_data.coordinator
    return (
        sensor.expected_keys(fast, snapshot)
        | binary_sensor.expected_keys(fast, snapshot)
        | switch.expected_keys(fast, snapshot)
        | update.expected_keys(fast, snapshot)
        | button.expected_keys(fast, snapshot)
    )


def expected_device_suffixes(snapshot: Snapshot) -> set[str]:
    """The device identifier suffixes this snapshot accounts for.

    `""` is the server device; it is listed so that the membership test below
    reads the same for it as for every child, and it is additionally refused
    outright in `can_remove_device`.
    """
    suffixes = {""}
    suffixes |= {f"disk_{disk.name}" for disk in snapshot.disks}
    suffixes |= {share_device_suffix(share.name) for share in snapshot.shares}
    suffixes |= {f"stack_{stack_key(stack)}" for stack in snapshot.stacks}
    suffixes |= {f"vm_{vm.name}" for vm in snapshot.vms}
    # Standalone containers have individual devices; Compose members share
    # their stack device.
    suffixes |= {container_device_suffix(snapshot, c) for c in snapshot.containers}
    return suffixes


def _identifier(entry: UnraidConfigEntry, suffix: str) -> tuple[str, str]:
    return (DOMAIN, f"{entry.entry_id}_{suffix}" if suffix else entry.entry_id)


@callback
def async_prune_stale(hass: HomeAssistant, entry: UnraidConfigEntry) -> None:
    """Drop entities absent from every successful poll for `STALE_GRACE`."""
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    snapshot = coordinator.data
    if not coordinator.last_update_success or snapshot is None:
        return
    prefix = entry.entry_id + "_"
    expected = {prefix + key for key in expected_keys(entry, snapshot)}
    failures = snapshot.unconfirmed | snapshot.telemetry.failed | snapshot.inventory.failed
    registry = er.async_get(hass)
    now = dt_util.utcnow()
    clocks: dict[str, datetime] = {}
    removed: list[tuple[str, str | None]] = []

    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.platform != DOMAIN:
            continue
        unique_id = item.unique_id
        if unique_id in expected:
            continue                       # back, or never gone: the clock is dropped
        suffix = unique_id.removeprefix(prefix)
        sections = _sections(_ENTITY_SECTIONS, suffix)
        if sections is None:
            continue
        if not sections & failures and _container_still_owned(
                suffix, snapshot, recorded_identity(item).get("name")):
            continue                       # a stack that is down, not an orphan
        if sections & failures:
            # Not judged this poll. The clock is neither started nor reset --
            # a server that cannot answer must not buy an entity more time,
            # and must not cost it any either.
            if unique_id in runtime.stale_since:
                clocks[unique_id] = runtime.stale_since[unique_id]
            continue
        since = runtime.stale_since.get(unique_id, now)
        if now - since < STALE_GRACE:
            clocks[unique_id] = since
            continue
        registry.async_remove(item.entity_id)
        removed.append((item.entity_id, item.device_id))
    runtime.stale_since = clocks

    minutes = int(STALE_GRACE.total_seconds() // 60)
    for entity_id, _ in removed:
        _LOGGER.info("unraid_ssh: removed %s (absent for %d min)", entity_id, minutes)
    if removed:
        async_forget_docker_interfaces(hass, entry)
    _remove_empty_devices(hass, entry, registry)


def _docker_interface_suffix(suffix: str) -> bool:
    """Whether a unique-id suffix is the rate sensor of a Docker-internal link."""
    for prefix in ("net_rx_", "net_tx_"):
        if suffix.startswith(prefix):
            try:
                name = bytes.fromhex(suffix.removeprefix(prefix)).decode("utf-8")
            except ValueError:
                return False
            return docker_internal_interface(name)
    return False


@callback
def async_forget_docker_interfaces(hass: HomeAssistant, entry: UnraidConfigEntry) -> int:
    """Drop the registry's record of our deleted Docker-internal link sensors.

    Home Assistant keeps every removed entity as a deleted entry so that it can
    restore its settings if the same unique id comes back, and for a config
    entry that still exists it keeps them forever. A `veth` or `br-<id>` name
    never comes back, so up to 0.10 every container start left two such
    entries behind -- 150 000 on the real server, all held in memory and
    rewritten with every registry save. Only those of this entry are touched.
    """
    registry = er.async_get(hass)
    prefix = entry.entry_id + "_"
    stale = [
        key
        for key, item in registry.deleted_entities.items()
        if item.platform == DOMAIN
        and item.config_entry_id == entry.entry_id
        and item.unique_id.startswith(prefix)
        and _docker_interface_suffix(item.unique_id.removeprefix(prefix))
    ]
    for key in stale:
        del registry.deleted_entities[key]
    if stale:
        registry.async_schedule_save()
        _LOGGER.info("unraid_ssh: forgot %d deleted Docker-internal interface entities", len(stale))
    return len(stale)


def _remove_empty_devices(hass: HomeAssistant, entry: UnraidConfigEntry, registry: er.EntityRegistry) -> None:
    """Drop our devices that nothing points at and the snapshot no longer has.

    This runs on every successful poll, not only after an entity removal in
    the same pass: a device whose last entity went some other way -- a manual
    delete, or an older version that removed entities but kept their device --
    would otherwise stay forever. Thirty-two such empty shells of one-off
    containers stood in the device list of the real server before 0.5.0.
    `can_remove_device` is the same test the Home Assistant UI asks before a
    manual delete: never the server device, never a device the snapshot still
    accounts for, never while the section that would report it failed.
    """
    runtime = entry.runtime_data
    devices = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if device.id == runtime.server_device_id or not device_belongs_only_to(device, entry.entry_id):
            continue
        # Include disabled entries and other integrations: an empty device is
        # one nothing points at any more. The shared "standalone containers"
        # device may fall too -- it is recreated the moment one reappears.
        if er.async_entries_for_device(registry, device.id, include_disabled_entities=True):
            continue
        if not can_remove_device(entry, device):
            continue
        devices.async_remove_device(device.id)
        _LOGGER.info("unraid_ssh: removed empty device %s", device.name)


def can_remove_device(entry: UnraidConfigEntry, device: dr.DeviceEntry) -> bool:
    """Whether the user may delete this device from the Home Assistant UI.

    Allowed exactly when the current snapshot accounts for none of the
    device's identifiers -- which is the manual way past the grace period.
    Refused while the relevant section failed, because a snapshot that could
    not read `docker` is not evidence that a container is gone. The server
    device is never removable: deleting it would take the whole entry's
    top-level entities with it and nothing would bring them back but a reload.
    """
    snapshot = entry.runtime_data.coordinator.data
    if snapshot is None:
        return False
    ours = [identifier for domain, identifier in device.identifiers if domain == DOMAIN]
    if not ours:
        return False
    expected = {_identifier(entry, suffix) for suffix in expected_device_suffixes(snapshot)}
    for identifier in ours:
        if (DOMAIN, identifier) in expected:
            return False
        sections = _sections(_DEVICE_SECTIONS, identifier.removeprefix(entry.entry_id + "_"))
        if sections is None or sections & snapshot.unconfirmed:
            return False
    return True
