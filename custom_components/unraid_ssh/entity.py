"""Entity base, device cards and the helper that adds entities as they appear."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import partial
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .const import DOMAIN, ENTITY_ICONS
from .coordinator import UnraidCoordinator
from .devices import container_assignment_complete, container_device_suffix, share_device_suffix
from .icon_cache import ContainerIconCache
from .model import (
    Snapshot, Stack, vm_metadata, container_identity, container_key, container_metadata,
    find_container_by_key, find_stack, stack_key,
)
from .parse import Container, Disk, Share, Vm

MANUFACTURER = "Lime Technology"


def _server_id(coordinator: UnraidCoordinator) -> tuple[str, str]:
    return (DOMAIN, coordinator.entry.entry_id)


def server_device(coordinator: UnraidCoordinator) -> DeviceInfo:
    array = coordinator.data.array if coordinator.data else None
    return DeviceInfo(
        identifiers={_server_id(coordinator)},
        name=coordinator.entry.title,
        manufacturer=MANUFACTURER,
        model="Unraid",
        sw_version=array.version if array else None,
        configuration_url=f"http://{coordinator.host}",
    )


def _child(
    coordinator: UnraidCoordinator,
    suffix: str,
    translation_key: str,
    model: str,
    component: str | None = None,
    **extra: Any,
) -> DeviceInfo:
    """A translated device below the server one.

    Every child carries the entry title, without exception. With
    `has_entity_name` the device name becomes the stem of every entity id
    created on it, so this is what makes the README's promise true -- the entry
    title is the prefix of all of them -- and what keeps `Test VM 1` or
    `nginx` from colliding with the entity ids of the other Unraid integration,
    where Home Assistant would silently append `_2`.
    """
    placeholders = {"prefix": coordinator.entry.title}
    if component is not None:
        placeholders["component"] = component
    return DeviceInfo(
        identifiers={(DOMAIN, f"{coordinator.entry.entry_id}_{suffix}")},
        translation_key=translation_key,
        translation_placeholders=placeholders,
        manufacturer=MANUFACTURER,
        model=model,
        **_parent_device(coordinator),
        **extra,
    )


def _parent_device(coordinator: UnraidCoordinator) -> dict[str, Any]:
    """Use the parent API available in the installed HA version."""
    if "via_device_id" not in DeviceInfo.__annotations__:
        return {"via_device": _server_id(coordinator)}
    device_id = getattr(coordinator.entry.runtime_data, "server_device_id", None)
    return {"via_device_id": device_id} if device_id else {}


def _preserve_failed_device(entity: Entity, coordinator: UnraidCoordinator, info: DeviceInfo) -> DeviceInfo:
    """A partial snapshot must not let platform setup bypass migration guards."""
    snapshot = coordinator.data
    suffix = entity.unique_id.removeprefix(coordinator.entry.entry_id + "_")
    section = next((section for prefixes, section in (
        (("container_", "update_", "restart_container_"), "docker"),
        (("gpu_util_", "gpu_vram_", "gpu_temp_", "gpu_power_", "gpu_fan_"), "gpu"),
        (("share_used_", "share_free_"), "shares"),
    ) if suffix.startswith(prefixes)), None)
    if snapshot is None or entity.hass is None:
        return info
    if section == "docker":
        prefix = next(p for p in ("restart_container_", "container_ram_used_", "container_ram_limit_", "container_cpu_", "container_", "update_") if suffix.startswith(p))
        key = suffix.removeprefix(prefix)
        failed = not container_assignment_complete(snapshot, find_container_by_key(snapshot, key))
    else:
        failed = section in snapshot.unconfirmed
    if not failed:
        return info
    registry = er.async_get(entity.hass)
    entity_id = registry.async_get_entity_id(entity.platform.domain, DOMAIN, entity.unique_id)
    if entity_id and (device_id := registry.async_get(entity_id).device_id):
        if device := dr.async_get(entity.hass).async_get(device_id):
            return DeviceInfo(identifiers=device.identifiers)
    return info


def recorded_identity(item: er.RegistryEntry) -> dict[str, Any]:
    """The container identity `remember_container_identity` left on an entry."""
    return item.options.get(DOMAIN, {}).get("container_identity", {})


def _recorded_compose_names(coordinator: UnraidCoordinator) -> set[str]:
    """Names of every container once seen as a Compose member.

    One walk over the registry per poll: `migration.async_reconcile_devices`
    drops the set before anything asks for it again.
    """
    if coordinator.compose_names is None:
        entries = er.async_entries_for_config_entry(er.async_get(coordinator.hass), coordinator.entry.entry_id)
        records = [recorded_identity(item) for item in entries if item.platform == DOMAIN]
        coordinator.compose_names = {record["name"] for record in records if record.get("kind") == "compose"}
    return coordinator.compose_names


def container_identity_regressed(coordinator: UnraidCoordinator, container: Container) -> bool:
    """Known Compose containers must not become new name aliases on label loss.

    The evidence lives on our entity registry entries, so it also survives an
    integration reload. A complete new Compose identity is an explicit change;
    absent labels are not evidence for a new standalone/legacy identity.
    """
    if (container.project and container_identity(coordinator.data, container)[1] == "stable"):
        return False
    if not hasattr(coordinator, "hass"):
        return False
    return container.name in _recorded_compose_names(coordinator)


def remember_container_identity(coordinator: UnraidCoordinator, container: Container, entity_id: str) -> None:
    """Persist only positively observed canonical identity, preserving options."""
    key, status = container_identity(coordinator.data, container)
    if not container.project or status != "stable":
        return
    registry = er.async_get(coordinator.hass)
    item = registry.async_get(entity_id)
    if item is None or item.platform != DOMAIN or item.config_entry_id != coordinator.entry.entry_id:
        return
    options = dict(item.options.get(DOMAIN, {}))
    record = {"name": container.name, "key": key, "kind": "compose"}
    if options.get("container_identity") != record:
        options["container_identity"] = record
        registry.async_update_entity_options(entity_id, DOMAIN, options)
        _recorded_compose_names(coordinator).add(container.name)


def can_register_container(coordinator: UnraidCoordinator, container: Container, domain: str, prefix: str | None = None) -> bool:
    """Defer uncertain new assignments; existing entities retain their device."""
    if container_identity_regressed(coordinator, container):
        return False
    if (container_assignment_complete(coordinator.data, container)
            and container_identity(coordinator.data, container)[1] != "ambiguous"):
        return True
    registry = er.async_get(coordinator.hass)
    prefix = prefix or {"switch": "container", "update": "update", "button": "restart_container"}[domain]
    unique_id = f"{coordinator.entry.entry_id}_{prefix}_{container_key(coordinator.data, container)}"
    entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
    if entity_id is None:
        return False
    item = registry.async_get(entity_id)
    return (
        item.config_entry_id == coordinator.entry.entry_id
        and item.device_id is not None
        and dr.async_get(coordinator.hass).async_get(item.device_id) is not None
    )


def disk_device(coordinator: UnraidCoordinator, disk: Disk) -> DeviceInfo:
    return _child(coordinator, f"disk_{disk.name}", "disk", f"{disk.kind} disk", disk.name)


def stack_device(coordinator: UnraidCoordinator, stack: Stack) -> DeviceInfo:
    """Identified by the folder basename, not by the live project name.

    `Stack.name` is the running project's name while the stack is up and a
    derived one while it is down, so keying the device on it would hand the
    same stack two devices over its lifetime -- and the older one would stay
    behind, forever unavailable. `model.stack_key` is the part that does not
    move.
    """
    key = stack_key(stack)
    return _child(coordinator, f"stack_{key}", "stack", "Compose stack", key)


def loose_containers_device(coordinator: UnraidCoordinator) -> DeviceInfo:
    return _child(coordinator, "containers", "standalone_containers", "Docker containers")


def device_for_container(coordinator: UnraidCoordinator, container: Container) -> DeviceInfo:
    """Return an individual standalone device or the container's stack device."""
    snapshot = coordinator.data
    if snapshot is None:
        raise ValueError("container device assignment requires a fast snapshot")
    suffix = container_device_suffix(snapshot, container)
    if not container.project:
        return _child(coordinator, suffix, "container", "Docker container", container.name)
    if stack := find_stack(snapshot, container.project):
        return stack_device(coordinator, stack)
    return _child(coordinator, suffix, "stack", "Compose stack", container.project)


