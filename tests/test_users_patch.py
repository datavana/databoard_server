from src import app as appModule


def _addUser(username, **kwargs):
    defaults = dict(
        username=username, password='pw', email=None, fullname=None,
        usertype='human', tokenExpires=True, rateLimit=None,
        scopes=['parse'], tier='common',
    )
    defaults.update(kwargs)
    appModule.accounts.addUser(**defaults)


# Patching one field leaves the others untouched.
def test_patch_updates_only_passed_fields(client):
    _addUser('alice', scopes=['parse'], tier='common')

    response = client.patch('/users/patch/alice', json={'tier': 'priority'})

    assert response.status_code == 200
    body = response.json()
    assert body['tier'] == 'priority'
    assert body['scopes'] == ['parse']


# All passed fields are updated at once.
def test_patch_updates_multiple_fields(client):
    _addUser('bob', scopes=['parse'], tier='common')

    response = client.patch('/users/patch/bob', json={
        'tier': 'priority',
        'scopes': ['detect'],
        'rateLimit': {'/tasks/run': {'requests': 5, 'seconds': 60}},
    })

    assert response.status_code == 200
    body = response.json()
    assert body['tier'] == 'priority'
    assert body['scopes'] == ['detect']
    assert body['rateLimit'] == {'/tasks/run': {'requests': 5, 'seconds': 60}}


# An invalid tier is rejected.
def test_patch_invalid_tier_answers_400(client):
    _addUser('carol')

    response = client.patch('/users/patch/carol', json={'tier': 'invalid'})

    assert response.status_code == 400


# Patching an unknown user answers 404.
def test_patch_unknown_user_answers_404(client):
    response = client.patch('/users/patch/nobody', json={'tier': 'priority'})

    assert response.status_code == 404
