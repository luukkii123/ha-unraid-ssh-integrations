"""The snapshot one poll produces, assembled section by section.

Each section is parsed on its own: a parser that raises marks its section in
`Snapshot.failed` and leaves the others intact -- after its last reading has been
held for `HOLD_POLLS` polls (`Snapshot.held`). Stacks come from the
compose.manager project folders (so a downed stack keeps existing) and are
enriched with `docker compose ls` and the container labels. A container whose
project label belongs to none of those still gets a stack of its own, so no
container is ever dropped on the floor.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import json
import re
import time
from typing import Any, Callable

from . import parse
from .const import HOLD_POLLS
from .inventory import DashboardInventory, parse_inventory_sections
from .telemetry import DashboardTelemetry, parse_dashboard_sections
from .icons import IconSource, parse_icon_metadata
from .parse import (
    ArrayInfo,
    Container,
    CpuTimes,
    Disk,
    Gpu,
    HwSensor,
    Load,
    Memory,
    Share,
    Vm,
    sensor_key,
    temp_plausible,
)

_INVALID_PROJECT_CHARS = re.compile(r"[^a-z0-9_-]+")


def normalize_project_name(name: str) -> str:
    """Compose project-name rules: lowercase, [a-z0-9_-], no leading/trailing -/_.

    A run of invalid characters collapses into a single `-`, the way compose
    itself turns a folder like `Stack Delta` into `stack-delta`.
    """
    return _INVALID_PROJECT_CHARS.sub("-", name.strip().lower()).strip("-_")


_UNRAID_PROJECT_CHARS = re.compile(r"[.\s-]")


def unraid_project_name(name: str) -> str:
    """The project name Unraid's own Compose Manager starts a folder under.

    Not compose's rule -- the plugin's. `sanitizeStr()` in
    `/usr/local/emhttp/plugins/compose.manager/php/util.php` (lines 3-8)
    replaces `.`, space and `-` with `_` and lowercases the result; the string
    it is applied to comes from
    `/usr/local/emhttp/plugins/compose.manager/php/compose_util.php`
    (lines 47-51): the folder basename, replaced by the content of the folder's
    `name` file where that file exists -- which is exactly what
    `parse.StackDir.name` already holds. The result is handed to `compose.sh`
    as `-p`, so it is the name under which the stack comes up.

    Read off this server: the folder `net-bridge` has no `name` file and runs
    as the project `net_bridge`; `Stack-Delta` has a `name` file saying
    `Stack Delta` and would come up as `stack_delta`.
    """
    return _UNRAID_PROJECT_CHARS.sub("_", name).lower()


@dataclass(frozen=True)
class Stack:
    name: str                  # the live project name while it runs, the fallback while it is down
    manager_name: str          # what Unraid would start it as, "" without a folder
    folder: str                # compose.manager project folder, "" when only seen in compose ls
    autostart: bool
    present: bool              # listed by `docker compose ls -a`
    running: int
    config_files: tuple[str, ...]
    containers: tuple[Container, ...]
    #: Name the Compose Manager shows: the folder's `name` file, else the folder
    #: basename; "" for a stack without a folder.
    display_name: str = ""
    #: Compose order and icon labels from the folder's compose files, also
    #: while the stack is down; None when they could not be read.
    services: parse.StackServices | None = None


def stack_key(stack: Stack) -> str:
    """The one name of a stack that does not move: its folder basename.

    `Stack.name` changes when the stack goes down (live project name -> derived
    name), so anything that has to stay put across a restart -- a device
    identifier, an entity's unique id -- keys on this instead. Only a stack
    without a folder has nothing but its project name, and that one cannot
    change: it exists only while compose reports it.
    """
    if stack.folder:
        return stack.folder.rstrip("/").rsplit("/", 1)[-1]
    return stack.name


def _match_projects(
    stack_dirs: list[parse.StackDir],
    projects: list[parse.ComposeProject],
) -> dict[int, parse.ComposeProject]:
    """Map folder index -> compose project.

    Three rules, in this order. First the compose-style name: the folder's
    `name` file, normalized, is often the project name outright. Then Unraid's
    own name -- `net-bridge` on disk becomes the project `net_bridge`, and that
    is what the Compose Manager itself would start it as. Only then the config
    files: a project started by hand from inside the folder is tied to it by
    that path alone. All name matches are resolved before any path match, so
    the order of the folders cannot let one folder take a project that another
    folder is actually named after; and a project claimed once is never
    claimed again.
    """
    matched: dict[int, parse.ComposeProject] = {}
    claimed: set[str] = set()
    for derive in (normalize_project_name, unraid_project_name):
        for index, folder in enumerate(stack_dirs):
            if index in matched:
                continue
            derived = derive(folder.name)
            for project in projects:
                if project.name not in claimed and project.name == derived:
                    matched[index] = project
                    claimed.add(project.name)
                    break
    for index, folder in enumerate(stack_dirs):
        if index in matched:
            continue
        prefix = folder.path if folder.path.endswith("/") else folder.path + "/"
        for project in projects:
            if project.name in claimed:
                continue
            if any(f.startswith(prefix) for f in project.config_files):
                matched[index] = project
                claimed.add(project.name)
                break
    return matched


def merge_stacks(
    stack_dirs: list[parse.StackDir],
    projects: list[parse.ComposeProject],
    containers: list[Container],
    stack_services: dict[str, parse.StackServices] | None = None,
    hidden_projects: frozenset[str] = frozenset(),
) -> tuple[tuple[Stack, ...], tuple[Container, ...]]:
    by_project: dict[str, list[Container]] = {}
    loose: list[Container] = []
    for container in containers:
        if container.project:
            by_project.setdefault(container.project, []).append(container)
        elif parse.container_is_owned(container):
            loose.append(container)
        # Else: a hand-started `docker run` with no project and no Unraid
        # manager label. It gets no entity at all, so nothing has to be
        # cleaned up after it -- the grace period in `prune` is the net that
        # catches whatever still slips through, not the first line of defence.

    matched = _match_projects(stack_dirs, projects)
    stacks: list[Stack] = []
    taken: set[str] = set()
    for index, folder in enumerate(stack_dirs):
        info = matched.get(index)
        # The compose project name is what `docker ps` labels and what every
        # compose command takes, so a matched stack carries it; an unmatched
        # folder falls back to its own normalized name.
        name = info.name if info else normalize_project_name(folder.name)
        taken.add(name)
        stacks.append(
            Stack(
                name=name,
                manager_name=unraid_project_name(folder.name),
                folder=folder.path,
                autostart=folder.autostart,
                present=info is not None,
                running=info.running if info else 0,
                config_files=info.config_files if info else (),
                containers=tuple(by_project.get(name, ())),
                display_name=folder.name,
                services=(stack_services or {}).get(folder.path),
            )
        )
    for info in projects:
        # A project without a folder whose containers are all hidden ones is
        # itself part of a test run.
        if info.name in taken or info.name in hidden_projects:
            continue
        taken.add(info.name)
        stacks.append(
            Stack(
                name=info.name, manager_name="", folder="", autostart=False, present=True,
                running=info.running, config_files=info.config_files,
                containers=tuple(by_project.get(info.name, ())),
            )
        )
    # Containers whose project label matches no stack we resolved: an orphan of a
    # removed or renamed project, or — the case that matters — every stack at once
    # when the `compose` section fails to parse while `docker` succeeds. They get a
    # synthetic stack instead of disappearing, so the device stays in place.
    for project_name, members in by_project.items():
        if project_name in taken:
            continue
        taken.add(project_name)
        stacks.append(
            Stack(
                name=project_name, manager_name="", folder="", autostart=False, present=False,
                running=sum(1 for c in members if c.state == "running"),
                config_files=(),
                containers=tuple(members),
            )
        )
    return tuple(stacks), tuple(loose)


@dataclass(frozen=True)
class SnapshotIndex:
    """Lookup tables over one snapshot; the first object of a name wins."""

    stacks_by_name: dict[str, Stack]
    stacks_by_key: dict[str, Stack]
    containers_by_name: dict[str, Container]
    containers_by_key: dict[str, Container]
    identities: dict[Container, tuple[str, str]]
    #: How often each (project, service, replica) occurs.
    replicas: Counter[tuple[str, str, int | None]]


@dataclass(frozen=True)
class Snapshot:
    array: ArrayInfo | None
    disks: tuple[Disk, ...]
    shares: tuple[Share, ...]
    cpu_times: CpuTimes | None
    cpu_percent: float | None
    memory: Memory | None
    load: Load | None
    gpus: tuple[Gpu, ...]
    stacks: tuple[Stack, ...]
    template_containers: tuple[Container, ...]
    containers: tuple[Container, ...]
    vms: tuple[Vm, ...]
    failed: frozenset[str]
    icon_sources: dict[str, IconSource] = field(default_factory=dict)
    icons_valid: bool = True
    # Last, and defaulted, only because dataclasses demand it: every field
    # above it is required, and the tests that build snapshots by hand
    # would all have to change for a channel list most of them do not use.
    sensors: tuple[HwSensor, ...] = ()
    container_resources: dict[str, parse.ResourceSample] = field(default_factory=dict)
    vm_resources: dict[str, parse.VmResourceSample] = field(default_factory=dict)
    sampled_at: float | None = None
    stack_services: dict[str, parse.StackServices] = field(default_factory=dict)
    telemetry: DashboardTelemetry = field(default_factory=DashboardTelemetry)
    pool_start_inventory: tuple[parse.PoolStartSlot, ...] | None = field(default=None, repr=False)
    inventory: DashboardInventory = field(default_factory=DashboardInventory)
    #: Section -> how many polls in a row its last reading has stood in for it.
    held: dict[str, int] = field(default_factory=dict)
    #: Section -> its reading, live or held; what the next poll can hold on to.
    readings: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Memory limit in bytes per container, 0 for none; a missing name is unknown.
    container_limits: dict[str, int] = field(default_factory=dict)
    vm_sampled_at: float | None = None
    stack_files_digest: str = ""

    @cached_property
    def unconfirmed(self) -> frozenset[str]:
        """Sections this poll did not read itself, whether or not a reading is held.

        Showing a held value is fine; deleting, creating or switching something
        because of it is not. Those decisions look here instead of at `failed`.
        """
        return self.failed | self.held.keys()

    @cached_property
    def index(self) -> SnapshotIndex:
        """Built once per snapshot and freed with it.

        `build_snapshot` builds it before anybody else holds the snapshot, so
        the worker thread and the event loop never build it at the same time.
        """
        stacks_by_name: dict[str, Stack] = {}
        stacks_by_key: dict[str, Stack] = {}
        for stack in self.stacks:
            stacks_by_name.setdefault(stack.name, stack)
            stacks_by_key.setdefault(stack_key(stack), stack)
        replicas = Counter(_replica(container) for container in self.containers)
        containers_by_name: dict[str, Container] = {}
        containers_by_key: dict[str, Container] = {}
        identities: dict[Container, tuple[str, str]] = {}
        for container in self.containers:
            identity = _identify(container, stacks_by_name, replicas, self.failed)
            identities[container] = identity
            containers_by_name.setdefault(container.name, container)
            containers_by_key.setdefault(identity[0], container)
        return SnapshotIndex(stacks_by_name, stacks_by_key, containers_by_name, containers_by_key,
                             identities, replicas)


class _Sections:
    """Reads the sections of one poll, holding the last reading of a silent one."""

    def __init__(self, texts: dict[str, str], previous: Snapshot | None) -> None:
        self._texts = texts
        self._previous = previous
        self.failed: set[str] = set()
        self.held: dict[str, int] = {}
        self.readings: dict[str, Any] = {}

    def read(self, name: str, fn: Callable[[str], Any], default: Any) -> Any:
        text = self._texts.get(name)
        if text is not None:
            try:
                self.readings[name] = fn(text)
                return self.readings[name]
            except Exception:  # noqa: BLE001 — one bad section must not sink the poll
                pass
        if self._previous is not None and name in self._previous.readings:
            polls = self._previous.held.get(name, 0) + 1
            if polls <= HOLD_POLLS:
                self.held[name] = polls
                self.readings[name] = self._previous.readings[name]
                return self.readings[name]
        self.failed.add(name)
        return default


def _vm_resources(
    vms: tuple[Vm, ...], samples: dict[str, parse.VmResourceSample], previous: Snapshot | None,
    sampled_at: float, *, held: bool,
) -> dict[str, parse.VmResourceSample]:
    """CPU load from the counter difference to the last sample actually taken."""
    elapsed = 0.0
    if previous and previous.vm_sampled_at is not None:
        elapsed = sampled_at - previous.vm_sampled_at
    resources = {}
    for vm in vms:
        if vm.state != "running" or vm.name not in samples:
            continue
        old = previous.vm_resources.get(vm.name) if previous else None
        old_vm = find_vm(previous, vm.name) if previous else None
        same_run = old_vm and old_vm.state == "running" and old_vm.runtime_id == vm.runtime_id
        if held:
            if same_run and old:
                resources[vm.name] = old
            continue
        sample = samples[vm.name]
        cpu = None
        if (same_run and old and elapsed > 0
                and old.cpu_time is not None and sample.cpu_time is not None
                and sample.cpu_time >= old.cpu_time):
            cpu = (sample.cpu_time - old.cpu_time) / (elapsed * 1e9) * 100
        resources[vm.name] = replace(sample, cpu_percent=cpu)
    return resources


def build_snapshot(
    sections: dict[str, str], previous: Snapshot | None, *, sampled_at: float | None = None,
    inventory: DashboardInventory | None = None,
) -> Snapshot:
    """Runs in a worker thread: it only reads `previous`, never its lazy index.

    `inventory` replaces the one of `previous` when a poll in between failed.
    """
    if inventory is None and previous:
        inventory = previous.inventory
    sampled_at = time.monotonic() if sampled_at is None else sampled_at
    source = _Sections(sections, previous)
    array = source.read("var", parse.parse_var, None)
    disks = tuple(source.read("disks", parse.parse_disks, []))
    shares = tuple(source.read("shares", parse.parse_shares, []))
    cpu_times = source.read("stat", parse.parse_proc_stat, None)
    memory = source.read("mem", parse.parse_meminfo, None)
    load = source.read("load", parse.parse_load, None)
    if "load" in source.held and previous.sampled_at is not None:
        # The uptime keeps counting, or the boot time would move with every poll.
        load = replace(load, uptime_seconds=load.uptime_seconds + sampled_at - previous.sampled_at)
        source.readings["load"] = load
    gpus = tuple(source.read("gpu", parse.parse_gpus, []))
    sensors = tuple(source.read("sensors", parse.parse_sensors, []))
    listed = source.read("docker", parse.parse_containers, [])
    # Filtered once, here, so that `merge_stacks`, `snapshot.containers` and
    # every platform that walks either of them see the same inventory. A
    # hand-started container that reached only one of the two would still get
    # an entity from that one -- which is how the restart buttons of fourteen
    # long-gone one-offs outlived their switches.
    containers = [c for c in listed if parse.container_is_owned(c)]
    hidden_projects = frozenset(c.project for c in listed if c.project) - {c.project for c in containers}
    icon_sources = source.read("icons", parse_icon_metadata, {})
    projects = source.read("compose", parse.parse_compose_ls, [])
    stack_dirs = source.read("stacks", parse.parse_stack_dirs, [])
    vms = tuple(source.read("vms", parse.parse_vms, []))
    docker_stats = source.read("docker_stats", parse.parse_docker_stats, {})
    docker_limits = source.read("docker_limits", parse.parse_docker_limits, {})
    vm_stats = source.read("vm_stats", parse.parse_vm_stats, {})
    vm_stats_held = "vm_stats" in source.held
    # Pictures only: a missing or broken section keeps the last good reading and
    # never marks the poll as failed, so stack devices and switches are untouched.
    stack_services = previous.stack_services if previous else {}
    stack_files_digest = previous.stack_files_digest if previous else ""
    if (stack_files := sections.get("stack_files")) is not None:
        # YAML is by far the slowest parser here and the files hardly ever change.
        digest = hashlib.sha256(stack_files.encode("utf-8", "replace")).hexdigest()
        if digest != stack_files_digest:
            try:
                stack_services = parse.parse_stack_services(stack_files)
                stack_files_digest = digest
            except Exception:  # noqa: BLE001 -- e.g. PyYAML missing; keep the last reading
                pass
    stacks, loose = merge_stacks(stack_dirs, projects, containers, stack_services, hidden_projects)
    if cpu_times is None:
        cpu_percent = None
    elif "stat" in source.held:
        cpu_percent = previous.cpu_percent
    else:
        cpu_percent = parse.cpu_percent(previous.cpu_times if previous else None, cpu_times)
    # A separate, conservative safety projection must not change disk entities
    # or the existing disk parser's success/failure semantics.
    pool_start_inventory = None
    if 'disks' in sections:
        try:
            pool_start_inventory = parse.parse_pool_start_inventory(sections['disks'])
        except ValueError:
            pass
    snapshot = Snapshot(
        array=array,
        disks=disks,
        shares=shares,
        cpu_times=cpu_times,
        cpu_percent=cpu_percent,
        memory=memory,
        load=load,
        gpus=gpus,
        sensors=sensors,
        stacks=stacks,
        template_containers=loose,
        containers=tuple(containers),
        vms=vms,
        failed=frozenset(source.failed),
        icon_sources=icon_sources,
        icons_valid="icons" not in source.failed,
        container_resources={c.name: replace(docker_stats[c.name], ram_limit=docker_limits.get(c.name) or None)
                             for c in containers if c.state == "running" and c.name in docker_stats},
        vm_resources=_vm_resources(vms, vm_stats, previous, sampled_at, held=vm_stats_held),
        sampled_at=sampled_at, stack_services=stack_services,
        inventory=parse_inventory_sections(sections, inventory, sampled_at=sampled_at),
        telemetry=parse_dashboard_sections(sections, previous.telemetry if previous else None, sampled_at=sampled_at),
        pool_start_inventory=pool_start_inventory,
        held=source.held,
        readings=source.readings,
        container_limits=docker_limits,
        vm_sampled_at=previous.vm_sampled_at if vm_stats_held else sampled_at,
        stack_files_digest=stack_files_digest,
    )
    snapshot.index  # noqa: B018 -- built here, see `Snapshot.index`
    return snapshot


def find_disk(snapshot: Snapshot, name: str) -> Disk | None:
    return next((d for d in snapshot.disks if d.name == name), None)


def find_share(snapshot: Snapshot, name: str) -> Share | None:
    return next((s for s in snapshot.shares if s.name == name), None)


def find_gpu(snapshot: Snapshot, index: int) -> Gpu | None:
    return next((g for g in snapshot.gpus if g.index == index), None)


def find_sensor(snapshot: Snapshot, key: str) -> HwSensor | None:
    """By `parse.sensor_key` -- chip, device and channel, never the hwmon number."""
    return next((s for s in snapshot.sensors if sensor_key(s) == key), None)


#: Chip names mapped to something a dashboard can read. `Composite` and
#: `Sensor 1` mean nothing on their own; `NVMe Composite` does.
_CHIP_NAMES: tuple[tuple[str, str], ...] = (
    ("k10temp", "CPU"),
    ("coretemp", "CPU"),
    ("nvme", "NVMe"),
    ("drivetemp", "Disk"),
)

#: Prefixes of the Super-I/O chips that sit on the board itself. The exact
#: model varies per board (nct6798 here, nct6775/it8728 elsewhere), and the
#: number is no help to anyone reading a dashboard.
_BOARD_CHIPS: tuple[str, ...] = ("nct67", "nct61", "it87", "it86")


def is_board_chip(chip: str) -> bool:
    return chip.lower().startswith(_BOARD_CHIPS)


def chip_display_name(chip: str) -> str:
    """A readable chip name, or the raw one when the table has no entry."""
    lowered = chip.lower()
    if is_board_chip(lowered):
        return "Mainboard"
    return next((name for prefix, name in _CHIP_NAMES if lowered.startswith(prefix)), chip)


def _find_labelled(snapshot: Snapshot, chip: str, label: str) -> HwSensor | None:
    """One temperature channel, addressed the way a human would: chip and label."""
    for sensor in snapshot.sensors:
        if sensor.kind != "temp":
            continue
        matches_chip = is_board_chip(sensor.chip) if chip == "board" else sensor.chip.lower().startswith(chip)
        if matches_chip and (sensor.label == label or sensor.channel == label):
            return sensor
    return None


#: In order of trust. `Tctl` is what AMD itself reports to the fan control,
#: `Package id 0` is Intel's equivalent; `CPUTIN` is the board's own reading
#: of the socket and only a fallback, because some boards wire it elsewhere.
_CPU_TEMP_SOURCES: tuple[tuple[str, str], ...] = (
    ("k10temp", "Tctl"),
    ("k10temp", "Tdie"),
    ("coretemp", "Package id 0"),
    ("board", "CPUTIN"),
)
_BOARD_TEMP_SOURCES: tuple[tuple[str, str], ...] = (
    ("board", "SYSTIN"),
    ("acpitz", "temp1"),
)


def _first_temp(snapshot: Snapshot, sources: tuple[tuple[str, str], ...]) -> float | None:
    for chip, label in sources:
        sensor = _find_labelled(snapshot, chip, label)
        if sensor is not None and temp_plausible(sensor.value):
            return float(sensor.value)
    return None


def cpu_temp(snapshot: Snapshot) -> float | None:
    """The one CPU temperature a dashboard can bind to for good.

    The per-channel sensors carry the chip in their id, so a board swap or a
    move from AMD to Intel renames every one of them. This one does not: it
    picks the best source that exists right now and keeps its own id.
    """
    return _first_temp(snapshot, _CPU_TEMP_SOURCES)


def board_temp(snapshot: Snapshot) -> float | None:
    return _first_temp(snapshot, _BOARD_TEMP_SOURCES)


def stack_switchable(stack: Stack) -> bool:
    """False for a stack that has neither a folder nor a compose file.

    Such a stack exists only because its containers still carry the project
    label. `docker compose -p <name> down` works there (it goes by label and
    would remove them), but `up -d` cannot -- there is no configuration file to
    read. A switch would therefore be a trapdoor: switching off empties the
    project, `merge_stacks` finds no members left, the stack disappears from the
    snapshot, and neither the switch nor its containers can ever come back from
    Home Assistant. The stack device and the switches of its containers stay --
    they are the only handle left on those containers.
    """
    return bool(stack.folder or stack.config_files)


def container_updatable(container: Container, stack: Stack | None) -> bool:
    """True only where `actions.container_update_cmd` can actually work.

    Two update paths exist, and each has a precondition. A template container
    (no compose project, hence no service label) is updated by Unraid's own
    `update_container` script -- which knows template containers and nothing
    else. A compose container is updated with `docker compose ... pull <svc>`
    and `up -d <svc>`, using exactly the files its stack was started from;
    without a single `-f`, compose answers "no configuration file provided"
    (measured on this server). So a compose container whose stack has no config
    files -- a downed compose.manager folder, or an orphan whose project label
    matches no stack at all -- has no working path. Its update entity still
    shows the version comparison; only INSTALL is withheld, because a button
    that can only fail is worse than no button.
    """
    if not container.service:
        return True
    return stack is not None and bool(stack.config_files)


def find_stack(snapshot: Snapshot, name: str) -> Stack | None:
    """By project name -- what a container's `project` label gives you."""
    return snapshot.index.stacks_by_name.get(name)


