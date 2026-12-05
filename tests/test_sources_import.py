import struct
from pathlib import Path

import pytest

from fpv_uploader import importer
from fpv_uploader.config import Config, render_description
from fpv_uploader.errors import FpvError
from fpv_uploader.msp import Msp, _crc8_dvb_s2
from fpv_uploader.sources import discover, output_name

from test_blackbox import build_log


def make_cfg(tmp_path: Path) -> Config:
    cfg = Config(videos_dir=tmp_path / "videos")
    cfg.videos_dir.mkdir()
    return cfg


def touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_discover_files_and_flight_folders(tmp_path: Path) -> None:
    cfg = make_cfg(tmp_path)
    touch(cfg.videos_dir / "PICT2.AVI")
    touch(cfg.videos_dir / "notes.txt")
    touch(cfg.videos_dir / "vol_b" / "PICT0001.AVI")
    touch(cfg.videos_dir / "vol_b" / "btfl_001.bbl")
    touch(cfg.videos_dir / "vol_b" / "padding.txt")
    touch(cfg.videos_dir / "vol_a" / "PICT0001.AVI")
    touch(cfg.videos_dir / "vol_a" / "PICT0002.AVI")
    (cfg.videos_dir / "vide").mkdir()

    sources, notes = discover(cfg)
    assert [(s.relative, len(s.logs)) for s in sources] == [
        ("PICT2.AVI", 0), ("vol_a/PICT0001.AVI", 0), ("vol_a/PICT0002.AVI", 0), ("vol_b/PICT0001.AVI", 1)]
    assert [s.output_name for s in sources] == ["PICT2", "vol_a_PICT0001", "vol_a_PICT0002", "vol_b_PICT0001"]
    assert notes == ["vide : aucun fichier vidéo, dossier ignoré"]
    assert output_name("vol_b/PICT0001.AVI") == "vol_b_PICT0001"


@pytest.mark.parametrize("videos", [0, 2])
def test_discover_rejects_inconsistent_flight_folder(tmp_path: Path, videos: int) -> None:
    cfg = make_cfg(tmp_path)
    touch(cfg.videos_dir / "PICT1.AVI")
    for k in range(videos):
        touch(cfg.videos_dir / "vol" / f"PICT000{k}.AVI")
    touch(cfg.videos_dir / "vol" / "btfl_001.bbl")
    with pytest.raises(FpvError, match="rien n'a été traité"):
        discover(cfg)


def test_description_places_chapters() -> None:
    cfg = Config()
    description = render_description(cfg, 25, [], "0:00 Intro\n0:12 Vol 1")
    assert description.endswith("\n\nChapters:\n0:00 Intro\n0:12 Vol 1\n")
    cfg.description_template = "{chapters}\n---\n{tracklist}"
    assert render_description(cfg, 25, [], "0:00 Intro").startswith("Chapters:\n0:00 Intro\n---")
    assert render_description(cfg, 25, []) == "\n---\n"


# ------------------------------------------------------------------------------------------- MSP et import
class FakeSerial:
    """Contrôleur Betaflight simulé : répond aux trames MSP v2 qu'on lui écrit."""

    def __init__(self, flash: bytes):
        self.flash = bytearray(flash)
        self.pending = bytearray()
        self.timeout = 2.0
        self.erased = False

    def reset_input_buffer(self) -> None:
        self.pending.clear()

    def close(self) -> None:
        pass

    def write(self, frame: bytes) -> None:
        assert frame[:3] == b"$X<"
        _, cmd, size = struct.unpack("<BHH", frame[3:8])
        payload = frame[8:8 + size]
        assert frame[8 + size] == _crc8_dvb_s2(frame[3:8 + size])
        if cmd == 2:
            reply = b"BTFL"
        elif cmd == 3:
            reply = bytes([26, 6, 0])
        elif cmd == 70:
            reply = struct.pack("<BIII", 3, 256, 16 << 20, len(self.flash))
        elif cmd == 71:
            address, length, _ = struct.unpack("<IHB", payload)
            data = bytes(self.flash[address:address + length])
            reply = struct.pack("<IHB", address, len(data), 0) + data
        elif cmd == 72:
            self.flash.clear()
            self.erased = True
            return  # pas de réponse pendant l'effacement
        else:
            raise AssertionError(cmd)
        header = struct.pack("<BHH", 0, cmd, len(reply))
        self.pending += b"$X>" + header + reply + bytes([_crc8_dvb_s2(header + reply)])

    def read(self, n: int) -> bytes:
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data


