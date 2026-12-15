from itertools import combinations, product
from pathlib import Path

import pytest

from pubanon._errors import PubanonError
from pubanon._snapshots._withdrawal import (
    Withdrawal,
    WithdrawnPublication,
    derive_withdrawal,
    split_withdrawal,
    tag_order,
    withdrawal_poststate,
)
from tests._git import git_text


def _tag_choices(index: int) -> list[tuple[str, ...]]:
    ordered = (f'v{index + 1}.0.0', f'v{index + 1}.0.1', 'alias')
    return [choice for count in range(3) for choice in combinations(ordered, count)]


def test_derive_withdrawal_reads_ancestry_from_the_store(tmp_path: Path) -> None:
    git_text(tmp_path, 'init', '--bare', '-b', 'main')
    tree = git_text(tmp_path, 'mktree', input_bytes=b'')
    tags: dict[str, str] = {}
    parents = ()
    for tag in ('v3.1.0', 'v3.2.0', 'v3.3.0', 'v3.4.0'):
        oid = git_text(tmp_path, 'commit-tree', tree, *parents, '-m', tag)
        git_text(tmp_path, 'tag', tag, oid)
        tags[tag] = oid
        parents = ('-p', oid)
    git_text(tmp_path, 'update-ref', 'refs/heads/main', tags['v3.4.0'])
    kept = tags['v3.2.0']
    descendants = (tags['v3.3.0'], tags['v3.4.0'])
    assert derive_withdrawal(tmp_path, kept, descendants, tags) == Withdrawal(
        kept,
        (
            WithdrawnPublication(tags['v3.3.0'], ('v3.3.0',)),
            WithdrawnPublication(tags['v3.4.0'], ('v3.4.0',)),
        ),
        {tag: tags[tag] for tag in ('v3.1.0', 'v3.2.0')},
        {tag: tags[tag] for tag in ('v3.3.0', 'v3.4.0')},
    )
    # A kept tag two commits behind the kept release is still an ancestor.
    later = derive_withdrawal(tmp_path, tags['v3.3.0'], (tags['v3.4.0'],), tags)
    assert later.kept_tags == {tag: tags[tag] for tag in ('v3.1.0', 'v3.2.0', 'v3.3.0')}
    assert later.withdrawn_tags == {'v3.4.0': tags['v3.4.0']}
    other = git_text(tmp_path, 'commit-tree', tree, '-m', 'other root')
    with pytest.raises(PubanonError) as error:
        derive_withdrawal(tmp_path, kept, descendants, tags | {'alias': other})
    assert error.value.fact == 'alias'


@pytest.mark.parametrize('length', range(2, 6))
def test_split_withdrawal_matches_a_slice_expectation_for_every_small_history(length: int) -> None:
    line = tuple(f'commit-{index}' for index in range(length))
    for layout in product(*(_tag_choices(index) for index in range(length))):
        if sum('alias' in names for names in layout) > 1:
            continue  # A published tag can point to only one commit.
        tags = {
            tag: oid for oid, names in zip(line, layout, strict=True) for tag in reversed(names)
        }
        for k, kept in enumerate(line[:-1]):
            kept_side = line[: k + 1]
            descendants = line[k + 1 :]
            withdrawal = split_withdrawal(kept, descendants, tags, kept_side)
            kept_tags = {tag: oid for tag, oid in tags.items() if oid in kept_side}
            assert withdrawal == Withdrawal(
                kept,
                tuple(
                    WithdrawnPublication(oid, names)
                    for oid, names in zip(descendants, layout[k + 1 :], strict=True)
                ),
                kept_tags,
                {tag: oid for tag, oid in tags.items() if oid in descendants},
            )
            assert withdrawal_poststate(withdrawal, 'new', 'v9.0.0') == kept_tags | {
                'v9.0.0': 'new'
            }
            assert withdrawal_poststate(withdrawal, 'new', None) == kept_tags


def test_split_withdrawal_refuses_a_tag_on_neither_side() -> None:
    with pytest.raises(PubanonError) as error:
        split_withdrawal('kept', ('tip',), {'alias': 'other'}, {'kept'})
    assert str(error.value) == 'published tag points outside the published main line'
    assert error.value.fact == 'alias'


@pytest.mark.parametrize(
    ('tip_tags', 'label'),
    [
        (('v3.4.0', 'alias', 'v3.3.9'), 'v3.4.0'),
        (('alias',), '0123456789ab'),
        ((), '0123456789ab'),
    ],
)
def test_split_withdrawal_refuses_the_tip(tip_tags: tuple[str, ...], label: str) -> None:
    tip = '0123456789abcdef' * 2 + '01234567'
    tags = {'v9.0.0': 'ancestor'} | dict.fromkeys(tip_tags, tip)
    with pytest.raises(PubanonError) as error:
        split_withdrawal(tip, (), tags, {tip, 'ancestor'})
    assert str(error.value) == f'nothing is published after {label}; use pubanon prepare'


def test_tag_order_sorts_versions_then_other_names() -> None:
    assert tag_order(['v3.10.0', 'beta', 'v3.3.0', 'alpha']) == (
        'v3.3.0',
        'v3.10.0',
        'alpha',
        'beta',
    )
