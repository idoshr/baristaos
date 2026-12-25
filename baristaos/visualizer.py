"""Share a saved shot with Visualizer (https://visualizer.coffee).

Three parts, all used by the dashboard only:

* :func:`shot_file` turns a saved shot into a file Visualizer can read.
* :class:`VisualizerSettings` keeps the account in
  ``~/.baristaos/visualizer.json`` with mode 0600.
* :class:`VisualizerClient` sends the file to ``POST /api/shots/upload``.

The file
--------
Visualizer picks a parser from the content of an upload. JSON with a
``samples`` key is read as GaggiMate, and a BaristaOS shot has one, so the
shot is never sent as it is. It is rewritten in the shape Visualizer's
"Decent JSON" parser reads (``app/models/parsers/decent_json.rb``), which is
what any other JSON object is read as::

    {
      "timestamp": 1762586882,          # started_at, Unix seconds
      "elapsed": [0.0, 0.3, ...],       # t           -> timeframe
      "pressure": {"pressure": [...]},  # head_bar    -> espresso_pressure
      "flow": {"flow": [...]},          # flow_mls    -> espresso_flow
      "app": {"data": {"settings": {
        "bean_type": "Kiambu",          # bean
        "bean_weight": "18.0",          # dose, grams
        "grinder_setting": "2.5",       # grind
        "espresso_notes": "Syrupy"      # note
      }}}
    }

Visualizer's own shot JSON names these ``timeframe`` and
``data.espresso_pressure`` / ``data.espresso_flow``. That is how it serves a
shot, not what its parser reads: an upload in that shape gets no curve and
no checksum, and Visualizer refuses it.

The curve is the one the dashboard draws: points after the shot's
``seconds`` are left off, the same rule as ``clipShotSamples`` in
``dashboard_logic.js``. Points marked ``filled`` are left off too. They
only repeat the last reading across a stall or up to the closing instant,
and Visualizer has no way to mark a point as not measured, so it draws a
straight line between the real readings either side instead. A point
missing its head pressure or its flow reading is left off with its time,
so ``elapsed`` and the two curves stay the same length and hold no
``null``. A file needs at least 2 points; with fewer, there is no file
(:class:`NoCurve`). Boiler
pressure has no place in the format and stays on BaristaOS. So do the
volume (it is in ml, and Visualizer's drink weight is in grams) and the
rating.

The account
-----------
Visualizer takes HTTP Basic with the account's email and password, or an
OAuth Bearer token. The file holds one or the other. No API returns it:
the dashboard learns only whether one is saved. Nothing here prints,
logs or raises with it, and text that comes back from Visualizer has it
taken out before it is shown.
"""

import base64
import json
import math
import os
import re
import tempfile
import threading
from datetime import datetime
from typing import Any, Iterable, Optional, Union

import requests
from requests.auth import AuthBase

from baristaos.state_home import expand_state_path

DEFAULT_STATE_PATH = "~/.baristaos/visualizer.json"
FILE_VERSION = 1

UPLOAD_URL = "https://visualizer.coffee/api/shots/upload"
SHOT_URL = "https://visualizer.coffee/shots/{id}"
# Seconds to connect, then to wait for the answer. A Flask worker waits,
# never the render loop.
TIMEOUT = (5.0, 15.0)

EMAIL_LIMIT = 254
PASSWORD_LIMIT = 1024
TOKEN_LIMIT = 4096
# Visualizer's daily cap without Premium. Only used in the message.
DAILY_LIMIT = 30

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# A lone UTF-16 half. JSON's "\\ud800" escape gives one, and UTF-8 can't hold it.
_SURROGATE = re.compile("[\ud800-\udfff]")
_TOKEN = re.compile(r"^[\x21-\x7e]+$")
_SERVER_TEXT_LIMIT = 200

