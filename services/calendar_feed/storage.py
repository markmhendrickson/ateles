"""Serialized, atomic JSON file transactions on Unix."""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def transaction(path):
    path = Path(path)
    fd = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def read(path):
    with open(path, encoding='utf-8') as stream:
        return json.load(stream)


def write(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if read(path) != value:
            raise ValueError('Storage verification failed')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def initialize(path, value):
    with transaction(path) as target:
        if target.exists():
            raise ValueError('Store already exists')
        write(target, value)
