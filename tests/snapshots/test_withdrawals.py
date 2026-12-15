from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from pubanon import _filesystem
from pubanon._errors import PubanonError
from pubanon._snapshots import _withdrawals
from pubanon._snapshots._records import CandidateRecord, RecordedDestination, ReplaceScope
from pubanon._snapshots._source import PinnedSource
from pubanon._snapshots._store import store_path
from pubanon._snapshots._withdrawal import WithdrawnPublication
from tests._git import git_text
from tests._permissions import assert_private_mode
from tests._setup import make_paths

_KEPT = '2' * 40
_FIRST = '3' * 40
_LAST = '4' * 40
_NEW = '5' * 40
_OWNER = 'public-owner'
_REPO = 'public-repo'
_TAG = 'v3.4.0'
_REFUSAL = (
    'v3.4.0 was withdrawn from public-owner/public-repo; '
    'a withdrawn version cannot be published again'
)


def _candidate(tag_intent: str | None, tags: dict[str, str]) -> CandidateRecord:
    return CandidateRecord(
        commit=_NEW,
        tree='a' * 40,
        snapshot_digest='b' * 64,
        tag_intent=tag_intent,
        fingerprint='c' * 64,
        pinned=PinnedSource(_FIRST, 'explicit', None, None),
        destination=RecordedDestination('github', _OWNER, _REPO, 'public', _OWNER),
        prestate_main=_LAST,
        prestate_tags=tags,
        state='retained',
        message='Release',
    )


def _entry() -> _withdrawals.WithdrawalEntry:
    return _withdrawals.WithdrawalEntry(
        _OWNER,
        _REPO,
        _NEW,
        _KEPT,
        (WithdrawnPublication(_FIRST, ()), WithdrawnPublication(_LAST, (_TAG, 'alias'))),
    )


