import argparse
import sys
from argparse import _HelpAction
from collections.abc import Callable, Generator
from contextlib import contextmanager, redirect_stderr
from functools import partial
from io import StringIO
from typing import Never
from unittest.mock import patch

import pytest

from pubanon._vendor.strictargs import (
    StrictParser,
)


def _assert_same_help(
    parser: StrictParser, help_argv: list[str], argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as alone:
        parser.parse_args(help_argv)
    assert alone.value.code == 0
    expected = capsys.readouterr().out
    assert expected
    with pytest.raises(SystemExit) as beside_typo:
        parser.parse_args(argv)
    assert beside_typo.value.code == 0
    assert capsys.readouterr() == (expected, '')


def _parse_error(
    parser: argparse.ArgumentParser, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> str:
    with pytest.raises(SystemExit) as error:
        parser.parse_args(argv)
    assert error.value.code == 2
    return capsys.readouterr().err


def _parser_with_help_registration(factory: Callable[..., argparse.Action]) -> StrictParser:
    class Parser(StrictParser):
        def register(
            self, registry_name: str, value: object, *args: object, **kwargs: object
        ) -> None:
            if registry_name == 'action' and value == 'help':
                super().register(registry_name, value, factory)
            else:
                super().register(registry_name, value, *args, **kwargs)

    return Parser()


def _reference_parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, allow_abbrev=False)
    if sys.version_info >= (3, 14):
        parser.suggest_on_error = True
    return parser


def _render_error(parser: argparse.ArgumentParser, message: str) -> str:
    stderr = StringIO()
    with redirect_stderr(stderr), pytest.raises(SystemExit):
        argparse.ArgumentParser.error(parser, message)
    return stderr.getvalue()


@contextmanager
def _assert_usage_error(parser: StrictParser, diagnostic: str) -> Generator[StringIO]:
    stderr = StringIO()
    with (
        patch.object(parser, 'error', wraps=parser.error) as handler,
        redirect_stderr(stderr),
        pytest.raises(SystemExit) as error,
    ):
        yield stderr
    assert error.value.code == 2
    handler.assert_called_once_with(diagnostic)
    assert stderr.getvalue() == _render_error(parser, diagnostic)


def test_abbreviation_setting_is_fixed() -> None:
    with pytest.raises(TypeError, match='allow_abbrev'):
        StrictParser(allow_abbrev=True)


def test_callable_subparser_factory_accepts_child_options() -> None:
    parser = StrictParser(prog='tool')
    action_type = type(argparse.ArgumentParser().add_subparsers())
    parser.register('action', 'parsers', partial(action_type))
    parser.add_subparsers().add_parser('run').add_argument('--scope')
    assert parser.parse_known_args(['run', '--scope=x']) == (argparse.Namespace(scope='x'), [])


def test_caller_added_help_alias_wins_over_an_unknown_option(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = StrictParser()
    parser.add_argument('--usage', action='help')
    parser.add_argument('--scope')
    _assert_same_help(parser, ['--usage'], ['--usage', '--scop'], capsys)


def test_delimiter_and_ordinary_leftovers(capsys: pytest.CaptureFixture[str]) -> None:
    parser = StrictParser(prog='tool')
    reference = _reference_parser('tool')
    for target in (parser, reference):
        target.add_argument('operand')
        target.add_argument('--write', action='store_true')
    argv = ['one', '--', '--wri', 'two']
    namespace, remaining = parser.parse_known_args(iter(argv))
    assert namespace.operand == 'one'
    assert remaining == ['--wri', 'two']
    assert _parse_error(parser, argv, capsys) == _parse_error(reference, argv, capsys)
    with _assert_usage_error(parser, 'unrecognized arguments: --wri (did you mean --write?)'):
        parser.parse_known_args(['--wri', *argv])


def test_help_subclass_does_not_override_a_typo(capsys: pytest.CaptureFixture[str]) -> None:
    class CustomHelp(_HelpAction):
        def __call__(
            self, parser: argparse.ArgumentParser, *_args: object, **_kwargs: object
        ) -> None:
            print('custom help')
            parser.exit()

    parser = StrictParser()
    parser.add_argument('--usage', action=CustomHelp)
    parser.add_argument('--scope')
    with _assert_usage_error(parser, 'unrecognized arguments: --scop (did you mean --scope?)'):
        parser.parse_args(['--usage', '--scop'])
    with pytest.raises(SystemExit) as error:
        parser.parse_args(['--usage'])
    assert error.value.code == 0
    assert capsys.readouterr() == ('custom help\n', '')


def test_name_suggestions_are_enabled_unless_disabled() -> None:
    if sys.version_info < (3, 14):
        pytest.skip('argparse added name suggestions in 3.14')
    assert StrictParser().suggest_on_error
    assert not StrictParser(suggest_on_error=False).suggest_on_error


def test_parent_failure_before_subcommand_selection_keeps_argparse_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = StrictParser(prog='tool')
    reference = _reference_parser('tool')
    for target in (root, reference):
        target.add_argument('--count', type=int)
        target.add_subparsers().add_parser('read')
    argv = ['--coun', '--count', 'bad', 'read']
    assert _parse_error(root, argv, capsys) == _parse_error(reference, argv, capsys)


def test_parent_reports_unknown_leftover_without_a_subcommand() -> None:
    root = StrictParser(prog='tool')
    root.add_argument('--scope')
    root.add_subparsers().add_parser('read')
    _, tail = root.parse_known_args(['read', '--', '--scop'])
    assert tail == ['--', '--scop']
    with _assert_usage_error(root, 'unrecognized arguments: --scop (did you mean --scope?)'):
        root.parse_known_args(['--scop'])


def test_parent_required_option_error_precedes_leftover_typo(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = StrictParser(prog='tool')
    reference = _reference_parser('tool')
    for target in (root, reference):
        target.add_argument('--scope', required=True)
        target.add_subparsers().add_parser('read')
    argv = ['--scop', 'read']
    assert _parse_error(root, argv, capsys) == _parse_error(reference, argv, capsys)


def test_regular_parser_arity_does_not_hide_subcommands() -> None:
    root = StrictParser()
    root.add_argument('--forward', nargs=argparse.PARSER)
    child = root.add_subparsers().add_parser('read')
    child.add_argument('--scope')
    assert root.parse_args(['read', '--scope=x']).scope == 'x'


def test_regular_parser_arity_keeps_leaf_typo_precedence() -> None:
    parser = StrictParser()
    parser.add_argument('--forward', nargs=argparse.PARSER, choices=['read'])
    parser.add_argument('--scope', required=True)
    with _assert_usage_error(parser, 'unrecognized arguments: --scop (did you mean --scope?)'):
        parser.parse_args(['--forward', 'read', '--scop'])


@pytest.mark.parametrize(
    ('settings', 'option'),
    [
        ({'exit_on_error': False}, 'exit_on_error'),
        ({'fromfile_prefix_chars': '@'}, 'fromfile_prefix_chars'),
    ],
)
def test_settings_that_bypass_usage_errors_are_rejected(
    settings: dict[str, object], option: str
) -> None:
    with pytest.raises(TypeError, match=rf'{option}.*error'):
        StrictParser(**settings)


@pytest.mark.parametrize('method', ['parse_args', 'parse_known_args'])
def test_diagnostic_lists_only_unknown_long_options_in_order(method: str) -> None:
    parser = StrictParser(prog='tool')
    parser.add_argument('--ca-bundle')
    parser.add_argument('--scope')
    argv = ['-z', '--ca', 'x', '--scope=valid', '--scoep=value', '--qqqq', 'tail']
    parse = parser.parse_args if method == 'parse_args' else parser.parse_known_args
    with _assert_usage_error(
        parser,
        'unrecognized arguments: --ca (did you mean --ca-bundle?) '
        '--scoep=value (did you mean --scope?) --qqqq',
    ):
        parse(iter(argv))


@pytest.mark.parametrize('kind', ['leaf', 'parent'])
def test_override_can_replace_all_diagnostic_text(
    kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    messages: list[str] = []

    class Parser(StrictParser):
        def error(self, message: str) -> Never:
            messages.append(message)
            super().error('invalid input')

    parser = Parser(prog='tool')
    parser.add_argument('--scope', required=kind == 'leaf')
    if kind == 'parent':
        parser.add_subparsers().add_parser('read')
    with pytest.raises(SystemExit) as error:
        parser.parse_known_args(['--scop=sensitive'])
    assert messages == ['unrecognized arguments: --scop=sensitive (did you mean --scope?)']
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == _render_error(parser, 'invalid input')


@pytest.mark.parametrize('command', [[], ['run']], ids=['standalone', 'subcommand'])
@pytest.mark.parametrize('help_first', [True, False], ids=['help-first', 'typo-first'])
@pytest.mark.parametrize('option', ['--help', '-h'])
def test_help_wins_over_an_unknown_option(
    command: list[str], option: str, capsys: pytest.CaptureFixture[str], *, help_first: bool
) -> None:
    parser = StrictParser(prog='tool')
    leaf = parser.add_subparsers().add_parser('run') if command else parser
    leaf.add_argument('--scope')
    options = [option, '--scop'] if help_first else ['--scop', option]
    _assert_same_help(parser, [*command, option], [*command, *options], capsys)


@pytest.mark.parametrize('invocation', ['standalone', 'direct-child', 'dispatched-child'])
def test_help_beside_a_typo_runs_no_other_action(
    invocation: str, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []

    class Record(argparse.Action):
        def __call__(self, *_args: object, **_kwargs: object) -> None:
            calls.append(self.dest)

    root = StrictParser(prog='tool')
    leaf = root if invocation == 'standalone' else root.add_subparsers().add_parser('run')
    leaf.add_argument('--record', action=Record, nargs=0)
    leaf.add_argument('--scope')
    argv = ['--record', '--scop', '--help']
    if invocation == 'dispatched-child':
        parser = root
        argv = ['run', *argv]
        namespace = None
    else:
        parser = leaf
        namespace = argparse.Namespace(existing='keep')
    with pytest.raises(SystemExit) as error:
        parser.parse_args(argv, namespace)
    assert error.value.code == 0
    assert capsys.readouterr() == (leaf.format_help(), '')
    assert calls == []
    if namespace is not None:
        assert vars(namespace) == {'existing': 'keep'}


@pytest.mark.parametrize('timing', ['during-construction', 'after-construction'])
def test_help_survives_replaced_help_registrations(
    timing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    factory = partial(_HelpAction)
    if timing == 'during-construction':
        parser = _parser_with_help_registration(factory)
    else:
        parser = StrictParser()
        parser.register('action', 'help', factory)
    parser.add_argument('--scope')
    _assert_same_help(parser, ['--help'], ['--help', '--scop'], capsys)


def test_subcommand_reports_its_usage_and_options() -> None:
    root = StrictParser(prog='tool')
    root.add_argument('--cache')
    child = root.add_subparsers().add_parser('get-token')
    child.add_argument('--ca-bundle', required=True)
    with _assert_usage_error(
        child, 'unrecognized arguments: --ca (did you mean --ca-bundle?)'
    ) as stderr:
        root.parse_args(['get-token', '--ca', 'x'])
    assert child.prog == 'tool get-token'
    reference = _reference_parser('tool get-token')
    reference.add_argument('--ca-bundle', required=True)
    assert reference.format_usage() in stderr.getvalue()


def test_two_completions_and_hidden_spelling() -> None:
    parser = StrictParser()
    parser.add_argument('--cache')
    parser.add_argument('--ca-bundle')
    parser.add_argument('--hidden', help=argparse.SUPPRESS)
    assert parser.parse_args(['--hidden=ok']).hidden == 'ok'
    with _assert_usage_error(
        parser, 'unrecognized arguments: --ca (did you mean --ca-bundle or --cache?) --hidde'
    ):
        parser.parse_args(['--ca', '--hidde'])
    parser.add_argument('--catalog')
    with _assert_usage_error(
        parser, 'unrecognized arguments: --ca (did you mean --ca-bundle, --cache or --catalog?)'
    ):
        parser.parse_known_args(['--ca'])


def test_typo_precedes_conflicting_options() -> None:
    parser = StrictParser(prog='tool')
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--diff', action='store_true')
    output.add_argument('--write', action='store_true')
    parser.add_argument('--verbose', action='store_true')
    with _assert_usage_error(parser, 'unrecognized arguments: --verbos (did you mean --verbose?)'):
        parser.parse_args(['--diff', '--write', '--verbos'])


def test_typo_precedes_missing_option_value() -> None:
    parser = StrictParser(prog='tool')
    parser.add_argument('--scope')
    parser.add_argument('--event')
    with _assert_usage_error(parser, 'unrecognized arguments: --evnt (did you mean --event?)'):
        parser.parse_args(['--scope', '--evnt', 'x'])


def test_typo_precedes_missing_required_option() -> None:
    parser = StrictParser(prog='tool')
    parser.add_argument('--scope', required=True)
    with _assert_usage_error(parser, 'unrecognized arguments: --scop (did you mean --scope?)'):
        parser.parse_args(['--scop', 'x'])


@pytest.mark.parametrize('case', ['store-true', 'replaced-help', 'operand', 'version'])
def test_unknown_option_wins_over_non_help_options(case: str) -> None:
    if case == 'store-true':
        parser = StrictParser(add_help=False)
        parser.add_argument('--help', action='store_true')
        argv = ['--help', '--scop']
    elif case == 'replaced-help':
        flag = argparse.ArgumentParser().add_argument('--flag', action='store_true')
        parser = _parser_with_help_registration(type(flag))
        argv = ['-h', '--scop']
    elif case == 'operand':
        parser = StrictParser()
        parser.add_argument('rest', nargs=argparse.REMAINDER)
        argv = ['--scop', '--', '--help']
    else:
        parser = StrictParser()
        parser.add_argument('--version', action='version', version='1')
        argv = ['--version', '--scop']
    parser.add_argument('--scope')
    with _assert_usage_error(parser, 'unrecognized arguments: --scop (did you mean --scope?)'):
        parser.parse_args(argv)


@pytest.mark.parametrize(
    'argv', [['--version', '--help'], ['--count', 'bad', '--help'], ['--forward', '--help']]
)
def test_command_lines_without_typos_are_unchanged(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    def parse(parser: argparse.ArgumentParser) -> argparse.Namespace | int | str | None:
        parser.add_argument('--version', action='version', version='1')
        parser.add_argument('--count', type=int)
        parser.add_argument('--forward', nargs=argparse.REMAINDER)
        try:
            return parser.parse_args(argv)
        except SystemExit as error:
            return error.code

    expected = parse(_reference_parser('tool'))
    output = capsys.readouterr()
    assert parse(StrictParser(prog='tool')) == expected
    assert capsys.readouterr() == output
