"""Decoder for Betaflight blackbox logs ("Blackbox flight data recorder" format, data version 2).

Decoding follows the betaflight/blackbox-tools reference decoder (parser.c, decoders.c) and the
firmware writer (blackbox.c), covering the I, P, S, and E frames, predictors, and encodings Betaflight uses.
The decoder rejects logs containing G or H (GPS) frames.
Each log can also be read with its original bytes for splitting a flash dump.
"""
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .errors import FpvError

LOG_MAGIC = b"H Product:Blackbox flight data recorder by Nicholas Sherlock\n"
MAX_FRAME_LENGTH = 256
MAX_TIME_JUMP_US = 10 * 1_000_000
MAX_ITERATION_JUMP = 500 * 10

# Predictors (blackbox_fielddefs.h)
P_ZERO, P_PREVIOUS, P_STRAIGHT_LINE, P_AVERAGE_2, P_MINTHROTTLE, P_MOTOR_0, P_INC = 0, 1, 2, 3, 4, 5, 6
P_1500, P_VBATREF, P_MINMOTOR = 8, 9, 11
# Encodings
E_SIGNED_VB, E_UNSIGNED_VB, E_NEG_14BIT, E_TAG8_8SVB, E_TAG2_3S32, E_TAG8_4S16, E_NULL = 0, 1, 3, 6, 7, 8, 9

SUPPORTED_PREDICTORS = frozenset({P_ZERO, P_PREVIOUS, P_STRAIGHT_LINE, P_AVERAGE_2, P_MINTHROTTLE, P_MOTOR_0, P_INC,
                                  P_1500, P_VBATREF, P_MINMOTOR})
SUPPORTED_ENCODINGS = frozenset({E_SIGNED_VB, E_UNSIGNED_VB, E_NEG_14BIT, E_TAG8_8SVB, E_TAG2_3S32, E_TAG8_4S16, E_NULL})

EVENT_SYNC_BEEP, EVENT_INFLIGHT_ADJUSTMENT, EVENT_LOGGING_RESUME = 0, 13, 14
EVENT_DISARM, EVENT_FLIGHTMODE, EVENT_LOG_END = 15, 30, 255

FRAME_MARKERS = frozenset(b"IPGHES")


class BlackboxError(FpvError):
    """Unreadable or unsupported blackbox log."""


@dataclass
class FrameDef:
    names: list[str] = field(default_factory=list)
    signed: list[int] = field(default_factory=list)
    predictor: list[int] = field(default_factory=list)
    encoding: list[int] = field(default_factory=list)


@dataclass
class Event:
    kind: int
    data: dict[str, int | float]


@dataclass
class FlightLog:
    """One log, from arming to disarming."""

    headers: dict[str, str]
    main_names: list[str]
    main: np.ndarray            # (n, I fields) int64, valid main frames in order
    slow_names: list[str]
    slow: np.ndarray            # (n, S fields) int64, latest S frame at each main frame (-1 before any S frame)
    events: list[Event]
    corrupt_frames: int
    ended_cleanly: bool
    cut_tail: bool               # An incomplete final frame was dropped

    def column(self, name: str) -> np.ndarray:
        if name in self.main_names:
            return self.main[:, self.main_names.index(name)]
        if name in self.slow_names:
            return self.slow[:, self.slow_names.index(name)]
        raise BlackboxError(f"Blackbox field {name} is missing from the log.")

    def has(self, name: str) -> bool:
        return name in self.main_names or name in self.slow_names


def split_logs(data: bytes) -> list[bytes]:
    """Split a file or a full flash dump into logs at their headers."""
    starts = []
    pos = data.find(LOG_MAGIC)
    while pos != -1:
        starts.append(pos)
        pos = data.find(LOG_MAGIC, pos + 1)
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


class _Truncated(Exception):
    pass


