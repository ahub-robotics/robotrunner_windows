from contextlib import contextmanager
import json
import threading
import time
from unittest.mock import Mock

import pytest

from toolset.browser import state_guard as sg


def envelope(data):
    return json.dumps({'ok': True, 'exit_code': 0,
                       'stdout': json.dumps({'success': True, 'data': data})})


class Executor:
    def __init__(self, session='workflow', endpoint='ws://127.0.0.1:9223/devtools/browser/test'):
        self.session, self.endpoint = session, endpoint
        self.timeout, self.max_output = 30, 24000
        self.active = 'main'
        self.tabs = [dict(tabId='t1', targetId='main', label='workflow'),
                     dict(tabId='t2', targetId='other', label='other')]
        self.identity = {'main': ['https://example.test/challenge', 100],
                         'other': ['https://example.test/other', 200]}
        self.raw_calls = []
        self.conditions_match = True
        self.on_action = None
        self.inspection_error = None
        self.action_error = None
        self.ambiguous = set()

    @contextmanager
    def transaction(self, timeout_seconds=None):
        yield

    def run(self, argv, *, stdin=None):
        return sg.guarded_run(self, argv, stdin, self._run)

    def _run(self, argv, *, stdin=None):
        self.raw_calls.append(list(argv))
        if argv == ['tab']:
            return envelope({'tabs': [{**t, 'active': t['targetId'] == self.active} for t in self.tabs]})
        if argv == ['get', 'cdp-url']:
            return envelope({'cdpUrl': self.endpoint})
        if argv[0] == 'eval' and 'Fixed read-only observation' in argv[1]:
            if self.inspection_error:
                return envelope({'result': {'ok': False, 'error': self.inspection_error}})
            query = json.loads(argv[1].rsplit('})(', 1)[1].rstrip(')\n'))
            url, origin = self.identity[self.active]
            return envelope({'result': {'ok': True, 'inspection_complete': True,
                'document_url': url, 'time_origin': origin,
                'conditions_match': self.conditions_match and not any(
                    c['selector'] in self.ambiguous for c in query['checks']),
                'checks': [{'passed': False, 'unresolved': True,
                            'actual': {'selector': c['selector'], 'matches': 2}}
                           if c['selector'] in self.ambiguous else
                           {'passed': self.conditions_match, 'actual': {'selector': c['selector']}}
                           for c in query['checks']]}})
        if len(argv) == 2 and argv[0] == 'tab':
            self.active = next(t['targetId'] for t in self.tabs if argv[1] in (t['tabId'], t['targetId'], t['label']))
        if self.on_action:
            self.on_action(argv)
        if self.action_error:
            return json.dumps({'ok': False, 'error': self.action_error})
        return envelope({'command': argv[0]})


@pytest.fixture(autouse=True)
def clear_guards():
    sg._GUARDS.clear()
    sg._RELEASED.clear()
    yield
    sg._GUARDS.clear()
    sg._RELEASED.clear()


def protect(executor, checks=None):
    response = json.loads(sg.protect_state(executor, checks=checks or [{'selector': '#state', 'text': 'In Progress'}]))
    assert response['ok'], response
    return response['data']['guard_id']


def test_no_guard_does_not_add_browser_calls():
    executor = Executor()
    sg.assert_active_state(executor)
    assert executor.raw_calls == []
    assert json.loads(executor.run(['open', 'https://example.test/']))['ok']
    assert executor.raw_calls == [['open', 'https://example.test/']]


@pytest.mark.parametrize('argv', [
    ['open', 'https://example.test/invoice.jpg'], ['--headed', 'open', 'https://example.test/'],
    ['goto', 'https://example.test/'], ['navigate', 'https://example.test/'],
    ['back'], ['forward'], ['reload'], ['pushstate', '/reset'], ['close'],
    ['close', '--all'], ['tab', 'close'], ['tab', 'close', 't1'], ['tab', 'close', 'workflow'],
    ['window', 'close'], ['connect', '9999'], ['batch'], ['--cdp', '9999', 'open', 'https://example.test/'],
])
def test_destructive_command_is_blocked_before_dispatch(argv):
    executor = Executor()
    guard_id = protect(executor)
    executor.raw_calls.clear()
    response = json.loads(executor.run(argv))
    assert response['ok'] is False
    assert response['data']['action_dispatched'] is False
    assert response['dispatch_evidence']['state'] == 'not_dispatched'
    assert argv not in executor.raw_calls
    assert sg._GUARDS[guard_id].state == 'active'


