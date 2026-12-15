"""Review and delete approved release pages before publishing a withdrawal."""

import time
from collections import defaultdict
from collections.abc import Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from pubanon._changelog import version_from_tag
from pubanon._config import PackageObservation, Paths
from pubanon._errors import ObservationTimeoutError, OperationCanceled, PubanonError
from pubanon._remote import _host, _releases
from pubanon._remote._host import Destination, GitHubRelease
from pubanon._snapshots._candidate import published_refs
from pubanon._snapshots._records import CandidateRecord
from pubanon._snapshots._withdrawal import Withdrawal, tag_order
from pubanon._terminal import escape, fields, heading, interactive_input, output, series

_READ_BACK_FIRST_WAIT = 0.5
_READ_BACK_SECONDS = 10.0
_monotonic = time.monotonic
_sleep = time.sleep


@dataclass(frozen=True)
class PageOutcome:
    """Identify an approved release page and what this run knows about its deletion.

    Attributes:
        tag: Tag on the approved page.
        identifier: GitHub release ID from the preview.
        outcome: Pending before deletion, or the result observed by this run.
    """

    tag: str
    identifier: int
    outcome: Literal['pending', 'deleted', 'absent', 'still present', 'unverified']


def _approved_state(page: GitHubRelease) -> tuple[int, str, bool, bool, bool]:
    """Return the page identity and status the operator approved."""
    return page.identifier, page.tag, page.draft, page.prerelease, page.immutable


def _page_rows(tags: tuple[str, ...], pages: Sequence[GitHubRelease]) -> str:
    """Describe each selected page and account for withdrawn tags without a page."""
    states: defaultdict[str, list[str]] = defaultdict(list)
    for page in pages:
        status = ['draft' if page.draft else 'published']
        if page.prerelease:
            status.append('prerelease')
        status.extend(('immutable' if page.immutable else 'mutable', f'id {page.identifier}'))
        states[page.tag].append(', '.join(status))
    return '\n'.join(
        f'{escape(tag)} ({state})' for tag in tags for state in states.get(tag, ['no page'])
    )


def _require_unique_ids(listing: Sequence[GitHubRelease]) -> None:
    """Refuse a listing that repeats a release page across results."""
    seen: set[int] = set()
    for page in listing:
        if page.identifier in seen:
            raise PubanonError(
                f'duplicate release page ID {page.identifier} in the GitHub listing',
                recovery='pubanon publish',
            )
        seen.add(page.identifier)


def _read_back_deletion(
    dest: Destination, page: GitHubRelease, approved_ids: set[int], *, deleted: bool
) -> tuple[PageOutcome, GitHubRelease | None]:
    """Verify absence after a 404 or allow pending approved pages after a deletion."""
    expected_ids = approved_ids if deleted else {page.identifier}
    deadline = _monotonic() + _READ_BACK_SECONDS
    wait = _READ_BACK_FIRST_WAIT
    while True:
        listing = _host.all_releases(dest, deadline=deadline)
        _require_unique_ids(listing)
        replacement = next(
            (
                other
                for other in listing
                if other.tag == page.tag and other.identifier not in expected_ids
            ),
            None,
        )
        present = any(other.identifier == page.identifier for other in listing)
        if not present or replacement is not None:
            if replacement is not None and not deleted:
                state = 'unverified'
            elif present:
                state = 'still present'
            else:
                state = 'deleted' if deleted else 'absent'
            return PageOutcome(page.tag, page.identifier, state), replacement
        remaining = deadline - _monotonic()
        if remaining <= 0:
            break
        # Reserve one initial polling interval for a final deadline-limited listing.
        if remaining > _READ_BACK_FIRST_WAIT:
            remaining -= _READ_BACK_FIRST_WAIT
        _sleep(min(wait, remaining))
        if _monotonic() >= deadline:
            break
        wait *= 2
    return PageOutcome(page.tag, page.identifier, 'still present'), None


def _withdrawal_warnings(
    pages: Sequence[GitHubRelease],
    tags: tuple[str, ...],
    package: PackageObservation | None,
    visibility: str,
) -> None:
    """Explain irreversible page deletion and copies of the withdrawn releases."""
    warnings: list[str] = []
    if pages:
        warnings.extend(
            (
                'Deleting a release page cannot be undone and deletes its attached files.',
                (
                    'pubanon deletes the pages first, then pushes. If anything stops it after '
                    'a deletion, the deleted pages stay deleted, and pubanon names the '
                    'command that continues.'
                ),
            )
        )
    warnings.append(
        'pubanon checked for GitHub rules that would refuse the push, but cannot '
        'reserve permissions or rules until the push.'
    )
    if tags:
        warnings.append('A withdrawn version cannot be published again on this repository.')
    if package is not None:
        versions = series([tag for tag in tags if version_from_tag(tag) is not None])
        which = f' for {versions}' if versions else ''
        warnings.append(
            f'Packages already uploaded{which} stay on PyPI; remove them there yourself.'
        )
    warnings.extend(
        (
            (
                'This changes published history. Old commits and GitHub activity, Actions logs, '
                'and artifacts may remain.'
            ),
            'Existing clones may retain old history.',
        )
    )
    if visibility == 'public':
        warnings.append('Public forks and caches may also retain the old commits.')
    for warning in warnings:
        output(f'warning: {warning}', kind='warning')


