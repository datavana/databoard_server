import pytest
from celery.result import GroupResult

from databoard_core.clients import ParserClient, register_parser, unregister_parser
from src.jobs import worker


class StubParserClient(ParserClient):
    """Placeholder parser: answers with fixed XML derived from the input."""
    def answer(self, content):
        return {'xml': f'<stub>{content}</stub>', 'errors': []}


@pytest.fixture(autouse=True)
def stubParser():
    register_parser('stub', 'test', StubParserClient)
    yield
    unregister_parser('stub', 'test')


def postParse(client, input, options=None):
    options = {'rules': {'formalism': 'stub', 'dialect': 'test'}} if options is None else options
    return client.post('/tasks/run', json={'task': 'parse', 'input': input, 'options': options})


def restoreBatch(batchId):
    return GroupResult.restore(batchId, app=worker.celery)


# A list of inputs is accepted with 202, one id and a Location to that id, so the client sees a single batch and not a list of task ids.
def test_list_of_inputs_returns_202_with_one_id_and_location(pendingClient):
    response = postParse(pendingClient, ['a', 'b', 'c'])

    assert response.status_code == 202
    body = response.json()
    assert body['state'] == 'PENDING'
    assert response.headers['Location'] == '/tasks/run/' + body['task_id']


# One Celery task is started per input, bundled as a group, so the work can be spread across workers.
def test_each_input_becomes_one_task_in_one_group(client):
    batchId = postParse(client, ['a', 'b', 'c']).json()['task_id']

    batch = restoreBatch(batchId)
    assert len(batch.results) == 3


# The tasks run the parse workflow for their own input and keep the input order, so results can later be matched by position.
def test_tasks_parse_their_input_in_input_order(client):
    batchId = postParse(client, ['first', 'second', 'third']).json()['task_id']

    results = [task.get() for task in restoreBatch(batchId).results]
    assert [r['xml'] for r in results] == [
        '<stub>first</stub>', '<stub>second</stub>', '<stub>third</stub>'
    ]
    assert all(r['failed'] is False for r in results)


# A single string runs as a group of one, so the response always has the same shape.
def test_single_string_runs_as_group_of_one(client):
    response = postParse(client, 'only')

    assert response.status_code == 200
    assert len(response.json()['result']) == 1
    batch = restoreBatch(response.json()['task_id'])
    assert len(batch.results) == 1
    assert batch.results[0].get()['xml'] == '<stub>only</stub>'


def test_rules_select_parser_and_reach_task(client, monkeypatch):
    received = []
    original = StubParserClient.answer

    def record(self, content):
        received.append(self.settings['rules'])
        return original(self, content)

    monkeypatch.setattr(StubParserClient, 'answer', record)
    rules = {'formalism': 'stub', 'dialect': 'test'}
    response = postParse(client, ['a'], {'rules': rules})

    assert response.status_code == 200
    assert response.json()['state'] == 'SUCCESS'
    assert response.json()['result'][0]['result']['xml'] == '<stub>a</stub>'
    assert received == [rules]


def test_direct_options_do_not_change_parser_selected_by_rules(client):
    response = postParse(client, ['a'], {
        'formalism': 'unknown', 'dialect': 'unknown',
        'rules': {'formalism': 'stub', 'dialect': 'test'}
    })

    assert response.status_code == 200


def test_direct_options_cannot_select_parser(client):
    response = postParse(client, ['a'], {'formalism': 'stub', 'dialect': 'test'})

    assert response.status_code == 400
    assert 'rules' in response.json()['msg']


def test_direct_options_cannot_fill_missing_rules(client):
    response = postParse(client, ['a'], {
        'formalism': 'stub', 'dialect': 'test', 'rules': {'formalism': 'stub'}
    })

    assert response.status_code == 400
    assert 'dialect' in response.json()['msg']


def test_real_parser_accepts_rules(client):
    response = postParse(client, ['<sco><sec><par><lno>Anno domini</lno></par></sec></sco>'], {
        'rules': {'formalism': 'ebnf', 'dialect': 'dio'}
    })

    assert response.status_code == 200
    result = response.json()['result'][0]['result']
    assert set(result) == {'xml', 'errors', 'failed'}
    assert result['failed'] is False


