"""A section that does not answer keeps its last reading for two polls, not longer."""
import pytest

from unraid_ssh import model, server_actions
from unraid_ssh.devices import container_assignment_complete
from unraid_ssh.server_actions import ServerAction, ServerActionError
from test_resources import inventory, stats

STATS = '{"Name":"web","CPUPerc":"7%","MemUsage":"10MiB / 32GiB"}'


def poll(previous, at, **sections):
    return model.build_snapshot(inventory(**sections), previous, sampled_at=at)


def test_docker_stats_survive_two_silent_polls_and_fail_on_the_third():
    first = poll(None, 0, docker_stats=STATS)
    second = poll(first, 60)
    third = poll(second, 120)
    for number, held in enumerate((second, third), start=1):
        assert held.container_resources['web'].cpu_percent == 7
        assert held.held['docker_stats'] == number
        assert 'docker_stats' not in held.failed and 'docker_stats' in held.unconfirmed
    for gone in (poll(third, 180), poll(poll(third, 180), 240)):
        assert gone.container_resources == {}
        assert 'docker_stats' in gone.failed and 'docker_stats' not in gone.held
    recovered = poll(third, 180, docker_stats=STATS.replace('7%', '9%'))
    assert recovered.container_resources['web'].cpu_percent == 9 and 'docker_stats' not in recovered.held
    assert poll(recovered, 240).held['docker_stats'] == 1


def test_a_section_that_never_answered_fails_at_once():
    assert 'docker_stats' in poll(None, 0).failed
    assert 'docker_stats' in poll(poll(None, 0), 60).failed


def test_a_garbled_section_is_held_like_a_missing_one():
    good = 'cpu 100 0 0 900 0\n'
    first = poll(None, 0, stat=good)
    second = poll(first, 60, stat='cpu 200 0 0 1000 0\n')
    held = poll(second, 120, stat='nonsense')
    assert second.cpu_percent == 50
    assert held.cpu_percent == 50 and held.held['stat'] == 1
    # The next delta spans the gap: 100 busy of 400 since the last real sample.
    assert poll(held, 180, stat='cpu 300 0 0 1300 0\n').cpu_percent == 25


def test_a_stopped_container_loses_its_held_value():
    first = poll(None, 0, docker_stats=STATS)
    stopped = {**inventory(), 'docker': inventory()['docker'].replace('running', 'exited')}
    assert model.build_snapshot(stopped, first, sampled_at=60).container_resources == {}


def test_vm_cpu_after_a_gap_uses_the_time_since_the_last_real_sample():
    first = poll(None, 0, vm_stats=stats(1_000_000_000))
    second = poll(first, 10, vm_stats=stats(6_000_000_000))
    held = poll(second, 20)
    assert second.vm_resources['Guest'].cpu_percent == 50
    assert held.vm_resources['Guest'] == second.vm_resources['Guest']
    after = poll(held, 30, vm_stats=stats(16_000_000_000))
    assert after.vm_resources['Guest'].cpu_percent == 50


def test_the_uptime_keeps_counting_while_it_is_held():
    first = poll(None, 100, load='1 2 3 1/1 1\n1000.0 1\n')
    held = poll(poll(first, 160), 220)
    assert held.load.load1 == 1 and held.load.uptime_seconds == 1120


def compose(**extra):
    sections = {
        'docker': 'shop-web-1\trunning\tw\tshop\tweb\tnull\t1\t',
        'compose': '[{"Name":"shop","Status":"running(1)","ConfigFiles":"/p/Shop/docker-compose.yml"}]',
        'stacks': '/p/Shop/\tShop\ttrue\n', **extra}
    return {name: text for name, text in sections.items() if text is not None}


def test_a_silent_compose_section_keeps_identities_but_confirms_nothing():
    first = model.build_snapshot(compose(), None, sampled_at=0)
    held = model.build_snapshot(compose(compose=None, stacks=None), first, sampled_at=60)
    container = held.containers[0]
    assert model.container_key(held, container) == 'compose:["Shop","web",1]'
    assert model.container_key(held, container) == model.container_key(first, first.containers[0])
    # Shown, but no basis for creating or moving a device.
    assert container_assignment_complete(first, container)
    assert not container_assignment_complete(held, container)


def test_server_actions_refuse_a_held_array_state(fixture):
    sections = {'var': fixture('var.ini')}
    first = model.build_snapshot(sections, None, sampled_at=0)
    assert server_actions.server_action_command(ServerAction.SERVER_REBOOT, first)
    held = model.build_snapshot({}, first, sampled_at=60)
    assert held.array == first.array
    with pytest.raises(ServerActionError, match='unknown_state'):
        server_actions.server_action_command(ServerAction.SERVER_REBOOT, held)
