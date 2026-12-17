import pytest
from celery.result import GroupResult

import databoard_core.clients as clients
from databoard_core.clients import ParserClient
from src.jobs import worker


class StubParserClient(ParserClient):
    """Placeholder parser: answers with fixed XML derived from the input."""
    def answer(self, content):
        return {'text': f'<stub>{content}</stub>', 'status': None}


@pytest.fixture(autouse=True)
def stubParser(monkeypatch):
    monkeypatch.setattr(clients, 'ParserClient', StubParserClient)


def postParse(client, input, options=None):
    options = {'model': 'dio'} if options is None else options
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

    results = [task.get()['answers'][0] for task in restoreBatch(batchId).results]
    assert [r['db_result'] for r in results] == [
        '<stub>first</stub>', '<stub>second</stub>', '<stub>third</stub>'
    ]
    assert all(r['db_status'] is None for r in results)


# A single string runs as a group of one, so the response always has the same shape.
def test_single_string_runs_as_group_of_one(client):
    response = postParse(client, 'only')

    assert response.status_code == 200
    assert len(response.json()['result']['answers']) == 1
    batch = restoreBatch(response.json()['task_id'])
    assert len(batch.results) == 1
    assert batch.results[0].get()['answers'][0]['db_result'] == '<stub>only</stub>'


def test_model_selects_parser_and_reaches_task(client, monkeypatch):
    received = []
    original = StubParserClient.answer

    def record(self, content):
        received.append(self.settings.get('model'))
        return original(self, content)

    monkeypatch.setattr(StubParserClient, 'answer', record)
    response = postParse(client, ['a'], {'model': 'dio'})

    assert response.status_code == 200
    assert response.json()['state'] == 'SUCCESS'
    assert response.json()['result']['answers'][0]['db_result'] == '<stub>a</stub>'
    assert received == ['dio']


# The real DIO parser accepts the model end to end, when DHParser is installed.
def test_real_parser_accepts_model(client, monkeypatch):
    pytest.importorskip('DHParser')
    from databoard_core.clients.parser import ParserClient as RealParserClient
    monkeypatch.setattr(clients, 'ParserClient', RealParserClient)

    response = postParse(client, ['<sco><sec><par><lno>Anno domini</lno></par></sec></sco>'], {'model': 'dio'})

    assert response.status_code == 200
    result = response.json()['result']['answers'][0]
    assert set(result) == {'db_result', 'db_status'}
    assert result['db_status'] is None


# A missing model answers 400 with a message naming the field, so a client notices its mistake at once.
def test_missing_model_answers_400(client):
    response = postParse(client, ['a'], {})

    assert response.status_code == 400
    assert 'model' in response.json()['msg']


# Missing options altogether answer 400 as well.
def test_missing_options_answer_400(client):
    response = postParse(client, ['a'], {})

    assert response.status_code == 400


# A model without a parser answers 400 and names the model, so users see which model is not supported.
def test_unknown_model_answers_400_naming_the_model(client):
    response = postParse(client, ['a'], {'model': 'isodate'})

    assert response.status_code == 400
    assert "'isodate'" in response.json()['msg']


# Options that are not strings answer 400 instead of crashing the server.
def test_non_string_model_answers_400(client):
    response = postParse(client, ['a'], {'model': ['dio']})

    assert response.status_code == 400


# An invalid model name answers 400.
def test_invalid_model_name_answers_400(client):
    response = postParse(client, ['a'], {'model': 'not-a-valid-identifier'})

    assert response.status_code == 400


# An empty input list answers 400, because there is nothing to parse and an empty batch would have no meaningful state.
def test_empty_input_answers_400(client):
    response = postParse(client, [])

    assert response.status_code == 400


# A rejected request starts no task at all, so invalid requests do not use up worker capacity.
@pytest.mark.parametrize('options', [
    {'model': 'isodate'},
    {'model': []},
    {},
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

    async def fakeStatus(taskId, wait=0, fmt='batch'):
        return {'state': 'PENDING', 'task_id': taskId}

    monkeypatch.setattr(worker.summarize, 'delay', lambda data, options: calls.append((data, options)) or FakeTask())
    monkeypatch.setattr(worker, 'getStatus', fakeStatus)

    response = client.post('/tasks/run', json={'task': 'summarize', 'input': ['text'], 'options': {'x': 1}})

    assert calls == [(['text'], {'x': 1})]
    assert response.status_code == 202
    assert response.json() == {'state': 'PENDING', 'task_id': 'fake-id'}
