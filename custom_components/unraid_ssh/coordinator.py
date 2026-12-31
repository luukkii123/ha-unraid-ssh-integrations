"""Two coordinators.

The fast one: one SSH round trip per interval, one Snapshot.
The slow one: the container image inventory plus one registry lookup per
unique image -- minutes, not seconds, so it runs on its own schedule.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .collect import (
    TruncatedOutput,
    build_inventory_command,
    build_remote_digest_command,
    build_state_command,
    split_output,
)
from .const import (
    CONF_HOST,
    CONF_HOST_KEY,
    CONF_PORT,
    CONF_PRIVATE_KEY,
    CONF_SCAN_INTERVAL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    POLL_TIMEOUT,
    UPDATE_TIMEOUT,
)
from .inventory import DashboardInventory, parse_inventory_sections
from .telemetry import FAST, INVENTORY
from .model import ImageStatus, Snapshot, build_snapshot, build_update_state, refs_to_check
from .parse import parse_image_digests, parse_inventory, parse_remote_digests
from .ssh import SSHAuthError, SSHError, SSHHostKeyError, UnraidSSH

if TYPE_CHECKING:
    from .icon_cache import ContainerIconCache

_LOGGER = logging.getLogger(__name__)

# Assignment instead of PEP 695 so the file still parses under Python 3.11.
UnraidConfigEntry = ConfigEntry["UnraidRuntime"]


@dataclass
class UnraidRuntime:
    client: UnraidSSH
    coordinator: "UnraidCoordinator"
    updates: "UpdateCoordinator"                 # always set in async_setup_entry
    icons: "ContainerIconCache"
    queue: Any = None
    server_device_id: str | None = None
    device_infos: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Unique id -> the first successful poll that did not expect it any more.
    #: Deliberately not in the registry: a restart costs one grace period, and
    #: a persisted clock would have to be migrated and cleaned up forever.
    stale_since: dict[str, datetime] = field(default_factory=dict)
    server_action_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def setting(entry: ConfigEntry, key: str, default: Any) -> Any:
    """Options win over data — options are what gets edited later."""
    return entry.options.get(key, entry.data.get(key, default))


def build_client(entry: ConfigEntry) -> UnraidSSH:
    return UnraidSSH(
        entry.data[CONF_HOST],
        int(entry.data.get(CONF_PORT, DEFAULT_PORT)),
        entry.data[CONF_PRIVATE_KEY],
        entry.data[CONF_HOST_KEY],
    )


_DataT = TypeVar("_DataT")


class _ServerCoordinator(DataUpdateCoordinator[_DataT]):
    """One poll at a time, which a button can start or join."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: UnraidSSH, *, name: str, interval: timedelta) -> None:
        super().__init__(hass, _LOGGER, name=name, update_interval=interval, config_entry=entry)
        self.entry = entry
        self.client = client
        self._lock = asyncio.Lock()

    async def async_check_now(self) -> None:
        """Button: poll now; if a poll is running, wait for it instead of starting another.

        Either way `last_update_success` and `data` are those of that poll
        afterwards: Home Assistant stores the result without yielding once
        `_async_update_data` has released the lock.
        """
        if self._lock.locked():
            async with self._lock:
                return
        await self.async_refresh()

    async def _async_update_data(self) -> _DataT:
        async with self._lock:
            return await self._async_poll()

    async def _async_poll(self) -> _DataT:
        raise NotImplementedError