class _Reader:
    __slots__ = ("buf", "pos", "end")

    def __init__(self, buf: bytes, pos: int, end: int):
        self.buf = buf
        self.pos = pos
        self.end = end

    def byte(self) -> int:
        if self.pos >= self.end:
            raise _Truncated
        b = self.buf[self.pos]
        self.pos += 1
        return b

    def uvb(self) -> int:
        result = 0
        shift = 0
        for _ in range(5):
            c = self.byte()
            result |= (c & 0x7F) << shift
            if c < 128:
                return result & 0xFFFFFFFF
            shift += 7
        return 0  # oversized integer, following the reference decoder's convention

    def svb(self) -> int:
        u = self.uvb()
        return (u >> 1) ^ -(u & 1)


def _sx(value: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return (value & (sign - 1)) - (value & sign)


def _read_tag2_3s32(r: _Reader) -> list[int]:
    lead = r.byte()
    sel = lead >> 6
    if sel == 0:
        return [_sx((lead >> 4) & 3, 2), _sx((lead >> 2) & 3, 2), _sx(lead & 3, 2)]
    if sel == 1:
        v0 = _sx(lead & 0x0F, 4)
        b = r.byte()
        return [v0, _sx(b >> 4, 4), _sx(b & 0x0F, 4)]
    if sel == 2:
        v0 = _sx(lead & 0x3F, 6)
        v1 = _sx(r.byte() & 0x3F, 6)
        v2 = _sx(r.byte() & 0x3F, 6)
        return [v0, v1, v2]
    values = []
    for _ in range(3):
        size = lead & 3
        if size == 0:
            values.append(_sx(r.byte(), 8))
        elif size == 1:
            b1 = r.byte()
            values.append(_sx(b1 | (r.byte() << 8), 16))
        elif size == 2:
            b1 = r.byte()
            b2 = r.byte()
            values.append(_sx(b1 | (b2 << 8) | (r.byte() << 16), 24))
        else:
            b1 = r.byte()
            b2 = r.byte()
            b3 = r.byte()
            values.append(_sx(b1 | (b2 << 8) | (b3 << 16) | (r.byte() << 24), 32))
        lead >>= 2
    return values


def _read_tag8_4s16_v2(r: _Reader) -> list[int]:
    selector = r.byte()
    values = []
    nibble = 0
    buffer = 0
    for _ in range(4):
        kind = selector & 3
        if kind == 0:
            values.append(0)
        elif kind == 1:
            if nibble == 0:
                buffer = r.byte()
                values.append(_sx(buffer >> 4, 4))
                nibble = 1
            else:
                values.append(_sx(buffer & 0x0F, 4))
                nibble = 0
        elif kind == 2:
            if nibble == 0:
                values.append(_sx(r.byte(), 8))
            else:
                c1 = (buffer << 4) & 0xFF
                buffer = r.byte()
                values.append(_sx(c1 | (buffer >> 4), 8))
        else:
            if nibble == 0:
                c1 = r.byte()
                values.append(_sx((c1 << 8) | r.byte(), 16))
            else:
                c1 = r.byte()
                c2 = r.byte()
                values.append(_sx(((buffer << 12) | (c1 << 4) | (c2 >> 4)) & 0xFFFF, 16))
                buffer = c2
        selector >>= 2
    return values


def _read_tag8_8svb(r: _Reader, count: int) -> list[int]:
    if count == 1:
        return [r.svb()]
    header = r.byte()
    values = []
    for _ in range(count):
        values.append(r.svb() if header & 1 else 0)
        header >>= 1
    return values


def _ints(text: str) -> list[int]:
    return [int(part) for part in text.split(",")]


class _Decoder:
    def __init__(self, chunk: bytes):
        self.buf = chunk
        self.headers: dict[str, str] = {}
        self.defs = {c: FrameDef() for c in "IPS"}
        self.pos = 0

    # -------------------------------------------------------------- headers
    def parse_headers(self) -> None:
        buf = self.buf
        while self.pos < len(buf) and buf[self.pos] == ord("H"):
            nl = buf.find(b"\n", self.pos)
            if nl == -1:
                raise BlackboxError("Truncated blackbox header.")
            line = buf[self.pos + 2:nl].decode("latin-1")
            self.pos = nl + 1
            key, sep, value = line.partition(":")
            if not sep:
                continue
            self.headers[key] = value
            parts = key.split(" ")
            if len(parts) == 3 and parts[0] == "Field" and parts[1] in ("I", "P", "S", "G", "H"):
                frame, attr = parts[1], parts[2]
                if frame in ("G", "H"):
                    raise BlackboxError("Blackbox logs containing GPS frames are unsupported.")
                d = self.defs[frame]
                if attr == "name":
                    d.names = value.split(",")
                elif attr == "signed":
                    d.signed = _ints(value)
                elif attr == "predictor":
                    d.predictor = _ints(value)
                elif attr == "encoding":
                    d.encoding = _ints(value)
                elif attr == "width":
                    if any(w != 4 for w in _ints(value)):
                        raise BlackboxError("Unsupported blackbox field width.")
        if self.headers.get("Data version") != "2":
            raise BlackboxError(f"Unsupported blackbox data version {self.headers.get('Data version')!r}.")
        i_def, p_def = self.defs["I"], self.defs["P"]
        n = len(i_def.names)
        if n == 0 or not (len(i_def.signed) == len(i_def.predictor) == len(i_def.encoding) == n):
            raise BlackboxError("Incomplete I frame definition.")
        # P frames use the field names and signedness of I frames
        p_def.names, p_def.signed = i_def.names, i_def.signed
        if not (len(p_def.predictor) == len(p_def.encoding) == n):
            raise BlackboxError("Incomplete P frame definition.")
        s_def = self.defs["S"]
        if s_def.names and not (len(s_def.signed) == len(s_def.predictor) == len(s_def.encoding) == len(s_def.names)):
            raise BlackboxError("Incomplete S frame definition.")
        if i_def.names[:2] != ["loopIteration", "time"]:
            raise BlackboxError("The first two blackbox fields must be loopIteration and time.")
        for frame, d in self.defs.items():
            for enc in set(d.encoding) - SUPPORTED_ENCODINGS:
                raise BlackboxError(f"Unsupported blackbox encoding {enc} for {frame} frames.")
            for pred in set(d.predictor) - SUPPORTED_PREDICTORS:
                raise BlackboxError(f"Unsupported blackbox predictor {pred} for {frame} frames.")

        self.i_interval = max(1, int(self.headers.get("I interval", "32")))
        p_interval = self.headers.get("P interval", "1")
        if "/" in p_interval:
            num, den = p_interval.split("/")
            self.p_num, self.p_den = int(num), int(den)
        else:
            self.p_num, self.p_den = 1, int(p_interval)
        if self.p_num < 1 or self.p_den < 1:
            raise BlackboxError(f"Invalid P interval {p_interval!r}.")
        self.motor0 = i_def.names.index("motor[0]") if "motor[0]" in i_def.names else -1
        self.vbatref = int(self.headers.get("vbatref", "0"))
        self.minmotor = int(self.headers["motorOutput"].split(",")[0]) if "motorOutput" in self.headers else 0
        self.minthrottle = int(self.headers.get("minthrottle", "0"))

    def should_have_frame(self, index: int) -> bool:
        return (index % self.i_interval + self.p_num - 1) % self.p_den < self.p_num

    # -------------------------------------------------------------- frames
    def predict(self, pred: int, i: int, value: int, cur: list[int], prev, prev2) -> int:
        if pred == P_ZERO:
            return value
        if pred == P_PREVIOUS:
            return value + prev[i] if prev is not None else value
        if pred == P_STRAIGHT_LINE:
            return value + 2 * prev[i] - prev2[i] if prev is not None else value
        if pred == P_AVERAGE_2:
            # C integer division truncates toward zero
            return value + int((prev[i] + prev2[i]) / 2) if prev is not None else value
        if pred == P_MOTOR_0:
            if self.motor0 < 0:
                raise BlackboxError("The motor[0] predictor requires a motor[0] field.")
            return value + cur[self.motor0]
        if pred == P_VBATREF:
            return value + self.vbatref
        if pred == P_MINMOTOR:
            return value + self.minmotor
        if pred == P_1500:
            return value + 1500
        if pred == P_MINTHROTTLE:
            return value + self.minthrottle
        raise BlackboxError(f"Unsupported blackbox predictor {pred}.")

    def parse_fields(self, r: _Reader, d: FrameDef, prev, prev2, skipped: int) -> list[int]:
        n = len(d.names)
        cur = [0] * n
        enc, pred, signed = d.encoding, d.predictor, d.signed
        i = 0
        while i < n:
            if pred[i] == P_INC:
                cur[i] = skipped + 1 + (prev[i] if prev is not None else 0)
                i += 1
                continue
            e = enc[i]
            if e in (E_TAG8_4S16, E_TAG2_3S32, E_TAG8_8SVB):
                if e == E_TAG8_4S16:
                    values = _read_tag8_4s16_v2(r)
                elif e == E_TAG2_3S32:
                    values = _read_tag2_3s32(r)
                else:
                    j = i + 1
                    while j < i + 8 and j < n and enc[j] == E_TAG8_8SVB:
                        j += 1
                    values = _read_tag8_8svb(r, j - i)
                for v in values:
                    cur[i] = self.predict(pred[i], i, v, cur, prev, prev2)
                    i += 1
                continue
            if e == E_SIGNED_VB:
                value = r.svb()
            elif e == E_UNSIGNED_VB:
                value = r.uvb()
            elif e == E_NEG_14BIT:
                value = -_sx(r.uvb() & 0xFFFF, 14)
            else:  # E_NULL
                value = 0
            value = self.predict(pred[i], i, value, cur, prev, prev2)
            # Truncate 32-bit fields (the default width) as the reference decoder does
            value = _sx(value & 0xFFFFFFFF, 32) if signed[i] else value & 0xFFFFFFFF
            cur[i] = value
            i += 1
        return cur

    def parse_event(self, r: _Reader, time_offset: int) -> Event | None:
        kind = r.byte()
        if kind == EVENT_SYNC_BEEP:
            return Event(kind, {"time": r.uvb() + time_offset})
        if kind == EVENT_INFLIGHT_ADJUSTMENT:
            func = r.byte()
            if func > 127:
                raw = bytes(r.byte() for _ in range(4))
                return Event(kind, {"function": func, "value": float(np.frombuffer(raw, "<f4")[0])})
            return Event(kind, {"function": func, "value": r.svb()})
        if kind == EVENT_LOGGING_RESUME:
            it = r.uvb()
            return Event(kind, {"iteration": it, "time": r.uvb() + time_offset})
        if kind == EVENT_DISARM:
            return Event(kind, {"reason": r.uvb()})
        if kind == EVENT_FLIGHTMODE:
            flags = r.uvb()
            return Event(kind, {"flags": flags, "last_flags": r.uvb()})
        if kind == EVENT_LOG_END:
            msg = bytes(r.byte() for _ in range(11))
            return Event(kind, {}) if msg == b"End of log\x00" else None
        return None

    def decode(self, check_cancelled: Callable[[], None]) -> FlightLog:
        check_cancelled()
        self.parse_headers()
        buf = self.buf
        end = len(buf)
        written_end = len(buf.rstrip(b"\xff"))
        i_def, p_def, s_def = self.defs["I"], self.defs["P"], self.defs["S"]
        main_rows: list[list[int]] = []
        slow_rows: list[list[int]] = []
        events: list[Event] = []
        n_slow = len(s_def.names)
        last_slow = [-1] * n_slow
        prev = prev2 = None
        valid = False
        last_iter = -1
        last_time = -1
        rollover = 0
        corrupt = 0
        ended = False
        cut_tail = False

        pos = self.pos
        while pos < end:
            check_cancelled()
            marker = buf[pos]
            if marker not in FRAME_MARKERS:
                valid = False
                pos += 1
                continue
            start = pos + 1
            r = _Reader(buf, start, end)
            ftype = chr(marker)
            try:
                if ftype == "I":
                    frame = self.parse_fields(r, i_def, prev, None, 0)
                elif ftype == "P":
                    skipped = 0
                    if last_iter != -1:
                        k = last_iter + 1
                        while not self.should_have_frame(k):
                            skipped += 1
                            k += 1
                    if prev is not None:
                        frame = self.parse_fields(r, p_def, prev, prev2, skipped)
                    else:
                        # The stream is out of sync. Read and skip the frame, since it cannot be reconstructed.
                        zeros = [0] * len(p_def.names)
                        self.parse_fields(r, p_def, zeros, zeros, skipped)
                        frame = None
                elif ftype == "S":
                    frame = self.parse_fields(r, s_def, None, None, 0)
                elif ftype == "E":
                    frame = self.parse_event(r, rollover)
                else:
                    raise BlackboxError("Blackbox logs containing GPS frames are unsupported.")
                truncated = False
            except _Truncated:
                truncated = True
            size = r.pos - start
            nxt = buf[r.pos] if r.pos < end else None
            log_end = ftype == "E" and not truncated and frame is not None and frame.kind == EVENT_LOG_END
            # The log stops at "End of log", followed by erased bytes in flash
            complete = not truncated and size <= MAX_FRAME_LENGTH and (log_end or nxt is None or nxt in FRAME_MARKERS)
            if not complete:
                # Power loss can leave a half-written frame before erased flash or the chunk end.
                # Written bytes beyond the read position may belong to later frames.
                if written_end <= r.pos and written_end - start <= MAX_FRAME_LENGTH:
                    cut_tail = True
                    break
                valid = False
                corrupt += 1
                pos = start  # look for the next frame starting at the next byte
                continue
            pos = r.pos

            if ftype in ("I", "P"):
                if frame is None:
                    continue
                t = frame[1]
                # 32-bit time counter wraparound
                if last_time != -1 and (t & 0xFFFFFFFF) < (last_time & 0xFFFFFFFF) \
                        and ((t - last_time) & 0xFFFFFFFF) < MAX_TIME_JUMP_US:
                    rollover += 1 << 32
                frame[1] = (t & 0xFFFFFFFF) + rollover
                it, t = frame[0] & 0xFFFFFFFF, frame[1]
                in_range = (last_iter == -1 or (last_iter <= it < last_iter + MAX_ITERATION_JUMP
                                                and last_time <= t < last_time + MAX_TIME_JUMP_US))
                if ftype == "I":
                    valid = in_range
                elif valid and not in_range:
                    valid = False
                if not valid:
                    prev = prev2 = None
                    continue
                last_iter, last_time = it, t
                main_rows.append(frame)
                slow_rows.append(list(last_slow))
                if ftype == "I":
                    prev = prev2 = frame
                else:
                    prev2, prev = prev, frame
            elif ftype == "S":
                last_slow = frame
            elif frame is not None:  # E
                events.append(frame)
                if frame.kind == EVENT_LOGGING_RESUME:
                    last_iter, last_time = int(frame.data["iteration"]), int(frame.data["time"])
                elif frame.kind == EVENT_LOG_END:
                    ended = True
                    break

        return FlightLog(
            headers=self.headers,
            main_names=list(i_def.names),
            main=np.array(main_rows, dtype=np.int64).reshape(-1, len(i_def.names)),
            slow_names=list(s_def.names),
            slow=np.array(slow_rows, dtype=np.int64).reshape(len(main_rows), n_slow),
            events=events,
            corrupt_frames=corrupt,
            ended_cleanly=ended,
            cut_tail=cut_tail,
        )


def decode_log(chunk: bytes, *, check_cancelled: Callable[[], None] = lambda: None) -> FlightLog:
    try:
        return _Decoder(chunk).decode(check_cancelled)
    except (ValueError, IndexError) as exc:
        raise BlackboxError(f"Invalid blackbox data: {exc}") from exc


def read_logs(path: Path, *, check_cancelled: Callable[[], None] = lambda: None) -> Iterator[tuple[bytes, FlightLog]]:
    """Read the exact bytes and decoded frames of each log in flash order."""
    check_cancelled()
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise BlackboxError(f"Cannot read {path}: {exc}") from exc
    chunks = split_logs(data)
    if not chunks:
        raise BlackboxError(f"{path.name} contains no blackbox logs.")
    for chunk in chunks:
        yield chunk, decode_log(chunk, check_cancelled=check_cancelled)


def decode_file(path: Path) -> list[FlightLog]:
    """Decode all logs in a .bbl file. Skip logs with no main frames."""
    return [log for _, log in read_logs(path) if len(log.main)]