def test_dom_pagination_preserves_guard_without_comparing_changing_rows():
    executor = Executor()
    guard_id = protect(executor)
    for command in [['click', '#next'], ['find', 'role', 'link', 'click', '--name', '3'], ['eval', 'trusted read']]:
        response = json.loads(executor.run(command))
        assert response['ok'] is True
        assert command in executor.raw_calls
    assert json.loads(sg.check_state(executor, guard_id))['data']['verified'] is True


@pytest.mark.parametrize('change', ['time_origin', 'url', 'required_condition'])
def test_changed_state_blocks_next_interaction_and_cannot_be_rearmed(change):
    executor = Executor()
    guard_id = protect(executor)
    if change == 'time_origin': executor.identity['main'][1] += 1
    if change == 'url': executor.identity['main'][0] += '?reset=1'
    if change == 'required_condition': executor.conditions_match = False
    response = json.loads(executor.run(['click', '#next']))
    assert response['ok'] is False
    assert response['data']['action_dispatched'] is False
    assert ['click', '#next'] not in executor.raw_calls
    assert sg._GUARDS[guard_id].state == 'changed'
    assert json.loads(sg.protect_state(executor))['ok'] is False
    with pytest.raises(sg.StateGuardError): sg.assert_active_state(executor)
    # Reading evidence remains possible; it does not silently reset the guard.
    assert json.loads(executor.run(['snapshot']))['ok'] is True
    assert json.loads(executor.run(['screenshot', '/tmp/proof.png']))['ok'] is True


def test_postcheck_detects_change_without_claiming_action_was_not_dispatched():
    executor = Executor()
    guard_id = protect(executor)
    executor.on_action = lambda argv: executor.identity['main'].__setitem__(1, 101)
    response = json.loads(executor.run(['click', '#reset-link']))
    assert response['ok'] is False
    assert ['click', '#reset-link'] in executor.raw_calls
    assert response['data']['action_dispatched'] is True
    assert response['dispatch_evidence']['state'] == 'may_have_dispatched'
    assert sg._GUARDS[guard_id].state == 'changed'


def test_own_action_that_changes_app_state_retires_checks_but_keeps_identity_protection():
    # e.g. pressing START removes the Start button the guard was armed with.
    executor = Executor()
    guard_id = protect(executor)
    executor.on_action = lambda argv: setattr(executor, 'conditions_match', False)
    response = json.loads(executor.run(['click', '#start']))
    assert response['ok'] is True
    assert response['state_guard']['retired_checks'] == [{'selector': '#state', 'text': 'In Progress'}]
    guard = sg._GUARDS[guard_id]
    assert guard.state == 'active' and guard.checks == []
    executor.on_action = None
    executor.conditions_match = True  # no guard checks remain; nothing else fails
    assert json.loads(executor.run(['fill', '#name', 'Ana']))['ok'] is True
    # Identity is still enforced: a reload invalidates the guard and blocks input.
    executor.identity['main'][1] += 1
    blocked = json.loads(executor.run(['click', '#submit']))
    assert blocked['ok'] is False and blocked['data']['action_dispatched'] is False


@pytest.mark.parametrize('reply_error', [None, 'Timeout after 30s'])
def test_single_upload_is_terminal_even_when_its_response_is_uncertain(reply_error):
    executor = Executor()
    guard_id = protect(executor)
    executor.action_error = reply_error
    executor.on_action = lambda argv: executor.identity['main'].__setitem__(1, 101)
    first = json.loads(executor.run(['upload', '#file', '/tmp/result.csv']))
    assert first['ok'] is (reply_error is None)
    assert sg._GUARDS[guard_id].state == 'submission_attempted'
    executor.action_error = None
    second = json.loads(executor.run(['upload', '#file', '/tmp/result.csv']))
    assert second['ok'] is False and second['data']['action_dispatched'] is False
    assert executor.raw_calls.count(['upload', '#file', '/tmp/result.csv']) == 1
    assert json.loads(executor.run(['snapshot']))['ok'] is True
    assert json.loads(executor.run(['click', '#submit']))['ok'] is False
    with pytest.raises(sg.StateGuardError, match='already attempted'):
        sg.assert_active_state(executor, guard_id)


