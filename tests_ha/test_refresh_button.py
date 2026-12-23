"""The refresh button: waits for the values, joins a running poll, reports failure."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.unraid_ssh import button as button_module
from custom_components.unraid_ssh.ssh import CommandResult, SSHAuthError, SSHError
from test_device_migration import own_entities
from test_load import Server, server_output, start


async def press(hass, entity_id):
    await hass.services.async_call('button', 'press', {'entity_id': entity_id}, blocking=True)


class Gate(Server):
    """Holds every poll until released, then answers or fails."""

    def __init__(self):
        super().__init__(5)
        self.polls = 0
        self.failure = None

    async def run(self, command, *, timeout):
        if 'docker_stats' not in command:
            return CommandResult(1, '', '')
        self.polls += 1
        self.started.set()
        await asyncio.sleep(0)           # a network answer never comes in the same step
        await self.release.wait()
        if self.failure:
            raise self.failure
        return CommandResult(0, server_output(5, 100 + self.polls), '')


@pytest.fixture
async def server(hass, monkeypatch, tmp_path):
    entry = await start(hass, monkeypatch, tmp_path, 5)
    gate = Gate()
    entry.runtime_data.coordinator.client = gate
    refresh = own_entities(hass, entry)['_refresh']
    yield entry, gate, refresh.entity_id
    gate.release.set()
    await hass.config_entries.async_unload(entry.entry_id)


def ram(hass, entry):
    return hass.states.get(own_entities(hass, entry)['_container_ram_used_solo4'].entity_id).state


async def test_the_entity_follows_the_card_contract(hass, server):
    entry, _, entity_id = server
    item = own_entities(hass, entry)['_refresh']
    assert item.unique_id == f'{entry.entry_id}_refresh' and item.translation_key == 'refresh'
    assert item.device_id == entry.runtime_data.server_device_id
    assert hass.states.get(entity_id).state != 'unavailable'


async def test_a_press_returns_with_the_new_values(hass, server):
    entry, gate, entity_id = server
    before = ram(hass, entry)
    await asyncio.gather(press(hass, entity_id), press(hass, entity_id))     # one poll for both
    assert gate.polls == 1 and ram(hass, entry) != before


@pytest.mark.parametrize('failure', [None, SSHError('private detail'), SSHAuthError('private detail')])
async def test_a_press_joins_the_running_poll_and_shares_its_outcome(hass, server, monkeypatch, failure):
    # A rejected key would open the reauth dialog, which is not under test here.
    monkeypatch.setattr(hass.config_entries.flow, 'async_init', AsyncMock())
    entry, gate, entity_id = server
    before = ram(hass, entry)
    gate.release.clear()
    gate.failure = failure
    running = hass.async_create_task(entry.runtime_data.coordinator.async_refresh())
    await gate.started.wait()
    presses = [hass.async_create_task(press(hass, entity_id)) for _ in range(2)]
    await asyncio.sleep(0)
    gate.release.set()
    results = await asyncio.gather(running, *presses, return_exceptions=True)
    assert gate.polls == 1
    for result in results[1:]:
        if failure is None:
            assert result is None
        else:
            assert isinstance(result, HomeAssistantError) and result.translation_key == 'refresh_failed'
            assert 'private' not in str(result)
    if failure is None:
        assert ram(hass, entry) != before


async def test_a_failed_poll_is_reported_and_the_button_stays_usable(hass, server):
    entry, gate, entity_id = server
    gate.failure = SSHError('private detail')
    for _ in range(2):
        with pytest.raises(HomeAssistantError) as error:
            await press(hass, entity_id)
        assert error.value.translation_domain == 'unraid_ssh' and error.value.translation_key == 'refresh_failed'
        assert hass.states.get(entity_id).state != 'unavailable'
    assert gate.polls == 2 and ram(hass, entry) == 'unavailable'
    gate.failure = None
    await press(hass, entity_id)
    assert ram(hass, entry) != 'unavailable'


async def test_a_press_gives_up_at_the_poll_limit_without_cancelling_the_poll(hass, server, monkeypatch):
    entry, gate, entity_id = server
    monkeypatch.setattr(button_module, 'POLL_TIMEOUT', 0.05)
    before = ram(hass, entry)
    gate.release.clear()
    with pytest.raises(HomeAssistantError) as error:
        await press(hass, entity_id)
    assert error.value.translation_key == 'refresh_failed'
    gate.release.set()
    async with entry.runtime_data.coordinator._lock:
        pass
    await hass.async_block_till_done()
    assert gate.polls == 1 and ram(hass, entry) != before