def history_labels(withdrawal: Withdrawal) -> tuple[str, str]:
    """Format the kept publication and the ordered withdrawn publications for display."""
    kept = withdrawal.kept[:7]
    kept_tags = tag_order(
        tag for tag, oid in withdrawal.kept_tags.items() if oid == withdrawal.kept
    )
    withdrawn = '\n'.join(
        f'{item.commit[:7]} {escape(", ".join(item.tags) or "untagged")}'
        for item in withdrawal.withdrawn
    )
    return f'{escape(", ".join(kept_tags) or "untagged")} ({kept})', withdrawn


def page_outcome_text(outcomes: Sequence[PageOutcome]) -> str:
    """Render one line per approved page in the order supplied."""
    return '\n'.join(
        f'{escape(page.tag)} (id {page.identifier}): {page.outcome}' for page in outcomes
    )


@contextmanager
def before_withdrawal_push(
    outcomes: Sequence[PageOutcome], *, recovery: str | None = None
) -> Generator[None]:
    """Attach current page outcomes and recovery to a stop before the Git push.

    Args:
        outcomes: Approved pages in deletion order, updated as observations
            arrive.
        recovery: Next command when a page operation stops. By default, retain
            the failed check's recovery advice.

    Raises:
        OperationCanceled: The operator interrupted the withdrawal.
        PubanonError: A check, deletion or read-back failed.
    """
    try:
        yield
    except (OSError, PubanonError, ObservationTimeoutError, KeyboardInterrupt) as error:
        if isinstance(error, PubanonError):
            failure = error
        elif isinstance(error, KeyboardInterrupt):
            failure = OperationCanceled('Withdrawal interrupted.')
        elif isinstance(error, ObservationTimeoutError):
            failure = PubanonError('release page observation timed out')
        else:
            failure = PubanonError(escape(str(error)))
        host_advice = failure.recovery if recovery and failure.recovery != recovery else None
        facts = (failure.fact, host_advice, 'No push was attempted.', page_outcome_text(outcomes))
        failure.fact = '\n'.join(filter(None, facts))
        failure.recovery = recovery or failure.recovery or 'pubanon publish'
        raise failure from None


def refuse_unattended_withdrawal(*, yes: bool) -> None:
    """Require interactive approval before preparing a withdrawal for publication.

    Raises:
        PubanonError: Unattended approval was requested or stdin is not a
            terminal.
    """
    if yes:
        raise PubanonError('--yes cannot approve withdrawing published releases')
    if not interactive_input():
        raise PubanonError('withdrawing releases needs an interactive terminal')


def require_local_published_refs(paths: Paths, project: str, record: CandidateRecord) -> None:
    """Require local main and every published tag to match the frozen prestate.

    Raises:
        PubanonError: Local published refs cannot be read or differ from the
            snapshot.
    """
    actual = _host.RemoteRefs(*published_refs(paths, project))
    expected = _host.RemoteRefs(record.prestate_main, record.prestate_tags)
    if actual != expected:
        raise PubanonError(
            'local published refs do not match what this snapshot expects',
            expected=escape(_host.remote_refs_text(expected)),
            actual=escape(_host.remote_refs_text(actual)),
            recovery='pubanon status --remote',
        )


def require_no_blocking_rules(dest: Destination) -> None:
    """Check GitHub rules before approving a push that removes published releases.

    Raises:
        PubanonError: A rule might refuse the push or GitHub could not verify
            the rules.
    """
    findings = _host.repository_rules(dest).findings
    if findings:
        raise PubanonError(
            'GitHub rules could refuse this withdrawal',
            fact='\n'.join(findings),
            recovery='turn the rules off for the withdrawal, then run pubanon publish',
        )


def select_withdrawn_pages(
    dest: Destination, withdrawn_tags: Collection[str]
) -> tuple[GitHubRelease, ...]:
    """List all matching release pages, including drafts, in withdrawal tag order.

    Returns:
        Pages by increasing release version, then by other tag names in
        alphabetical order. For the same tag, lower page IDs come first.

    Raises:
        PubanonError: GitHub cannot supply the complete release listing or
            lists the same release ID more than once.
    """
    order = {tag: index for index, tag in enumerate(tag_order(withdrawn_tags))}
    listing = _host.all_releases(dest)
    _require_unique_ids(listing)
    selected = [page for page in listing if page.tag in order]
    return tuple(sorted(selected, key=lambda page: (order[page.tag], page.identifier)))


