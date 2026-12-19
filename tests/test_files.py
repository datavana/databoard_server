import asyncio
import urllib.request

import pytest

from src.jobs import files as fileio

TEN_MB = 10 * 1024 * 1024


def test_isUrl():
    assert fileio.isUrl('https://example.com/a.jpg')
    assert fileio.isUrl('http://example.com/a.jpg')
    assert not fileio.isUrl('data:image/jpeg;base64,...')
    assert not fileio.isUrl('file:batch/uuid.jpg')
    assert not fileio.isUrl('batch/uuid.jpg')


class FakeResponse:
    def __init__(self, data=b'fake-image-bytes'):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        data, self._data = self._data, b''
        return data


# URLs are downloaded and stored as file: references, while references pass through.
def test_materialize_urls(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))
    monkeypatch.setattr(urllib.request, 'urlopen', lambda url, timeout=5: FakeResponse())

    result = fileio.materializeImages(['https://example.com/a.jpg', 'file:batch/uuid.jpg'])

    assert result[1] == 'file:batch/uuid.jpg'
    assert result[0].startswith('file:')
    assert (tmp_path / 'input' / result[0][len('file:'):]).read_bytes() == b'fake-image-bytes'


# A URL that cannot be downloaded is rejected with a ValueError naming the URL.
def test_materialize_url_failure_raises(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))

    def fail(url, timeout=5):
        raise urllib.error.URLError('boom')

    monkeypatch.setattr(urllib.request, 'urlopen', fail)

    with pytest.raises(ValueError, match='download'):
        fileio.materializeImages(['https://example.com/a.jpg'])


# A URL whose content exceeds the size limit is rejected.
def test_materialize_url_size_limit(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))
    monkeypatch.setattr(
        urllib.request, 'urlopen',
        lambda url, timeout=5: FakeResponse(b'x' * (TEN_MB + 1)),
    )

    with pytest.raises(ValueError, match='exceeds'):
        fileio.materializeImages(['https://example.com/a.jpg'])


class FakeUpload:
    def __init__(self, filename, size):
        self.filename = filename
        self._remaining = size

    async def read(self, size=-1):
        if self._remaining <= 0:
            return b''
        n = self._remaining if size < 0 else min(size, self._remaining)
        self._remaining -= n
        return b'x' * n


# An uploaded file larger than the limit is rejected.
def test_upload_size_limit(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABOARD_DATA_FOLDER', str(tmp_path))
    big = FakeUpload('big.jpg', TEN_MB + 1)

    with pytest.raises(ValueError, match='exceeds'):
        asyncio.run(fileio.saveUploads([big]))