SIMULATED_NOTE = "Simulated shot from the BaristaOS simulator, not a real shot."
SUSPECT_NOTE = (
    "BaristaOS: the flow meter reading for this shot is not plausible for an "
    "espresso, so the flow line may be wrong."
)


# ---- the file --------------------------------------------------------------


# Visualizer draws no chart for one point, so a file needs two.
MIN_POINTS = 2


class NoCurve(ValueError):
    """Fewer than :data:`MIN_POINTS` measured points with both readings to send."""


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def clip_samples(samples: Optional[Iterable[Any]], seconds: object) -> list[dict]:
    """The points the dashboard charts, as ``clipShotSamples`` picks them.

    With a duration, points after it are left off. Without one, only a
    trailing head reading of 0 is dropped, so a real 0 mid-shot stays.
    """
    points = [point for point in samples or () if isinstance(point, dict)]
    duration = _number(seconds)
    if duration is not None:
        kept = []
        for point in points:
            moment = _number(point.get("t"))
            if moment is not None and moment <= duration + 1e-9:
                kept.append(point)
        return kept
    while points and _number(points[-1].get("head_bar")) == 0:
        points.pop()
    return points


def measured_samples(shot: dict) -> list:
    """The clipped curve without ``filled`` points, which were not measured."""
    return [
        point
        for point in clip_samples(shot.get("samples"), shot.get("seconds"))
        if point.get("filled") is not True and _number(point.get("t")) is not None
    ]


def _unix_seconds(started_at) -> Optional[int]:
    if not isinstance(started_at, str):
        return None
    try:
        moment = datetime.fromisoformat(started_at)
    except ValueError:
        return None
    if moment.tzinfo is None:
        # The Pi writes an offset. A stamp without one is read as local time.
        moment = moment.astimezone()
    return int(moment.timestamp())


