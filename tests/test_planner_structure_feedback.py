"""Structural hints for observed planner errors, with no automatic plan repair."""
from copy import deepcopy
import json

from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.messages import AIMessage
import pytest
from pydantic import ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from services.planner_validation import (
    PlanningValidationSession, PlannerValidationError, _structural_feedback,
)


def scalar(kind='string'):
    return {'type': kind, 'properties': [], 'items': None, 'nullable': False}


def object_schema(**fields):
    return {'type': 'object', 'properties': [{'name': name, 'schema': value} for name, value in fields.items()],
            'items': None, 'nullable': False}


def simple(name, agent='system', schema=None, inputs=None):
    return {'kind': 'simple', 'id': name, 'title': name, 'instructions': 'Observe and preserve workflow data',
            'expected_results': 'Verified output', 'agent': agent, 'inputs': inputs or [],
            'output_type': 'object', 'output_schema': schema or object_schema(value=scalar())}


@pytest.fixture
def plan_type():
    registry = AgentRegistry()
    for agent in ('system', 'browser', 'document'):
        registry.register(agent, FunctionAgent(lambda *_: {}), agent)
    return build_plan_model(registry, require_output_schema=True)


@pytest.fixture
def draft():
    return {'objective': 'Protect workflow, verify CSV and upload once', 'responsibilities': [], 'blockers': [],
            'tasks': [simple('protect', 'browser', object_schema(guard_id=scalar())),
                      simple('validate', 'system', object_schema(sha256=scalar(), validated_path=scalar())),
                      simple('upload', 'browser', object_schema(submitted=scalar('boolean')), [
                          {'name': 'guard_id', 'source': {'source': 'task', 'key': 'protect', 'path': '/guard_id'}},
                          {'name': 'expected_sha256', 'source': {'source': 'task', 'key': 'validate', 'path': '/sha256'}}])]} 


def error_for(plan_type, draft):
    with pytest.raises(ValidationError) as caught:
        plan_type.model_validate(draft)
    return StructuredOutputValidationError(tool_name=plan_type.__name__, source=caught.value,
        ai_message=AIMessage(content='', tool_calls=[{'name': plan_type.__name__, 'args': draft,
                                                    'id': 'observed-plan', 'type': 'tool_call'}]))


def test_root_extra_fields_and_missing_blockers_receive_concrete_structure_hint(plan_type, draft, tmp_path):
    draft.pop('blockers')
    draft['result'] = {'source': 'task', 'key': 'upload', 'path': ''}
    draft['value'] = True
    original = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl')
    feedback = session.handle_error(error_for(plan_type, draft))
    assert 'objective, tasks, responsibilities y blockers' in feedback
    assert 'lista (vacía si no hay un bloqueo real)' in feedback
    assert 'nunca en Plan ni LoopTask' in feedback
    assert feedback.index('La raíz de Plan') < feedback.index('- /blockers:')
    assert 'guard_id' in feedback and 'hashes esperados' in feedback
    assert draft == original
    logged = json.loads(session.diagnostics_path.read_text())
    assert logged['proposals'][0]['args'] == original
    assert logged['status'] == 'validation_error'
    with pytest.raises(ValidationError): plan_type.model_validate(draft)


def test_agent_move_hint_only_when_nested_owner_is_unambiguous(plan_type, draft, tmp_path):
    task = draft['tasks'][0]
    task['output_schema']['agent'] = task.pop('agent')
    original = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl')
    feedback = session.handle_error(error_for(plan_type, draft))
    assert 'En /tasks/0, mueve agent="browser" fuera de output_schema' in feedback
    assert 'campos hermanos' in feedback
    assert draft == original
    assert draft['tasks'][2]['inputs'][0]['source']['path'] == '/guard_id'
    assert draft['tasks'][2]['inputs'][1]['source']['path'] == '/sha256'
    with pytest.raises(ValidationError): plan_type.model_validate(draft)


def test_conflicting_existing_agent_does_not_receive_move_hint(plan_type, draft, tmp_path):
    draft['tasks'][0]['output_schema']['agent'] = 'document'
    feedback = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl').handle_error(error_for(plan_type, draft))
    assert 'mueve agent=' not in feedback


@pytest.mark.parametrize('schema', [
    {'type': 'string', 'properties': [{'name': 'site_response', 'schema': scalar()}], 'items': None},
    {'type': 'number', 'properties': [], 'items': scalar()},
])
def test_scalar_hint_preserves_real_object_or_array_data_for_model_review(plan_type, draft, tmp_path, schema):
    draft['tasks'][2]['output_schema']['properties'][0]['schema'] = schema
    original = deepcopy(draft)
    feedback = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl').handle_error(error_for(plan_type, draft))
    assert 'properties=[] e items=null' in feedback
    assert 'corrige type a object o array' in feedback
    assert 'no borres campos necesarios' in feedback
    assert draft == original
    with pytest.raises(ValidationError): plan_type.model_validate(draft)


