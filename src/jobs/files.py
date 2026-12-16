"""
Helpers to store and reference files that are too large for the task queue.

Images and other binary input are stored in a shared data folder and passed to
tasks as ``file:`` references instead of being put into the queue. Inline data
(``data:`` URIs) is stored on the server side and replaced by a reference.
"""
import base64
import os
import uuid


# The 'file:' prefix marks a reference to a file in the input data folder,
# analogous to the 'data:' prefix for inline base64 data.
FILE_PREFIX = 'file:'

IMAGE_EXTENSIONS = {
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/tiff': '.tiff',
    'image/gif': '.gif',
    'image/webp': '.webp',
    'image/bmp': '.bmp',
}


def dataFolder():
    """The shared data folder."""
    return os.getenv('DATABOARD_DATA_FOLDER', '/app/data')


def inputFolder():
    """The folder that holds the input files of jobs/tasks."""
    return os.path.join(dataFolder(), 'input')


def toReference(relativePath):
    """Prefix a relative path with the file: scheme."""
    return f'{FILE_PREFIX}{relativePath}'


def fromReference(reference):
    """
    The relative path of a file: reference.

    :param reference: A file: reference or None
    :return: The path without the prefix, or None if it is not a reference.
    """
    if isinstance(reference, str) and reference.startswith(FILE_PREFIX):
        return reference[len(FILE_PREFIX):]
    return None


def isDataUri(item):
    return isinstance(item, str) and item.startswith('data:')


def resolveReference(reference):
    """
    Resolve a file: reference to its path in the input folder.

    :param reference: A file: reference
    :return: The absolute path of the referenced file
    :raises ValueError: If the reference is invalid or escapes the input folder
    """
    path = fromReference(reference)
    if path is None:
        raise ValueError(f"Invalid file reference '{reference}'")
    if os.path.isabs(path) or '..' in path.replace('\\', '/').split('/'):
        raise ValueError(f"Invalid file reference '{reference}'")
    return os.path.join(inputFolder(), path)


def _saveDataUri(dataUri, folder):
    """Decode a data URI and store it in the folder, returning the file name."""
    header, _, encoded = dataUri.partition(',')
    mime = header[5:].split(';')[0]
    ext = IMAGE_EXTENSIONS.get(mime, '.jpg')
    name = f'{uuid.uuid4().hex}{ext}'
    with open(os.path.join(folder, name), 'wb') as handle:
        handle.write(base64.b64decode(encoded))
    return name


async def saveUploads(files):
    """
    Store uploaded files in a fresh per-operation folder.

    :param files: The uploaded files.
    :return: A list of file: references.
    """
    batch = uuid.uuid4().hex
    folder = os.path.join(inputFolder(), batch)
    os.makedirs(folder, exist_ok=True)

    references = []
    for file in files:
        suffix = os.path.splitext(file.filename or '')[1] or '.jpg'
        name = f'{uuid.uuid4().hex}{suffix}'
        with open(os.path.join(folder, name), 'wb') as handle:
            handle.write(await file.read())
        references.append(toReference(f'{batch}/{name}'))
    return references


def materializeImages(items):
    """
    Replace inline images (data URIs) with file: references, storing the images
    in the input folder. file: references pass through unchanged.

    :param items: A string or a list of data URIs and file: references.
    :return: A list of file: references.
    :raises ValueError: If an item is neither a data URI nor a file: reference.
    """
    items = [items] if isinstance(items, str) else items

    for item in items:
        if not isDataUri(item) and fromReference(item) is None:
            raise ValueError(f"Invalid file reference '{item}'")

    if not any(isDataUri(item) for item in items):
        return items

    batch = uuid.uuid4().hex
    folder = os.path.join(inputFolder(), batch)
    os.makedirs(folder, exist_ok=True)

    result = []
    for item in items:
        if isDataUri(item):
            name = _saveDataUri(item, folder)
            result.append(toReference(f'{batch}/{name}'))
        else:
            result.append(item)
    return result