def delete_withdrawn_pages(
    dest: Destination,
    approved: Sequence[GitHubRelease],
    withdrawn_tags: Collection[str],
) -> tuple[PageOutcome, ...]:
    """Delete approved pages in order and verify that withdrawn tags have no pages.

    For each page still present, compare its ID, tag, draft, prerelease and
    immutable flags before deletion. Title and notes are outside this check.
    Earlier deletions stand if a later step fails or is interrupted.

    Args:
        dest: Verified destination.
        approved: Confirmed pages in the order from `select_withdrawn_pages`.
        withdrawn_tags: All tags to withdraw, including tags without an
            approved page.

    Returns:
        One verified outcome per approved page in preview order.

    Raises:
        PubanonError: A checked field differs, a request fails, or a page
            remains on a withdrawn tag.
        OperationCanceled: The operator interrupted deletion or verification.
    """
    outcomes = [PageOutcome(page.tag, page.identifier, 'pending') for page in approved]
    pending_ids: defaultdict[str, set[int]] = defaultdict(set)
    for page in approved:
        pending_ids[page.tag].add(page.identifier)
    with before_withdrawal_push(outcomes, recovery='pubanon publish'):
        for index, page in enumerate(approved):
            outcomes[index] = replace(outcomes[index], outcome='unverified')
            current = _host.find_release_by_id(dest, page.identifier)
            if current is not None and _approved_state(current) != _approved_state(page):
                outcomes[index] = replace(outcomes[index], outcome='still present')
                raise PubanonError(
                    f'release page {escape(page.tag)} (id {page.identifier}) changed; '
                    'review a fresh preview'
                )
            deleted = current is not None and _host.delete_release(dest, page.identifier)
            outcome, replacement = _read_back_deletion(
                dest, page, pending_ids[page.tag], deleted=deleted
            )
            pending_ids[page.tag].remove(page.identifier)
            outcomes[index] = outcome
            if replacement is not None:
                raise PubanonError(
                    f'another release page (id {replacement.identifier}) has tag '
                    f'{escape(page.tag)}; review a fresh preview'
                )
            if outcome.outcome == 'still present':
                raise PubanonError('a withdrawn release page is still listed after deletion')
        remaining = select_withdrawn_pages(dest, withdrawn_tags)
        if remaining:
            ids = {page.identifier for page in remaining}
            for index, outcome in enumerate(outcomes):
                if outcome.identifier in ids:
                    outcomes[index] = replace(outcome, outcome='still present')
            raise PubanonError(
                'withdrawn tags still have release pages; review a fresh preview',
                fact='\n'.join(f'{escape(p.tag)} (id {p.identifier})' for p in remaining),
            )
    return tuple(outcomes)


def recheck_before_deletion(
    dest: Destination,
    approved: Sequence[GitHubRelease],
    withdrawn_tags: Collection[str],
    outcomes: Sequence[PageOutcome],
) -> None:
    """Require clear rules and exactly the pages and states approved in the preview.

    Raises:
        PubanonError: A rule may block the push, the pages changed, or a read
            failed.
        OperationCanceled: The operator interrupted a check.
    """
    with before_withdrawal_push(outcomes):
        require_no_blocking_rules(dest)
    with before_withdrawal_push(outcomes, recovery='pubanon publish'):
        current = select_withdrawn_pages(dest, withdrawn_tags)
        if tuple(map(_approved_state, current)) != tuple(map(_approved_state, approved)):
            raise PubanonError('the release page selection changed; review a fresh preview')


def show_withdrawal_review(
    record: CandidateRecord,
    withdrawal: Withdrawal,
    pages: Sequence[GitHubRelease],
    page: _releases.PagePlan,
    package: PackageObservation | None,
) -> str:
    """Show the ref changes, page operations and risks and return the approval question.

    Args:
        record: Verified candidate with its frozen destination and new
            publication.
        withdrawal: History derived from that candidate's prestate.
        pages: Selected pages on withdrawn tags in deletion order.
        page: The independent publication plan for the new version's page.
        package: Registry configuration, when uploaded packages may need
            attention.
    """
    dest = _releases.recorded_destination(record)
    new = escape(record.tag_intent or 'an untagged snapshot')
    heading(f'Withdraw releases and publish {new}')
    kept, withdrawn = history_labels(withdrawal)
    removed = tag_order(withdrawal.withdrawn_tags)
    updates = [f'main {withdrawal.withdrawn[-1].commit[:7]} -> {record.commit[:7]}']
    if record.tag_intent:
        updates.append(f'create {new}')
    if removed:
        updates.append(f'delete {escape(", ".join(removed))}')
    rows = [
        ('Repository', f'{escape(dest.owner)}/{escape(dest.repo)} ({escape(dest.visibility)})'),
        ('Kept', kept),
        ('Withdrawn', withdrawn),
        ('Commit', f'{record.commit[:7]} (only parent {withdrawal.kept[:7]})'),
        ('Updates', '; '.join(updates)),
    ]
    if removed:
        rows.append(('Pages to delete', _page_rows(removed, pages)))
    fields(rows)
    _releases.show_page_plan(page)
    output()
    _withdrawal_warnings(pages, removed, package, dest.visibility)
    labels = [
        escape(', '.join(item.tags)) if item.tags else f'untagged {item.commit[:7]}'
        for item in withdrawal.withdrawn
    ]
    return f'Withdraw {series(labels)} and publish {new}?'
