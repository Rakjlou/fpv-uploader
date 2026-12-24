import os
import subprocess
import sys
from pathlib import Path

import pytest

from fpv_uploader.cli import main
from fpv_uploader.config import Config
from fpv_uploader.importer import ImportResult


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert "{run,render,publish,tracks,import,link,auth,playlists,tui}" in capsys.readouterr().out


def test_import_accepts_no_blackbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "custom config.yaml"
    config.write_text("{}", encoding="utf-8")
    card = tmp_path / "fake-card"

    def run_import(cfg, *, keep, no_blackbox, card, port, out, progress):
        assert keep and no_blackbox
        assert card == tmp_path / "fake-card"
        assert callable(out) and callable(progress)
        return ImportResult(tmp_path / "flight", needs_link=False)

    monkeypatch.setattr("fpv_uploader.importer.run_import", run_import)
    assert main(["import", "--no-blackbox", "--keep", "--sd", str(card), "--config", str(config)]) == 0


def test_import_prints_link_hint_with_custom_config(tmp_path, monkeypatch, capsys) -> None:
    config = tmp_path / "custom config.yaml"
    config.write_text("{}", encoding="utf-8")
    result = ImportResult(tmp_path / "flight", needs_link=True)
    monkeypatch.setattr("fpv_uploader.importer.run_import", lambda *args, **kwargs: result)

    assert main(["import", "--config", str(config)]) == 0
    quoted = f'"{config}"' if sys.platform == "win32" else f"'{config}'"
    assert f"fpv-uploader link flight --config {quoted}" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--unknown", "--dry-run"])
def test_invalid_arguments_return_error_code(capsys: pytest.CaptureFixture[str], option: str) -> None:
    assert main(["run", option]) == 1
    assert f"unrecognized arguments: {option}" in capsys.readouterr().err


def test_run_accepts_options_and_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    def run(cfg: Config, *, unlisted: bool, state_path: Path | None, observer) -> int:
        assert callable(observer.progress)
        assert cfg.state_file == tmp_path / "state.json"
        assert unlisted is True
        assert state_path == Path("other.json")
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.run", run)

    assert main(["run", "--unlisted", "--state", "other.json", "--config", str(path)]) == 0


@pytest.mark.parametrize("force", [False, True])
def test_render_accepts_state_and_custom_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("{}", encoding="utf-8")

    def render(cfg: Config, *, state_path: Path | None, observer, **kwargs) -> int:
        assert callable(observer.progress)
        assert cfg.state_file == tmp_path / "state.json"
        assert kwargs["force"] is force
        assert state_path == Path("x.json")
        assert cfg.trim_idle is True
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.render", render)

    args = ["render", "--state", "x.json", "--config", str(path)]
    if force:
        args.append("--force")
    assert main(args) == 0


def test_publish_accepts_options_and_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("start_index: 42\n", encoding="utf-8")

    def publish(cfg: Config, *, unlisted: bool, state_path: Path | None, observer) -> int:
        assert cfg.start_index == 42
        assert unlisted is True
        assert state_path == Path("other.json")
        observer.stage("UPLOAD")
        observer.progress(8, 8)
        return 0

    monkeypatch.setattr("fpv_uploader.cli.pipeline.publish", publish)
    assert main(["publish", "--unlisted", "--state", "other.json", "--config", str(path)]) == 0
    assert "YouTube upload: 100%" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["run", "render", "publish"])
def test_no_trim_overrides_config(command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("trim_idle: true\n", encoding="utf-8")

    def invoke(cfg: Config, **kwargs) -> int:
        assert cfg.trim_idle is False
        return 0

    monkeypatch.setattr(f"fpv_uploader.cli.pipeline.{command}", invoke)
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