def find_stack_by_key(snapshot: Snapshot, key: str) -> Stack | None:
    """By stable key -- what an entity created once has to keep looking up.

    An entity's item key is frozen when it is created, and `Stack.name` is not:
    a stack that was running as `net_bridge` is called `net-bridge` once it is
    down. Looking up by name would make the stack switch unavailable exactly
    when someone wants to switch it back on.
    """
    return snapshot.index.stacks_by_key.get(key)


def find_container(snapshot: Snapshot, name: str) -> Container | None:
    return snapshot.index.containers_by_name.get(name)


def find_vm(snapshot: Snapshot, name: str) -> Vm | None:
    return next((v for v in snapshot.vms if v.name == name), None)


# --- update inventory --------------------------------------------------------------


@dataclass(frozen=True)
class ImageStatus:
    container: str
    image_ref: str
    local_digest: str | None
    remote_digest: str | None
    update_available: bool | None      # None = remote unknown


def refs_to_check(inventory: list[parse.InventoryRow], image_digests: dict[str, tuple[str, ...]]) -> list[str]:
    """Every distinct reference worth a registry lookup, sorted for a stable command."""
    return sorted({row.image_ref for row in inventory if image_digests.get(row.image_id)})


def build_update_state(
    inventory: list[parse.InventoryRow],
    image_digests: dict[str, tuple[str, ...]],
    remote: dict[str, str | None],
) -> dict[str, ImageStatus]:
    out: dict[str, ImageStatus] = {}
    for row in inventory:
        local = image_digests.get(row.image_id) or ()
        if not local:
            continue                       # locally built image: nothing to compare against
        remote_digest = remote.get(row.image_ref)
        available = None if remote_digest is None else remote_digest not in local
        out[row.name] = ImageStatus(
            container=row.name,
            image_ref=row.image_ref,
            local_digest=local[0],
            remote_digest=remote_digest,
            update_available=available,
        )
    return out


