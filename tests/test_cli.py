from pathlib import Path

import pytest

from fpv_uploader.cli import main


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert "{run,tracks,auth,playlists}" in capsys.readouterr().out


def test_invalid_arguments_return_error_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--unknown"]) == 1
    assert "--unknown" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [["run", "--dry-run", "--unlisted", "--state", "other.json"], ["auth"], ["playlists"]],
)
def test_subcommands_load_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("fpv_uploader.cli.load_tracks", lambda cfg: [])
    monkeypatch.setattr("fpv_uploader.cli.validate_tracks", lambda cfg, tracks: [])

    assert main([*command, "--config", str(path)]) == 1
    output = capsys.readouterr()
    assert output.out == "pas encore implémenté\n"
    assert output.err == ""


def test_run_dry_run_validates_tracks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    (tmp_path / "tracks").mkdir()
    (tmp_path / "tracks.yaml").write_text("tracks: []\n", encoding="utf-8")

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
