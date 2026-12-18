from src import app as appModule
from src.users import users


def _overrideUser(**kwargs):
    defaults = dict(username='u', password='x', disabled=False)
    defaults.update(kwargs)
    appModule.app.dependency_overrides[appModule.get_current_user] = lambda: users.User(**defaults)


# --- canAccess ---

def test_user_tier_defaults_to_common():
    user = users.User(username='u', password='x')
    assert user.tier == 'common'


def test_admin_can_access_everything():
    user = users.User(username='a', password='x', usertype='admin', scopes=[])
    assert user.canAccess('detect') is True


def test_default_denies_access():
    user = users.User(username='u', password='x', scopes=None)
    assert user.canAccess('detect') is False


def test_user_can_only_access_granted_scopes():
    user = users.User(username='r', password='x', scopes=['detect'])
    assert user.canAccess('detect') is True
    assert user.canAccess('summarize') is False


def test_empty_scopes_deny_everything():
    user = users.User(username='d', password='x', scopes=[])
    assert user.canAccess('detect') is False


# --- endpoint access control ---

def test_user_without_scopes_is_denied(client):
    _overrideUser(scopes=None)

    response = client.post(
        '/tasks/run',
        json={'task': 'detect', 'input': ['file:a.jpg'], 'options': {'model': 'lucia'}},
    )

    assert response.status_code == 403


def test_user_is_denied_ungranted_task(client):
    _overrideUser(scopes=['detect'])

    response = client.post('/tasks/run', json={'task': 'summarize', 'input': ['text']})

    assert response.status_code == 403


def test_user_can_access_granted_task(client):
    _overrideUser(scopes=['detect'])

    response = client.post(
        '/tasks/run',
        json={'task': 'detect', 'input': ['file:a.jpg'], 'options': {'model': 'does_not_exist'}},
    )

    assert response.status_code == 400  # access granted, the model file is missing


def test_upload_requires_scope(client):
    _overrideUser(scopes=['detect'])

    response = client.post('/upload', files={'files': ('a.jpg', b'x', 'image/jpeg')})

    assert response.status_code == 403


def test_admin_can_access_upload(client):
    _overrideUser(usertype='admin', scopes=[])

    response = client.post('/upload', files={'files': ('a.jpg', b'x', 'image/jpeg')})

    assert response.status_code == 200
