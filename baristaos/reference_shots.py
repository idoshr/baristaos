"""The shot a barista compares the others against, one per bean.

A reference is a saved shot that tasted right. There is one per bean, found
by the shot's ``bean`` text with case and surrounding spaces ignored, plus
one default for shots saved without a bean. References live in their own
file, ``~/.baristaos/reference_shots.json``, so the shot records and the
shot schema stay as they are::

    {"version": 1, "beans": {"ethiopia guji": 76}, "default": 80,
     "live_overlay": true}

``live_overlay`` is the setting that draws the reference behind the live
curve on the Now view. It is on unless the barista turns it off.

The shot log keeps the last 200 shots. A reference whose shot has fallen
off, or whose shot no longer carries that bean, is cleared quietly the next
time the references are read. When the shot log failed to load, a missing
shot says nothing, so its reference is kept until a start where it loads.
Writes are atomic with a ``.bak`` copy, the same as the shot log, and an
unreadable file is kept aside, not overwritten.
"""

import re
import threading
import time
from typing import Callable, Dict, Iterable, Optional

from baristaos.json_store import (
    atomic_write_json,
    load_json,
    load_with_backup,
    quarantine,
)
from baristaos.state_home import expand_state_path

DEFAULT_STATE_PATH = "~/.baristaos/reference_shots.json"
FILE_VERSION = 1
# A write that failed is tried again on a read this long after, not on every
# read: /api/status reads the references, and a slow disk must not hold it.
RETRY_SECONDS = 30.0

# Shot id -> that shot's bean, or None when it has none. Ids the shot log
# no longer keeps are left out of the result.
BeanLookup = Callable[[Iterable[int]], Dict[int, Optional[str]]]


# What counts as a space in a bean name. Python's ``str.split()`` and the
# browser's ``\s`` disagree on U+FEFF, U+0085 and U+001C to U+001F, so the
# set is spelled out here and in the dashboard's ``referenceKey``.
_SPACES = re.compile(
    "[\t\n\v\f\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff]+"
)


class ReferenceSaveError(RuntimeError):
    """The references could not be written. The previous ones stay in use."""


def bean_key(bean) -> Optional[str]:
    """The key a bean is filed under: trimmed, single-spaced, lower case.

    None for a missing or blank bean: that shot uses the default reference.
    The dashboard applies the same rule in ``referenceKey``.
    """
    if not isinstance(bean, str):
        return None
    text = _SPACES.sub(" ", bean).strip(" ").lower()
    return text or None