def test_other_tab_navigation_is_allowed_but_owned_guard_cannot_verify_wrong_active_target():
    executor = Executor()
    guard_id = protect(executor)
    assert json.loads(executor.run(['tab', 't2']))['ok']
    assert json.loads(executor.run(['open', 'https://example.test/invoice.jpg']))['ok']
    with pytest.raises(sg.StateGuardError, match='active tab'):
        sg.assert_active_state(executor)
    assert json.loads(executor.run(['tab', 'close', 't1']))['ok'] is False
    assert json.loads(executor.run(['tab', 'close', 'other']))['ok']
    assert json.loads(executor.run(['tab', 't1']))['ok']
    assert sg.assert_active_state(executor, guard_id)['guard_id'] == guard_id


def test_another_session_on_same_browser_target_enforces_protection():
    original = Executor('one')
    guard_id = protect(original)
    other = Executor('two')
    assert json.loads(other.run(['open', 'https://example.test/invoice.jpg']))['ok'] is False
    assert sg.assert_active_state(other)['guard_id'] == guard_id
    assert json.loads(sg.protect_state(other))['ok'] is False
    unrelated = Executor('other-browser', endpoint='ws://127.0.0.1:9999/devtools/browser/other')
    assert json.loads(unrelated.run(['open', 'https://example.test/invoice.jpg']))['ok']
    assert sg.assert_active_state(unrelated) is None


@pytest.mark.parametrize('host', ['localhost', '[::1]', '127.0.0.2'])
def test_loopback_alias_cannot_bypass_another_sessions_protected_target(host):
    guard_id = protect(Executor('owner'))
    alias = Executor('alias', endpoint=f'ws://{host}:9223/devtools/browser/test')
    command = ['open', 'https://example.test/invoice.jpg']
    result = json.loads(alias.run(command))
    assert result['ok'] is False and result['data']['action_dispatched'] is False
    assert command not in alias.raw_calls
    assert sg.assert_active_state(alias)['guard_id'] == guard_id
    assert json.loads(sg.check_state(alias, guard_id))['data']['verified'] is True
    assert json.loads(sg.protect_state(alias))['ok'] is False
    sg._GUARDS[guard_id].final_observed = True
    assert json.loads(sg.release_state(alias, guard_id, 'Abandon observed fixture workflow'))['ok'] is True


@pytest.mark.parametrize('endpoint', [
    'ws://localhost:9333/devtools/browser/test',
    'wss://localhost:9223/devtools/browser/test',
    'ws://localhost:9223/devtools/browser/another',
])
def test_distinct_browser_identity_is_not_collapsed_by_loopback_normalization(endpoint):
    protect(Executor('owner'))
    other = Executor('other', endpoint=endpoint)
    command = ['open', 'https://example.test/other']
    assert json.loads(other.run(command))['ok'] is True
    assert command in other.raw_calls
    assert sg.assert_active_state(other) is None


def test_remote_host_is_not_accepted_as_an_alias_of_a_local_browser():
    protect(Executor('owner'))
    remote = Executor('remote', endpoint='ws://192.0.2.1:9223/devtools/browser/test')
    command = ['open', 'https://example.test/other']
    assert json.loads(remote.run(command))['ok'] is False
    assert command not in remote.raw_calls


def test_new_executor_for_same_session_cannot_forget_guard():
    guard_id = protect(Executor('same'))
    executor = Executor('same')
    assert json.loads(executor.run(['reload']))['ok'] is False
    assert sg.assert_active_state(executor)['guard_id'] == guard_id


def test_second_protect_reports_existing_guard_without_replacing_its_baseline():
    executor = Executor()
    guard_id = protect(executor)
    baseline = sg._GUARDS[guard_id].metadata()
    executor.raw_calls.clear()
    result = json.loads(sg.protect_state(executor, checks=[{'selector': '#other', 'text': 'New baseline'}]))
    assert result['ok'] is False
    assert result['data']['guard_id'] == guard_id
    assert result['data']['tab_id'] == baseline['tab_id']
    assert result['data']['state'] == baseline['state']
    assert sg._GUARDS[guard_id].metadata() == baseline
    assert not executor.raw_calls