# Metadata contract v1. Keys are opaque to consumers; config_entry_id is the
# instance namespace. Docker names remain runtime targets, never Compose IDs.
def _replica(container: Container) -> tuple[str, str, int | None]:
    return container.project, container.service, container.replica


def _identify(
    container: Container, stacks: dict[str, Stack], replicas: Counter, failed: frozenset[str],
) -> tuple[str, str]:
    if not container.project:
        return container.name, "stable"
    stack = stacks.get(container.project)
    if (not container.service or container.replica is None or stack is None
            or {"docker", "compose", "stacks"} & failed):
        return container.name, "legacy"
    if replicas[_replica(container)] != 1:
        return container.name, "ambiguous"
    return "compose:" + json.dumps([stack_key(stack), container.service, container.replica],
                                  ensure_ascii=True, separators=(",", ":")), "stable"


def container_identity(snapshot: Snapshot, container: Container) -> tuple[str, str]:
    index = snapshot.index
    # A container of an earlier snapshot is judged against this one.
    return index.identities.get(container) or _identify(
        container, index.stacks_by_name, index.replicas, snapshot.failed)


def container_key(snapshot: Snapshot, container: Container) -> str:
    return container_identity(snapshot, container)[0]


def find_container_by_key(snapshot: Snapshot, key: str) -> Container | None:
    return snapshot.index.containers_by_key.get(key)


