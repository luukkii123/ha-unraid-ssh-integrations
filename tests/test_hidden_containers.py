"""Containers of test and development runs never reach Home Assistant."""
import pytest

from unraid_ssh import model, parse


def row(name, project='', managed=''):
    return f'{name}\trunning\timage\t{project}\t{"svc" if project else ""}\tnull\t{1 if project else ""}\t{managed}'


@pytest.mark.parametrize('name, owned', [
    ('test-db', False), ('dev-web', False), ('web-test-1', True), ('testing', True), ('device', True), ('web', True),
])
def test_only_the_name_prefix_hides_an_owned_container(name, owned):
    container = parse.parse_containers(row(name, managed='dockerman'))[0]
    assert parse.container_is_owned(container) is owned


def test_hidden_containers_leave_the_snapshot_and_their_folderless_stack():
    sections = {
        'docker': '\n'.join((row('test-run-db', 'run'), row('dev-run-web', 'run'), row('test-shop', 'shop'),
                             row('mixed-1', 'mixed'), row('test-mixed', 'mixed'), row('test-solo', managed='dockerman'))),
        'compose': '[{"Name":"run","Status":"running(2)","ConfigFiles":"/tmp/run.yml"},'
                   '{"Name":"shop","Status":"running(1)","ConfigFiles":"/p/shop/docker-compose.yml"},'
                   '{"Name":"mixed","Status":"running(2)","ConfigFiles":"/tmp/mixed.yml"}]',
        'stacks': '/p/shop/\tshop\ttrue\n'}
    snapshot = model.build_snapshot(sections, None)
    assert [c.name for c in snapshot.containers] == ['mixed-1']
    # A stack with a folder is the user's own, a stack with another container too.
    assert [s.name for s in snapshot.stacks] == ['shop', 'mixed']
    assert snapshot.template_containers == ()


def test_hidden_containers_are_not_checked_for_updates():
    rows = parse.parse_inventory('/web\tw:1\tsha256:a\n/test-db\tdb:1\tsha256:b\n/dev-x\tx:1\tsha256:c\n')
    assert [r.name for r in rows] == ['web']
    assert model.refs_to_check(rows, {'sha256:a': ('d',), 'sha256:b': ('e',)}) == ['w:1']
