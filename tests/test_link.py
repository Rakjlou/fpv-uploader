import subprocess
from pathlib import Path

import numpy as np
import pytest

from fpv_uploader import link
from fpv_uploader.blackbox import decode_file, decode_log
from fpv_uploader.cli import main
from fpv_uploader.config import Config
from fpv_uploader.errors import FpvError
from fpv_uploader.flightdata import load_cycles
from fpv_uploader.sources import discover

from test_blackbox import HEADER, arming
from test_sources_import import touch


@pytest.fixture
def imported(tmp_path: Path):
    cfg = Config(videos_dir=tmp_path / "videos", done_dir=tmp_path / "done")
    folder = cfg.videos_dir / "flight"
    videos = [touch(folder / f"PICT{number}.AVI", str(number).encode()) for number in (1, 2, 10)]
    logs = [arming(start) for start in (10, 20, 9, 12, 21, 28, 33)]
    dump = touch(folder / "original.BFL", b"\xff" * 10 + b"".join(logs))
    return cfg, folder, videos, logs, dump


def test_link_listing_returns_data_and_cli_prints_it(
    tmp_path: Path, imported, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, folder, paths, _, _ = imported
    config = touch(tmp_path / "test.yaml", b"{}")
    ffprobe = Path("unused-ffprobe")
    monkeypatch.setattr(link, "resolve_ffprobe", lambda cfg: ffprobe)

    def duration(probe, path):
        assert probe == ffprobe
        return float(path.read_bytes())

    monkeypatch.setattr(link, "video_duration", duration)
    videos, logs = link.inspect_folder(cfg, folder.name)
    assert [(video.path, video.duration) for video in videos] == list(zip(paths, [1.0, 2.0, 10.0]))
    assert [(log.number, log.power_cycle, log.duration) for log in logs] == [
        (n, 1 if n < 3 else 2, 1.0) for n in range(1, 8)
    ]
    assert logs[0].max_throttle is not None
    assert main(["link", str(folder), "--config", str(config)]) == 0
    output = capsys.readouterr().out
    assert "PICT10.AVI: 10.00 s" in output
    assert f"3: power cycle 2, 1.00 s, max throttle {logs[2].max_throttle:.0%}" in output
    assert not cfg.done_dir.exists()


def test_link_splits_exact_bytes_in_flash_order_and_discover_accepts_result(
    tmp_path: Path, imported, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, folder, videos, logs, dump = imported
    original_bytes = dump.read_bytes()
    inodes = [video.stat().st_ino for video in videos]
    archive_inode = dump.stat().st_ino
    touch(folder / ".DS_Store")
    touch(folder / ".metadata" / "hidden.txt")
    with pytest.raises(FpvError, match="fpv-uploader link flight"):
        discover(cfg)

    rename = Path.rename
    moved = []

    def checked_rename(path, target):
        assert (cfg.videos_dir / "flight_1" / "blackbox.bbl").read_bytes() == b"".join(logs[:3])
        assert (cfg.videos_dir / "flight_2" / "blackbox.bbl").read_bytes() == logs[2] + logs[3] + logs[5]
        moved.append(path)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", checked_rename)
    config = touch(tmp_path / "test.yaml", b"{}")
    assert main([
        "link", folder.name, "pict2.aVi=6,4,3", "PICT10=none", "pict1=1-3", "--config", str(config),
    ]) == 0
    assert moved == [*videos, dump]
    assert not folder.exists()
    archived = cfg.done_dir / folder.name / dump.name
    assert archived.stat().st_ino == archive_inode
    assert archived.read_bytes() == original_bytes
    assert "Logs linked to no video: 5, 7" in capsys.readouterr().out

    sources, _ = discover(cfg)
    assert [source.relative for source in sources] == [
        "flight_1/PICT1.AVI", "flight_2/PICT2.AVI", "flight_3/PICT10.AVI",
    ]
    assert [source.video.stat().st_ino for source in sources] == inodes
    assert not sources[-1].logs
    for source, indices in zip(sources[:2], [(0, 1, 2), (2, 3, 5)], strict=True):
        decoded = decode_file(source.logs[0])
        assert len(decoded) == len(indices)
        for flight, index in zip(decoded, indices, strict=True):
            np.testing.assert_array_equal(flight.main, decode_log(logs[index]).main)
    cycles = load_cycles(sources[0].logs, out=lambda _: None)
    assert [[flight.start for flight in cycle] for cycle in cycles] == [[10, 20], [9]]


def test_link_keeps_remaining_visible_files(imported) -> None:
    cfg, folder, _, _, dump = imported
    notes = touch(folder / "notes.txt")
    result = link.apply_links(cfg, folder, [("PICT1", []), ("PICT2", []), ("PICT10", [])])
    assert (result.archive / dump.name).is_file()
    assert result.unlinked == list(range(1, 8))
    assert list(folder.iterdir()) == [notes]


def test_link_reads_video_duration_and_accepts_a_path_outside_videos_dir(
    tmp_path: Path, ffmpeg_binaries: tuple[Path, Path],
) -> None:
    ffmpeg, ffprobe = ffmpeg_binaries
    cfg = Config(videos_dir=tmp_path / "videos", done_dir=tmp_path / "done", ffprobe_path=ffprobe)
    folder = tmp_path / "old flight"
    folder.mkdir()
    video = folder / "test video.AVI"
    subprocess.run([
        str(ffmpeg), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=30",
        "-t", "1.5", "-c:v", "mjpeg", str(video),
    ], check=True)
    log = arming(10).replace(b"rcCommand[", b"unusedRC[")
    touch(folder / "blackbox.bbl", log)

    videos, logs = link.inspect_folder(cfg, folder)
    assert videos == [link.VideoInfo(video, 1.5)]
    assert logs == [link.LogInfo(1, 1, 1.0, None)]
    result = link.apply_links(cfg, folder, [("test video", [1])])
    assert (result.folders[0] / video.name).is_file()
    assert (result.archive / "blackbox.bbl").read_bytes() == log
    assert not folder.exists()


@pytest.mark.parametrize(
    "assignments, error",
    [
        (["PICT1=1", "PICT2=2"], "Missing video assignments"),
        (["OTHER=1"], "Unknown video"),
        (["PICT1=8"], "out of range"),
        (["PICT1=0"], "out of range"),
        (["PICT1=1-100000000000000000000000"], "out of range"),
        (["PICT1=-1"], "Invalid log number or range"),
        (["PICT1=1,"], "Invalid log number or range"),
        (["PICT1=2-1"], "Invalid log number or range"),
        (["PICT1=bad"], "Invalid log number or range"),
        (["PICT1=１"], "Invalid log number or range"),
        (["PICT1"], "Invalid assignment"),
        (["PICT1="], "Invalid assignment"),
        (["=1"], "Invalid assignment"),
        (["PICT1=1", "PICT1=2"], "mentioned more than once"),
        (["PICT1=1", "pict1.avi=2"], "mentioned more than once"),
    ],
)
def test_link_cli_refuses_invalid_mappings(
    tmp_path: Path, imported, capsys: pytest.CaptureFixture[str], assignments: list[str], error: str,
) -> None:
    cfg, folder, videos, _, dump = imported
    config = touch(tmp_path / "test.yaml", b"{}")
    assert main(["link", folder.name, *assignments, "--config", str(config)]) == 1
    assert error in capsys.readouterr().err
    assert set(folder.iterdir()) == {*videos, dump}
    assert list(cfg.videos_dir.iterdir()) == [folder]
    assert not cfg.done_dir.exists()


@pytest.mark.parametrize("condition", ["no dump", "two dumps", "no videos", "no usable logs", "ambiguous stem"])
def test_link_refuses_invalid_folder_contents(imported, condition: str) -> None:
    cfg, folder, videos, _, dump = imported
    mapping = [("PICT1", [1]), ("PICT2", [2]), ("PICT10", [])]
    if condition == "no dump":
        dump.unlink()
        error = "exactly one blackbox log file"
    elif condition == "two dumps":
        touch(folder / "other.bbl", dump.read_bytes())
        error = "exactly one blackbox log file"
    elif condition == "no videos":
        for video in videos:
            video.unlink()
        error = "contains no videos"
    elif condition == "no usable logs":
        dump.write_bytes(HEADER.encode())
        error = "no usable blackbox logs"
    else:
        cfg.video_extensions.append(".mov")
        touch(folder / "PICT1.MOV")
        error = "Ambiguous video"
    before = set(folder.iterdir())
    with pytest.raises(FpvError, match=error):
        link.apply_links(cfg, folder, mapping)
    assert set(folder.iterdir()) == before
    assert list(cfg.videos_dir.iterdir()) == [folder]
    assert not cfg.done_dir.exists()


@pytest.mark.parametrize("existing", ["video folder", "archive folder", "dangling symlink"])
def test_link_refuses_existing_targets(imported, existing: str) -> None:
    cfg, folder, videos, _, dump = imported
    target = cfg.done_dir / folder.name if existing == "archive folder" else cfg.videos_dir / "flight_2"
    if existing == "dangling symlink":
        try:
            target.symlink_to(target.with_name("absent"))
        except OSError:
            pytest.skip("Creating symlinks is not permitted on this system.")
    else:
        sentinel = touch(target / "keep")
    with pytest.raises(FpvError, match="Target already exists"):
        link.apply_links(cfg, folder, [("PICT1", [1]), ("PICT2", [2]), ("PICT10", [])])
    assert set(folder.iterdir()) == {*videos, dump}
    assert not (cfg.videos_dir / "flight_1").exists()
    if existing != "dangling symlink":
        assert sentinel.read_bytes() == b"x"


@pytest.mark.parametrize("failure", ["write logs", "move video", "archive dump", "remove old folder"])
def test_link_rolls_back_on_failure(imported, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    cfg, folder, videos, _, dump = imported
    original = {path: path.read_bytes() for path in [*videos, dump]}
    rename = Path.rename
    open_file = Path.open

    def rename_or_fail(path, target):
        if (failure == "move video" and path == videos[1]) or (failure == "archive dump" and path == dump):
            raise OSError("test rename failure")
        return rename(path, target)

    def open_or_fail(path, mode="r", *args, **kwargs):
        if failure == "write logs" and mode == "xb" and path.parent.name == "flight_2":
            raise OSError("test write failure")
        return open_file(path, mode, *args, **kwargs)

    def fail_removal(path):
        assert path == folder and not dump.exists()
        assert (cfg.done_dir / folder.name / dump.name).exists()
        raise OSError("test cleanup failure")

    monkeypatch.setattr(Path, "rename", rename_or_fail)
    monkeypatch.setattr(Path, "open", open_or_fail)
    if failure == "remove old folder":
        monkeypatch.setattr(link, "_remove_empty_input", fail_removal)
    with pytest.raises(FpvError, match="test .* failure"):
        link.apply_links(cfg, folder, [("PICT1", [1]), ("PICT2", [2]), ("PICT10", [])])
    assert {path: path.read_bytes() for path in folder.iterdir()} == original
    assert list(cfg.videos_dir.iterdir()) == [folder]
    assert not (cfg.done_dir / folder.name).exists()