def _shot_id(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _parse(payload) -> dict:
    """The stored references. A bad entry is left out; the rest still load."""
    if not isinstance(payload, dict):
        raise ValueError(f"expected an object, got {type(payload).__name__}")
    version = payload.get("version", FILE_VERSION)
    if version != FILE_VERSION:
        raise ValueError(f"unknown reference file version: {version!r}")
    raw_beans = payload.get("beans", {})
    if not isinstance(raw_beans, dict):
        raise ValueError(f"beans is not an object: {type(raw_beans).__name__}")
    beans: Dict[str, int] = {}
    for raw_key, raw_id in raw_beans.items():
        key = bean_key(raw_key)
        shot_id = _shot_id(raw_id)
        if key is None or shot_id is None:
            continue
        beans[key] = shot_id
    live_overlay = payload.get("live_overlay", True)
    return {
        "beans": beans,
        "default": _shot_id(payload.get("default")),
        "live_overlay": live_overlay if isinstance(live_overlay, bool) else True,
    }


def saved_shot_ids(state_path: Optional[str]) -> set:
    """Every shot id the reference file or its ``.bak`` names, read only.

    For a run without the dashboard, which does not own the file: nothing
    is moved aside or written, and a file that cannot be read names none.
    """
    path = expand_state_path(state_path) if state_path else None
    ids: set = set()
    if not path:
        return ids
    for name in (path, path + ".bak"):
        try:
            loaded = _parse(load_json(name))
        except (OSError, ValueError, TypeError):
            continue
        ids.update(loaded["beans"].values())
        if loaded["default"] is not None:
            ids.add(loaded["default"])
    return ids


class ReferenceShots:
    """Reference shot ids by bean, the default reference, and the live setting.

    ``state_path`` may be None to keep everything in memory, which is what
    the tests and a dashboard built without a store use. Reads and writes
    share a lock: Flask serves requests from several threads.
    """

    def __init__(self, state_path: Optional[str] = DEFAULT_STATE_PATH):
        self.state_path = expand_state_path(state_path) if state_path else None
        self._lock = threading.Lock()
        self._beans: Dict[str, int] = {}
        self._default: Optional[int] = None
        self._live_overlay = True
        # The file may not match memory: a write failed. A read after
        # _retry_at writes memory out again.
        self._unsaved = False
        self._retry_at = 0.0
        if self.state_path:
            loaded = load_with_backup(self.state_path, _parse)
            if loaded is not None:
                self._beans = loaded["beans"]
                self._default = loaded["default"]
                self._live_overlay = loaded["live_overlay"]

    def public(self, kept: BeanLookup, keep_missing: bool = False) -> dict:
        """The references, after clearing any that no longer hold.

        ``kept`` gives the bean of each shot the log still has. A reference
        to a shot that fell off the log, or that now carries another bean,
        is dropped and the file is rewritten. ``keep_missing`` is for a log
        that failed to load: a reference whose shot is not in it is kept,
        since that shot may only be missing. One whose shot is there with
        another bean is still dropped. A failed write is logged once and
        tried again every ``RETRY_SECONDS`` until it succeeds.
        """
        with self._lock:
            changed = self._prune_locked(kept, keep_missing)
            due = self._unsaved and time.monotonic() >= self._retry_at
            if changed or due:
                retrying = self._unsaved
                try:
                    self._save_locked()
                except ReferenceSaveError as error:
                    self._unsaved = True
                    self._retry_at = time.monotonic() + RETRY_SECONDS
                    if not retrying:
                        print(error)
            return self._payload_locked()

    def current(self) -> dict:
        """The references as they are, none checked or cleared.

        For when the shots cannot be read: a reference is never cleared
        because its shot could not be looked up.
        """
        with self._lock:
            return self._payload_locked()

    def held_ids(self) -> set:
        """Every shot id a reference names, the default included."""
        with self._lock:
            return self._ids_locked()

    def _ids_locked(self) -> set:
        ids = set(self._beans.values())
        if self._default is not None:
            ids.add(self._default)
        return ids

    def _prune_locked(self, kept: BeanLookup, keep_missing: bool) -> bool:
        """Drop references ``kept`` no longer backs. True when any went."""
        ids = self._ids_locked()
        beans_now = kept(sorted(ids)) if ids else {}

        def stale(shot_id: int, key: Optional[str]) -> bool:
            # The default reference is filed under no bean: key None.
            if shot_id not in beans_now:
                return not keep_missing
            return bean_key(beans_now[shot_id]) != key

        changed = False
        for key, shot_id in list(self._beans.items()):
            if stale(shot_id, key):
                del self._beans[key]
                changed = True
        if self._default is not None and stale(self._default, None):
            self._default = None
            changed = True
        return changed

    def set(self, shot_id: int, bean) -> None:
        """Make ``shot_id`` the reference for ``bean``, or the default without one.

        Replaces the reference that bean had. A shot is a reference for its
        own bean only, so any other entry naming this shot is dropped.
        """
        with self._lock:
            before = self._state_locked()
            self._drop_locked(shot_id)
            key = bean_key(bean)
            if key is None:
                self._default = shot_id
            else:
                self._beans[key] = shot_id
            self._commit_locked(before)

    def clear(self, shot_id: int) -> None:
        """Stop using ``shot_id`` as a reference. A shot that is not one is a no-op."""
        with self._lock:
            before = self._state_locked()
            if self._drop_locked(shot_id):
                self._commit_locked(before)

    def set_live_overlay(self, enabled: bool) -> None:
        """Turn the reference behind the live curve on or off."""
        with self._lock:
            before = self._state_locked()
            if self._live_overlay == enabled:
                return
            self._live_overlay = enabled
            self._commit_locked(before)

    def _drop_locked(self, shot_id: int) -> bool:
        dropped = False
        for key, held in list(self._beans.items()):
            if held == shot_id:
                del self._beans[key]
                dropped = True
        if self._default == shot_id:
            self._default = None
            dropped = True
        return dropped

    def _state_locked(self) -> tuple:
        return dict(self._beans), self._default, self._live_overlay

    def _commit_locked(self, before: tuple) -> None:
        """Save, or put the previous references back and raise.

        A write can fail after the new file has replaced the old one: the
        directory sync comes last. The file is read back to tell. Holding
        the change, it stands (a restart would load it anyway) and only the
        failed sync is logged. Holding the previous references, they are put
        back and the error raised. Unreadable, the rename may or may not have
        happened, so the previous references are put back and written again
        straight away: a restart then loads what the caller heard. If that
        write fails too, it is tried again on the next read. A file that is
        not JSON is kept aside first, so the write does not rotate it into
        ``.bak``.
        """
        try:
            self._save_locked()
        except ReferenceSaveError as error:
            stored = self._file_holds_locked()
            if stored:
                print(f"{error}. The change was written; its sync is not certain.")
                return
            self._beans, self._default, self._live_overlay = before
            if stored is None:
                try:
                    self._save_locked()
                except ReferenceSaveError:
                    self._unsaved = True
                    self._retry_at = 0.0
            raise

    def _file_holds_locked(self) -> Optional[bool]:
        """Whether the file holds the references in memory. None: unreadable."""
        if not self.state_path:
            return True
        payload = {"version": FILE_VERSION}
        payload.update(self._payload_locked())
        try:
            return load_json(self.state_path) == payload
        except FileNotFoundError:
            return False
        except ValueError as error:
            print(f"Unreadable reference shots {self.state_path}: {error}")
            try:
                print(f"Preserved them as {quarantine(self.state_path)}")
            except OSError as move_error:
                print(f"Could not preserve {self.state_path}: {move_error}")
            return None
        except OSError:
            return None

    def _payload_locked(self) -> dict:
        return {
            "beans": dict(sorted(self._beans.items())),
            "default": self._default,
            "live_overlay": self._live_overlay,
        }

    def _save_locked(self) -> None:
        if not self.state_path:
            return
        payload = {"version": FILE_VERSION}
        payload.update(self._payload_locked())
        try:
            atomic_write_json(self.state_path, payload)
        except OSError as error:
            raise ReferenceSaveError(
                f"Could not save reference shots to {self.state_path}: {error}"
            ) from error
        self._unsaved = False
