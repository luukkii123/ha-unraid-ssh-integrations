"""Limit sensors without a limit and entities of hidden containers go away."""
from dataclasses import replace

import pytest

from custom_components.unraid_ssh.const import STALE_GRACE
from custom_components.unraid_ssh.parse import Container
from test_card_contract import compose_snapshot
from test_device_migration import inventory, legacy, load, own_entities
from test_orphan_cleanup import poll

LIMIT = '_container_ram_limit_'


async def wait_and_poll(hass, entry, freezer, snapshot):
    await poll(hass, entry, snapshot)
    freezer.tick(STALE_GRACE * 2)
    await poll(hass, entry, snapshot)


async def test_only_containers_with_a_limit_get_a_limit_sensor(hass, monkeypatch, tmp_path):
    hass.config.config_dir = str(tmp_path)
    entry, _, _ = legacy(hass)
    await load(hass, monkeypatch, entry, replace(inventory(), container_limits={'alpha_one': 1024, 'beta': 0}))
    current = own_entities(hass, entry)
    assert LIMIT + 'alpha_one' in current and LIMIT + 'beta' not in current
    assert '_container_ram_used_beta' in current
    # A limit set later brings the sensor without a reload.
    await poll(hass, entry, replace(inventory(), container_limits={'alpha_one': 1024, 'beta': 2048}))
    assert LIMIT + 'beta' in own_entities(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_dead_limit_sensor_goes_even_for_a_stopped_container(hass, monkeypatch, tmp_path, freezer):
    hass.config.config_dir = str(tmp_path)
    entry, _, old = legacy(hass)
    for name in ('alpha_one', 'beta'):          # beta is stopped
        old.entity('sensor', LIMIT + name, old.alpha)
    snapshot = replace(inventory(), container_limits={'alpha_one': 0, 'beta': 0})
    await load(hass, monkeypatch, entry, snapshot)
    await wait_and_poll(hass, entry, freezer, snapshot)
    current = own_entities(hass, entry)
    assert LIMIT + 'alpha_one' not in current and LIMIT + 'beta' not in current
    assert {'_container_alpha_one', '_container_ram_used_alpha_one', '_container_beta'} <= current.keys()
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize('blind', [
    {'container_limits': {}},                                                  # the row is missing
    {'container_limits': {}, 'failed': frozenset({'docker_limits'})},
    {'container_limits': {'alpha_one': 0}, 'held': {'docker_limits': 1}},      # an old reading only
    {'container_limits': {'alpha_one': 0}, 'held': {'docker': 1}},
])
async def test_an_unread_limit_never_removes_a_sensor(hass, monkeypatch, tmp_path, freezer, blind):
    hass.config.config_dir = str(tmp_path)
    entry, _, _ = legacy(hass)
    await load(hass, monkeypatch, entry, replace(inventory(), container_limits={'alpha_one': 1024}))
    before = own_entities(hass, entry)[LIMIT + 'alpha_one']
    await wait_and_poll(hass, entry, freezer, replace(inventory(), **blind))
    assert own_entities(hass, entry)[LIMIT + 'alpha_one'] == before
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize('held', ['docker', 'compose', 'stacks'])
async def test_a_held_section_removes_nothing(hass, monkeypatch, tmp_path, freezer, held):
    """The snapshot no longer has the stack, but this poll did not look."""
    hass.config.config_dir = str(tmp_path)
    entry, _, _ = legacy(hass)
    await load(hass, monkeypatch, entry, compose_snapshot())
    before = own_entities(hass, entry).keys()
    await wait_and_poll(hass, entry, freezer, replace(compose_snapshot(), containers=(), stacks=(), held={held: 1}))
    gone = {key for key in before - own_entities(hass, entry).keys() if 'stack_' in key}
    assert gone == set()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_of_hidden_containers_are_removed(hass, monkeypatch, tmp_path, freezer):
    """Also the member of a stack that stays: its key does not tell its name."""
    hass.config.config_dir = str(tmp_path)
    entry, _, _ = legacy(hass)
    before = compose_snapshot('test-web')
    solo = Container('dev-solo', 'running', 'example/solo', '', '', managed='dockerman')
    before = replace(before, containers=(*before.containers, solo), template_containers=(solo,))
    await load(hass, monkeypatch, entry, before)
    member = '_container_compose:["Stable","web",1]'
    assert {member, '_container_dev-solo'} <= own_entities(hass, entry).keys()
    stack = replace(before.stacks[0], containers=())
    after = replace(before, containers=(), template_containers=(), stacks=(stack,))
    await wait_and_poll(hass, entry, freezer, after)
    current = own_entities(hass, entry)
    assert not [key for key in current if 'dev-solo' in key or '"web"' in key]
    assert '_stack_Stable' in current
    await hass.config_entries.async_unload(entry.entry_id)
