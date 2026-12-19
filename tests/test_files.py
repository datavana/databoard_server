import urllib.request

import pytest

from src.jobs import files as fileio


def test_isUrl():
    assert fileio.isUrl('https://example.com/a.jpg')
    assert fileio.isUrl('http://example.com/a.jpg')
    assert not fileio.isUrl('data:image/jpeg;base64,...')
    assert not fileio.isUrl('file:batch/uuid.jpg')
    assert not fileio.isUrl('batch/uuid.jpg')


# URLs are downloaded and stored as file: references, while references pass through.
def test_materialize_urls(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'fake-image-bytes'

    monkeypatch.setattr(urllib.request, 'urlopen', lambda url, timeout=30: FakeResponse())

    result = fileio.materializeImages(['https://example.com/a.jpg', 'file:batch/uuid.jpg'])

    assert result[1] == 'file:batch/uuid.jpg'
    assert result[0].startswith('file:')
    assert (tmp_path / 'input' / result[0][len('file:'):]).read_bytes() == b'fake-image-bytes'


# A URL that cannot be downloaded is rejected with a ValueError naming the URL.
def test_materialize_url_failure_raises(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    def fail(url, timeout=30):
        raise urllib.error.URLError('boom')

    monkeypatch.setattr(urllib.request, 'urlopen', fail)

    with pytest.raises(ValueError, match='download'):
        fileio.materializeImages(['https://example.com/a.jpg'])