class UnraidCoordinator(_ServerCoordinator[Snapshot]):
    """Polls the state command chain."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: UnraidSSH) -> None:
        super().__init__(
            hass, entry, client, name=f"{DOMAIN} {entry.title}",
            interval=timedelta(seconds=int(setting(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))),
        )
        self.host: str = entry.data[CONF_HOST]
        #: Compose container names on record, see `entity._recorded_compose_names`.
        self.compose_names: set[str] | None = None
        self._reported_failed: set[str] = set()
        self._inventory_due = 0.0
        self._streams_due = 0.0
        self._users_due = 0.0
        self._usb_mapping_due = 0.0
        self._inventory_state: DashboardInventory | None = None

    async def async_refresh_inventory(self) -> None:
        """A guarded array start needs current pool membership, even off cadence."""
        self._inventory_due = 0.0
        await self.async_refresh()

    async def _async_poll(self) -> Snapshot:
        now = monotonic()
        include_inventory = now >= self._inventory_due
        include_streams = now >= self._streams_due
        include_users = now >= self._users_due
        include_usb_mapping = now >= self._usb_mapping_due
        # Deadlines advance for attempted groups, including errors. Optional
        # probes must never fall into a retry loop on the normal poll cadence.
        if include_inventory:
            self._inventory_due = now + 300
        if include_streams:
            self._streams_due = now + 60
        if include_users:
            self._users_due = now + 300
        if include_usb_mapping:
            self._usb_mapping_due = now + 60
        inventory_requested = '\n'.join(('inv_usb', 'inv_coral', *(('inv_users',) if include_users else ()),
                                         *(('inv_usb_mapping',) if include_usb_mapping else ())))
        def invalidate_inventory():
            # Transport/truncation failure also consumes due groups. Keep that
            # failed sample separately so a subsequent skip cannot revive data
            # from the last complete Snapshot.
            previous = self._inventory_state or (self.data.inventory if self.data else None)
            self._inventory_state = parse_inventory_sections({'inv_requested': inventory_requested}, previous, sampled_at=now)
        try:
            result = await self.client.run(build_state_command(
                include_inventory=include_inventory, include_streams=include_streams, include_devices=True,
                include_users=include_users, include_usb_mapping=include_usb_mapping), timeout=POLL_TIMEOUT)
        except (SSHAuthError, SSHHostKeyError) as err:
            invalidate_inventory()
            raise ConfigEntryAuthFailed(str(err)) from err
        except SSHError as err:
            invalidate_inventory()
            raise UpdateFailed(f"SSH: {err}") from err
        requested = (*FAST, *(INVENTORY if include_inventory else ()), *(('dash_streams',) if include_streams else ()))
        try:
            # Parsing takes longer than the event loop may be held up.
            snapshot = await self.hass.async_add_executor_job(
                _parse, result.stdout, self.data, self._inventory_state,
                {'inv_requested': inventory_requested, 'dash_requested': '\n'.join(requested)}, monotonic())
        except TruncatedOutput as err:
            invalidate_inventory()
            raise UpdateFailed(f"output truncated ({len(result.stdout)} bytes)") from err
        self._inventory_state = snapshot.inventory
        new_failures = snapshot.failed - self._reported_failed
        if new_failures:
            _LOGGER.warning("unraid_ssh: sections unparsable on %s: %s", self.host, ", ".join(sorted(new_failures)))
        self._reported_failed = set(snapshot.failed)
        return snapshot


def _parse(
    stdout: str, previous: Snapshot | None, inventory: DashboardInventory | None,
    requested: dict[str, str], sampled_at: float,
) -> Snapshot:
    """One poll's output as a finished snapshot; runs in the executor."""
    return build_snapshot({**split_output(stdout), **requested}, previous, sampled_at=sampled_at, inventory=inventory)


@dataclass
class UpdateState:
    images: dict[str, ImageStatus]
    checked_at: datetime | None


class UpdateCoordinator(_ServerCoordinator[UpdateState]):
    """Slow: inventory, then one registry lookup per unique image, sequentially."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: UnraidSSH) -> None:
        super().__init__(
            hass, entry, client, name=f"{DOMAIN} updates {entry.title}",
            interval=timedelta(hours=int(setting(entry, CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))),
        )

    async def async_check_container(self, name: str) -> None:
        """After an update: ask the registry about this one image, keep the other answers."""
        async with self._lock:
            state = await self._async_poll(name)
        self.async_set_updated_data(state)

    async def _async_poll(self, only: str | None = None) -> UpdateState:
        known: dict[str, str | None] = {}
        try:
            inventory_result = await self.client.run(build_inventory_command(), timeout=POLL_TIMEOUT * 3)
            sections = split_output(inventory_result.stdout)
            if not {"containers", "images"} <= sections.keys():
                raise SSHError("incomplete update inventory")
            inventory = parse_inventory(sections.get("containers", ""))
            digests = parse_image_digests(sections.get("images", ""))
            refs = refs_to_check(inventory, digests)
            if only and self.data:
                known = {status.image_ref: status.remote_digest for status in self.data.images.values()}
                refs = [row.image_ref for row in inventory if row.name == only]
            remote_result = await self.client.run(build_remote_digest_command(refs), timeout=UPDATE_TIMEOUT)
            answers = parse_remote_digests(split_output(remote_result.stdout).get("remote", ""))
            # No answer (rate limit) must not erase the digest the update was offered for.
            remote = known | {ref: digest for ref, digest in answers.items() if digest}
        except (SSHAuthError, SSHHostKeyError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (SSHError, TruncatedOutput) as err:
            raise UpdateFailed(f"update check: {err}") from err
        images = build_update_state(inventory, digests, remote)
        unknown = sorted(name for name, s in images.items() if s.remote_digest is None)
        if unknown:
            _LOGGER.info("unraid_ssh: no registry answer for %d image(s): %s", len(unknown), ", ".join(unknown[:10]))
        return UpdateState(images=images, checked_at=dt_util.utcnow())
