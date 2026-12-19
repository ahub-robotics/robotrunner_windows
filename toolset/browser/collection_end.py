"""Read-only, bounded evidence for completing an artifact-backed URL collection."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import time
from typing import Annotated

from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toolset.browser.collections import CollectionError, collection_progress
from toolset.browser.links import GetLinksArgs, LinkError, _SCRIPT as _LINK_SCRIPT, _decode, _validate_result


_SCRIPT = Path(__file__).with_name('collection_end_inspection.js').read_text()
_ARTIFACT_KEY = '__rpa_collection_end__'
_TOOL = 'browser_check_collection_end'
_SNAPSHOT = re.compile(r'links-v1-[0-9a-f]{16}\Z')
_CRITERIA = ('continuation_selector', 'continuation_text', 'end_selector', 'loading_selector', 'scroll_container_selector')
_BOTTOM_CYCLES_REQUIRED = 2
_BOTTOM_SETTLE_MS = 2000
_READ_ONLY = {'browser_read', 'browser_snapshot', 'browser_screenshot', 'browser_inspect_control',
              'browser_tab_list', 'browser_get_links', _TOOL, 'browser_wait_ms', 'browser_wait_load',
              'browser_wait_visible', 'browser_wait_hidden', 'browser_wait_url'}


class CheckCollectionEndArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    collection_id: Annotated[str, Field(strict=True, pattern=r'^links-[0-9a-f]{32}$')]
    continuation_selector: Annotated[str | None, Field(strict=True, min_length=1, max_length=8192)] = None
    continuation_text: Annotated[str | None, Field(strict=True, min_length=1, max_length=250)] = None
    end_selector: Annotated[str | None, Field(strict=True, min_length=1, max_length=8192)] = None
    loading_selector: Annotated[str | None, Field(strict=True, min_length=1, max_length=8192)] = None
    scroll_container_selector: Annotated[str | None, Field(strict=True, min_length=1, max_length=8192)] = None
    settle_ms: Annotated[int, Field(strict=True, ge=500, le=3000)] = _BOTTOM_SETTLE_MS
    timeout_seconds: Annotated[float, Field(strict=True, gt=0, le=30, allow_inf_nan=False)] = 10

    @model_validator(mode='before')
    @classmethod
    def injected_runtime(cls, value):
        if isinstance(value, dict) and isinstance(value.get('runtime'), ToolRuntime):
            return {key: item for key, item in value.items() if key != 'runtime'}
        return value

    @field_validator(*_CRITERIA)
    @classmethod
    def observed_targets(cls, value):
        if value is not None:
            value = value.strip()
            if not value or value.startswith('@'):
                raise ValueError('Usa un selector CSS o texto observado, no una referencia temporal @e.')
        return value

    @model_validator(mode='after')
    def compatible_criteria(self):
        if self.continuation_selector and self.continuation_text:
            raise ValueError('Usa continuation_selector o continuation_text, no ambos.')
        if self.timeout_seconds * 1000 <= self.settle_ms:
            raise ValueError('El timeout debe dejar tiempo para las dos observaciones y la espera.')
        return self


def _payload(content):
    if isinstance(content, list):
        content = '\n'.join(part.get('text', '') for part in content if isinstance(part, dict)
                            and part.get('type') in {'text', 'output_text'})
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return None
    if not isinstance(content, dict) or content.get('truncated') is True or content.get('output_complete') is False:
        return None
    if isinstance(content.get('_rpa_output'), dict) and content['_rpa_output'].get('complete') is False:
        return None
    if 'stdout' in content:
        return _payload(content['stdout']) if content.get('ok') is True and content.get('exit_code', 0) == 0 else None
    return content


def _success(message):
    value = _payload(message.content)
    return (message.status == 'success' and isinstance(value, dict) and not value.get('error')
            and value.get('ok') is not False and value.get('success') is not False
            and (value.get('ok') is True or value.get('success') is True))


def _validate_observation(value):
    def valid_number(number):
        return type(number) in (int, float) and math.isfinite(number)

    def count_fields(data, fields):
        return isinstance(data, dict) and all(type(data.get(field)) is int and data[field] >= 0 for field in fields)

    if not isinstance(value, dict) or value.get('inspection_complete') is not True:
        raise LinkError('ToolProtocolError', 'Falta una observación completa del final del listado.')
    if any(not isinstance(value.get(key), str) or not value[key] for key in ('page_url', 'base_uri')):
        raise LinkError('ToolProtocolError', 'Falta el contexto del documento observado.')
    viewport = value.get('viewport')
    scroll, loading, continuation, marker = (value.get(key) for key in ('scroll', 'loading', 'continuation', 'end_marker'))
    if (not valid_number(value.get('document_time_origin')) or not isinstance(scroll, dict)
            or not isinstance(viewport, dict) or any(not valid_number(viewport.get(key)) or viewport[key] <= 0 for key in ('width', 'height'))
            or any(type(scroll.get(key)) is not bool for key in ('ambiguous', 'document', 'at_bottom', 'visible'))
            or any(not valid_number(scroll.get(key)) or scroll[key] < 0 for key in ('scroll_top', 'client_height', 'scroll_height'))
            or scroll.get('selector') is not None and not isinstance(scroll['selector'], str)
            or not isinstance(scroll.get('candidates'), list) or len(scroll['candidates']) > 5
            or not isinstance(loading, dict) or type(loading.get('active')) is not bool
            or not count_fields(loading, ('count',)) or loading['active'] != (loading['count'] > 0)
            or not count_fields(continuation, ('matched_count', 'visible_count', 'enabled_count', 'disabled_count', 'disabled_in_viewport_count'))
            or type(continuation.get('configured')) is not bool
            or continuation['enabled_count'] + continuation['disabled_count'] != continuation['visible_count']
            or not continuation['matched_count'] >= continuation['visible_count'] >= continuation['disabled_in_viewport_count']
            or continuation['disabled_in_viewport_count'] > continuation['disabled_count']
            or not count_fields(marker, ('matched_count', 'invalid_count', 'visible_count'))
            or type(marker.get('configured')) is not bool
            or marker['invalid_count'] + marker['visible_count'] > marker['matched_count']
            or marker.get('text') is not None and not isinstance(marker['text'], str)):
        raise LinkError('ToolProtocolError', 'Los metadatos de scroll, carga o continuación son inválidos.')
    if not scroll['ambiguous'] and scroll['at_bottom'] != (
            scroll['client_height'] > 0 and scroll['scroll_top'] + scroll['client_height'] >= scroll['scroll_height'] - 2):
        raise LinkError('ToolProtocolError', 'La posición final no coincide con la geometría observada.')
    if (not scroll['ambiguous'] and not scroll['document'] and not scroll['selector']
            or any(not isinstance(candidate, dict)
                   or not isinstance(candidate.get('tag'), str) or not candidate['tag']
                   or not isinstance(candidate.get('selector'), str) or not candidate['selector']
                   or candidate.get('id') is not None and not isinstance(candidate['id'], str)
                   or type(candidate.get('in_shadow_root')) is not bool
                   for candidate in scroll['candidates'])):
        raise LinkError('ToolProtocolError', 'La identidad del contenedor de scroll es inválida.')
    return value


def _validate_criteria_observation(value, criteria):
    if (value['continuation']['configured'] != bool(criteria['continuation_selector'] or criteria['continuation_text'])
            or value['end_marker']['configured'] != bool(criteria['end_selector'])):
        raise LinkError('ToolProtocolError', 'La observación no corresponde a los criterios de continuación solicitados.')
    return value


def _artifacts(messages, collection_id):
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage) or message.name != _TOOL or message.status != 'success':
            continue
        artifact = message.artifact
        if not isinstance(artifact, dict) or artifact.get('collection_id') != collection_id:
            continue
        if type(artifact.get(_ARTIFACT_KEY)) is not int or artifact[_ARTIFACT_KEY] != 1:
            continue
        try:
            if not isinstance(artifact.get('snapshot_id'), str) or not _SNAPSHOT.fullmatch(artifact['snapshot_id']):
                continue
            _validate_observation(artifact['before'])
            _validate_observation(artifact['after'])
            if not isinstance(artifact.get('criteria'), dict) or set(artifact['criteria']) != set(_CRITERIA):
                continue
            CheckCollectionEndArgs.model_validate({'collection_id': collection_id, **artifact['criteria'],
                                                   'settle_ms': artifact['settle_ms']})
            _validate_criteria_observation(artifact['before'], artifact['criteria'])
            _validate_criteria_observation(artifact['after'], artifact['criteria'])
            if (type(artifact.get('stable')) is not bool or type(artifact.get('ready_to_finalize')) is not bool
                    or not _success(message) or artifact['stable'] and artifact['before'] != artifact['after']):
                continue
        except (KeyError, TypeError, ValueError, LinkError):
            continue
        yield index, artifact


def _tool_calls(messages):
    return {call['id']: call for message in messages if isinstance(message, AIMessage)
            for call in message.tool_calls if isinstance(call, dict) and isinstance(call.get('id'), str)}


def _end_eligible(before, after, stable, progress):
    if not stable or not progress['snapshot_complete'] or not progress['collection_complete']:
        return False
    if any(observation['scroll']['ambiguous'] or observation['page_url'] != progress['page_url']
           or observation['base_uri'] != progress['base_uri'] for observation in (before, after)):
        return False
    if before['loading']['active'] or after['loading']['active']:
        return False
    if before['continuation']['enabled_count'] or after['continuation']['enabled_count']:
        return False
    return True


def _bottom_eligible(before, after, stable, progress):
    return (_end_eligible(before, after, stable, progress)
            and progress['total_unique'] > 0 and progress['collected_count'] > 0
            and all(observed['scroll']['visible'] and observed['scroll']['at_bottom']
                    for observed in (before, after)))


def _downward_advance(message, calls, scroll):
    call = calls.get(message.tool_call_id, {})
    if message.name != 'browser_scroll' or call.get('name') != 'browser_scroll' or not _success(message):
        return False
    args = call.get('args') or {}
    pixels = args.get('pixels', 500)
    data = _payload(message.content).get('data', {})
    return (isinstance(data, dict) and data.get('scrolled') is True
            and args.get('direction') == 'down' and type(pixels) in (int, float)
            and math.isfinite(pixels) and pixels > 0
            and (not args.get('selector') if scroll['document'] else args.get('selector') == scroll['selector']))


def _stable_bottom_cycles(before, after, stable, progress, criteria, messages, settle_ms):
    """Replay tool observations; a model claim or repeated read cannot add a cycle."""
    artifacts = dict(_artifacts(messages, progress['collection_id']))
    calls = _tool_calls(messages)
    baseline = None
    cycles = 0
    advanced = False

    def reset():
        nonlocal baseline, cycles, advanced
        baseline, cycles, advanced = None, 0, False

    def observe(first, last, is_stable, observed_progress, wait):
        nonlocal baseline, cycles, advanced
        if (observed_progress['snapshot_id'] != progress['snapshot_id']
                or last != after or not _bottom_eligible(first, last, is_stable, observed_progress)):
            reset()
            return
        if wait < _BOTTOM_SETTLE_MS:
            return  # A short read neither establishes a baseline nor consumes a pending advance.
        if baseline is None:
            baseline = last
        elif advanced:
            cycles = min(cycles + 1, _BOTTOM_CYCLES_REQUIRED)
        advanced = False

    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage):
            continue
        name = message.name or calls.get(message.tool_call_id, {}).get('name', '')
        if name == _TOOL:
            artifact = artifacts.get(index)
            if artifact is None or artifact['criteria'] != criteria:
                reset()
                continue
            try:
                previous = collection_progress(messages[:index], progress['collection_id'])
                if artifact['snapshot_id'] != previous['snapshot_id']:
                    reset()
                    continue
                observe(artifact['before'], artifact['after'], artifact['stable'], previous, artifact['settle_ms'])
            except (CollectionError, KeyError, TypeError, ValueError, LinkError):
                reset()
        elif name.startswith('browser_'):
            if not _success(message):
                reset()
            elif baseline is not None and _downward_advance(message, calls, baseline['scroll']):
                advanced = True
            elif _mutating(message, calls):
                reset()
            elif any(url != after['page_url'] for url in _observed_page_urls(message, calls)):
                reset()
            elif name == 'browser_get_links':
                value = _payload(message.content)
                data = value.get('data') if value else None
                if not isinstance(data, dict) or data.get('snapshot_id') != progress['snapshot_id']:
                    reset()
    observe(before, after, stable, progress, settle_ms)
    return cycles


def _end_reason(before, after, stable, progress, bottom_cycles=0):
    if not _end_eligible(before, after, stable, progress):
        return None
    if before['end_marker']['visible_count'] == after['end_marker']['visible_count'] == 1:
        if before['end_marker']['text'] == after['end_marker']['text']:
            return 'explicit_end_marker'
    if all(observation['continuation']['matched_count'] == 1
           and observation['continuation']['disabled_in_viewport_count'] == 1 for observation in (before, after)):
        return 'disabled_continuation'
    if bottom_cycles >= _BOTTOM_CYCLES_REQUIRED and _bottom_eligible(before, after, stable, progress):
        return 'stable_bottom_after_observed_advances'
    return None


def _mutating(message, calls):
    name = message.name or calls.get(message.tool_call_id, {}).get('name', '')
    if name in _READ_ONLY or name.startswith(('browser_get_', 'browser_is_')):
        return False
    if name.startswith('browser_find_'):
        return (calls.get(message.tool_call_id, {}).get('args') or {}).get('action') not in {'text', 'count'}
    return name.startswith('browser_')


def _observed_page_urls(message, calls):
    """Read current-page context only; an explicit browser_read URL is a fetch."""
    if not _success(message):
        return []
    call = calls.get(message.tool_call_id, {})
    name = message.name or call.get('name', '')
    args = call.get('args') or {}
    if name == 'browser_read' and args.get('url'):
        return []
    value = _payload(message.content)
    data = value.get('data', {}) if isinstance(value, dict) else {}
    if not isinstance(data, dict):
        return []
    values = []
    if name == 'browser_get_url':
        values.append(data.get('url'))
    elif name == 'browser_read':
        values.extend(data.get(key) for key in ('url', 'finalUrl', 'page_url'))
    elif name == 'browser_snapshot':
        values.extend(data.get(key) for key in ('origin', 'url', 'page_url'))
        snapshot = data.get('snapshot')
        if isinstance(snapshot, dict):
            values.extend(snapshot.get(key) for key in ('origin', 'url', 'page_url'))
    if name in {'browser_snapshot', 'browser_read', 'browser_inspect_control'}:
        context = data.get('context')
        if isinstance(context, dict):
            values.append(context.get('document_url'))
    return [url for url in values if isinstance(url, str) and url.startswith(('http://', 'https://'))]


def has_verified_collection_end(messages, collection_id, snapshot_id):
    """Check an optional current tool certificate without trusting model claims."""
    if not isinstance(messages, (list, tuple)):
        return False
    candidates = list(_artifacts(messages, collection_id))
    if not candidates:
        return False
    index, artifact = candidates[-1]
    if not artifact['ready_to_finalize'] or artifact['snapshot_id'] != snapshot_id:
        return False
    calls = _tool_calls(messages)
    for message in messages[index + 1:]:
        if not isinstance(message, ToolMessage):
            continue
        name = message.name or calls.get(message.tool_call_id, {}).get('name', '')
        if name == _TOOL:
            return False  # A later failed or incompatible check supersedes old evidence.
        if _mutating(message, calls):
            return False
        if any(url != artifact['after']['page_url'] for url in _observed_page_urls(message, calls)):
            return False
        if name == 'browser_get_links':
            value = _payload(message.content)
            if not value or value.get('ok') is not True or value.get('data', {}).get('snapshot_id') != snapshot_id:
                return False
    try:
        progress = collection_progress(messages[:index], collection_id)
        cycles = _stable_bottom_cycles(artifact['before'], artifact['after'], artifact['stable'], progress,
            artifact['criteria'], messages[:index], artifact['settle_ms'])
        return bool(progress['snapshot_id'] == snapshot_id and _end_reason(
            artifact['before'], artifact['after'], artifact['stable'], progress,
            cycles if artifact['settle_ms'] >= _BOTTOM_SETTLE_MS else 0))
    except (CollectionError, KeyError, TypeError, ValueError, LinkError):
        return False


def make_collection_end_tools(executor):
    def check_collection_end(collection_id, continuation_selector=None, continuation_text=None, end_selector=None,
                             loading_selector=None, scroll_container_selector=None, settle_ms=_BOTTOM_SETTLE_MS,
                             timeout_seconds=10, runtime: ToolRuntime = None):
        args = CheckCollectionEndArgs(collection_id=collection_id, continuation_selector=continuation_selector,
            continuation_text=continuation_text, end_selector=end_selector, loading_selector=loading_selector,
            scroll_container_selector=scroll_container_selector, settle_ms=settle_ms, timeout_seconds=timeout_seconds)
        state = runtime.state if runtime is not None else {}
        messages = state.get('messages', []) if isinstance(state, Mapping) else getattr(state, 'messages', [])
        artifact = None
        try:
            progress = collection_progress(messages, args.collection_id)
            criteria = {key: getattr(args, key) for key in _CRITERIA}
            budget = min(int(getattr(executor, 'max_output', 24000)) - 2048, 20000)
            if budget < 512:
                raise LinkError('OutputBudgetExceeded', 'La comprobación necesita espacio para metadatos completos.')
            started = time.monotonic()
            deadline = started + args.timeout_seconds

            def read():
                if time.monotonic() >= deadline:
                    raise TimeoutError('Se agotó el plazo para comprobar el final del listado.')
                link_args = GetLinksArgs(selector=progress['selector'], limit=1)
                query = {**link_args.model_dump(exclude={'timeout_seconds', 'collection_id'}), 'max_result_chars': budget}
                links = _validate_result(_decode(executor.run(['eval', _LINK_SCRIPT.replace('__LINK_QUERY__', json.dumps(query))])), link_args)
                inspection_query = {'selector': progress['selector'], **criteria}
                observed = _validate_criteria_observation(_validate_observation(_decode(executor.run(
                    ['eval', _SCRIPT.replace('__END_QUERY__', json.dumps(inspection_query))]))), criteria)
                closing = _validate_result(_decode(executor.run(['eval', _LINK_SCRIPT.replace('__LINK_QUERY__', json.dumps(query))])), link_args)
                if time.monotonic() >= deadline:
                    raise TimeoutError('Se agotó el plazo para comprobar el final del listado.')
                if links['page_url'] != observed['page_url'] or links['base_uri'] != observed['base_uri']:
                    raise LinkError('DocumentChanged', 'El documento cambió durante una observación del listado.')
                if links['snapshot_id'] != closing['snapshot_id']:
                    raise LinkError('SnapshotChanged', 'El listado cambió durante la lectura de su estado final; vuelve a recoger desde offset=0.',
                        {'collection_id': args.collection_id, 'snapshot_id': closing['snapshot_id'], 'total_unique': closing['total_unique']})
                return links, observed

            with executor.transaction(timeout_seconds=args.timeout_seconds):
                first, before = read()
                if time.monotonic() + args.settle_ms / 1000 >= deadline:
                    raise TimeoutError('No queda tiempo para una segunda observación estable.')
                time.sleep(args.settle_ms / 1000)
                last, after = read()
            stable = (first['snapshot_id'] == last['snapshot_id'] == progress['snapshot_id']
                and first['page_url'] == last['page_url'] == progress['page_url']
                and first['base_uri'] == last['base_uri'] == progress['base_uri']
                and first['total_unique'] == last['total_unique'] == progress['total_unique']
                and before == after)
            cycles = _stable_bottom_cycles(before, after, stable, progress, criteria, messages, args.settle_ms)
            reason = _end_reason(before, after, stable, progress,
                                 cycles if args.settle_ms >= _BOTTOM_SETTLE_MS else 0)
            evidence = {
                'explicit_end_marker': 'Marcador explícito de fin visible y estable, sin carga ni continuación habilitada.',
                'disabled_continuation': 'Control de continuación visible y deshabilitado en ambas observaciones estables.',
                'stable_bottom_after_observed_advances': 'El listado permaneció estable al fondo tras dos ciclos adicionales de avance y comprobación, sin nuevas URLs, carga ni continuación disponible.',
            }.get(reason, 'Comprobación inconclusa: todavía no acredita el final del listado; no implica que queden resultados.')
            if not reason and after['continuation']['enabled_count']:
                evidence = 'Hay continuación habilitada en la página observada; el recorrido todavía no ha terminado.'
            if last['snapshot_id'] != progress['snapshot_id'] or not stable:
                recovery = 'El listado o su contexto cambió: vuelve a browser_get_links desde offset=0 y conserva collection_id.'
            elif not progress['snapshot_complete'] or not progress['collection_complete']:
                recovery = 'Completa los lotes pendientes indicados por next_unread_offset antes de finalizar.'
            elif after['loading']['active']:
                recovery = 'Espera a que termine la carga observada y vuelve a comprobar el listado.'
            elif after['continuation']['enabled_count']:
                recovery = 'Hay continuación habilitada: avanza con el control observado y recoge las nuevas URLs.'
            elif after['scroll']['ambiguous']:
                recovery = 'Identifica un único contenedor de resultados con scroll_container_selector observado.'
            elif not after['scroll']['at_bottom']:
                recovery = 'Desplaza hacia abajo el contenedor indicado por scroll.selector y recoge posibles URLs nuevas.'
            elif not progress['total_unique']:
                recovery = 'Confirma el estado de cero resultados mediante un marcador explícito observado; el fondo vacío no demuestra que el selector sea correcto.'
            elif args.settle_ms < _BOTTOM_SETTLE_MS:
                recovery = 'Vuelve a comprobar con settle_ms >= 2000 para establecer o confirmar la estabilidad al fondo.'
            elif _bottom_eligible(before, after, stable, progress):
                remaining = _BOTTOM_CYCLES_REQUIRED - cycles
                pending = 'Falta 1 ciclo adicional' if remaining == 1 else f'Faltan {remaining} ciclos adicionales'
                recovery = (f'{pending} de avance y comprobación al fondo. '
                    'En cada ciclo usa browser_scroll hacia abajo con píxeles positivos '
                    'en scroll.selector (sin selector si scroll.document=true), y después '
                    'browser_check_collection_end con settle_ms >= 2000. Si aparecen nuevas URLs, recógelas antes de continuar.')
            else:
                recovery = 'Comprueba un marcador de fin o la continuación observada; una ausencia aislada o el footer no prueban agotamiento.'
            summary = {'collection_id': args.collection_id, 'snapshot_id': last['snapshot_id'],
                'collected_count': progress['collected_count'], 'snapshot_complete': progress['snapshot_complete'],
                'site_exhausted': True if reason else False if after['continuation']['enabled_count'] else None,
                'ready_to_finalize': bool(reason), 'stable': stable,
                'stable_bottom_cycles_completed': cycles, 'stable_bottom_cycles_required': _BOTTOM_CYCLES_REQUIRED,
                'evidence': evidence, 'recovery_action': None if reason else recovery,
                'scroll': after['scroll'], 'loading': after['loading'],
                'continuation': after['continuation'], 'end_marker': after['end_marker']}
            artifact = {_ARTIFACT_KEY: 1, 'collection_id': args.collection_id, 'snapshot_id': last['snapshot_id'],
                'criteria': criteria, 'before': deepcopy(before), 'after': deepcopy(after),
                'settle_ms': args.settle_ms, 'elapsed_ms': round((time.monotonic() - started) * 1000),
                'observed_at': datetime.now(timezone.utc).isoformat(),
                'stable': stable, 'ready_to_finalize': bool(reason), 'reason': reason,
                'stable_bottom_cycles_completed': cycles, 'stable_bottom_cycles_required': _BOTTOM_CYCLES_REQUIRED}
            result = {'ok': True, 'data': summary}
        except (LinkError, CollectionError) as exc:
            result = {'ok': False, 'error_type': exc.kind, 'error': str(exc), 'data': getattr(exc, 'data', {})}
        except TimeoutError as exc:
            result = {'ok': False, 'error_type': 'CollectionEndTimeout', 'error': str(exc), 'data': {}}
        return json.dumps(result, ensure_ascii=False, allow_nan=False), artifact

    return [StructuredTool.from_function(check_collection_end, name=_TOOL, args_schema=CheckCollectionEndArgs,
        infer_schema=False, response_format='content_and_artifact', description=(
            'Optional, read-only aid for checking the end of an existing URL collection. '
            'Uses Vercel to compare two settled DOM observations without navigating, scrolling or returning URLs. '
            'Supply observed continuation CSS or exact button/link text, optional explicit end marker/loading selector '
            'and the actual scroll container. A footer, missing button or duplicate batch alone never proves completion. '
            'Without an explicit end marker or disabled continuation, establish a stable bottom baseline, '
            'then perform two additional cycles of browser_scroll down on the reported container followed by '
            'this check with settle_ms>=2000 (default). No prior observation of a continuation is required. '
            'Repeated checks without a successful downward scroll do not add cycles; changed data or context, '
            'loading, failures or incompatible interactions restart them. '
            'site_exhausted is true for verified completion, false for an available continuation, null when inconclusive. '
            'ready_to_finalize=true provides end evidence for the observed state. An inconclusive check can be '
            'supplemented by ordinary page observations; this tool is not required for returning a fully covered '
            'collection with observed end evidence. Respect the collection recovery budget.'
        ))]
