import os
import subprocess
import sys
from pathlib import Path

import pytest

from fpv_uploader.cli import main
from fpv_uploader.config import Config


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert "{run,render,tracks,import,auth,playlists,tui}" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--unknown", "--dry-run"])
def test_invalid_arguments_return_error_code(capsys: pytest.CaptureFixture[str], option: str) -> None:
    assert main(["run", option]) == 1
    assert f"unrecognized arguments: {option}" in capsys.readouterr().err


def test_run_accepts_options_and_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    def run(cfg: Config, *, dry_run: bool, unlisted: bool, state_path: Path | None, progress) -> int:
        assert callable(progress)
        assert cfg.state_file == tmp_path / "state.json"
        assert dry_run is False
        assert unlisted is True
        assert state_path == Path("other.json")
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.run", run)

    assert main(["run", "--unlisted", "--state", "other.json", "--config", str(path)]) == 0


def test_render_accepts_state_and_custom_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    def run(cfg: Config, *, dry_run: bool, unlisted: bool, state_path: Path | None, progress) -> int:
        assert callable(progress)
        assert cfg.state_file == tmp_path / "state.json"
        assert dry_run is True
        assert unlisted is False
        assert state_path == Path("x.json")
        assert cfg.trim_idle is True
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.run", run)

    assert main(["render", "--state", "x.json", "--config", str(path)]) == 0


@pytest.mark.parametrize("command", ["run", "render"])
def test_no_trim_overrides_config(command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("trim_idle: true\n", encoding="utf-8")

    def run(cfg: Config, **kwargs) -> int:
        assert cfg.trim_idle is False
        assert kwargs["dry_run"] is (command == "render")
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.run", run)
    assert main([command, "--no-trim", "--config", str(path)]) == 0


def test_render_validates_tracks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    (tmp_path / "tracks").mkdir()
    (tmp_path / "tracks.yaml").write_text("tracks: []\n", encoding="utf-8")
    monkeypatch.setattr("fpv_uploader.pipeline.resolve_binaries", lambda cfg: (Path("ffmpeg"), Path("ffprobe")))

    assert main(["render", "--config", str(config)]) == 1
    assert "No usable tracks" in capsys.readouterr().err


@pytest.mark.parametrize("debug", [False, True])
def test_config_error_uses_stderr_and_debug_controls_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], debug: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    argv = ["--debug", "run"] if debug else ["run"]

    assert main(argv) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Copy config.example.yaml to config.yaml." in output.err
    assert ("Traceback" in output.err) is debug


def test_redirected_config_error_uses_utf8(tmp_path: Path) -> None:
    config = tmp_path / "missing-→.yaml"
    result = subprocess.run(
        [sys.executable, "-m", "fpv_uploader.cli", "render", "--config", str(config)],
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True,
    )

    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr.decode("utf-8").splitlines() == [
        f"Configuration file missing ({config}). Copy config.example.yaml to config.yaml."
    ]
