"""200 containers, counted in function calls: the work per poll grows linearly.

Every run takes the real path (command output, executor, listeners, entities).
Counting calls inside the integration instead of milliseconds keeps the result
the same on a busy machine.
"""
import base64
import json
import sys
import threading

from homeassistant.helpers import device_registry as dr, entity_registry as er, frame
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unraid_ssh import model, parse
from custom_components.unraid_ssh.coordinator import UpdateCoordinator, UpdateState
from custom_components.unraid_ssh.ssh import CommandResult
from test_device_migration import own_entities
from test_icon_cache import PictureSSH

PER_STACK = 5


def server_output(count, tick=0):
    """`docker` and friends for `count` containers, one in five standalone."""
    docker, limits, stats, folders, projects, files = [], [], [], [], [], []
    members = count - count // 5
    for number in range(count):
        if number < members:
            stack, service = f'stack{number // PER_STACK}', f'svc{number % PER_STACK}'
            name = f'{stack}-{service}-1'
            docker.append(f'{name}\trunning\timg:{number}\t{stack}\t{service}\tnull\t1\t')
        else:
            name = f'solo{number}'
            docker.append(f'{name}\trunning\timg:{number}\t\t\tnull\t\tdockerman')
        limits.append(f'/{name}\t{1048576 if number % 2 else 0}')
        stats.append(json.dumps({'Name': name, 'CPUPerc': f'{(number + tick) % 90}%', 'MemUsage': f'{number + tick + 1}MiB / 32GiB'}))
    for number in range(members // PER_STACK):
        path = f'/p/stack{number}/'
        folders.append(f'{path}\tstack{number}\ttrue')
        projects.append({'Name': f'stack{number}', 'Status': 'running(5)', 'ConfigFiles': path + 'docker-compose.yml'})
        compose = 'services:\n' + ''.join(f'  svc{n}:\n    image: img\n' for n in range(PER_STACK))
        files.append(f'{path}\tdocker-compose.yml\t{base64.b64encode(compose.encode()).decode()}')
    sections = {'docker': docker, 'docker_limits': limits, 'docker_stats': stats, 'stacks': folders,
                'compose': [json.dumps(projects)], 'stack_files': files, 'icons': ['{}'], 'vms': [''], 'gpu': ['']}
    return ''.join(f'@@@ {name}\n' + '\n'.join(rows) + f'\n@@@ {name} status=0\n' for name, rows in sections.items()) + '@@@ end\n'


class Server(PictureSSH):
    def __init__(self, count):
        super().__init__()
        self.count, self.tick = count, 0

    async def run(self, command, *, timeout):
        self.tick += 1
        return CommandResult(0, server_output(self.count, self.tick), '')


async def start(hass, monkeypatch, tmp_path, count):
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain='unraid_ssh', title='Example', data={'host': 'example.invalid'})
    entry.add_to_hass(hass)
    monkeypatch.setattr('custom_components.unraid_ssh.build_client', lambda entry: Server(count))

    async def updates(self):
        return UpdateState({c.name: model.ImageStatus(c.name, c.image, 'sha256:a', 'sha256:b', True)
                            for c in entry.runtime_data.coordinator.data.containers}, None)
    monkeypatch.setattr(UpdateCoordinator, '_async_update_data', updates)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def calls_per_poll(hass, entry):
    """Python calls into the integration on the event loop during one poll."""
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    count = 0

    def tracer(frame, event, arg):
        nonlocal count
        if event == 'call' and '/unraid_ssh/' in frame.f_code.co_filename:
            count += 1
    sys.setprofile(tracer)
    try:
        await entry.runtime_data.coordinator.async_refresh()
    finally:
        sys.setprofile(None)
    await hass.async_block_till_done()
    return count


async def test_event_loop_work_grows_linearly_up_to_200_containers(hass, monkeypatch, tmp_path):
    calls = {}
    for count in (100, 200):
        entry = await start(hass, monkeypatch, tmp_path, count)
        entities = len(own_entities(hass, entry))
        assert entities > count * 6
        calls[count] = await calls_per_poll(hass, entry), entities
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    print(f'\nAufrufe je Abfrage (Aufrufe, Entitaeten): {calls}')
    (small, _), (large, entities) = calls[100], calls[200]
    assert large < small * 2.3
    assert large < entities * 100


async def test_a_known_entity_is_not_built_again(hass, monkeypatch, tmp_path):
    from custom_components.unraid_ssh.entity import UnraidEntity
    entry = await start(hass, monkeypatch, tmp_path, 20)
    built = []
    original = UnraidEntity.__init__
    monkeypatch.setattr(UnraidEntity, '__init__', lambda self, *a, **k: (built.append(1), original(self, *a, **k))[1])
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert built == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_output_is_parsed_and_indexed_off_the_event_loop(hass, monkeypatch, tmp_path):
    entry = await start(hass, monkeypatch, tmp_path, 20)
    threads = {'parse': [], 'index': []}
    parse_containers, identify = parse.parse_containers, model._identify
    monkeypatch.setattr(parse, 'parse_containers', lambda text: (threads['parse'].append(threading.get_ident()), parse_containers(text))[1])
    monkeypatch.setattr(model, '_identify', lambda *args: (threads['index'].append(threading.get_ident()), identify(*args))[1])
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    # The index is complete before the event loop sees the snapshot.
    assert len(threads['parse']) == 1 and len(threads['index']) == 20
    assert threading.get_ident() not in threads['parse'] + threads['index']
    await hass.config_entries.async_unload(entry.entry_id)


async def test_one_registry_walk_for_compose_names_per_poll(hass, monkeypatch, tmp_path):
    from custom_components.unraid_ssh import entity
    entry = await start(hass, monkeypatch, tmp_path, 50)
    walks = []
    original = entity.er.async_entries_for_config_entry

    def walk(registry, entry_id):
        if sys._getframe(1).f_code.co_filename.endswith('/unraid_ssh/entity.py'):
            walks.append(1)
        return original(registry, entry_id)
    monkeypatch.setattr(entity.er, 'async_entries_for_config_entry', walk)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(walks) <= 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_poll_uses_no_deprecated_registry_access(hass, monkeypatch, tmp_path):
    """Each reported access walks all loaded modules, even when already reported."""
    entry = await start(hass, monkeypatch, tmp_path, 20)
    reported = []
    for module in (frame, dr, er):
        monkeypatch.setattr(module, 'report_usage', lambda what, **kw: reported.append(what), raising=False)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert reported == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_device_infos_may_be_dataclasses_and_unchanged_devices_are_left_alone(hass, monkeypatch, tmp_path):
    """The shape `DeviceInfo` has from 2026.12, on whatever version runs this."""
    from custom_components.unraid_ssh import entity
    from custom_components.unraid_ssh.migration import async_reconcile_devices

    class Info:
        __annotations__ = {'via_device_id': str} if 'via_device_id' in dr.DeviceInfo.__annotations__ else {}

        def __init__(self, **fields):
            self._fields = fields

        def as_dict(self):
            return dict(self._fields)

    entry = await start(hass, monkeypatch, tmp_path, 20)
    monkeypatch.setattr(entity, 'DeviceInfo', Info)
    written = []
    monkeypatch.setattr(dr.async_get(hass), 'async_get_or_create', lambda **kw: written.append(kw))
    # Called directly: Home Assistant only logs what a listener raises.
    async_reconcile_devices(hass, entry)
    assert written == []
    await hass.config_entries.async_unload(entry.entry_id)
