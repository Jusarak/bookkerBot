"""Primitives shared by the Bookker worker, its renewal page and its notifications."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

MADRID = "Europe/Madrid"


def write_json(path: Path, data: dict, *, exclusive=False):
    # Flush a complete record, create it without overwriting another process's
    # record, then flush the directory entry before anything can act on it.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
            if exclusive:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    if exclusive:
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def same_origin(url, base_url):
    current, expected = urlsplit(url), urlsplit(base_url)
    return (current.scheme, current.netloc) == (expected.scheme, expected.netloc)
