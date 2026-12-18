import base64

from databoard_core.flows import ImageWorkflow
from src.jobs import worker


# The detect task defaults to the 'lucia' model.
def test_detect_default_model_is_lucia():
    assert ImageWorkflow.modelSettings({}) == 'lucia'


# A model without a file is rejected with 400 before any task is started.
def test_detect_rejects_unknown_model(client):
    response = client.post(
        '/tasks/run',
        json={'task': 'detect', 'input': ['file:a.jpg'], 'options': {'model': 'does_not_exist'}},
    )

    assert response.status_code == 400
    assert 'does_not_exist' in response.json()['msg']


# A reference without the file: prefix is rejected with 400.
def test_detect_rejects_invalid_reference(client):
    response = client.post(
        '/tasks/run',
        json={'task': 'detect', 'input': ['batch/uuid.jpg'], 'options': {'model': 'lucia'}},
    )

    assert response.status_code == 400
    assert 'file reference' in response.json()['msg']


# The upload endpoint stores files in the shared data folder and returns file: references.
def test_upload_stores_file_and_returns_reference(client, monkeypatch, tmp_path):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    response = client.post(
        '/upload',
        files={'files': ('test.jpg', b'fake-image-bytes', 'image/jpeg')},
    )

    assert response.status_code == 200
    references = response.json()['files']
    assert len(references) == 1
    assert references[0].startswith('file:')
    assert (tmp_path / 'input' / references[0][len('file:'):]).read_bytes() == b'fake-image-bytes'


# Each upload goes into its own folder, so files with the same name do not overwrite each other.
def test_uploads_do_not_overwrite_each_other(client, monkeypatch, tmp_path):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    first = client.post('/upload', files={'files': ('a.jpg', b'first', 'image/jpeg')}).json()['files']
    second = client.post('/upload', files={'files': ('a.jpg', b'second', 'image/jpeg')}).json()['files']

    assert first != second
    assert (tmp_path / 'input' / first[0][len('file:'):]).read_bytes() == b'first'
    assert (tmp_path / 'input' / second[0][len('file:'):]).read_bytes() == b'second'


# An inline image (data URI) is stored in the data folder and only a file: reference is submitted.
def test_detect_materializes_inline_images(client, monkeypatch, tmp_path):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    captured = {}

    class FakeTask:
        id = 'fake-id'

    async def fakeStatus(taskId, wait=0, fmt='batch'):
        return {'state': 'PENDING', 'task_id': taskId}

    monkeypatch.setattr(worker, 'submit', lambda task, inputs, options, tier='common': captured.update(inputs=inputs) or FakeTask())
    monkeypatch.setattr(worker, 'getStatus', fakeStatus)

    encoded = base64.b64encode(b'fake-image-bytes').decode()
    response = client.post('/tasks/run', json={
        'task': 'detect',
        'input': [f'data:image/jpeg;base64,{encoded}'],
        'options': {'model': 'lucia'},
    })

    assert response.status_code == 202
    reference = captured['inputs'][0]
    assert reference.startswith('file:')
    assert (tmp_path / 'input' / reference[len('file:'):]).read_bytes() == b'fake-image-bytes'


# file: references from /upload pass through unchanged.
def test_detect_passes_references_through(client, monkeypatch):
    captured = {}

    class FakeTask:
        id = 'fake-id'

    async def fakeStatus(taskId, wait=0, fmt='batch'):
        return {'state': 'PENDING', 'task_id': taskId}

    monkeypatch.setattr(worker, 'submit', lambda task, inputs, options, tier='common': captured.update(inputs=inputs) or FakeTask())
    monkeypatch.setattr(worker, 'getStatus', fakeStatus)

    client.post('/tasks/run', json={
        'task': 'detect',
        'input': ['file:batch/uuid.jpg'],
        'options': {'model': 'lucia'},
    })

    assert captured['inputs'] == ['file:batch/uuid.jpg']