def test_result_hint_is_specific_to_loop_not_allowed_conditional_branch():
    loop = {'kind': 'loop', 'id': 'invoices', 'result': {'source': 'task', 'key': 'download', 'path': ''}}
    case = {'value': True, 'tasks': [], 'result': {'source': 'task', 'key': 'upload', 'path': ''}}
    draft = {'tasks': [loop, {'kind': 'conditional', 'cases': [case]}]}
    original = deepcopy(draft)
    errors = [{'loc': ['tasks', 0, 'LoopTask', 'result'], 'type': 'extra_forbidden', 'msg': 'Extra inputs are not permitted'}]
    feedback = '\n'.join(_structural_feedback(errors, draft))
    assert 'En /tasks/0, result no pertenece a LoopTask' in feedback
    assert 'ámbito de sus referencias' in feedback
    assert draft == original
    assert _structural_feedback([], draft) == []


def test_real_terminal_diagnostic_location_is_read_without_union_path_confusion():
    # Exact location and scalar symptom captured by the real planner-only run.
    location = ['tasks', 10, 'function-after[validate_branches(), function-after[validate_branches(), ConditionalTask]]',
                'cases', 0, 'tasks', 1, 'function-after[validate_branches(), ConditionalTask]',
                'cases', 1, 'tasks', 2, 'function-after[validate_output_contract(), SimpleTask]',
                'output_schema', 'properties', 3, 'schema']
    schema = {'type': 'string', 'properties': [{'name': 'detail', 'schema': scalar()}], 'items': None}
    task = simple('report', schema=object_schema(a=scalar(), b=scalar(), c=scalar(), details=schema))
    nested = {'kind': 'conditional', 'cases': [{}, {'value': False, 'tasks': [{}, {}, task]}]}
    draft = {'tasks': [{}] * 10 + [{'kind': 'conditional', 'cases': [{'value': True, 'tasks': [{}, nested]}]}],
             'result': None, 'value': None}
    errors = [{'loc': location, 'type': 'value_error', 'msg': 'Value error, Un esquema escalar no admite properties ni items.'},
              {'loc': ['blockers'], 'type': 'missing', 'msg': 'Field required'},
              {'loc': ['result'], 'type': 'extra_forbidden', 'msg': 'Extra inputs are not permitted'},
              {'loc': ['value'], 'type': 'extra_forbidden', 'msg': 'Extra inputs are not permitted'}]
    original = deepcopy(draft)
    feedback = '\n'.join(_structural_feedback(errors, draft))
    assert '/tasks/10/cases/0/tasks/1/cases/1/tasks/2/output_schema/properties/3/schema' in feedback
    assert 'properties=[] e items=null' in feedback
    assert 'La raíz de Plan' in feedback
    assert draft == original


def test_feedback_does_not_relax_validation_or_change_correction_budget(plan_type, draft, tmp_path):
    draft.pop('blockers')
    original = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl', max_validation_retries=2)
    error = error_for(plan_type, draft)
    session.handle_error(error)
    session.handle_error(error)
    with pytest.raises(PlannerValidationError, match='3 propuestas rechazadas'):
        session.handle_error(error)
    assert session.validation_errors == 3
    records = [json.loads(line) for line in session.diagnostics_path.read_text().splitlines()]
    assert [record['terminal'] for record in records] == [False, False, True]
    assert all(record['proposals'][0]['args'] == original for record in records)
    with pytest.raises(ValidationError): plan_type.model_validate(draft)


def test_repair_feedback_locates_duplicate_tasks_even_when_schema_error_masks_them(plan_type, draft, tmp_path):
    draft['tasks'].append(deepcopy(draft['tasks'][0]))
    draft['tasks'][0]['output_schema'][','] = None
    original = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl', enable_repairs=True)
    feedback = session.handle_error(error_for(plan_type, draft))
    identifier = draft['tasks'][0]['id']
    assert f'ID duplicado "{identifier}": /tasks/0, /tasks/3.' in feedback
    assert 'índices desde cero' in feedback
    assert 'PlanPatch' in feedback and 'base_sha256' in feedback
    assert 'Devuelve el Plan completo corregido' not in feedback
    assert draft == original
    with pytest.raises(ValidationError): plan_type.model_validate(draft)


def test_repair_feedback_includes_all_eight_hidden_scope_errors(plan_type, draft, tmp_path):
    tasks = []
    for index in range(8):
        task = deepcopy(draft['tasks'][0])
        task['id'] = f'early_{index}'
        task['inputs'] = [{'name': 'future_data', 'source': {'source': 'task', 'key': 'future', 'path': ''}}]
        tasks.append(task)
    future = deepcopy(draft['tasks'][0])
    future['id'] = 'future'
    future['inputs'] = []
    draft['tasks'] = [*tasks, future]
    draft['tasks'][0].pop('expected_results')
    before = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / 'attempts.jsonl', enable_repairs=True)
    feedback = session.handle_error(error_for(plan_type, draft))
    for index in range(8):
        assert f'/tasks/{index}/inputs/0/source' in feedback
    assert 'Productores accesibles en ese ámbito:' in feedback
    assert draft == before


@pytest.mark.parametrize('draft', [None, [], 'invalid', 1])
def test_unstructured_proposal_gets_no_speculative_relocation(draft):
    assert _structural_feedback([{'loc': ['agent'], 'type': 'missing', 'msg': 'required'}], draft) == []
