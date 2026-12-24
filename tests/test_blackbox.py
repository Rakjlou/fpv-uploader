from pathlib import Path

import numpy as np
import pytest

from fpv_uploader.blackbox import BlackboxError, decode_file, decode_log, split_logs
from fpv_uploader.errors import FpvError
from fpv_uploader.flightdata import load_cycles, to_flight


def uvb(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def svb(value: int) -> bytes:
    return uvb((value << 1) ^ (value >> 31))


def tag8_8svb(values: list[int]) -> bytes:
    header = sum(1 << i for i, v in enumerate(values) if v)
    return bytes([header]) + b"".join(svb(v) for v in values if v)


def tag2_3s32_16bit(values: list[int]) -> bytes:
    # Selector 3 (explicit sizes), with three 16-bit little-endian fields
    return bytes([0xD5]) + b"".join((v & 0xFFFF).to_bytes(2, "little") for v in values)


def tag8_4s16(values: list[int]) -> bytes:
    # Each field is 16 bits (selector 3), with no pending nibble
    return bytes([0xFF]) + b"".join(((v & 0xFFFF) >> 8 & 0xFF).to_bytes(1) + (v & 0xFF).to_bytes(1) for v in values)


NAMES = ["loopIteration", "time", "axisI[0]", "axisI[1]", "axisI[2]",
         "rcCommand[0]", "rcCommand[1]", "rcCommand[2]", "rcCommand[3]",
         "vbatLatest", "motor[0]", "motor[1]", "gyroADC[0]", "gyroADC[1]", "gyroADC[2]"]
HEADER = (
    "H Product:Blackbox flight data recorder by Nicholas Sherlock\n"
    "H Data version:2\n"
    f"H Field I name:{','.join(NAMES)}\n"
    "H Field I signed:0,0,1,1,1,1,1,1,0,0,0,0,1,1,1\n"
    "H Field I predictor:0,0,0,0,0,0,0,0,0,9,11,5,0,0,0\n"
    "H Field I encoding:1,1,0,0,0,0,0,0,1,3,1,0,0,0,0\n"
    "H Field P predictor:6,2,1,1,1,1,1,1,1,1,1,1,3,3,3\n"
    "H Field P encoding:9,0,7,7,7,8,8,8,8,6,6,6,0,0,0\n"
    "H Field S name:flightModeFlags,stateFlags\n"
    "H Field S signed:0,0\n"
    "H Field S predictor:0,0\n"
    "H Field S encoding:1,1\n"
    "H I interval:4\n"
    "H P interval:2\n"
    "H vbatref:400\n"
    "H motorOutput:150,2047\n"
)


def i_frame(f: dict) -> bytes:
    return b"I" + b"".join([
        uvb(f["it"]), uvb(f["t"]), svb(f["i"][0]), svb(f["i"][1]), svb(f["i"][2]),
        svb(f["rc"][0]), svb(f["rc"][1]), svb(f["rc"][2]), uvb(f["rc"][3]),
        uvb((-(f["vbat"] - 400)) & 0x3FFF), uvb(f["m"][0] - 150), svb(f["m"][1] - f["m"][0]),
        svb(f["g"][0]), svb(f["g"][1]), svb(f["g"][2]),
    ])


def p_frame(f: dict, prev: dict, prev2: dict) -> bytes:
    def avg(k, i):
        return int((prev[k][i] + prev2[k][i]) / 2)
    return b"P" + b"".join([
        svb(f["t"] - (2 * prev["t"] - prev2["t"])),
        tag2_3s32_16bit([f["i"][k] - prev["i"][k] for k in range(3)]),
        tag8_4s16([f["rc"][k] - prev["rc"][k] for k in range(4)]),
        tag8_8svb([f["vbat"] - prev["vbat"], f["m"][0] - prev["m"][0], f["m"][1] - prev["m"][1]]),
        svb(f["g"][0] - avg("g", 0)), svb(f["g"][1] - avg("g", 1)), svb(f["g"][2] - avg("g", 2)),
    ])


def frames(n: int) -> list[dict]:
    rng = np.random.default_rng(3)
    out = []
    for k in range(n):
        out.append({
            "t": 1_000_000 + 625 * k + int(rng.integers(0, 5)),
            "i": [int(v) for v in rng.integers(-100, 100, 3)],
            "rc": [int(v) for v in rng.integers(-500, 500, 3)] + [int(rng.integers(1000, 2000))],
            "vbat": int(rng.integers(330, 420)),
            "m": [int(v) for v in rng.integers(150, 2047, 2)],
            "g": [int(v) for v in rng.integers(-2000, 2000, 3)],
        })
    return out


def arming(start: int, device: str = "A") -> bytes:
    frame = frames(1)[0]
    header = (HEADER + f"H DeviceUID:{device}\n").encode()
    return header + b"".join(
        i_frame(dict(frame, it=k * 4, t=(start + k) * 1_000_000)) for k in range(2)
    ) + b"E\xffEnd of log\x00\xff\xff"


def build_log(n: int = 9) -> tuple[bytes, list[dict]]:
    # An I interval of 4 and a P interval of 2 give frames at iterations 0 (I), 2 (P), 4 (I), 6 (P), and so on
    fs = frames(n)
    body = bytearray(HEADER.encode())
    body += b"S" + uvb(1) + uvb(0)
    for k, f in enumerate(fs):
        f["it"] = 2 * k
        if k % 2 == 0:
            body += i_frame(f)
        else:
            # After an I frame, both reference frames point to that I frame
            body += p_frame(f, fs[k - 1], fs[k - 1])
    body += b"E" + bytes([15]) + uvb(4)
    body += b"E\xffEnd of log\x00" + b"\xff" * 64
    return bytes(body), fs


def test_decode_synthetic_log() -> None:
    data, fs = build_log()
    log = decode_log(data)
    assert log.ended_cleanly
    assert not log.cut_tail
    assert log.corrupt_frames == 0
    assert len(log.main) == len(fs)
    assert list(log.column("loopIteration")) == [f["it"] for f in fs]
    assert list(log.column("time")) == [f["t"] for f in fs]
    for k in range(3):
        assert list(log.column(f"axisI[{k}]")) == [f["i"][k] for f in fs]
        assert list(log.column(f"gyroADC[{k}]")) == [f["g"][k] for f in fs]
    for k in range(4):
        assert list(log.column(f"rcCommand[{k}]")) == [f["rc"][k] for f in fs]
    assert list(log.column("vbatLatest")) == [f["vbat"] for f in fs]
    assert list(log.column("motor[1]")) == [f["m"][1] for f in fs]
    assert set(log.column("flightModeFlags")) == {1}
    assert [e.kind for e in log.events] == [15, 255]


@pytest.mark.parametrize("erased_bytes", [0, 128])
def test_power_cut_drops_incomplete_final_frame(erased_bytes: int) -> None:
    data, fs = build_log(8)
    last_frame = p_frame(fs[-1], fs[-2], fs[-2])
    end_events = data.rindex(b"E\x0f\x04E\xffEnd of log\x00")
    cut = end_events - len(last_frame) + len(last_frame) // 2
    log = decode_log(data[:cut] + b"\xff" * erased_bytes)

    assert log.corrupt_frames == 0
    assert log.cut_tail
    assert not log.ended_cleanly
    assert not to_flight(log).ended_cleanly
    np.testing.assert_array_equal(log.main, decode_log(data).main[:-1])


def test_split_and_deduplicate_files(tmp_path: Path) -> None:
    one, _ = build_log()
    (tmp_path / "all.bbl").write_bytes(one + one)
    logs = decode_file(tmp_path / "all.bbl")
    assert len(split_logs(one + one)) == 2
    assert len(logs) == 2
    assert np.array_equal(logs[0].main, logs[1].main)


def test_power_cycles_use_dump_order_even_after_deduplication(tmp_path: Path) -> None:
    a, b, dump = (tmp_path / name for name in ("a.bbl", "b.bbl", "all.bbl"))
    a.write_bytes(arming(20))
    b.write_bytes(arming(10))
    # Separate exports without overlapping clocks still sort by drone time.
    assert [f.start for f in load_cycles([a, b])[0]] == [10, 20]
    dump.write_bytes(arming(10) + arming(20) + arming(11) + arming(30) + arming(5))
    assert [[f.start for f in cycle] for cycle in load_cycles([a, dump, b])] == [[10, 20], [11, 30], [5]]

    b.write_bytes(arming(11) + arming(20))
    with pytest.raises(FpvError, match="log order"):
        load_cycles([dump, b])

    b.write_bytes(arming(20, "B"))
    with pytest.raises(FpvError, match="multiple drones"):
        load_cycles([a, b])  # Identical samples from different devices.


def test_overlapping_exports_require_known_order_and_device(tmp_path: Path) -> None:
    first, second = build_log(8)[0], build_log(9)[0]
    a, b = tmp_path / "a.bbl", tmp_path / "b.bbl"
    header = (HEADER + "H DeviceUID:A\n").encode()
    a.write_bytes(first.replace(HEADER.encode(), header))
    b.write_bytes(second.replace(HEADER.encode(), header))
    with pytest.raises(FpvError, match="complete flash dump"):
        load_cycles([a, b])
    a.write_bytes(first + second)
    with pytest.raises(FpvError, match="drone ID"):
        load_cycles([a])


def test_corrupt_bytes_resynchronise_on_next_i_frame() -> None:
    data, fs = build_log()
    start = data.index(b"I", len(HEADER))
    second_p = data.index(b"P", data.index(b"P", start) + 1)
    corrupted = data[:second_p] + b"\x00\x00" + data[second_p:]
    log = decode_log(corrupted)
    assert log.corrupt_frames >= 1
    times = list(log.column("time"))
    assert set(times) <= {f["t"] for f in fs}
    assert times == sorted(times)


def test_unsupported_data_version() -> None:
    data, _ = build_log()
    with pytest.raises(BlackboxError, match="Unsupported blackbox data version"):
        decode_log(data.replace(b"Data version:2", b"Data version:1"))
