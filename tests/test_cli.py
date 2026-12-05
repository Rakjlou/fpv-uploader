from pathlib import Path

import pytest

from fpv_uploader.cli import main
from fpv_uploader.config import Config


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert "{run,tracks,import,auth,playlists}" in capsys.readouterr().out


def test_invalid_arguments_return_error_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--unknown"]) == 1
    assert "--unknown" in capsys.readouterr().err


def test_run_accepts_options_and_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    def run(cfg: Config, *, dry_run: bool, unlisted: bool, state_path: Path | None, progress) -> int:
        assert callable(progress)
        assert cfg.state_file == tmp_path / "state.json"
        assert dry_run and unlisted
        assert state_path == Path("other.json")
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.run", run)

    assert main(["run", "--dry-run", "--unlisted", "--state", "other.json", "--config", str(path)]) == 0


def test_run_dry_run_validates_tracks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    (tmp_path / "tracks").mkdir()
    (tmp_path / "tracks.yaml").write_text("tracks: []\n", encoding="utf-8")
    monkeypatch.setattr("fpv_uploader.pipeline.resolve_binaries", lambda cfg: (Path("ffmpeg"), Path("ffprobe")))

    assert main(["run", "--dry-run", "--config", str(config)]) == 1
    assert "Aucun morceau utilisable" in capsys.readouterr().err


@pytest.mark.parametrize("debug", [False, True])
def test_config_error_uses_stderr_and_debug_controls_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], debug: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    argv = ["--debug", "run"] if debug else ["run"]

    assert main(argv) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Copiez config.example.yaml en config.yaml." in output.err
    assert ("Traceback" in output.err) is debug