def test_release_requires_reason_and_does_not_navigate_or_delete_files():
    executor = Executor()
    guard_id = protect(executor)
    executor.raw_calls.clear()
    assert json.loads(sg.release_state(executor, guard_id, ' '))['ok'] is False
    kept = json.loads(sg.release_state(executor, guard_id, 'Giving up after a failed step'))
    # Not a failure: the guard is simply kept until the run's end is observed.
    assert kept['ok'] is True and kept['data']['released'] is False and kept['data']['kept_active'] is True
    assert guard_id in sg._GUARDS
    sg._GUARDS[guard_id].final_observed = True
    result = json.loads(sg.release_state(executor, guard_id, 'Observed final accepted result'))
    assert result['ok'] is True and result['data']['released'] is True
    assert executor.raw_calls == []
    assert guard_id not in sg._GUARDS
    assert json.loads(executor.run(['reload']))['ok'] is True


def test_unknown_guard_is_not_treated_as_success_after_restart():
    executor = Executor()
    with pytest.raises(sg.StateGuardError, match='Unknown'):
        sg.assert_active_state(executor, 'missing')
    assert json.loads(sg.check_state(executor, 'missing'))['ok'] is False


def test_failed_initial_conditions_do_not_arm_guard():
    executor = Executor()
    executor.conditions_match = False
    assert json.loads(sg.protect_state(executor, checks=[{'selector': '#state', 'text': 'In Progress'}]))['ok'] is False
    assert not sg._GUARDS


@pytest.mark.parametrize('error', ['Frame context cannot be certified', 'State check must resolve exactly one element',
                                 'State observation exceeds output budget'])
def test_incomplete_or_ambiguous_inspection_never_arms_guard(error):
    executor = Executor()
    executor.inspection_error = error
    assert json.loads(sg.protect_state(executor))['ok'] is False
    assert not sg._GUARDS


def test_additional_checks_do_not_change_persistent_baseline():
    executor = Executor()
    guard_id = protect(executor)
    checked = json.loads(sg.check_state(executor, guard_id, checks=[{'selector': '#row-id', 'text': 'original-id'}]))
    assert checked['ok'] is True
    assert len(checked['data']['observation']['checks']) == 2
    assert len(sg._GUARDS[guard_id].checks) == 1


@pytest.mark.parametrize('check', [
    {'selector': '@e1', 'text': 'ready'}, {'selector': ' ', 'visible': True},
    {'selector': '#state'}, {'selector': '#state', 'attribute': 'data-phase'},
    {'selector': '#state', 'value': 'running'}, {'selector': '#state', 'attribute': None, 'value': None},
])
def test_invalid_check_schema_fails_before_browser_read(check):
    executor = Executor()
    assert json.loads(sg.protect_state(executor, checks=[check]))['ok'] is False
    assert executor.raw_calls == []


def test_attribute_absence_can_be_checked_explicitly():
    executor = Executor()
    guard_id = protect(executor, [{'selector': '#state', 'attribute': 'disabled', 'value': None}])
    assert sg._GUARDS[guard_id].checks[0]['value'] is None


def test_inspection_deadline_exhaustion_does_not_dispatch_action(monkeypatch):
    executor = Executor()
    guard_id = protect(executor)
    now = [100.0]
    monkeypatch.setattr(sg.time, 'monotonic', lambda: now[0])
    original = executor._run
    def slow(argv, **kwargs):
        raw = original(argv, **kwargs)
        now[0] += 31
        return raw
    executor._run = slow
    result = json.loads(executor.run(['click', '#next']))
    assert result['ok'] is False and result['data']['action_dispatched'] is False
    assert ['click', '#next'] not in executor.raw_calls
    assert sg._GUARDS[guard_id].state == 'active'


class LegacyExecutor:
    """CLI adapter with the legacy lock/timeout interface and no transaction API."""
    run = Executor.run
    _run = Executor._run

    def __init__(self):
        Executor.__init__(self)
        self.lock = threading.RLock()
        self.timeout = 90


