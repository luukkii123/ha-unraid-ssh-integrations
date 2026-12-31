"""Fixed, shell-quoted commands for everything the integration can do.

Builders are pure functions (tested against exact strings). `run_action`
executes one over SSH and raises `ActionError` — with the tail of stderr, so
the reason is visible in Home Assistant instead of a silent no-op.
"""

from __future__ import annotations

import shlex

from .const import COMPOSE_SH, UPDATE_CONTAINER_SH
from .model import Stack
from .parse import Container
from .ssh import SSHError

_q = shlex.quote


class ActionError(Exception):
    """A command failed. `.stderr` is empty when this wraps an `SSHError`."""

    def __init__(self, message: str, stderr: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr


# --- containers -------------------------------------------------------------------


def container_start_cmd(name: str) -> str:
    return f"docker start {_q(name)}"


def container_stop_cmd(name: str) -> str:
    return f"docker stop {_q(name)}"


def container_update_cmd(container: Container, stack: Stack | None) -> str:
    """Compose: pull + recreate exactly this service. Template container:
    Unraid's own update script."""
    if stack is None or not container.service:
        return f"{UPDATE_CONTAINER_SH} {_q(container.name)}"
    return " && ".join(container_update_phases(container, stack))


def container_update_phases(container: Container, stack: Stack) -> tuple[str, str]:
    """Structured phases: never parse a shell-quoted command to split it.

    Compose files and `.env` come from the labels Compose stamped on this very
    container. `compose ls` merges the files of all containers of a project,
    including ones that no longer exist, and the Compose Manager may keep the
    `.env` outside the stack folder (`envpath`).

    `set --` plus `"$@"` keeps paths with spaces whole and still expands to
    nothing without an `.env`; `set -f` stops globbing while the comma lists
    are split. `--no-deps`: a database next to it must not be recreated.
    """
    name = _q(container.name)

    def label(key: str) -> str:
        fmt = _q('{{index .Config.Labels "com.docker.compose.project.%s"}}' % key)
        return f"$(docker inspect --format {fmt} {name})"

    prefix = (
        f"files={label('config_files')} && envs={label('environment_file')} && "
        "set -f && set -- && IFS=, && "
        'for f in $envs; do set -- "$@" --env-file "$f"; done && '
        'for f in $files; do set -- "$@" -f "$f"; done && unset IFS && '
    )
    compose = f'docker compose "$@" -p {_q(stack.name)}'
    service = _q(container.service)
    # Compose versions without JSON progress ignore the variable.
    return f"{prefix}COMPOSE_PROGRESS=json {compose} pull {service}", f"{prefix}{compose} up -d --no-deps {service}"


# --- compose stacks -----------------------------------------------------------------


def _compose_manager_cmd(stack: Stack, verb: str, project: str) -> str:
    folder = stack.folder.rstrip("/")
    env = f"{folder}/.env"
    base = f"{COMPOSE_SH} -c {verb} -d {_q(folder)} -p {_q(project)}"
    return f"if [ -f {_q(env)} ]; then {base} -e {_q(env)}; else {base}; fi"


def _plain_compose_cmd(stack: Stack, verb: str) -> str:
    # Built from parts and joined once: a global space collapse would also eat
    # a double space inside a quoted config-file path.
    parts = ["docker", "compose", "-p", _q(stack.name)]
    for path in stack.config_files:
        parts += ["-f", _q(path)]
    parts.append(verb)  # a literal ("up -d" / "down"), never user data
    return " ".join(parts)


def stack_up_cmd(stack: Stack) -> str:
    """Start a folder-backed stack exactly as Unraid's own button would.

    `manager_name` is what the Compose Manager computes from the folder (see
    `model.unraid_project_name`), and starting under any other name would build
    a *second* compose project beside it: its own network, its own named
    volumes -- a database would come up empty -- its own container names, and
    with them a second set of entities. The stack is down whenever this runs,
    so there is no live project name to prefer over it.
    """
    if stack.folder:
        return _compose_manager_cmd(stack, "up", stack.manager_name or stack.name)
    return _plain_compose_cmd(stack, "up -d")


def stack_down_cmd(stack: Stack) -> str:
    """Stop what is actually running, which is `Stack.name`.

    The counterpart to `stack_up_cmd`: a stack can only be switched off while
    it runs, and while it runs `Stack.name` is the project name straight out of
    `docker compose ls` -- including the case where somebody started it by hand
    under a name Unraid would never have chosen.
    """
    if stack.folder:
        return _compose_manager_cmd(stack, "down", stack.name)
    return _plain_compose_cmd(stack, "down")


# --- virtual machines ---------------------------------------------------------------


def vm_start_cmd(name: str) -> str:
    return f"virsh start {_q(name)}"


def vm_shutdown_cmd(name: str) -> str:
    return f"virsh shutdown {_q(name)}"


def vm_force_stop_cmd(name: str) -> str:
    """Immediately power off one VM; never fall back from graceful shutdown."""
    return f"virsh destroy {_q(name)}"


# --- runner ---------------------------------------------------------------------------


async def run_action(client, command: str, timeout: float) -> str:
    try:
        result = await client.run(command, timeout=timeout)
    except SSHError as err:
        raise ActionError(f"SSH: {err}") from err
    if result.exit_status != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-3:])
        raise ActionError(f"exit {result.exit_status}: {tail or 'no stderr'}", result.stderr)
    return result.stdout


def container_restart_cmd(name: str) -> str:
    """A native restart keeps Docker's restart semantics."""
    return f"docker restart {_q(name)}"


def stack_restart_cmd(stack: Stack) -> str:
    """Restart the actual project with its recorded files; never recreate it."""
    if not stack.config_files:
        raise ValueError("stack restart requires recorded compose files")
    parts = ["docker", "compose"]
    if stack.folder:
        parts.append('"$@"')
    parts += ["-p", _q(stack.name)]
    for path in stack.config_files:
        parts += ["-f", _q(path)]
    command = " ".join(parts + ["restart"])
    if not stack.folder:
        return command
    folder = stack.folder.rstrip("/")
    env = _q(f"{folder}/.env")
    return (f"if [ -f {env} ]; then set -- --env-file {env}; else set --; fi && "
            f"cd {_q(folder)} && {command}")


def vm_restart_cmd(name: str) -> str:
    """Request a guest reboot; never fall back to destroy/reset or stop/start."""
    return f"virsh reboot {_q(name)}"