def share_device(coordinator: UnraidCoordinator, share: Share) -> DeviceInfo:
    return _child(coordinator, share_device_suffix(share.name), "share", "Unraid share", share.name)


def vm_device(coordinator: UnraidCoordinator, vm: Vm) -> DeviceInfo:
    return _child(coordinator, f"vm_{vm.name}", "vm", "Virtual machine", vm.name)


class UnraidEntity(CoordinatorEntity[UnraidCoordinator]):
    """Base for every entity: device, unique id, icon, item lookup."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: UnraidCoordinator,
        description: EntityDescription,
        device: DeviceInfo,
        unique_suffix: str,
        item_key: Any = None,
        finder: Callable[[Snapshot, Any], Any] | None = None,
        placeholders: dict[str, str] | None = None,
        *,
        use_device_name: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{unique_suffix}"
        self._attr_device_info = device
        if use_device_name:
            # The main entity of a device: name None (with has_entity_name) makes
            # HA show the device name alone. A translated name here would repeat
            # it -- "nginx nginx", "Stack webstack Stack" -- and that repetition
            # is baked into the entity id at creation time.
            self._attr_name = None
        else:
            self._attr_translation_key = description.translation_key or description.key
            if placeholders:
                self._attr_translation_placeholders = placeholders
        # HA supplies a default icon per device class, but not for ENUM.
        if getattr(description, "device_class", None) in (None, SensorDeviceClass.ENUM):
            self._attr_icon = ENTITY_ICONS.get(description.key)
        self._item_key = item_key
        self._finder = finder

    @property
    def device_info(self) -> DeviceInfo:
        return _preserve_failed_device(self, self.coordinator, self._attr_device_info)

    @property
    def snapshot(self) -> Snapshot | None:
        return self.coordinator.data

    @property
    def item(self) -> Any:
        """The current object this entity describes, or None (server-level: the snapshot)."""
        if self.snapshot is None:
            return None
        if self._finder is None:
            return self.snapshot
        return self._finder(self.snapshot, self._item_key)

    @property
    def available(self) -> bool:
        return super().available and self.item is not None


def track_new(
    coordinator: DataUpdateCoordinator[Any],
    async_add_entities: AddEntitiesCallback,
    plan: Callable[[Any], Iterable[tuple[str, Callable[[], Entity] | None]]],
    *,
    listen_to: tuple[DataUpdateCoordinator[Any], ...] = (),
) -> None:
    """Add unseen entities when primary data or a dependent coordinator changes.

    ``plan`` always receives ``coordinator.data`` and yields each unique key with
    the factory of its entity, or ``None`` while it must not be created. Only
    unseen entities are built. Platforms whose plan also depends on another
    coordinator pass it through ``listen_to`` so discovery is retried when that
    secondary data becomes complete.
    """
    known: set[str] = set()

    def _sync() -> None:
        if coordinator.data is None:
            return
        fresh = {key: make() for key, make in plan(coordinator.data) if make is not None and key not in known}
        if fresh:
            known.update(fresh)
            for key, entity in fresh.items():
                # Without this the set would remember a key forever: a
                # container that comes back after the cleanup removed it would
                # be filtered out here and never get its entity again, even
                # though its unique id is free.
                entity.async_on_remove(partial(known.discard, key))
            async_add_entities(list(fresh.values()))

    _sync()
    for source in (coordinator, *listen_to):
        coordinator.entry.async_on_unload(source.async_add_listener(_sync))


class ContainerPictureMixin:
    """Same live picture and listener lifecycle for every container entity."""

    _icons: ContainerIconCache
    _container_name: str
    _container_key: str
    _role = "control"

    @property
    def current_container(self) -> Container | None:
        fast = getattr(self, "_fast", self.coordinator)
        # HA updates the registry entry when an exact legacy identity is
        # promoted after labels recover. Loaded entities must follow it too.
        if registry_entry := getattr(self, "registry_entry", None):
            suffix = registry_entry.unique_id.removeprefix(fast.entry.entry_id + "_")
            prefix = {"control": "container_", "update": "update_", "restart": "restart_container_",
                      "cpu": "container_cpu_", "ram_used": "container_ram_used_", "ram_limit": "container_ram_limit_"}[self._role]
            if suffix.startswith(prefix):
                self._container_key = suffix.removeprefix(prefix)
        return find_container_by_key(fast.data, self._container_key) if fast.data else None

    @property
    def item(self) -> Container | None:
        return self.current_container

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fast = getattr(self, "_fast", self.coordinator)
        if container := self.current_container:
            self._last_metadata = container_metadata(fast.data, container, fast.entry.entry_id, self._role)
        return getattr(self, "_last_metadata", {"kind": "container", "role": self._role,
                       "config_entry_id": fast.entry.entry_id, "container_key": self._container_key})

    @property
    def device_info(self) -> DeviceInfo:
        fast = getattr(self, "_fast", self.coordinator)
        snapshot = fast.data
        if snapshot is not None:
            if container := self.current_container:
                if container_assignment_complete(snapshot, container):
                    self._attr_device_info = device_for_container(fast, container)
        return _preserve_failed_device(self, fast, self._attr_device_info)

    @property
    def entity_picture(self) -> str | None:
        container = self.current_container
        return self._icons.picture(container.name if container else self._container_name)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._icons.async_add_listener(self.async_write_ha_state))
        if container := self.current_container:
            remember_container_identity(getattr(self, "_fast", self.coordinator), container, self.entity_id)


class VmMetadataMixin:
    """Stable VM metadata on its existing device and name identity."""
    _role = "state"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.item is not None:
            self._last_vm_metadata = vm_metadata(self.item, self.coordinator.entry.entry_id, self._role)
        return getattr(self, "_last_vm_metadata", {"kind": "vm", "role": self._role,
                       "config_entry_id": self.coordinator.entry.entry_id, "vm_key": self._item_key})
