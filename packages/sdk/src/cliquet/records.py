"""The JSON files an app's repository keeps beside its data, in `.git/app/`: its transactions,
its claims and the keys they dropped, its effects, and its inbox.

Only the runtime writes one, under its write lock, and in one step: a crash leaves the old file
or the new one. A read takes no lock, so a write may move or remove a file between the moment a
read finds it and the moment it opens it: that file then counts as one that isn't there.
"""

import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cliquet.store import write_atomically

HASHED = re.compile(r"[0-9a-f]{64}\.json")
"""The names `hashed` gives."""


def hashed(text: str) -> str:
    """The name of the file kept for a text that may hold any character, such as a key."""
    return f"{hashlib.sha256(text.encode()).hexdigest()}.json"


def write_json(path: Path, value: Any) -> None:
    """Write a value to a file of its own."""
    write_atomically(path, json.dumps(value, ensure_ascii=False).encode())


def read_json(path: Path) -> Any | None:
    """The value a file holds, or None when there is no file, or only a link."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        # Moved or removed by a write since.
        return None


def read_keys(index: Path) -> list[str]:
    """The keys an index lists, in its order: none when there is no index."""
    return [key for key in read_json(index) or [] if isinstance(key, str)]


def read_record[T](make: Callable[..., T], path: Path) -> T | None:
    """What `make` makes of the fields a file holds, or None when there is no file."""
    fields = read_json(path)
    return None if fields is None else make(**fields)


def read_records[T](make: Callable[..., T], folder: Path, name: re.Pattern[str]) -> list[T]:
    """What `make` makes of each of `record_files`, in their order."""
    found = (read_record(make, path) for path in record_files(folder, name))
    return [record for record in found if record is not None]


def record_files(folder: Path, name: re.Pattern[str]) -> list[Path]:
    """The files of `folder` with a name like `name`, sorted: none when there is no folder."""
    if not folder.is_dir():
        return []
    return [folder / one for one in sorted(os.listdir(folder)) if name.fullmatch(one)]