def test_check_withdrawal_entry_accepts_identical_and_refuses_conflicting_entries(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    entry = _entry()
    assert not _withdrawals.check_withdrawal_entry(paths, 'demo', entry)
    assert not paths.data_dir.exists()
    _withdrawals.record_withdrawal(paths, 'demo', entry)
    with patch.object(_filesystem, 'write_private') as write:
        assert _withdrawals.check_withdrawal_entry(paths, 'demo', entry)
        _withdrawals.record_withdrawal(paths, 'demo', entry)
        for operation in (_withdrawals.check_withdrawal_entry, _withdrawals.record_withdrawal):
            with pytest.raises(
                PubanonError, match=r'^withdrawal record conflicts with this withdrawal$'
            ):
                operation(paths, 'demo', replace(entry, kept='1' * 40))
        write.assert_not_called()


def test_completed_replacement_checks_withdrawn_alias_in_its_poststate(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    _withdrawals.record_withdrawal(paths, 'demo', _entry())
    record = replace(
        _candidate(None, {'alias': _LAST}),
        replaces=_LAST,
        replace_scope='one',
        tip=_NEW,
        poststate_tags={'alias': _NEW},
    )
    with pytest.raises(PubanonError, match='alias was withdrawn'):
        _withdrawals.refuse_withdrawn_candidate(paths, 'demo', record)
    withdrawal = replace(record, replaces=_KEPT, replace_scope='withdraw', poststate_tags={})
    _withdrawals.refuse_withdrawn_candidate(paths, 'demo', withdrawal)


def test_incomplete_withdrawn_name_check_distinguishes_replayed_and_earlier_commits(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    _withdrawals.record_withdrawal(paths, 'demo', _entry())
    store = store_path(paths, 'demo')
    tree = git_text(store, 'mktree', input_bytes=b'')
    earlier = git_text(store, 'commit-tree', tree, '-m', 'earlier')
    corrected = git_text(store, 'commit-tree', tree, '-p', earlier, '-m', 'corrected')
    replayed = git_text(store, 'commit-tree', tree, '-p', corrected, '-m', 'replayed')
    tip = git_text(store, 'commit-tree', tree, '-p', replayed, '-m', 'tip')
    record = replace(
        _candidate(None, {'alias': earlier}),
        prestate_main=tip,
        replaces=corrected,
        replace_scope='one',
    )
    _withdrawals.refuse_withdrawn_candidate(paths, 'demo', record)
    with pytest.raises(PubanonError, match='alias was withdrawn'):
        _withdrawals.refuse_withdrawn_candidate(
            paths, 'demo', replace(record, prestate_tags={'alias': replayed})
        )


@pytest.mark.parametrize(
    'damage', ['directory', 'dangling-link', 'utf8', 'unknown-key', 'tag-type', 'commit-id']
)
def test_load_withdrawals_reports_an_unreadable_file(tmp_path: Path, damage: str) -> None:
    paths = make_paths(tmp_path)
    _withdrawals.record_withdrawal(paths, 'demo', _entry())
    path = _withdrawals.withdrawals_path(paths, 'demo')
    if damage == 'directory':
        path.unlink()
        path.mkdir()
    elif damage == 'dangling-link':
        path.unlink()
        path.symlink_to('missing-record')
    elif damage == 'utf8':
        path.write_bytes(b'\xff')
    elif damage == 'unknown-key':
        path.write_text(path.read_text() + '\nextra = true\n')
    elif damage == 'tag-type':
        path.write_text(path.read_text().replace('"alias"', '42'))
    else:
        path.write_text(path.read_text().replace(_FIRST, 'short'))
    with pytest.raises(PubanonError, match=r'^withdrawal record is unreadable$') as error:
        _withdrawals.load_withdrawals(paths, 'demo')
    assert error.value.fact == path.as_posix()


@pytest.mark.parametrize(
    ('old', 'new', 'repo', 'blocked'),
    [
        (None, _LAST, _REPO, True),
        (_FIRST, _LAST, _REPO, True),
        (_LAST, _LAST, _REPO, False),
        (_LAST, None, _REPO, False),
        (None, _LAST, 'another', False),
    ],
)
def test_refuse_withdrawn_tag_changes_blocks_creation_and_moves_only(
    tmp_path: Path, old: str | None, new: str | None, repo: str, *, blocked: bool
) -> None:
    paths = make_paths(tmp_path)
    _withdrawals.record_withdrawal(paths, 'demo', _entry())
    changes = {_TAG: (old, new)}
    if blocked:
        with pytest.raises(PubanonError) as error:
            _withdrawals.refuse_withdrawn_tag_changes(paths, 'demo', _OWNER, repo, changes)
        assert str(error.value) == _REFUSAL
    else:
        _withdrawals.refuse_withdrawn_tag_changes(paths, 'demo', _OWNER, repo, changes)


@pytest.mark.parametrize(
    ('tags', 'intent', 'scope', 'blocked'),
    [
        ({}, _TAG, None, _TAG),
        ({_TAG: _LAST}, 'v3.5.0', None, None),
        ({'alias': _LAST}, None, 'one', 'alias'),
        ({}, _TAG, 'one', _TAG),
        pytest.param({'alias': _LAST}, None, 'all', None, id='all-deletes-tip-alias'),
        pytest.param({_TAG: _FIRST}, _TAG, 'all', _TAG, id='all-moves-earlier-tag'),
    ],
)
def test_refuse_withdrawn_candidate_covers_ordinary_and_replacement_records(
    tmp_path: Path,
    tags: dict[str, str],
    intent: str | None,
    scope: ReplaceScope | None,
    blocked: str | None,
) -> None:
    paths = make_paths(tmp_path)
    _withdrawals.record_withdrawal(paths, 'demo', _entry())
    record = replace(
        _candidate(intent, tags),
        replaces=_LAST if scope is not None else None,
        replace_scope=scope,
    )
    if blocked is None:
        _withdrawals.refuse_withdrawn_candidate(paths, 'demo', record)
    else:
        with pytest.raises(PubanonError) as error:
            _withdrawals.refuse_withdrawn_candidate(paths, 'demo', record)
        assert str(error.value) == _REFUSAL.replace(_TAG, blocked)


def test_unreadable_withdrawals_stop_checks_even_without_tag_changes(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    path = _withdrawals.withdrawals_path(paths, 'demo')
    path.mkdir(parents=True)
    with pytest.raises(PubanonError, match='withdrawal record is unreadable'):
        _withdrawals.refuse_withdrawn_tag_changes(paths, 'demo', _OWNER, _REPO, {})
    with pytest.raises(PubanonError, match='withdrawal record is unreadable'):
        _withdrawals.refuse_withdrawn_candidate(paths, 'demo', _candidate(None, {}))


def test_withdrawals_round_trip_with_untagged_and_mixed_suffixes(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    first = _entry()
    later = replace(
        first,
        withdrawing='7' * 40,
        kept=_LAST,
        withdrawn=(WithdrawnPublication(_NEW, ('alias',)),),
    )
    assert _withdrawals.load_withdrawals(paths, 'demo') == ()
    for entry in (first, later):
        _withdrawals.record_withdrawal(paths, 'demo', entry)
    entries = _withdrawals.load_withdrawals(paths, 'demo')
    assert entries == (first, later)
    assert_private_mode(paths.project_data('demo') / 'withdrawals.toml', 0o600)
    expected = {_TAG: _LAST, 'alias': _NEW}
    assert _withdrawals.withdrawn_names(entries, _OWNER, _REPO) == expected
    assert _withdrawals.withdrawn_names(entries, _OWNER.upper(), _REPO.upper()) == expected
    assert _withdrawals.withdrawn_names(entries, 'other-owner', _REPO) == {}
