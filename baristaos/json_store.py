"""Atomic JSON files that survive a bad write and a bad file on disk.

A power cut is how an espresso machine usually turns off. The temp file is
fsynced before it replaces the destination, and the directory is fsynced
after that, so the name points at a complete file. The previous good file
is kept beside it as ``<path>.bak``. A file that cannot be parsed is renamed
to ``<path>.corrupt-<time>`` and is never written over.
"""

import json
import os
import shutil
import tempfile
import time
from typing import Optional


def quarantine(path: str) -> str:
    """Rename ``path`` aside so a later save cannot replace it."""
    stamp = time.time_ns()
    dest = f"{path}.corrupt-{stamp}"
    suffix = 0
    while os.path.exists(dest):
        suffix += 1
        dest = f"{path}.corrupt-{stamp}-{suffix}"
    os.replace(path, dest)
    return dest


def load_json(path: str):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_with_backup(path: str, parse):
    """
    Load ``path``, or its ``.bak`` when the main file cannot be parsed.

    ``parse`` turns the decoded JSON into the caller's value and raises
    ``ValueError`` or ``TypeError`` when the shape is wrong. Returns None
    when nothing usable is on disk. An unreadable file is quarantined.
    """
    return load_with_backup_status(path, parse)[0]


def load_with_backup_status(path: str, parse) -> tuple:
    """
    :func:`load_with_backup`, and whether the load succeeded.

    Returns ``(value, ok)``. ``ok`` is False when the file or its ``.bak``
    was on disk and could not be used, even if the other one then loaded.
    Once a file has been quarantined its name may be gone, so with no file
    at ``path`` a ``.corrupt-*`` copy of it or of its ``.bak`` also counts
    as a failure. So does a file or folder that cannot be checked, such as
    a folder without search permission: that is not proof of absence.
    Nothing on disk and nothing quarantined is a first start:
    ``(None, True)``. No ``path`` at all is also ``(None, True)``.
    """
    if not path:
        return None, True

    ok = True
    present = _exists(path)
    if present:
        try:
            return parse(load_json(path)), True
        except (OSError, ValueError, TypeError) as error:
            ok = False
            print(f"Ignoring unreadable state {path}: {error}")
            try:
                kept = quarantine(path)
                print(f"Preserved unreadable state as {kept}")
            except OSError as move_error:
                print(f"Could not preserve unreadable state {path}: {move_error}")
                return None, False
    elif present is None or was_quarantined(path):
        ok = False

    backup = path + ".bak"
    has_backup = _exists(backup)
    if not has_backup:
        return None, ok and has_backup is False
    try:
        value = parse(load_json(backup))
    except (OSError, ValueError, TypeError) as error:
        print(f"Ignoring unreadable backup {backup}: {error}")
        try:
            quarantine(backup)
        except OSError as move_error:
            print(f"Could not preserve unreadable backup {backup}: {move_error}")
        return None, False
    print(f"Restored {path} from {backup}")
    return value, ok


def was_quarantined(path: str) -> bool:
    """True when ``path`` or its ``.bak`` has a ``.corrupt-*`` copy beside it.

    Also True when the folder exists but cannot be listed, since a copy
    there cannot be ruled out. A missing folder holds no copy.
    """
    directory = os.path.dirname(path) or "."
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return False
    except OSError as error:
        print(f"Could not look for quarantined copies of {path}: {error}")
        return True
    base = os.path.basename(path)
    prefixes = (base + ".corrupt-", base + ".bak.corrupt-")
    return any(name.startswith(prefixes) for name in names)


def _exists(path: str) -> Optional[bool]:
    """Whether ``path`` exists. None when it cannot be checked.

    ``os.path.exists`` says False for a file it cannot reach, for example
    behind a folder without search permission. Only a missing file is
    reported as missing here.
    """
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        print(f"Could not check state {path}: {error}")
        return None
    return True


def dumps_compact(payload) -> str:
    """The JSON text ``atomic_write_json`` stores, without the newline."""
    # ``json.dumps`` uses the C encoder. ``json.dump`` to a file always takes
    # the pure-Python path and is several times slower on a large log.
    return json.dumps(payload, separators=(",", ":"))


def atomic_write_json(path: str, payload, keep_backup: bool = True) -> None:
    """
    Replace ``path`` with ``payload``.

    The previous file, when there is one, is linked to ``path.bak`` first.
    ``keep_backup=False`` leaves the ``.bak`` as it is: for a caller that
    knows ``path`` may hold a change it refused. If the replace fails,
    ``path`` is left as it was.
    """
    atomic_write_text(path, dumps_compact(payload), keep_backup=keep_backup)


def atomic_write_text(path: str, text: str, keep_backup: bool = True) -> None:
    """
    Replace ``path`` with ``text`` (already-encoded JSON) and a newline.

    Same guarantees as :func:`atomic_write_json`. Callers that keep their
    records encoded, such as the shot log, use this to skip re-encoding.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temp_path: Optional[str]
    handle, temp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        if keep_backup:
            _keep_backup(path)
        os.replace(temp_path, path)
        temp_path = None
        _fsync_directory(directory)
    except BaseException:
        # Any failure, not only OSError: a caller that retries (the shot log
        # writer) would otherwise leave a full-size temp file per attempt.
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise


def _keep_backup(path: str) -> None:
    if not os.path.exists(path):
        return
    backup = path + ".bak"
    try:
        try:
            os.unlink(backup)
        except FileNotFoundError:
            pass
        os.link(path, backup)
    except OSError:
        try:
            shutil.copyfile(path, backup)
            _fsync_file(backup)
        except OSError as error:
            print(f"Could not keep a backup of {path}: {error}")


def _fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(directory: str) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
