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


def saved_account_email(state):
    """The one Microsoft account a saved browser session signed in with, or None.

    Bookker's web app keeps MSAL's account record in localStorage. Its username is
    the address Bookker's own login page asks for.
    """
    emails = set()
    for origin in (state or {}).get("origins") or ():
        for item in origin.get("localStorage") or ():
            try:
                record = json.loads(item.get("value") or "")
            except (TypeError, ValueError):
                continue
            if (isinstance(record, dict) and record.get("authorityType") and isinstance(record.get("username"), str)
                    and "@" in record["username"]):
                emails.add(record["username"])
    return emails.pop() if len(emails) == 1 else None