def fake_msp(flash: bytes) -> Msp:
    msp = Msp.__new__(Msp)
    msp.serial = FakeSerial(flash)
    msp.port = "COM9"
    return msp


def test_msp_download_and_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fpv_uploader.msp.time.sleep", lambda _: None)
    flash = bytes(range(256)) * 50
    msp = fake_msp(flash)
    assert msp.identify() == "BTFL 26.6.0"
    assert msp.flash_summary().used == len(flash)
    seen = []
    assert msp.download_flash(len(flash), lambda done, total: seen.append(done)) == flash
    assert seen[-1] == len(flash) and len(seen) == 4
    msp.erase_flash()
    assert msp.serial.erased and msp.flash_summary().used == 0


@pytest.fixture
def import_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = make_cfg(tmp_path)
    card = tmp_path / "card"
    video = touch(card / "DCIM" / "100DSCIM" / "PICT0001.AVI", b"video" * 1000)
    log, _ = build_log()
    msp = fake_msp(log)
    monkeypatch.setattr(importer, "find_flight_controller", lambda port: (msp, "BTFL 26.6.0"))
    monkeypatch.setattr("fpv_uploader.msp.time.sleep", lambda _: None)
    return cfg, card, video, msp, log


def test_import_copies_verifies_then_wipes(import_setup) -> None:
    cfg, card, video, msp, log = import_setup
    messages: list[str] = []
    folder = importer.run_import(cfg, card=card, out=messages.append)
    assert (folder / "PICT0001.AVI").read_bytes() == b"video" * 1000
    assert (folder / "blackbox.bbl").read_bytes() == log
    assert not video.exists()
    assert msp.serial.erased
    assert messages[-1] == f"Import terminé : {folder}"


def test_import_keep_leaves_sources(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    importer.run_import(cfg, card=card, keep=True, out=lambda _: None)
    assert video.exists()
    assert not msp.serial.erased


def test_import_refuses_several_videos(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    touch(video.with_name("PICT0002.AVI"))
    with pytest.raises(FpvError, match="plusieurs vidéos"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert video.exists() and not msp.serial.erased
    assert list(cfg.videos_dir.iterdir()) == []


def test_import_keeps_everything_when_copy_check_fails(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, card, video, msp, _ = import_setup
    monkeypatch.setattr(importer, "file_sha256", lambda path: "bad")
    with pytest.raises(FpvError, match="ne correspond pas"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert video.exists() and not msp.serial.erased


def test_import_failure_removes_incomplete_folder(import_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    # une copie interrompue ne doit pas laisser un dossier « journaux sans vidéo » qui bloquerait l'upload
    cfg, card, video, msp, _ = import_setup

    def broken_copy(source, destination, progress):
        raise FpvError("lecture de la carte SD impossible")

    monkeypatch.setattr(importer, "_copy_verified", broken_copy)
    with pytest.raises(FpvError, match="carte SD impossible"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert list(cfg.videos_dir.iterdir()) == []
    assert video.exists() and not msp.serial.erased


def test_import_without_video_keeps_nothing(import_setup) -> None:
    cfg, card, video, msp, _ = import_setup
    video.unlink()
    with pytest.raises(FpvError, match="Aucune vidéo"):
        importer.run_import(cfg, card=card, out=lambda _: None)
    assert list(cfg.videos_dir.iterdir()) == []
    assert not msp.serial.erased