def _text(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    # A saved note can hold a lone surrogate, which UTF-8 can't encode. It
    # becomes U+FFFD, so the file is still written and the rest is kept.
    text = _SURROGATE.sub("\ufffd", value).strip()
    return text or None


def _notes(shot: dict) -> Optional[str]:
    parts = []
    if shot.get("simulated") is True:
        parts.append(SIMULATED_NOTE)
    note = _text(shot.get("note"))
    if note:
        parts.append(note)
    if shot.get("volume_suspect") is True:
        parts.append(SUSPECT_NOTE)
    # Visualizer reads the notes as Markdown: a blank line between parts.
    return "\n\n".join(parts) or None


def shot_file(shot: dict) -> dict:
    """The shot as a JSON object Visualizer reads with its Decent JSON parser.

    Never has a top-level ``samples`` key. A point without a head pressure
    or a flow reading is left out, time included, so ``elapsed``,
    ``pressure.pressure`` and ``flow.flow`` stay aligned and hold no
    ``null``. Raises :class:`NoCurve` when fewer than :data:`MIN_POINTS`
    points are left once ``filled`` points and those are taken out.
    """
    # Visualizer matches an upload to an earlier one by a hash of these
    # curves, not by the start time, so sending a shot again once the first
    # upload is saved updates the same shot there. Two shots with identical
    # curves would be one shot.
    elapsed: list[float] = []
    pressure: list[float] = []
    flow: list[float] = []
    for point in measured_samples(shot):
        head = _number(point.get("head_bar"))
        rate = _number(point.get("flow_mls"))
        # A null is charted as a drop to 0, not a gap. Leaving out only one
        # series' null would misalign the arrays, so the whole point goes.
        if head is None or rate is None:
            continue
        elapsed.append(round(float(point["t"]), 2))
        pressure.append(head)
        flow.append(rate)
    if len(elapsed) < MIN_POINTS:
        raise NoCurve(f"This shot has fewer than {MIN_POINTS} points to send.")

    settings: dict = {}
    bean = _text(shot.get("bean"))
    if bean:
        settings["bean_type"] = bean
    dose = _number(shot.get("dose"))
    if dose is not None and dose > 0:
        # Decent writes its settings as text, and Visualizer keeps it as text.
        settings["bean_weight"] = f"{dose:.1f}"
    grind = _text(shot.get("grind"))
    if grind:
        settings["grinder_setting"] = grind
    notes = _notes(shot)
    if notes:
        settings["espresso_notes"] = notes

    body: dict = {}
    stamp = _unix_seconds(shot.get("started_at"))
    if stamp is not None:
        body["timestamp"] = stamp
    body["elapsed"] = elapsed
    body["pressure"] = {"pressure": pressure}
    body["flow"] = {"flow": flow}
    if settings:
        body["app"] = {"data": {"settings": settings}}
    return body


def shot_file_bytes(shot: dict) -> bytes:
    """:func:`shot_file` as UTF-8 JSON, the bytes uploaded and downloaded."""
    text = json.dumps(shot_file(shot), ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8")


def shot_filename(shot: dict) -> str:
    """``baristaos-shot-76-2026-11-08-0928.json``, in the shot's own local time."""
    shot_id = shot.get("id")
    name = "baristaos-shot"
    if isinstance(shot_id, int) and not isinstance(shot_id, bool):
        name += f"-{shot_id}"
    started_at = shot.get("started_at")
    if isinstance(started_at, str):
        try:
            moment = datetime.fromisoformat(started_at)
        except ValueError:
            moment = None
        if moment is not None:
            name += moment.strftime("-%Y-%m-%d-%H%M")
    return name + ".json"


# ---- the account -----------------------------------------------------------


class VisualizerInputError(ValueError):
    """A field the dashboard sent is not usable. The message never quotes it."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field


class VisualizerSaveError(RuntimeError):
    """The account could not be written or removed. The message has no secret."""


class VisualizerCredentials:
    """An email and password, or a token. Its repr never shows either."""

    __slots__ = ("email", "password", "token")

    def __init__(
        self,
        email: Optional[str] = None,
        password: Optional[str] = None,
        token: Optional[str] = None,
    ):
        self.email = email
        self.password = password
        self.token = token

    @property
    def method(self) -> str:
        return "token" if self.token else "password"

    def authorization(self) -> str:
        """The Authorization header value.

        Basic is built here as UTF-8: requests would encode it as Latin-1,
        and a password outside Latin-1 would raise with part of it quoted.
        """
        if self.token:
            return f"Bearer {self.token}"
        pair = f"{self.email}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(pair).decode("ascii")

    def secrets(self) -> tuple:
        """Every form of the account that must not leave the Pi as text."""
        if self.token:
            return (self.token,)
        found = [
            self.password or "",
            self.email or "",
            self.authorization().split(" ", 1)[1],
        ]
        return tuple(item for item in found if item)

    def to_file(self) -> dict:
        if self.token:
            return {"version": FILE_VERSION, "token": self.token}
        return {
            "version": FILE_VERSION,
            "email": self.email,
            "password": self.password,
        }

    def __repr__(self) -> str:
        return f"VisualizerCredentials(method={self.method!r})"

    __str__ = __repr__


def _clean_email(value) -> str:
    if not isinstance(value, str):
        raise VisualizerInputError("Enter your Visualizer email.", "email")
    email = value.strip()
    if (
        not email
        or len(email) > EMAIL_LIMIT
        or "@" not in email
        or ":" in email
        or re.search(r"\s", email)
        or _CONTROL.search(email)
        or _SURROGATE.search(email)
    ):
        raise VisualizerInputError(
            "Enter the email you sign in to Visualizer with.", "email"
        )
    return email


def _clean_password(value) -> str:
    # Not stripped: spaces at either end can be part of a password.
    if not isinstance(value, str) or not value:
        raise VisualizerInputError("Enter your Visualizer password.", "password")
    if (
        len(value) > PASSWORD_LIMIT
        or _CONTROL.search(value)
        or _SURROGATE.search(value)
    ):
        raise VisualizerInputError(
            "That password can't be sent to Visualizer.", "password"
        )
    return value


def _clean_token(value) -> str:
    if not isinstance(value, str):
        raise VisualizerInputError("Paste a Visualizer token.", "token")
    token = value.strip()
    # A pasted "Bearer abc" is the token abc; "Bearer" alone is no token.
    if re.match(r"(?i)bearer(\s|$)", token):
        token = token[6:].strip()
    if not token:
        raise VisualizerInputError("Paste a Visualizer token.", "token")
    if len(token) > TOKEN_LIMIT or not _TOKEN.match(token):
        raise VisualizerInputError(
            "That doesn't look like a token. Paste it without spaces.", "token"
        )
    return token


def credentials_from_body(body: object) -> VisualizerCredentials:
    """``{"email", "password"}`` or ``{"token"}``, checked. Raises on anything else."""
    if not isinstance(body, dict):
        raise VisualizerInputError("Send an email and password, or a token.")
    extra = set(body) - {"email", "password", "token"}
    if extra:
        names = ", ".join(sorted(str(name) for name in extra))
        raise VisualizerInputError(f"Unknown fields: {names}.")
    if "token" in body:
        if "email" in body or "password" in body:
            raise VisualizerInputError(
                "Send an email and password, or a token, not both.", "token"
            )
        return VisualizerCredentials(token=_clean_token(body["token"]))
    if "email" not in body and "password" not in body:
        raise VisualizerInputError("Send an email and password, or a token.")
    return VisualizerCredentials(
        email=_clean_email(body.get("email")),
        password=_clean_password(body.get("password")),
    )


def _from_file(payload) -> VisualizerCredentials:
    if not isinstance(payload, dict):
        raise ValueError("not an object")
    if payload.get("version", FILE_VERSION) != FILE_VERSION:
        raise ValueError("unknown version")
    fields = {
        key: payload[key] for key in ("email", "password", "token") if key in payload
    }
    try:
        return credentials_from_body(fields)
    except VisualizerInputError as error:
        raise ValueError("unusable account") from error


def _open_directory(directory: str) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    return os.open(directory, flags)


def _sync_directory(fd: int, directory: str, done: str) -> None:
    """fsync a directory after a change that has already taken effect.

    The change stands whatever happens here, so a failure is printed, not
    raised: the caller must not report the previous state as still in use.
    """
    try:
        os.fsync(fd)
    except OSError as error:
        print(f"{done}, but could not sync {directory} ({type(error).__name__})")
    finally:
        os.close(fd)


def write_private(path: str, text: str, temp_prefix: str = ".tmp-visualizer-") -> None:
    """Replace ``path`` with ``text``, readable and writable by its owner only.

    The temp file is created 0600 and fsynced before it replaces ``path``,
    so the name never points at a file anyone else could read, even for a
    moment. No ``.bak`` is kept: a second copy of the secret is one more
    file to leak.

    Raises only while the previous file is still the one in use. Once the
    new file has replaced it, syncing the directory is best effort.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # Opened first, so a directory that can't be synced stops the save
    # before anything changes.
    directory_fd = _open_directory(directory)
    replaced = False
    try:
        handle, temp_path = tempfile.mkstemp(dir=directory, prefix=temp_prefix)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(text)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
            replaced = True
        finally:
            if not replaced:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
    finally:
        if not replaced:
            os.close(directory_fd)
    _sync_directory(directory_fd, directory, f"Saved {path}")


def remove_private(path: str) -> None:
    """Delete ``path``. A missing file is fine.

    Raises only while the file is still there. The directory is synced after,
    so a power cut can't bring a removed file back.
    """
    directory = os.path.dirname(path) or "."
    try:
        directory_fd = _open_directory(directory)
    except FileNotFoundError:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        os.close(directory_fd)
        return
    except OSError:
        os.close(directory_fd)
        raise
    _sync_directory(directory_fd, directory, f"Removed {path}")


def make_private(path: str, mode: int) -> None:
    """Put right a file someone else could read. ``mode`` is its current mode."""
    if not mode & 0o077:
        return
    try:
        os.chmod(path, 0o600)
        print(f"Made {path} readable by its owner only")
    except OSError as error:
        print(f"Could not make {path} private ({type(error).__name__})")


class VisualizerSettings:
    """The Visualizer account, or none.

    ``state_path`` None keeps it in memory, which the tests and a dashboard
    built without a store use. The file is read on each use rather than
    cached, so a second dashboard or a hand edit is seen at once, and a
    cleared account is gone everywhere.
    """

    def __init__(self, state_path: Optional[str] = DEFAULT_STATE_PATH):
        # Links resolved, as the startup check compares them: a save or a
        # removal through a link then changes the file the link points at,
        # not the link, so dashboards sharing the account stay on one file.
        self.state_path = (
            os.path.realpath(expand_state_path(state_path)) if state_path else None
        )
        self._lock = threading.Lock()
        self._memory: Optional[VisualizerCredentials] = None

    def credentials(self) -> Optional[VisualizerCredentials]:
        """The saved account, or None. An unreadable file counts as none."""
        with self._lock:
            if self.state_path is None:
                return self._memory
            return self._load()

    def configured(self) -> bool:
        return self.credentials() is not None

    def public(self) -> dict:
        """What the dashboard may know: whether an account is saved."""
        return {"configured": self.configured()}

    def save(self, credentials: VisualizerCredentials) -> None:
        with self._lock:
            if self.state_path is None:
                self._memory = credentials
                return
            text = json.dumps(credentials.to_file())
            try:
                write_private(self.state_path, text)
            except OSError as error:
                # The path and the error kind only. The text is never quoted.
                raise VisualizerSaveError(
                    f"Could not save the Visualizer account to {self.state_path} "
                    f"({type(error).__name__})"
                ) from None

    def clear(self) -> None:
        """Forget the account. Clearing when none is saved is fine."""
        with self._lock:
            self._memory = None
            if self.state_path is None:
                return
            try:
                remove_private(self.state_path)
            except OSError as error:
                raise VisualizerSaveError(
                    f"Could not remove {self.state_path} ({type(error).__name__})"
                ) from None

    def _load(self) -> Optional[VisualizerCredentials]:
        path = self.state_path
        assert path is not None
        try:
            mode = os.stat(path).st_mode
        except FileNotFoundError:
            return None
        except OSError as error:
            print(f"Could not read {path} ({type(error).__name__})")
            return None
        # Before reading it.
        make_private(path, mode)
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            return _from_file(payload)
        except (OSError, ValueError, TypeError):
            # The error text can quote the file, so only the path is printed.
            print(f"Ignoring unreadable Visualizer settings in {path}")
            return None


# ---- the upload ------------------------------------------------------------


class UploadError(Exception):
    """An upload that did not land. ``message`` is safe to show and to log."""

    def __init__(self, reason: str, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status = status


class UploadResult:
    def __init__(self, shot_id: str, url: str):
        self.id = shot_id
        self.url = url

    def public(self) -> dict:
        return {"id": self.id, "url": self.url}


def redact(text: str, secrets: Iterable[str]) -> str:
    """``text`` with every secret taken out."""
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text


def _server_text(response, secrets: Iterable[str]) -> str:
    """Visualizer's ``error`` text, cleaned up to show in a sentence."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("error")
    if not isinstance(message, str):
        return ""
    message = _CONTROL.sub(" ", redact(message, secrets))
    message = " ".join(message.split())
    if len(message) > _SERVER_TEXT_LIMIT:
        message = message[: _SERVER_TEXT_LIMIT - 1].rstrip() + "…"
    return message


def _sentence(text: str) -> str:
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def upload_error(status: int, text: str) -> UploadError:
    """A readable error for a Visualizer answer that is not a success."""
    if status == 401:
        return UploadError(
            "auth",
            "Visualizer didn't accept the sign-in. Check the email and password, "
            "or the token, in Settings.",
            status,
        )
    if status == 403:
        if text:
            message = f"Visualizer refused the upload: {_sentence(text)}"
        else:
            message = (
                "Visualizer refused the upload. Check that the account's email "
                "is confirmed, and that a token has the upload or write scope."
            )
        return UploadError("forbidden", message, status)
    if status == 422:
        if "daily limit" in text.lower():
            return UploadError(
                "daily_limit",
                f"Visualizer's daily limit is reached: {DAILY_LIMIT} new shots a "
                "day without Premium. Try again tomorrow, or download the file.",
                status,
            )
        message = "Visualizer couldn't read this shot."
        if text:
            message += f" It said: {_sentence(text)}"
        return UploadError("rejected", message, status)
    if status == 429:
        return UploadError(
            "rate_limited",
            "Visualizer is getting too many requests. Wait a minute, then try again.",
            status,
        )
    return UploadError(
        "upstream",
        f"Visualizer answered with an error (HTTP {status}). Try again later, "
        "or download the file.",
        status,
    )


class _SavedAuthorization(AuthBase):
    """Sets the saved account's Authorization header.

    Passed as ``auth``, so Requests never swaps in a ``~/.netrc`` entry for
    visualizer.coffee and uploads under another account.
    """

    def __init__(self, value: str):
        self.value = value

    def __call__(self, request):
        request.headers["Authorization"] = self.value
        return request

    def __repr__(self) -> str:
        return "_SavedAuthorization()"


class VisualizerClient:
    """Sends one shot file to Visualizer.

    ``session`` defaults to plain ``requests``. Tests pass one that ignores
    the proxy settings so a local mock server is reached directly.
    """

    def __init__(
        self,
        upload_url: str = UPLOAD_URL,
        shot_url: str = SHOT_URL,
        timeout: Union[float, tuple[float, float]] = TIMEOUT,
        session: Optional[requests.Session] = None,
    ):
        self.upload_url = upload_url
        self.shot_url = shot_url
        self.timeout = timeout
        self.session = session

    def upload(self, body: bytes, credentials: VisualizerCredentials) -> UploadResult:
        """Upload ``body`` (a JSON shot file). Raises :class:`UploadError`."""
        secrets = credentials.secrets()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "BaristaOS",
        }
        poster = self.session if self.session is not None else requests
        try:
            # No redirects: the answer is the one this URL gives.
            response = poster.post(
                self.upload_url,
                data=body,
                headers=headers,
                auth=_SavedAuthorization(credentials.authorization()),
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.Timeout:
            # The shot may have landed. Once Visualizer has saved it, a repeat
            # upload updates the same shot, but a retry while it is still
            # being saved can add a second one.
            raise UploadError(
                "timeout",
                "Visualizer didn't answer in time, so the shot may already be "
                "there. Check your shots on Visualizer before you try again: "
                "trying again while it's still being saved can add it twice.",
            ) from None
        except requests.RequestException:
            # ``from None``: the request's error text and its chain stay out
            # of any traceback, whatever they might quote.
            raise UploadError(
                "network",
                "Couldn't reach Visualizer. Check the Pi's internet connection, "
                "or download the file.",
            ) from None
        with response:
            status = response.status_code
            if status != 200:
                raise upload_error(status, _server_text(response, secrets))
            try:
                payload = response.json()
            except ValueError:
                payload = None
        shot_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(shot_id, str) or not _UUID.match(shot_id):
            raise UploadError(
                "upstream",
                "Visualizer answered without a link to the shot. It may be there "
                "anyway: check your shots on Visualizer before you try again. "
                "Trying again while it's still being saved can add it twice.",
            )
        return UploadResult(shot_id, self.shot_url.format(id=shot_id))
