"""Explicit in-process protection of an ongoing browser workflow's document.

Known navigation commands are blocked before dispatch. Other interactions are
checked before and after; a postcondition failure reports an action that may
already have occurred. External browser clients are not blocked by this guard.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from toolset.browser.downloads import _browser_endpoint, _cli_data, _local_endpoint, _transaction
from toolset.browser.foreground import reported_not_dispatched


_SCRIPT = Path(__file__).with_name('state_guard_inspection.js').read_text()
_INTERNAL = ContextVar('browser_state_guard_internal', default=False)
_LOCK = threading.RLock()
_GUARDS: dict[str, 'StateGuard'] = {}
# Released guards stay known: later tasks may still observe (never act on) the outcome.
_RELEASED: dict[str, 'StateGuard'] = {}
_NAVIGATION = {'open', 'goto', 'navigate', 'back', 'forward', 'reload', 'pushstate'}
_READ_ONLY = {'get', 'snapshot', 'screenshot', 'pdf', 'is', 'console', 'errors', 'read', 'version', 'help'}


class StateGuardError(Exception):
    def __init__(self, message, *, guard=None, code='state_guard_failed', evidence=None):
        super().__init__(message)
        self.guard = guard
        self.code = code
        self.evidence = evidence or {}


class StateCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    selector: str = Field(min_length=1, max_length=4096)
    text: str | None = Field(default=None, max_length=4096, description='Exact trimmed textContent')
    attribute: str | None = Field(default=None, min_length=1, max_length=128)
    value: str | None = Field(default=None, max_length=4096)
    visible: bool | None = None

    @model_validator(mode='after')
    def validate_check(self):
        if not self.selector.strip() or self.selector.startswith('@'):
            raise ValueError('State checks require an observed CSS selector, not a transient @ref')
        if ('attribute' in self.model_fields_set) != ('value' in self.model_fields_set):
            raise ValueError('attribute and value must be supplied together')
        if 'attribute' in self.model_fields_set and self.attribute is None:
            raise ValueError('attribute must be a nonempty string')
        if self.text is None and self.attribute is None and self.visible is None:
            raise ValueError('Each state check needs text, attribute/value or visible')
        return self


class ProtectStateArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    checks: list[StateCheck] = Field(default_factory=list, max_length=20)
    timeout_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)


class CheckStateArgs(ProtectStateArgs):
    guard_id: str = Field(min_length=1, max_length=128)
    final: bool = Field(default=False, description=(
        'Observe the final outcome of a completed protected run. Requires checks that describe the '
        'observed completion (e.g. a success message). The guard invariants may disappear by design '
        'once the run ends; the document identity must still match.'))

    @model_validator(mode='after')
    def final_needs_outcome_checks(self):
        if self.final and not self.checks:
            raise ValueError('final=true requires checks that describe the observed completion state')
        return self


class ReleaseStateArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    guard_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=1000,
                        description='Observed completion or explicit abandonment; never release merely to bypass a blocked action')

    @model_validator(mode='after')
    def nonblank_reason(self):
        if not self.reason.strip():
            raise ValueError('A concrete release reason is required')
        return self


@dataclass
class StateGuard:
    guard_id: str
    session: str
    endpoint: str
    target_id: str
    tab_id: str
    document_url: str
    time_origin: float
    checks: list[dict]
    state: str = 'active'
    last_error: str | None = None
    final_observed: bool = False

    def metadata(self):
        return {'guard_id': self.guard_id, 'state': self.state, 'tab_id': self.tab_id,
                'target_id': self.target_id, 'document_url': self.document_url,
                'time_origin': self.time_origin, 'checks': self.checks,
                **({'last_error': self.last_error} if self.last_error else {})}


def _response(ok, data, error=None, *, dispatched=False):
    result = {'ok': ok, 'data': data}
    if error is not None:
        result.update(error=str(error), error_type=type(error).__name__,
                      technical_error={'code': getattr(error, 'code', 'state_guard_failed'),
                                       'scope': 'item' if getattr(error, 'code', None) == 'state_check_mismatch' else 'run',
                                       'action': 'observe', 'cause': str(error)},
                      dispatch_evidence={'state': 'may_have_dispatched' if dispatched else 'not_dispatched',
                                         'stage': 'state_guard', 'version': 1})
        if isinstance(error, StateGuardError) and error.evidence:
            result['evidence'] = error.evidence
    return json.dumps(result, ensure_ascii=False)


def _remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError('Browser state protection time budget exhausted')
    return value


@contextmanager
def _guard_lock(deadline):
    if not _LOCK.acquire(timeout=_remaining(deadline)):
        raise TimeoutError('Timed out waiting for browser state protection')
    try:
        yield
    finally:
        _LOCK.release()


def _invoke_with_budget(executor, invoke, argv, stdin, deadline):
    """Bound legacy CLI calls as well as executors with transaction deadlines."""
    remaining = _remaining(deadline)
    previous_timeout = getattr(executor, 'timeout', None)
    adjustable = (type(previous_timeout) in (int, float)
                  and math.isfinite(previous_timeout) and previous_timeout > 0)
    if adjustable:
        executor.timeout = min(previous_timeout, remaining)
    try:
        result = invoke(argv, stdin=stdin)
        _remaining(deadline)
        return result
    finally:
        if adjustable:
            executor.timeout = previous_timeout


def _browser_identity(endpoint):
    """Loopback aliases must identify the same Chrome browser socket."""
    if not isinstance(endpoint, str) or not _local_endpoint(endpoint):
        raise StateGuardError('State protection requires a local Chrome CDP endpoint')
    parsed = urlsplit(endpoint)
    try:
        port = parsed.port or (443 if parsed.scheme == 'wss' else 80)
    except ValueError as exc:
        raise StateGuardError('Invalid browser state protection endpoint') from exc
    if (not parsed.path.startswith('/devtools/browser/')
            or not parsed.path.removeprefix('/devtools/browser/')
            or parsed.query or parsed.fragment):
        raise StateGuardError('Cannot certify the browser state protection endpoint')
    return parsed.scheme, port, parsed.path


def _same_browser(first, second):
    return _browser_identity(first) == _browser_identity(second)


def _raw(executor, argv, deadline):
    _remaining(deadline)
    token = _INTERNAL.set(True)
    try:
        data = _cli_data(_invoke_with_budget(executor, executor.run, argv, None, deadline))
    finally:
        _INTERNAL.reset(token)
    _remaining(deadline)
    return data


def _context(executor, deadline):
    tabs = _raw(executor, ['tab'], deadline).get('tabs')
    if not isinstance(tabs, list):
        raise StateGuardError('Cannot identify browser tabs for state protection')
    active = [item for item in tabs if isinstance(item, dict) and item.get('active') is True]
    if len(active) != 1 or not active[0].get('targetId') or not active[0].get('tabId'):
        raise StateGuardError('Cannot identify exactly one active browser target')
    endpoint = _raw(executor, ['get', 'cdp-url'], deadline).get('cdpUrl')
    if not isinstance(endpoint, str) or not _local_endpoint(endpoint):
        raise StateGuardError('State protection requires a local Chrome CDP endpoint')
    endpoint = _browser_endpoint(endpoint, _remaining(deadline))
    _browser_identity(endpoint)
    return {'endpoint': endpoint, 'target_id': active[0]['targetId'],
            'tab_id': active[0]['tabId'], 'tabs': tabs}


def _checks(checks):
    return [check.model_dump(exclude_none=True) | ({'value': None} if check.attribute is not None and check.value is None else {})
            for check in checks]


def _observe(executor, checks, deadline):
    budget = min(getattr(executor, 'max_output', 24000) - 2048, 20000)
    if budget < 1024:
        raise StateGuardError('Browser output budget is too small for complete state inspection')
    script = _SCRIPT.replace('__STATE_GUARD_QUERY__', json.dumps({'checks': checks, 'max_result_chars': budget}, ensure_ascii=True))
    result = _raw(executor, ['eval', script], deadline).get('result')
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise StateGuardError(str(result.get('error', 'Invalid state observation')) if isinstance(result, dict)
                              else 'Invalid state observation')
    if (result.get('inspection_complete') is not True
            or not isinstance(result.get('document_url'), str)
            or not result['document_url'] or len(result['document_url']) > 16384
            or type(result.get('time_origin')) not in (int, float)
            or not math.isfinite(result['time_origin']) or result['time_origin'] <= 0
            or type(result.get('conditions_match')) is not bool
            or not isinstance(result.get('checks'), list) or len(result['checks']) != len(checks)
            or any(not isinstance(item, dict) or type(item.get('passed')) is not bool for item in result['checks'])
            or result['conditions_match'] != all(item['passed'] for item in result['checks'])):
        raise StateGuardError('Incomplete or malformed protected document observation')
    return result


def _matching(context):
    return [guard for guard in _GUARDS.values()
            if _same_browser(guard.endpoint, context['endpoint']) and guard.target_id == context['target_id']]


def _verify(executor, guard, context, deadline, checks=(), *, allow_terminal=False, final=False):
    if guard.state == 'submission_attempted' and not allow_terminal:
        raise StateGuardError('A file selection was already attempted. Observe the result; do not submit again.',
                              guard=guard, code='submission_already_attempted')
    if guard.state == 'changed':
        raise StateGuardError('Protected workflow state was lost. Do not resume or submit the old data; inspect and explicitly abandon this guard.',
                              guard=guard, code='protected_state_changed')
    if not _same_browser(guard.endpoint, context['endpoint']) or guard.target_id != context['target_id']:
        raise StateGuardError('The active tab is not the protected workflow target. Switch to its observed tab before continuing.',
                              guard=guard, code='protected_target_not_active')
    checks = list(checks)
    if final:
        # The run has ended: its starting invariants (forms, status buttons,
        # tables) may legitimately disappear, so only the caller's completion
        # checks are inspected. The document identity must still match.
        observed = _observe(executor, checks, deadline)
        if observed['document_url'] != guard.document_url or observed['time_origin'] != guard.time_origin:
            raise StateGuardError('The protected document was replaced or reloaded; its outcome cannot be '
                                  'attributed to this run.', guard=guard, code='protected_state_changed',
                                  evidence={'observed': observed})
        failed = [{'check': check, 'observed': result} for check, result in zip(checks, observed['checks'])
                  if result.get('passed') is not True]
        if failed:
            raise StateGuardError('Same protected document, but the completion checks did not match the '
                                  'observed page.', guard=guard, code='final_state_mismatch',
                                  evidence={'failed_checks': failed, 'guard_state': guard.state})
        return {**observed, 'final_observation': True}
    observed = _observe(executor, [*guard.checks, *checks], deadline)
    results = observed.get('checks') if isinstance(observed.get('checks'), list) else []
    complete = len(results) == len(guard.checks) + len(checks)
    guard_results, extra_results = results[:len(guard.checks)], results[len(guard.checks):]
    guard_ok = complete and all(isinstance(r, dict) and r.get('passed') is True for r in guard_results)
    if (observed['document_url'] != guard.document_url or observed['time_origin'] != guard.time_origin
            or not guard_ok):
        guard.state = 'changed'
        guard.last_error = 'Document identity or required application state changed'
        raise StateGuardError(guard.last_error + '; the collected data must not be submitted.', guard=guard,
                              code='protected_state_changed', evidence={'observed': observed})
    if not observed['conditions_match']:
        # Only checks supplied by this call failed. The protected document and
        # its own invariants are intact, so the guard stays active: a mistaken
        # ad-hoc expectation must not invalidate the workflow.
        failed = [{'check': check, 'observed': result} for check, result in zip(checks, extra_results)
                  if not (isinstance(result, dict) and result.get('passed') is True)]
        raise StateGuardError(
            'The protected state is intact (same document and guard invariants), but these additional checks '
            'did not match. Review each observed value; prefer short, stable checks (one selector, exact text '
            'of a single element) over whole-table text.', guard=guard, code='state_check_mismatch',
            evidence={'failed_checks': failed, 'guard_state': guard.state})
    return observed



def _after_action(executor, guard, context, deadline):
    """Re-check the protected workflow after our own action reached the page.

    The hard invariant is the document identity: same target, URL and time
    origin, i.e. no reload or replacement. If that changed, the run is lost and
    the guard is invalidated. Application-state checks (a Start button, a form,
    a status text) are different: the action that was just dispatched may change
    them by design (pressing Start removes the Start button, the last submit
    removes the form). Treating that as a lost run made correct workflows fail.
    So when the identity is intact but those checks no longer hold, they are
    retired and the guard keeps protecting the document identity; the caller is
    told, and can add its own checks to later browser_check_state calls.
    """
    if not _same_browser(guard.endpoint, context['endpoint']) or guard.target_id != context['target_id']:
        return None  # the action opened or focused another tab; next action re-verifies
    observed, intact = None, False
    if guard.checks:
        try:
            observed = _observe(executor, guard.checks, deadline)
            results = observed.get('checks') if isinstance(observed.get('checks'), list) else []
            intact = len(results) == len(guard.checks) and all(
                isinstance(r, dict) and r.get('passed') is True for r in results)
        except Exception:  # noqa: BLE001
            observed = None  # a check no longer resolves (or a dialog blocks); identity is observed below
    try:
        identity = observed if observed is not None else _observe(executor, [], deadline)
    except Exception as exc:  # noqa: BLE001 - CLI/transport errors are reported below
        if _dialog_blocking(exc):
            return {'guard_id': guard.guard_id, 'state': guard.state, 'dialog_open': True,
                    'note': 'The action opened a JavaScript dialog (alert/confirm/prompt). The page cannot '
                            'be inspected until it is resolved: use browser_dialog_accept or '
                            'browser_dialog_dismiss. The guard checks the document again on the next action.'}
        raise StateGuardError(f'{exc} The action was dispatched; do not repeat it blindly.',
                              guard=guard, code=getattr(exc, 'code', 'state_guard_failed'),
                              evidence=getattr(exc, 'evidence', None)) from exc
    if identity['document_url'] != guard.document_url or identity['time_origin'] != guard.time_origin:
        guard.state = 'changed'
        guard.last_error = 'The protected document was replaced or reloaded after the action'
        raise StateGuardError(
            guard.last_error + '; the collected data must not be submitted. The action was dispatched; '
            'do not repeat it blindly. If it completed the protected run, observe the outcome with '
            'browser_check_state(final=true) and checks for the visible completion state.',
            guard=guard, code='protected_state_changed', evidence={'observed': identity})
    if not guard.checks or intact:
        return None
    retired, guard.checks = guard.checks, []
    return {'guard_id': guard.guard_id, 'state': guard.state, 'retired_checks': retired,
            'note': 'Same protected document (no reload). The action changed the application state '
                    'that the initial checks described, as expected for a step of the run; those '
                    'checks were retired and the guard keeps protecting the document identity. '
                    'Observe the new state before the next step.'}


def _dialog_blocking(exc) -> bool:
    while exc is not None:
        if 'dialog is blocking' in str(exc).lower():
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _with_guard_note(result, note):
    try:
        reply = json.loads(result)
    except (TypeError, ValueError):
        return result
    if not isinstance(reply, dict):
        return result
    reply['state_guard'] = note
    return json.dumps(reply, ensure_ascii=False)


def _unknown_guard(executor, guard_id, message='Unknown or expired state guard'):
    """Error for a guard_id that is not registered.

    A long identifier copied by a model can be mistyped. List the guards this
    session really owns so the caller can copy the exact value from its inputs;
    the listed guard still verifies the page before anything is trusted.
    """
    owned = sorted(g.guard_id for g in _GUARDS.values() if g.session == executor.session)
    if owned:
        message += (f" ({guard_id!r} is not registered). Active guard_id(s) of this browser session: "
                    f"{owned}. If the value was mistyped, copy guard_id exactly from the task inputs.")
    else:
        message += f" ({guard_id!r} is not registered; this browser session has no active guard)."
    return StateGuardError(message)


def assert_active_state(executor, guard_id=None, timeout_seconds=30):
    """Validate an active protected workflow before a resource GET or file upload.

    A guard owned by this CLI session requires its target to be active. A guard
    on the same browser/target from another executor is also enforced.
    """
    if not _GUARDS and guard_id is None:
        return None
    deadline = time.monotonic() + timeout_seconds
    with _transaction(executor, timeout_seconds), _guard_lock(deadline):
        if guard_id is not None and guard_id not in _GUARDS:
            raise _unknown_guard(executor, guard_id, 'Unknown or expired state guard; do not fabricate or rearm it from old data')
        context = _context(executor, deadline)
        owned = [g for g in _GUARDS.values() if g.session == executor.session]
        candidates = [_GUARDS[guard_id]] if guard_id else owned or _matching(context)
        if not candidates:
            return None
        if len(candidates) != 1:
            raise StateGuardError('Multiple workflow guards exist; supply the explicit guard_id')
        guard = candidates[0]
        _verify(executor, guard, context, deadline)
        return guard.metadata()


def protect_state(executor, checks=None, timeout_seconds=30):
    try:
        args = ProtectStateArgs(checks=checks or [], timeout_seconds=timeout_seconds)
        deadline = time.monotonic() + args.timeout_seconds
        with _transaction(executor, args.timeout_seconds), _guard_lock(deadline):
            existing = next((guard for guard in _GUARDS.values() if guard.session == executor.session), None)
            if existing is not None:
                raise StateGuardError('This session already has a state guard; check it rather than replacing its baseline',
                                      guard=existing)
            context = _context(executor, deadline)
            if _matching(context):
                raise StateGuardError('This browser target is already protected by another session')
            rules = _checks(args.checks)
            observed = _observe(executor, rules, deadline)
            # A check whose selector matches zero or several elements cannot
            # describe the state; it says nothing about whether the workflow is
            # ready. It is left out (and reported) instead of refusing to arm:
            # the document identity is always protected. Checks that resolve to
            # one element but show other values still refuse, since they prove
            # the expected state is absent.
            unresolved = [index for index, result in enumerate(observed['checks']) if result.get('unresolved')]
            kept = [rule for index, rule in enumerate(rules) if index not in unresolved]
            kept_results = [result for index, result in enumerate(observed['checks']) if index not in unresolved]
            if not all(result.get('passed') is True for result in kept_results):
                raise StateGuardError('The required application state is not present; protection was not armed',
                                      evidence={'observed': observed})
            guard = StateGuard(uuid4().hex, executor.session, context['endpoint'], context['target_id'],
                               context['tab_id'], observed['document_url'], observed['time_origin'], kept)
            _GUARDS[guard.guard_id] = guard
            data = guard.metadata()
            if unresolved:
                data['dropped_checks'] = [observed['checks'][index]['actual'] for index in unresolved]
                data['warning'] = ('Protection is armed. These checks did not resolve to exactly one element '
                                   'and were left out; the guard protects the document identity and the '
                                   'remaining checks. Continue with the workflow; use a more specific '
                                   'selector in later browser_check_state calls if needed.')
            return _response(True, data)
    except Exception as exc:
        guard = getattr(exc, 'guard', None)
        return _response(False, {**(guard.metadata() if guard else {}), 'action_dispatched': False}, exc)


def check_state(executor, guard_id, checks=None, timeout_seconds=30, final=False):
    try:
        args = CheckStateArgs(guard_id=guard_id, checks=checks or [], timeout_seconds=timeout_seconds,
                              final=final)
        deadline = time.monotonic() + args.timeout_seconds
        with _transaction(executor, args.timeout_seconds), _guard_lock(deadline):
            guard = _GUARDS.get(args.guard_id)
            if guard is None and args.guard_id in _RELEASED:
                if not args.final:
                    raise StateGuardError('This guard was released after its run ended; only a final '
                                          'observation (final=true with completion checks) is possible.',
                                          guard=_RELEASED[args.guard_id], code='guard_released')
                guard = _RELEASED[args.guard_id]
            if guard is None:
                raise _unknown_guard(executor, args.guard_id)
            context = _context(executor, deadline)
            observed = _verify(executor, guard, context, deadline, _checks(args.checks),
                               allow_terminal=args.final, final=args.final)
            if args.final:
                guard.final_observed = True
            return _response(True, {**guard.metadata(), 'verified': True, 'observation': observed})
    except Exception as exc:
        guard = getattr(exc, 'guard', None)
        return _response(False, {**(guard.metadata() if guard else {}), 'verified': False,
                                 'action_dispatched': False}, exc)


def release_state(executor, guard_id, reason):
    try:
        args = ReleaseStateArgs(guard_id=guard_id, reason=reason)
        deadline = time.monotonic() + 30
        with _transaction(executor, 30), _guard_lock(deadline):
            guard = _GUARDS.get(args.guard_id)
            if guard is None and args.guard_id in _RELEASED:
                released = _RELEASED[args.guard_id]
                return _response(True, {**released.metadata(), 'released': True, 'already_released': True})
            if guard is None:
                raise _unknown_guard(executor, args.guard_id, 'Unknown or already released state guard')
            # Owner can release a lost/closed target without silently reopening it.
            if guard.session != executor.session:
                context = _context(executor, deadline)
                if not _same_browser(context['endpoint'], guard.endpoint):
                    raise StateGuardError('This guard belongs to another browser session')
            if guard.state == 'active' and not guard.final_observed:
                # Releasing a live run before its end is observed would strand
                # later tasks of the same run (unknown guard). The guard is kept,
                # but this is not an error: nothing failed, the protection simply
                # ends with the run.
                return _response(True, {**guard.metadata(), 'released': False, 'kept_active': True,
                                        'note': 'The guard was kept: its final state has not been observed. '
                                                'This is not a failure. If the run completed, observe it '
                                                'with browser_check_state(final=true) and release again; '
                                                'otherwise continue, the protection ends with the run.'})
            _GUARDS.pop(args.guard_id)
            guard.state = 'released'
            _RELEASED[args.guard_id] = guard
            return _response(True, {**guard.metadata(), 'released': True, 'reason': args.reason})
    except Exception as exc:
        return _response(False, {'released': False, 'action_dispatched': False}, exc)


def _command(argv):
    # The catalog currently prepends only --headed. Other global overrides are
    # opaque under a guard and must not hide the command being checked.
    args = list(argv)
    while args and args[0] == '--headed':
        args.pop(0)
    return args


def _readonly(args):
    if not args:
        return False
    if args[0] in _READ_ONLY:
        return True
    if args[0] == 'tab' and (len(args) == 1 or args[1] == 'list'):
        return True
    if args[0] == 'wait' and '--fn' not in args:
        return True
    if args[0] == 'find':
        position = 4 if len(args) > 1 and args[1] == 'nth' else 3
        return len(args) > position and args[position] == 'text'
    return False


def guarded_run(executor, argv, stdin, invoke):
    """Run a CLI command under the active workflow guard, without recursive hooks."""
    if _INTERNAL.get() or not _GUARDS:
        return invoke(argv, stdin=stdin)
    args = _command(argv)
    if _readonly(args):
        return invoke(argv, stdin=stdin)
    guard = None
    dispatched = False
    timeout = min(float(getattr(executor, 'timeout', 90)), 120)
    deadline = time.monotonic() + timeout

    def dispatch():
        nonlocal dispatched
        _remaining(deadline)
        dispatched = True
        return _invoke_with_budget(executor, invoke, argv, stdin, deadline)

    try:
        with _transaction(executor, timeout), _guard_lock(deadline):
            context = _context(executor, deadline)
            browser_guards = [g for g in _GUARDS.values() if _same_browser(g.endpoint, context['endpoint'])]
            matching = _matching(context)
            guard = matching[0] if matching else None
            if not args or args[0].startswith('-'):
                if browser_guards:
                    raise StateGuardError('Opaque command flags are not allowed while workflow state is protected', guard=guard)
            if args and args[0] in {'close', 'connect', 'batch'} and browser_guards:
                raise StateGuardError('This command can replace or close a protected workflow. Keep its tab open and use resource saving without navigation.', guard=guard)
            if args[:2] == ['window', 'close'] and browser_guards:
                raise StateGuardError('Cannot close a window while its workflow is protected', guard=guard)
            if args[:2] == ['tab', 'close']:
                requested = args[2] if len(args) > 2 else context['tab_id']
                targets = [tab.get('targetId') for tab in context['tabs'] if requested in
                           (tab.get('tabId'), tab.get('targetId'), tab.get('label'))]
                if browser_guards and (len(targets) != 1 or any(g.target_id in targets for g in browser_guards)):
                    raise StateGuardError('Cannot close the protected workflow tab', guard=guard)
                return dispatch()
            if guard is None:
                return dispatch()
            # Switching focus/creating a different tab does not replace the
            # protected document. Its next action will validate identity again.
            if args[0] == 'tab' or args[:2] == ['window', 'new']:
                return dispatch()
            # Resolving a JavaScript dialog never replaces the document, and while
            # the dialog is open the page cannot be inspected (evaluation is
            # blocked). Observing first would make the dialog impossible to close.
            if args[0] == 'dialog':
                return dispatch()
            if args[0] in _NAVIGATION:
                raise StateGuardError('Navigation would discard protected workflow state. Save observed file URLs with browser_save_resource without opening them; do not reload or go back.',
                                      guard=guard, code='protected_navigation_blocked')
            _verify(executor, guard, context, deadline)
            _remaining(deadline)
            previous_state = guard.state
            if args[0] == 'upload':
                # A failed CLI reply may still have selected/submitted the file.
                guard.state = 'submission_attempted'
            result = dispatch()
            if args[0] == 'upload' and reported_not_dispatched(result):
                # Refused before reaching the page (e.g. foreground preflight):
                # no selection happened, so the workflow may retry it.
                guard.state = previous_state
            if args[0] != 'upload':
                note = _after_action(executor, guard, _context(executor, deadline), deadline)
                if note is not None:
                    result = _with_guard_note(result, note)
            return result
    except Exception as exc:
        error_guard = getattr(exc, 'guard', None) or guard
        return _response(False, {**(error_guard.metadata() if error_guard else {}),
                                 'action_dispatched': dispatched}, exc, dispatched=dispatched)


def make_state_tools(executor):
    return [
        StructuredTool.from_function(func=lambda **kwargs: protect_state(executor, **kwargs),
            name='browser_protect_state', args_schema=ProtectStateArgs,
            description='Protect the current main-document workflow immediately after its active state is verified. Saves target/document identity and stable CSS checks. Blocks navigation/reload/closing and checks other actions. Use stable conditions across pagination, not visible row IDs that change between pages. Returns guard_id for later tasks. Does not survive process restart; refuses ambiguous frames.'),
        StructuredTool.from_function(func=lambda **kwargs: check_state(executor, **kwargs),
            name='browser_check_state', args_schema=CheckStateArgs,
            description='Verify the protected workflow is still the same active document and required application state. Optional additional CSS checks can confirm collected IDs on the final page before upload. A changed state invalidates the guard; never silently replace its baseline or submit old data. After the run ends (last submission or upload observed), use final=true with checks for the observed completion state: the original invariants may disappear by design.'),
        StructuredTool.from_function(func=lambda **kwargs: release_state(executor, **kwargs),
            name='browser_release_state', args_schema=ReleaseStateArgs,
            description='Explicitly release workflow protection after observing completion or abandoning the run. Requires a concrete reason. Does not restore state, navigate, delete files or authorize reusing old data. Never release merely to bypass a blocked navigation or repeat an uncertain submission.'),
    ]
