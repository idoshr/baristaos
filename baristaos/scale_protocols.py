"""What each Bluetooth scale sends and expects, as plain bytes.

One adapter per protocol: Decent Scale, Bookoo, Acaia and Felicita. Each has
a pure function from bytes to grams, so the tests need no Bluetooth. Nothing
here imports ``bleak``; ``scale.py`` runs the connection.

Where the layouts come from:

* Decent Scale: the maker's API page (decentespresso.com/decentscale_api).
* Bookoo: the maker's ``bookoo_mini_scale/protocols.md`` (BooKooCode/OpenSource).
  It lists a sign byte without its values. ASCII ``-`` is read as negative.
* Acaia: not published by the maker. The layout is the one the open source
  ``pyacaia`` reads and writes.
* Felicita: not published by the maker. The layout is the one the open source
  Beanconqueror app reads, with ASCII ``-`` in the byte before the digits read
  as negative.
"""

from typing import Optional


def _uuid(short: str) -> str:
    return f"0000{short}-0000-1000-8000-00805f9b34fb"


def xor_checksum(data: bytes) -> int:
    value = 0
    for byte in data:
        value ^= byte
    return value


def _with_xor(*data: int) -> bytes:
    return bytes(data) + bytes([xor_checksum(bytes(data))])


# ---- weight frames ---------------------------------------------------------


def parse_decent(frame: bytes) -> Optional[float]:
    """Grams from a Decent Scale notification, or None for anything else.

    ``03 CE`` (steady) or ``03 CA`` (changing), then tenths of a gram as a
    signed 16-bit number. Firmware 1.0 and 1.1 send 7 bytes, the last an XOR
    of the rest. Later firmware sends 10, with a timestamp.
    """
    if len(frame) not in (7, 10) or frame[0] != 0x03 or frame[1] not in (0xCE, 0xCA):
        return None
    if len(frame) == 7 and xor_checksum(frame[:6]) != frame[6]:
        return None
    return int.from_bytes(frame[2:4], "big", signed=True) / 10


def parse_bookoo(frame: bytes) -> Optional[float]:
    """Grams from a Bookoo weight notification, or None for anything else.

    20 bytes from ``03 0B``. Byte 7 is the sign, bytes 8 to 10 hundredths of
    a gram, and byte 20 the XOR of the rest.
    """
    if len(frame) != 20 or frame[:2] != b"\x03\x0b":
        return None
    if xor_checksum(frame[:19]) != frame[19]:
        return None
    grams = int.from_bytes(frame[7:10], "big") / 100
    return -grams if frame[6] == ord("-") else grams


def parse_felicita(frame: bytes) -> Optional[float]:
    """Grams from a Felicita status, or None for anything else.

    18 bytes: a sign at index 2, six ASCII digits of hundredths from index
    3, and the unit after them. A scale set to ounces gives no reading.
    """
    if len(frame) != 18:
        return None
    digits = frame[3:9]
    if not digits.isdigit() or b"oz" in frame[9:11].lower():
        return None
    grams = int(digits) / 100
    return -grams if frame[2] == ord("-") else grams


_ACAIA_HEADER = b"\xef\xdd"
_ACAIA_EVENT = 12
_ACAIA_WEIGHT = 5
_ACAIA_HEARTBEAT = 11
# No Acaia message is this long. A larger length byte is noise.
_ACAIA_LENGTH_MAX = 64


def split_acaia(buffer: bytes) -> tuple[list[bytes], bytes]:
    """The whole frames in ``buffer``, and the bytes of an unfinished one.

    A frame is ``EF DD``, a type, a length that counts itself, that many
    bytes, and two checksum bytes. The checksums are not compared: no
    source says how an incoming frame's are made. A frame can arrive split
    over several notifications.
    """
    frames: list[bytes] = []
    while True:
        start = buffer.find(_ACAIA_HEADER)
        if start < 0:
            # The header itself can be split.
            return frames, buffer[-1:] if buffer.endswith(b"\xef") else b""
        buffer = buffer[start:]
        if len(buffer) < 4:
            return frames, buffer
        length = buffer[3]
        if not 1 <= length <= _ACAIA_LENGTH_MAX:
            buffer = buffer[2:]
            continue
        end = length + 5
        if len(buffer) < end:
            return frames, buffer
        frames.append(buffer[:end])
        buffer = buffer[end:]


def parse_acaia(frame: bytes) -> Optional[float]:
    """Grams from one whole Acaia frame, or None when it holds no weight.

    A weight is an event of type 5, or sits in the answer to a heartbeat
    (type 11) after a 5. It is two bytes, low first, a decimal count two
    bytes later, and a byte whose bit 1 means negative.
    """
    if len(frame) < 7 or frame[:2] != _ACAIA_HEADER or frame[2] != _ACAIA_EVENT:
        return None
    payload = frame[5:-2]
    if frame[4] == _ACAIA_HEARTBEAT:
        if len(payload) < 3 or payload[2] != _ACAIA_WEIGHT:
            return None
        payload = payload[3:]
    elif frame[4] != _ACAIA_WEIGHT:
        return None
    if len(payload) < 6 or not 1 <= payload[4] <= 4:
        return None
    grams = int.from_bytes(payload[:2], "little") / 10 ** payload[4]
    return -grams if payload[5] & 0x02 else grams