def container_metadata(snapshot: Snapshot, container: Container, entry_id: str, role: str) -> dict[str, Any]:
    key, status = container_identity(snapshot, container)
    stack = find_stack(snapshot, container.project) if container.project else None
    return {"kind": "container", "role": role, "config_entry_id": entry_id,
            "container_key": key, "container_name": container.name,
            "container_state": container.state, "image": container.image,
            "stack_key": stack_key(stack) if stack else None,
            "stack_name": container.project or None,
            "stack_display_name": (stack.display_name or stack.name) if stack else None,
            "compose_service": container.service or None, "compose_replica": container.replica,
            "identity_status": status}


def stack_metadata(stack: Stack, entry_id: str, role: str) -> dict[str, Any]:
    return {"kind": "stack", "role": role, "config_entry_id": entry_id,
            "stack_key": stack_key(stack), "stack_name": stack.name,
            "stack_display_name": stack.display_name or stack.name,
            "running_containers": sum(c.state == "running" for c in stack.containers),
            "total_containers": len(stack.containers)}


def stack_restartable(stack: Stack) -> bool:
    return bool(stack.config_files)


def vm_metadata(vm: Vm, entry_id: str, role: str) -> dict[str, Any]:
    return {"kind": "vm", "role": role, "config_entry_id": entry_id,
            "vm_key": vm.name, "vm_name": vm.name, "vm_state": vm.state}
