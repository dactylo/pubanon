"""Plan and prepare retained snapshots."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pubanon import (
    _changelog,
    _config,
    _run,
)
from pubanon._cli import _context, _selection, _status
from pubanon._errors import OperationCanceled, PubanonError
from pubanon._gate import first_match, gate_unit, match_excerpt
from pubanon._snapshots import (
    _candidate,
    _history,
    _records,
    _reports,
    _rewrite,
    _source,
    _store,
    _verification,
    _withdrawal,
)
from pubanon._terminal import (
    confirm,
    detail,
    detail_fields,
    display_commit,
    escape,
    heading,
    next_step,
    output,
    project_command,
    style,
)
from pubanon._terminal import (
    field as terminal_field,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Mapping

    from pubanon._gate import RuleClass


@dataclass(frozen=True)
class PrepareOptions:
    """Hold immutable operator selections for one prepare invocation.

    Attributes:
        source: Source revision to pin before reading committed files.
        version: Requested release version, or `None` to infer it when
            possible.
        message: Commit-message override. With `None`, a correction or full
            replacement inherits the selected message. Other publications use a
            generated message.
        acknowledge_new_paths: Whether inclusion of new paths is acknowledged.
        yes: Whether preparation must proceed without interactive confirmation.
        replacement: Published snapshot to correct or replace, or `None` for a
            new publication or withdrawal.
        withdrawal: Published release to keep when withdrawing later
            publications.
    """

    source: str
    version: str | None
    message: str | None
    acknowledge_new_paths: bool
    yes: bool
    replacement: str | None = None
    withdrawal: str | None = None


@dataclass(frozen=True)
class _PreparePlan:
    """Retain verified prepare inputs while the caller holds the project lock."""

    ctx: _context.ProjectContext
    snapshot: _source.Snapshot
    pinned: _source.PinnedSource
    new_paths: list[str]
    published: tuple[str | None, dict[str, str]]
    version: str | None
    replaces: str | None = None
    replace_scope: _records.ReplaceScope | None = None
    withdrawal: _candidate.WithdrawalInputs | None = None
    base_label: str = 'the last release'


def _build_candidate(plan: _PreparePlan, options: PrepareOptions) -> _records.CandidateRecord:
    """Build a snapshot from an unchanged plan while holding its project lock."""
    record = _candidate.build_candidate(
        plan.ctx.paths,
        plan.ctx.global_config,
        plan.ctx.project,
        _candidate.CandidateInputs(
            plan.snapshot,
            plan.pinned,
            plan.version,
            options.message,
            prestate=plan.published,
            replaces=plan.replaces,
            replace_scope=plan.replace_scope,
            withdrawal=plan.withdrawal,
        ),
    )
    if record.replaces is not None:
        return record
    tag = record.tag_intent or 'untagged'
    count = len(plan.snapshot)
    print()
    output(
        f'Prepared snapshot {escape(tag)} with {count} file{"s" if count != 1 else ""}.',
        kind='success',
    )
    detail_fields([('Operation', 'new')])
    return record


def _file_gate_findings(entry: _source.Entry, rules: Mapping[RuleClass, tuple[str, ...]]) -> str:
    """Show blocked filename text and committed source excerpts for one included file."""
    findings: list[str] = []
    filename_terms = dict.fromkeys(
        hit.term for hit in gate_unit(entry.path, entry.path.encode(), rules)
    )
    if filename_terms:
        findings.append(
            f'    {style(escape(entry.path), stream=sys.stderr)} (filename)\n'
            f'      Blocked text: {escape(", ".join(filename_terms))}'
        )
    lines: dict[int, list[tuple[int, int, str]]] = {}
    for hit in gate_unit(entry.path, entry.data, rules):
        span = first_match(entry.data, hit.term)
        if span is None:
            raise PubanonError('gate match location could not be determined')
        start, end = span
        line = entry.data[:start].count(b'\n') + 1
        lines.setdefault(line, []).append((start, end, hit.term))
    for line, matches in sorted(lines.items()):
        excerpt, _span = match_excerpt(
            entry.data,
            min(start for start, _end, _term in matches),
            max(end for _start, end, _term in matches),
        )
        terms = dict.fromkeys(term for _start, _end, term in matches)
        findings.append(
            f'    {style(f"{escape(entry.path)}:{line}", stream=sys.stderr)}\n'
            f'      {escape(excerpt)}\n'
            f'      Blocked text: {escape(", ".join(terms))}'
        )
    return '\n\n'.join(findings)


def _new_paths(
    ctx: _context.ProjectContext,
    snapshot: _source.Snapshot,
    base: str | None,
) -> list[str]:
    """Return sanitized paths absent from the selected publication base."""
    if base is None:
        return [entry.path for entry in snapshot]
    old_paths = set(_reports.tree_paths(ctx.paths, ctx.project.name, base))
    return [entry.path for entry in snapshot if entry.path not in old_paths]


def _publication_version(snapshot: _source.Snapshot, requested: str | None) -> str | None:
    """Resolve the release version from selected committed package metadata."""
    entry = next(
        (item for item in snapshot if item.path == 'pyproject.toml' and item.kind == 'blob'),
        None,
    )
    if entry is None:
        return requested
    try:
        document = tomllib.loads(entry.data.decode('utf-8'))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise PubanonError(
            'cannot read the version from committed pyproject.toml',
            recovery='fix and commit pyproject.toml, then prepare again',
        ) from error
    project = document.get('project')
    if not isinstance(project, dict) or 'version' not in project:
        return requested
    version = cast('dict[str, object]', project)['version']
    if not isinstance(version, str):
        raise PubanonError(
            'committed pyproject.toml project.version must be a string in X.Y.Z form'
        )
    try:
        _candidate.tag_intent_for(version)
    except PubanonError as error:
        raise PubanonError(
            'committed pyproject.toml project.version must have X.Y.Z form',
            actual=escape(version),
        ) from error
    if requested is not None and requested != version:
        raise PubanonError(
            'release version does not match committed pyproject.toml',
            expected=escape(version),
            actual=escape(requested),
            recovery=(
                'omit --version to use the committed package version, or update and commit '
                'project.version before preparing that release'
            ),
        )
    return version


def _require_changelog_version(
    settings: _config.ReleasePageSettings | None,
    snapshot: _source.Snapshot,
    version: str | None,
) -> None:
    """Match a release tag to the newest recognized changelog heading, if any."""
    if version is None:
        return
    page = settings or _config.ReleasePageSettings()
    path = page.changelog_path
    entry = next((item for item in snapshot if item.path == path and item.kind == 'blob'), None)
    if entry is None:
        return
    versions = _changelog.recognize(entry.data, page.changelog_heading).versions
    # A changelog without recognized version headings cannot name a release.
    if not versions or versions[0] == version:
        return
    newest = versions[0]
    shown = escape(path)
    if _changelog.version_key(newest) < _changelog.version_key(version):
        recovery = f'add a {version} section to {shown} and commit it, then prepare again'
    else:
        recovery = (
            f'update and commit the package version to {newest}, or remove the unreleased '
            f'{newest} section from {shown}, then prepare again'
        )
    raise PubanonError(
        f'release version is not the newest version in {shown}',
        expected=escape(version),
        actual=escape(newest),
        recovery=recovery,
    )


def _require_no_prepared_candidate(ctx: _context.ProjectContext) -> None:
    """Keep the saved snapshot available and explain how to continue."""
    record = _records.load_candidate(ctx.paths, ctx.project.name)
    selection = f'--project={ctx.project.name}'
    if record is None:
        if _records.load_rewrite(ctx.paths, ctx.project.name) is not None:
            raise PubanonError(
                'a rewrite is already retained',
                recovery=(
                    'to start over, which deletes your conflict edits: '
                    f'{project_command(ctx.project.name, "discard", selection)}, then '
                    f'{project_command(ctx.project.name, "prepare", selection)}'
                ),
            )
        return
    _candidate.require_known_outcome(record)
    if record.replaces is not None and record.tip is None:
        raise PubanonError(
            'a rewrite is already retained',
            recovery=(
                f'{project_command(ctx.project.name, "prepare", selection, "--continue")}'
                '; '
                'to start over, which deletes your conflict edits: '
                f'{project_command(ctx.project.name, "discard", selection)}, '
                f'then {project_command(ctx.project.name, "prepare", selection)}'
            ),
        )
    tags = _reports.snapshot_tags(record)
    version = f'for {tags}' if tags else 'without a version tag'
    raise PubanonError(
        f'a snapshot is already prepared {version}',
        recovery=(
            f'to use it: {project_command(ctx.project.name, "inspect", selection)}, then '
            f'{project_command(ctx.project.name, "publish", selection)}; '
            'to replace it: '
            f'{project_command(ctx.project.name, "discard", selection)}, '
            f'then {project_command(ctx.project.name, "prepare", selection)}'
        ),
    )


def _run_gates(ctx: _context.ProjectContext, snapshot: _source.Snapshot) -> None:
    """Run active gates over every retained path and byte payload."""
    _config.check_publication_state_paths(
        ctx.paths, ctx.project, [entry.path for entry in snapshot]
    )
    derived = _config.derived_private_terms(ctx.paths, ctx.project, os.environ)
    rules = _config.assemble_rules(ctx.global_config, ctx.project, derived)
    groups = [details for entry in snapshot if (details := _file_gate_findings(entry, rules))]
    if groups:
        count = len(groups)
        subject = (
            '1 file selected for publication needs'
            if count == 1
            else (f'{count} files selected for publication need')
        )
        raise PubanonError(
            'cannot prepare: blocked text in included files',
            fact=(
                f'{subject} changes:\n\n'
                + '\n\n'.join(groups)
                + '\n\n  Locations refer to the selected commit. '
                'The first match for each blocked term is shown.'
            ),
            recovery=(
                'Edit these files to remove the blocked text, or exclude them from publication.\n'
                '  Commit source edits before rerunning pubanon prepare.'
            ),
        )


def _select_withdrawal(
    ctx: _context.ProjectContext, selector: str, published: tuple[str | None, dict[str, str]]
) -> _candidate.WithdrawalInputs:
    """Resolve the kept release and freeze its published line and collision set."""
    if selector == 'latest':
        raise PubanonError('withdrawal selector must be a published version tag or commit prefix')
    project = ctx.project.name
    entries = _history.publications(ctx.paths, project, include_deleted=True)
    kept = _history.select_publication(
        ctx.paths, project, selector, include_deleted=True, entries=entries
    ).commit
    store = _store.candidate_store_path(ctx.paths, project)
    main, tags = published
    descendants = _store.replacement_descendants(store, kept, main)
    return _candidate.WithdrawalInputs(
        _withdrawal.derive_withdrawal(store, kept, descendants, tags),
        frozenset(entry.commit for entry in entries),
    )


def _show_source_selection(
    ctx: _context.ProjectContext, options: PrepareOptions, pinned: _source.PinnedSource
) -> None:
    """Identify the committed selection and count omitted working changes."""
    changes = _source.working_changes(ctx.project.source_path)
    selector = (pinned.selector_name or options.source).removeprefix('refs/heads/')
    commit = display_commit(pinned.commit)
    omitted = ', '.join(
        f'{count} {label} {"change" if count == 1 else "changes"}'
        for label, count in (
            ('staged', changes.staged),
            ('unstaged', changes.unstaged),
            ('untracked', changes.untracked),
        )
        if count
    )
    suffix = f' (left out: {omitted})' if omitted else ''
    print(terminal_field('Source', f'{escape(selector)} at {commit}{suffix}'))
    rows = [('Selected source', escape(options.source))]
    if pinned.selector_name is not None:
        rows.append(('Selected source ref', escape(pinned.selector_name)))
    detail_fields(rows)
    if options.source != 'HEAD':
        current = _run.run_git(
            ['rev-parse', '--verify', 'HEAD^{commit}'], cwd=ctx.project.source_path, check=False
        )
        if current.returncode != 0:
            detail('Using the selected revision; current HEAD is unavailable.')
        elif current.stdout != f'{pinned.commit}\n'.encode():
            detail(
                'Selected revision differs from current HEAD; only the selected commit is used.'
            )
        else:
            detail('The selected revision currently matches HEAD.')
    detail('Only committed files are selected. Run `git status` for working-change details.')


def _plan_prepare_locked(
    ctx: _context.ProjectContext,
    options: PrepareOptions,
) -> _PreparePlan:
    """Verify and retain snapshot inputs while holding the project lock."""
    _config.gate_host_coordinates(
        ctx.paths,
        ctx.global_config,
        ctx.project,
        coordinates=(ctx.project.owner, ctx.project.repo),
    )
    _config.gate_host_coordinates(
        ctx.paths,
        ctx.global_config,
        ctx.project,
        coordinates=(ctx.project.owner, _config.stage_repository(ctx.project)),
    )
    _require_no_prepared_candidate(ctx)
    tag_intent = _candidate.tag_intent_for(options.version)
    published = _candidate.published_refs(ctx.paths, ctx.project.name)
    scope = None
    replaces = None
    withdrawal = None
    base_label = 'the last release'
    if options.withdrawal is not None:
        withdrawal = _select_withdrawal(ctx, options.withdrawal, published)
        replaces, scope = withdrawal.line.kept, 'withdraw'
        versions = _withdrawal.tag_order(
            tag
            for tag, oid in published[1].items()
            if oid == replaces and _changelog.version_from_tag(tag) is not None
        )
        base_label = versions[-1] if versions else display_commit(replaces)
    elif options.replacement is not None:
        replaces, scope = _rewrite.resolve_replacement(
            ctx.paths, ctx.project.name, options.replacement
        )
    moved_tags = tuple(
        tag for tag, oid in published[1].items() if oid == replaces and scope == 'one'
    )
    if tag_intent is not None and tag_intent in published[1] and scope != 'all' and not moved_tags:
        raise PubanonError(
            'intended tag is already published',
            recovery=(
                'choose a new version; to correct the snapshot that carries this tag: '
                + project_command(
                    ctx.project.name,
                    'prepare',
                    f'--project={ctx.project.name}',
                    '--replace',
                    tag_intent,
                )
            ),
        )
    _source.check_source_safety(ctx.project.source_path)
    pinned = _source.pin(ctx.project.source_path, options.source)
    _show_source_selection(ctx, options, pinned)
    snapshot = _source.read_snapshot(ctx.project.source_path, pinned.commit)
    ctx = _selection.review_selection(ctx, snapshot, yes=options.yes)
    sanitized = _selection.sanitized_snapshot(ctx, snapshot)
    version = _candidate.replacement_version(
        _publication_version(sanitized, options.version), moved_tags
    )
    inferred_tag = _candidate.tag_intent_for(version)
    if (
        inferred_tag is not None
        and inferred_tag in published[1]
        and scope != 'all'
        and not moved_tags
    ):
        raise PubanonError(
            'intended tag is already published',
            fact=f'tag: {escape(inferred_tag)}',
            recovery=(
                'update and commit the package version before preparing a new release; '
                'to correct the snapshot that carries this tag: '
                + project_command(
                    ctx.project.name,
                    'prepare',
                    f'--project={ctx.project.name}',
                    '--replace',
                    inferred_tag,
                )
            ),
        )
    _require_changelog_version(ctx.project.release_page, sanitized, version)
    new_paths = _new_paths(ctx, sanitized, replaces if scope == 'withdraw' else published[0])
    if new_paths:
        _selection.show_new_paths(
            ctx, new_paths, show=published[0] is not None, base_label=base_label
        )
    _run_gates(ctx, sanitized)
    return _PreparePlan(
        ctx,
        sanitized,
        pinned,
        new_paths,
        published,
        version,
        replaces,
        scope,
        withdrawal,
        base_label,
    )


def prepare_locked(
    ctx: _context.ProjectContext,
    options: PrepareOptions,
) -> _records.CandidateRecord:
    """Prepare one snapshot while the caller holds the project lock.

    No host operation is performed. Accepted file-selection changes may be
    saved before candidate construction.

    Returns:
        The retained candidate. A replacement can remain incomplete and require
        continuation before publication.

    Raises:
        PubanonError: Source selection, current gates, saved state, or
            candidate construction fails.
        OperationCanceled: Interactive selection or confirmation is canceled.
    """
    plan = _plan_prepare_locked(ctx, options)
    first_release = plan.published[0] is None
    if plan.new_paths and not first_release and not options.acknowledge_new_paths:
        if options.yes:
            raise PubanonError(
                '--yes cannot acknowledge new paths',
                recovery=(
                    'run interactive pubanon prepare, or rerun with '
                    '--acknowledge-new-paths after reviewing the complete list'
                ),
            )
        if not confirm(
            f'Include these {len(plan.new_paths)} files that were not in {plan.base_label}?'
        ):
            raise OperationCanceled(
                'Canceled. No snapshot was created. Saved file choices and path reports are kept.'
            )
    return _build_candidate(plan, options)


def command_prepare(args: argparse.Namespace) -> None:
    """Prepare one retained snapshot without host contact.

    Args:
        args: Parsed `prepare` options for `project`. Use `continue_rewrite`
            without construction options. Otherwise `source` defaults to `HEAD`
            and `version` and `message` are optional. Choose at most one of
            `replace` and `withdraw_after`. `yes` does not imply
            `acknowledge_new_paths`.

    Raises:
        PubanonError: Configuration, source selection, current gates, or
            retained preparation fails.
        OperationCanceled: An interactive decision is declined or the operation
            is canceled.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        ctx = _context.load_context(paths, name)
        if args.continue_rewrite:
            record = _rewrite.continue_rewrite(
                ctx.paths, ctx.global_config, ctx.project, env=os.environ
            )
        else:
            record = prepare_locked(
                ctx,
                PrepareOptions(
                    args.source or 'HEAD',
                    args.version,
                    args.message,
                    args.acknowledge_new_paths,
                    args.yes,
                    args.replace,
                    args.withdraw_after,
                ),
            )
            if record.replaces is not None and record.tip is None:
                ctx = _context.load_context(paths, name)
                record = _rewrite.continue_rewrite(
                    ctx.paths, ctx.global_config, ctx.project, env=os.environ
                )
            elif record.replaces is not None:
                # The new-paths prompt may allow configuration changes. Reload before
                # prepare's first proof of replacement structure.
                ctx = _context.load_context(paths, name)
                _verification.verify_retained_candidate(
                    paths, ctx.global_config, ctx.project, record, env=os.environ
                )
        if record.replaces is not None:
            heading(
                'Prepared snapshot'
                if record.tip is not None
                else 'Snapshot preparation incomplete'
            )
            print(terminal_field('Version', _reports.snapshot_tags(record) or 'untagged'))
            detail_fields([('Operation', _reports.snapshot_operation(record))])
            print('\n'.join(_status.rewrite_status(paths, name, record)))
            if record.tip is None:
                next_step(project_command(name, 'prepare', f'--project={name}', '--continue'))
                return
    next_step('pubanon inspect')
