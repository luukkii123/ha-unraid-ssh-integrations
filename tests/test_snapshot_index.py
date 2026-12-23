"""One index per snapshot: lookups stay cheap and nothing outlives its snapshot."""
import base64
import gc
from dataclasses import replace
import weakref

from unraid_ssh import model, parse


def many(count):
    rows, projects = [], []
    for number in range(count):
        rows.append(f's{number // 5}-w{number % 5}-1\trunning\ti\ts{number // 5}\tw{number % 5}\tnull\t1\t')
    for number in range(count // 5):
        projects.append(f'{{"Name":"s{number}","Status":"running(5)","ConfigFiles":"/p/s{number}/c.yml"}}')
    return {'docker': '\n'.join(rows), 'compose': '[' + ','.join(projects) + ']',
            'stacks': ''.join(f'/p/s{n}/\ts{n}\ttrue\n' for n in range(count // 5))}


def test_identities_are_worked_out_once_per_container(monkeypatch):
    calls = []
    monkeypatch.setattr(model, 'stack_key', lambda stack, plain=model.stack_key: (calls.append(1), plain(stack))[1])
    snapshot = model.build_snapshot(many(200), None)
    calls.clear()
    for container in snapshot.containers:
        key = model.container_key(snapshot, container)
        assert model.find_container_by_key(snapshot, key) is container
    # A search over all containers for every container would take 40 000 steps.
    assert len(calls) <= 200


def test_the_index_dies_with_its_snapshot_and_a_changed_copy_gets_its_own():
    first = model.build_snapshot(many(10), None)
    second = model.build_snapshot(many(10), first)
    copy = replace(second, containers=second.containers[:1])
    gone = second.containers[1]
    assert model.find_container(second, gone.name) is gone
    assert model.find_container(copy, gone.name) is None
    old = weakref.ref(first)
    del first
    gc.collect()
    assert old() is None


def test_unchanged_compose_files_are_not_parsed_again(monkeypatch):
    def files(image):
        text = f'services:\n  web:\n    labels:\n      net.unraid.docker.icon: {image}\n'
        return '/p/s0/\tdocker-compose.yml\t' + base64.b64encode(text.encode()).decode() + '\n'
    calls = []
    original = parse.parse_stack_services
    monkeypatch.setattr(parse, 'parse_stack_services', lambda text: (calls.append(1), original(text))[1])
    first = model.build_snapshot({**many(5), 'stack_files': files('a')}, None)
    same = model.build_snapshot({**many(5), 'stack_files': files('a')}, first)
    missing = model.build_snapshot(many(5), same)
    back = model.build_snapshot({**many(5), 'stack_files': files('a')}, missing)
    assert len(calls) == 1
    assert back.stacks[0].services.icons == first.stacks[0].services.icons == {'web': 'a'}
    changed = model.build_snapshot({**many(5), 'stack_files': files('b')}, back)
    assert len(calls) == 2 and changed.stacks[0].services.icons == {'web': 'b'}
