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
    [["run", "--dry-run", "--unlisted", "--state", "other.json"], ["tracks", "sync"], ["auth"], ["playlists"]],
)
def test_subcommands_load_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    assert main([*command, "--config", str(path)]) == 1
    output = capsys.readouterr()
    assert output.out == "pas encore implémenté\n"
    assert output.err == ""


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