def test_legacy_inspection_uses_remaining_cli_budget_and_restores_timeout(monkeypatch):
    executor = LegacyExecutor()
    now = [100.0]
    monkeypatch.setattr(sg.time, 'monotonic', lambda: now[0])
    original = executor._run
    observed_timeouts = []

    def read(argv, **kwargs):
        observed_timeouts.append(executor.timeout)
        result = original(argv, **kwargs)
        now[0] += 2
        return result

    executor._run = read
    result = json.loads(sg.protect_state(executor, timeout_seconds=7))
    assert result['ok'] is True
    assert observed_timeouts == [7, 5, 3]
    assert executor.timeout == 90


def test_legacy_timeout_is_restored_even_when_a_read_fails():
    executor = LegacyExecutor()
    observed_timeouts = []

    def fail(argv, **kwargs):
        observed_timeouts.append(executor.timeout)
        raise TimeoutError('CLI timeout')

    executor._run = fail
    result = json.loads(sg.protect_state(executor, timeout_seconds=3))
    assert result['ok'] is False and not sg._GUARDS
    assert len(observed_timeouts) == 1 and 0 < observed_timeouts[0] <= 3
    assert executor.timeout == 90


def test_legacy_action_uses_budget_left_after_guard_observations(monkeypatch):
    executor = LegacyExecutor()
    guard_id = protect(executor)
    now = [100.0]
    monkeypatch.setattr(sg.time, 'monotonic', lambda: now[0])
    original = executor._run
    observed = []

    def run(argv, **kwargs):
        observed.append((argv[0], executor.timeout))
        value = original(argv, **kwargs)
        now[0] += 10
        return value

    executor._run = run
    result = json.loads(executor.run(['click', '#next']))
    assert result['ok'] is True
    assert observed == [('tab', 90), ('get', 80), ('eval', 70), ('click', 60),
                        ('tab', 50), ('get', 40), ('eval', 30)]
    assert executor.timeout == 90
    assert sg._GUARDS[guard_id].state == 'active'


@pytest.mark.parametrize('lock_kind', ['legacy_session', 'global_guard'])
def test_contended_lock_exhausts_budget_without_sending_cli_commands(lock_kind):
    executor = LegacyExecutor()
    locked = executor.lock if lock_kind == 'legacy_session' else sg._LOCK
    acquired, release = threading.Event(), threading.Event()

    def hold():
        with locked:
            acquired.set()
            release.wait(5)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert acquired.wait(1)
    started = time.monotonic()
    try:
        result = json.loads(sg.protect_state(executor, timeout_seconds=.05))
        assert result['ok'] is False
        assert not executor.raw_calls and not sg._GUARDS
        assert time.monotonic() - started < .5
    finally:
        release.set()
        thread.join(timeout=1)
    assert not thread.is_alive()


def test_upload_refused_before_dispatch_keeps_guard_retryable():
    # Regression (run 0e0e331e, 2026-11-26): the foreground preflight refused the
    # upload, but the guard became submission_attempted and blocked every retry.
    executor = Executor()
    guard_id = protect(executor)
    blocked = json.dumps({'ok': False, 'error': 'tab hidden; the action was not dispatched',
                          'dispatch_evidence': {'version': 1, 'state': 'not_dispatched',
                                                'stage': 'foreground_preflight', 'command': 'upload'}})

    def refuse_upload(argv, *, stdin=None):
        return blocked if argv[0] == 'upload' else executor._run(argv, stdin=stdin)

    first = json.loads(sg.guarded_run(executor, ['upload', '#file', '/tmp/result.csv'], None, refuse_upload))
    assert first['ok'] is False
    assert sg._GUARDS[guard_id].state == 'active'
    assert ['upload', '#file', '/tmp/result.csv'] not in executor.raw_calls

    second = json.loads(executor.run(['upload', '#file', '/tmp/result.csv']))
    assert second['ok'] is True
    assert sg._GUARDS[guard_id].state == 'submission_attempted'
    assert executor.raw_calls.count(['upload', '#file', '/tmp/result.csv']) == 1