@pytest.mark.parametrize('rules', ['stub', [], 1])
def test_non_dict_rules_answer_400(client, rules):
    response = postParse(client, ['a'], {'rules': rules})

    assert response.status_code == 400
    assert 'rules' in response.json()['msg']


@pytest.mark.parametrize('rules, missing', [
    ({'dialect': 'test'}, 'formalism'),
    ({'formalism': 'stub'}, 'dialect'),
    ({'formalism': ['stub'], 'dialect': 'test'}, 'formalism'),
])
def test_invalid_rules_fields_answer_400(client, rules, missing):
    response = postParse(client, ['a'], {'rules': rules})

    assert response.status_code == 400
    assert missing in response.json()['msg']


def test_unknown_rules_pair_answers_400(client):
    response = postParse(client, ['a'], {'rules': {'formalism': 'ebnf', 'dialect': 'isodate'}})

    assert response.status_code == 400
    assert "'ebnf'" in response.json()['msg'] and "'isodate'" in response.json()['msg']


# A missing formalism answers 400 with a message naming the field, so a client notices its mistake at once.
def test_missing_formalism_answers_400(client):
    response = postParse(client, ['a'], {'rules': {'dialect': 'test'}})

    assert response.status_code == 400
    assert 'formalism' in response.json()['msg']


# A missing dialect answers 400, so a text is never silently parsed with a default Dialect.
def test_missing_dialect_answers_400(client):
    response = postParse(client, ['a'], {'rules': {'formalism': 'stub'}})

    assert response.status_code == 400
    assert 'dialect' in response.json()['msg']


# Missing options altogether answer 400 as well.
def test_missing_options_answer_400(client):
    response = postParse(client, ['a'], {})

    assert response.status_code == 400


# A pair without a parser answers 400 and names the pair, so users see which combination is not supported.
def test_unknown_pair_answers_400_naming_the_pair(client):
    response = postParse(client, ['a'], {'rules': {'formalism': 'ebnf', 'dialect': 'isodate'}})

    assert response.status_code == 400
    assert "'ebnf'" in response.json()['msg'] and "'isodate'" in response.json()['msg']


# Options that are not strings answer 400 instead of crashing the server.
def test_non_string_option_answers_400(client):
    response = postParse(client, ['a'], {'rules': {'formalism': ['stub'], 'dialect': 'test'}})

    assert response.status_code == 400


# An empty input list answers 400, because there is nothing to parse and an empty batch would have no meaningful state.
def test_empty_input_answers_400(client):
    response = postParse(client, [])

    assert response.status_code == 400


# A rejected request starts no task at all, so invalid requests do not use up worker capacity.
@pytest.mark.parametrize('options', [
    {'formalism': 'ebnf', 'dialect': 'isodate'},
    {'rules': {'formalism': 'ebnf', 'dialect': 'isodate'}},
    {'rules': []},
])
def test_rejected_request_starts_no_task(client, monkeypatch, options):
    started = []
    monkeypatch.setattr(worker.parse, 'apply_async', lambda *a, **k: started.append(1))
    monkeypatch.setattr(worker.parse, 's', lambda *a, **k: started.append(1))

    postParse(client, ['a'], options)

    assert started == []


# LLM tasks are unchanged: they still start one task for the whole input and return its status.
def test_llm_tasks_are_unchanged(client, monkeypatch):
    calls = []

    class FakeTask:
        id = 'fake-id'

    async def fakeStatus(taskId, wait=0):
        return {'state': 'PENDING', 'task_id': taskId}

    monkeypatch.setattr(worker.summarize, 'delay', lambda data, options: calls.append((data, options)) or FakeTask())
    monkeypatch.setattr(worker, 'getStatus', fakeStatus)

    response = client.post('/tasks/run', json={'task': 'summarize', 'input': ['text'], 'options': {'x': 1}})

    assert calls == [(['text'], {'x': 1})]
    assert response.status_code == 202
    assert response.json() == {'state': 'PENDING', 'task_id': 'fake-id'}
