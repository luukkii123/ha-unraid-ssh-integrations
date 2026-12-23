"""Time allowances and races of the two slow Docker sections, with a fake docker."""
import os
import subprocess

import pytest

from unraid_ssh import collect, parse


def run_limits(tmp_path, inspect):
    docker = tmp_path / 'docker'
    docker.write_text('#!/bin/bash\ncase "$1 $2" in "ps -aq") echo "abc"; echo "def";; inspect*) ' + inspect + ';; *) exit 9;; esac\n')
    docker.chmod(0o755)
    return subprocess.run(['bash', '-c', dict(collect.SECTIONS)['docker_limits']], capture_output=True, text=True,
                          env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}'})


@pytest.mark.parametrize('message', ['Error: No such object: def', 'error: no such object: def'])
def test_a_container_removed_meanwhile_only_loses_its_own_limit(tmp_path, message):
    done = run_limits(tmp_path, f"printf '/web\\t4096\\n/free\\t0\\n'; echo '{message}' >&2; exit 1")
    assert done.returncode == 0
    assert parse.parse_docker_limits(done.stdout) == {'web': 4096, 'free': 0}


@pytest.mark.parametrize('inspect', [
    "echo 'Cannot connect to the Docker daemon' >&2; exit 1",
    "printf '/web\\t1\\n'; echo 'error: no such object: def' >&2; echo 'permission denied' >&2; exit 1",
    'exit 1',
])
def test_any_other_failure_still_drops_the_section(tmp_path, inspect):
    assert run_limits(tmp_path, inspect).returncode != 0


def test_slow_docker_sections_finish_without_displacing_the_others(monkeypatch):
    names = [name for name, _ in collect.SECTIONS]
    slow = {'docker_stats': 'sleep 4.5; ', 'docker_limits': 'sleep 2; '}
    monkeypatch.setattr(collect, 'SECTIONS', tuple((name, slow.get(name, 'sleep 0.3; ') + 'printf ' + name) for name in names))
    monkeypatch.setattr(collect, 'dashboard_sections', lambda **kw: (('dash_requested', 'printf marker'),))
    result = subprocess.run(['bash', '-c', collect.build_state_command()], capture_output=True, text=True, timeout=15)
    assert list(collect.split_output(result.stdout)) == ['dash_requested', *names]