def test_final_observation_accepts_completion_after_invariants_disappear():
    # Generic: a protected run whose starting element (form, status button, table)
    # disappears when it ends is verified by its completion state, same document.
    executor = Executor()
    guard_id = protect(executor)
    executor.conditions_match = False  # the starting invariant no longer holds
    default = json.loads(sg.check_state(executor, guard_id))
    assert default['ok'] is False
    sg._GUARDS[guard_id].state = 'active'
    executor.conditions_match = True
    final = json.loads(sg.check_state(executor, guard_id, final=True,
                                      checks=[{'selector': '.message', 'text': 'Done'}]))
    assert final['ok'] is True and final['data']['observation']['final_observation'] is True


def test_final_observation_requires_completion_checks_and_same_document():
    executor = Executor()
    guard_id = protect(executor)
    assert json.loads(sg.check_state(executor, guard_id, final=True))['ok'] is False
    executor.identity['main'][1] = 101  # reloaded document
    reloaded = json.loads(sg.check_state(executor, guard_id, final=True,
                                         checks=[{'selector': '.message', 'text': 'Done'}]))
    assert reloaded['ok'] is False and 'replaced or reloaded' in reloaded['error']


def test_final_observation_reports_unmatched_completion_without_invalidating():
    executor = Executor()
    guard_id = protect(executor)
    executor.conditions_match = False
    result = json.loads(sg.check_state(executor, guard_id, final=True,
                                       checks=[{'selector': '.message', 'text': 'Done'}]))
    assert result['ok'] is False and result['technical_error']['code'] == 'final_state_mismatch'
    assert sg._GUARDS[guard_id].state == 'active'


def test_released_guard_still_allows_final_observation_but_no_actions():
    executor = Executor()
    guard_id = protect(executor)
    sg._GUARDS[guard_id].final_observed = True
    assert json.loads(sg.release_state(executor, guard_id, 'Observed completion'))['ok'] is True
    again = json.loads(sg.release_state(executor, guard_id, 'Observed completion'))
    assert again['ok'] is True and again['data']['already_released'] is True
    final = json.loads(sg.check_state(executor, guard_id, checks=[{'selector': '#done', 'text': 'OK'}],
                                      final=True))
    assert final['ok'] is True and final['data']['observation']['final_observation'] is True
    plain = json.loads(sg.check_state(executor, guard_id))
    assert plain['ok'] is False and plain['technical_error']['code'] == 'guard_released'
    assert json.loads(executor.run(['reload']))['ok'] is True  # released: no longer protected


def test_ambiguous_check_is_dropped_and_guard_still_arms():
    executor = Executor()
    executor.ambiguous = {'form button'}
    result = json.loads(sg.protect_state(executor, checks=[
        {'selector': 'form', 'visible': True},
        {'selector': 'form button', 'text': 'SUBMIT', 'visible': True}]))
    assert result['ok'] is True
    assert [c['selector'] for c in result['data']['checks']] == ['form']
    assert result['data']['dropped_checks'][0]['selector'] == 'form button'
    assert 'warning' in result['data']


def test_resolved_but_mismatching_check_still_refuses():
    executor = Executor()
    executor.ambiguous = {'form button'}
    executor.conditions_match = False
    result = json.loads(sg.protect_state(executor, checks=[
        {'selector': '#state', 'text': 'In Progress'},
        {'selector': 'form button', 'text': 'SUBMIT'}]))
    assert result['ok'] is False and not sg._GUARDS


def test_dialog_commands_bypass_observation_and_dialog_after_click_is_a_note():
    executor = Executor()
    guard_id = protect(executor)
    dialog_open = {'value': False}
    blocked = 'A JavaScript confirm dialog is blocking the page: "I am a JS Confirm".'

    def on_action(argv):
        if argv[0] == 'click':
            dialog_open['value'] = True
        if argv[0] == 'dialog':
            dialog_open['value'] = False
    executor.on_action = on_action
    original = executor._run

    def run(argv, *, stdin=None):
        if dialog_open['value'] and argv[0] == 'eval':
            executor.raw_calls.append(list(argv))
            return json.dumps({'ok': False, 'error': blocked})
        return original(argv, stdin=stdin)
    executor._run = run
    clicked = json.loads(executor.run(['click', '#confirm']))
    assert clicked['state_guard']['dialog_open'] is True
    assert sg._GUARDS[guard_id].state == 'active'
    dismissed = json.loads(executor.run(['dialog', 'dismiss']))
    assert dismissed.get('ok') is not False
    assert not dialog_open['value']