def encode_acaia(kind: int, payload: bytes) -> bytes:
    """A frame to send. The checksums are the sums of the even and odd bytes."""
    checks = bytes([sum(payload[0::2]) & 0xFF, sum(payload[1::2]) & 0xFF])
    return _ACAIA_HEADER + bytes([kind]) + payload + checks


# ---- adapters --------------------------------------------------------------


class ScaleAdapter:
    """One protocol on one connection. A new one is made for each connection.

    ``notify_uuids`` and ``write_uuids`` pair up: the first pair the scale
    has is used. The scale's own service is not looked at.
    """

    label = ""
    notify_uuids: tuple[str, ...] = ()
    write_uuids: tuple[str, ...] = ()
    # Seconds between ``heartbeat`` messages. None sends none.
    heartbeat_seconds: Optional[float] = None
    # A reading older than this no longer says what is on the scale.
    stale_after = 2.0

    def selected(self, index: int) -> None:
        """Told which pair of characteristics the scale has."""

    def hello(self) -> list[bytes]:
        """Messages to send once connected."""
        return []

    def heartbeat(self) -> list[bytes]:
        return []

    def tare(self) -> list[bytes]:
        raise NotImplementedError

    def feed(self, data: bytes) -> Optional[float]:
        """The newest weight in one notification, in grams, or None."""
        raise NotImplementedError


class DecentAdapter(ScaleAdapter):
    label = "Decent Scale"
    notify_uuids = (_uuid("fff4"),)
    write_uuids = (_uuid("36f5"),)
    heartbeat_seconds = 2.0

    def __init__(self) -> None:
        self._tares = 0

    def hello(self) -> list[bytes]:
        # Turns the scale's display on, as its own apps do.
        return [_with_xor(0x03, 0x0A, 0x01, 0x01, 0x00, 0x00)]

    def heartbeat(self) -> list[bytes]:
        return [_with_xor(0x03, 0x0A, 0x03, 0xFF, 0xFF, 0x00)]

    def tare(self) -> list[bytes]:
        # The third byte changes with each tare, so a repeat is a new one.
        self._tares = (self._tares + 1) % 256
        return [_with_xor(0x03, 0x0F, self._tares, 0x00, 0x00, 0x01)]

    def feed(self, data: bytes) -> Optional[float]:
        return parse_decent(data)


class BookooAdapter(ScaleAdapter):
    label = "Bookoo"
    notify_uuids = (_uuid("ff11"),)
    write_uuids = (_uuid("ff12"),)

    def tare(self) -> list[bytes]:
        return [_with_xor(0x03, 0x0A, 0x01, 0x00, 0x00)]

    def feed(self, data: bytes) -> Optional[float]:
        return parse_bookoo(data)


class FelicitaAdapter(ScaleAdapter):
    label = "Felicita"
    notify_uuids = (_uuid("ffe1"),)
    write_uuids = (_uuid("ffe1"),)

    def tare(self) -> list[bytes]:
        return [b"\x54"]

    def feed(self, data: bytes) -> Optional[float]:
        return parse_felicita(data)


class AcaiaAdapter(ScaleAdapter):
    """Newer scales have a pair of characteristics, older ones a single one."""

    label = "Acaia"
    notify_uuids = ("49535343-1e4d-4bd9-ba61-23c647249616", _uuid("2a80"))
    write_uuids = ("49535343-8841-43f4-a8d4-ecbe34729bb3", _uuid("2a80"))
    heartbeat_seconds = 2.0
    # A steady weight is sent again only with the answer to a heartbeat.
    stale_after = 5.0

    def __init__(self) -> None:
        self._older = False
        self._buffer = b""

    def selected(self, index: int) -> None:
        self._older = index == 1

    def _identify(self) -> bytes:
        return encode_acaia(11, b"-" * 15 if self._older else b"012345678901234")

    def hello(self) -> list[bytes]:
        # Ask for weight, battery, timer and button events.
        events = bytes([9, 0, 1, 1, 2, 2, 5, 3, 4])
        return [self._identify(), encode_acaia(_ACAIA_EVENT, events)]

    def heartbeat(self) -> list[bytes]:
        beat = encode_acaia(0, b"\x02\x00")
        return [beat] if self._older else [self._identify(), beat]

    def tare(self) -> list[bytes]:
        return [encode_acaia(4, b"\x00")]

    def feed(self, data: bytes) -> Optional[float]:
        frames, self._buffer = split_acaia(self._buffer + data)
        weights = [parse_acaia(frame) for frame in frames]
        known = [weight for weight in weights if weight is not None]
        return known[-1] if known else None


ADAPTERS: dict[str, type[ScaleAdapter]] = {
    "acaia": AcaiaAdapter,
    "bookoo": BookooAdapter,
    "decent": DecentAdapter,
    "felicita": FelicitaAdapter,
}
