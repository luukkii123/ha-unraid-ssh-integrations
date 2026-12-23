"""An outage of `docker stats` seen through the real coordinator and its log."""
import logging

from custom_components.unraid_ssh.ssh import CommandResult
from test_device_migration import own_entities
from test_load import Server, server_output, start


class Flaky(Server):
    silent = False

    async def run(self, command, *, timeout):
        self.tick += 1
        text = server_output(self.count, self.tick)
        if self.silent:
            head, _, rest = text.partition('@@@ docker_stats\n')
            text = head + rest.partition('@@@ docker_stats status=0\n')[2]
        return CommandResult(0, text, '')


async def test_two_silent_polls_keep_the_value_the_third_warns(hass, monkeypatch, tmp_path, caplog):
    entry = await start(hass, monkeypatch, tmp_path, 5)
    coordinator = entry.runtime_data.coordinator
    coordinator.client = client = Flaky(5)
    sensor = own_entities(hass, entry)['_container_ram_used_solo4'].entity_id

    async def refresh():
        caplog.clear()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and 'docker_stats' in r.getMessage()]
        return hass.states.get(sensor).state, len(warnings)

    last, _ = await refresh()
    client.silent = True
    assert [await refresh() for _ in range(4)] == [(last, 0), (last, 0), ('unavailable', 1), ('unavailable', 0)]
    client.silent = False
    state, warnings = await refresh()
    assert state != 'unavailable' and warnings == 0
    await hass.config_entries.async_unload(entry.entry_id)
