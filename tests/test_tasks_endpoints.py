from src import app as appModule
from src.users import users


def _overrideUser(**kwargs):
    defaults = dict(username='u', password='x', disabled=False)
    defaults.update(kwargs)
    appModule.app.dependency_overrides[appModule.get_current_user] = lambda: users.User(**defaults)


# The task list names every task the server understands, so clients can offer them.
def test_tasks_lists_available_tasks(client):
    response = client.get('/tasks')

    assert response.status_code == 200
    assert set(response.json()['tasks']) == {
        'summarize', 'coding', 'triples', 'annotate', 'parse', 'detect'
    }


# The parse task exposes the installed parsers.
def test_tasks_get_lists_parse_models(client):
    response = client.get('/tasks/get', params={'task': 'parse'})

    assert response.status_code == 200
    assert response.json()['task'] == 'parse'
    assert 'dio' in response.json()['models']


# The detect task exposes the installed detection models.
def test_tasks_get_lists_detect_models(client):
    response = client.get('/tasks/get', params={'task': 'detect'})

    assert response.status_code == 200
    assert response.json()['task'] == 'detect'
    assert 'lucia' in response.json()['models']


# An unknown task answers 400, so a client notices the mistake.
def test_tasks_get_unknown_task_answers_400(client):
    response = client.get('/tasks/get', params={'task': 'dance'})

    assert response.status_code == 400


# Only users that have the task in their scope may list its models.
def test_tasks_get_requires_scope(client):
    _overrideUser(scopes=['parse'])

    response = client.get('/tasks/get', params={'task': 'detect'})

    assert response.status_code == 403


# A user with the task in their scope may list its models.
def test_tasks_get_allows_granted_scope(client):
    _overrideUser(scopes=['parse'])

    response = client.get('/tasks/get', params={'task': 'parse'})

    assert response.status_code == 200
    assert 'dio' in response.json()['models']
