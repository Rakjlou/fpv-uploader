from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace

import pytest

from fpv_uploader.config import (
    Config, ConfigError, load_config, parse_title_number, render_description, render_title, title_lines, update_config,
)


def test_load_example(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_bytes(example.read_bytes())
    cfg = load_config(path)

    defaults = tmp_path / "defaults.yaml"
    defaults.write_text("{}", encoding="utf-8")
    assert cfg == load_config(defaults)
    assert cfg.crossfade_seconds == 5
    assert cfg.overlay_style == "osd"
    assert cfg.trim_idle is True
    assert cfg.video_extensions == [".avi"]
    assert cfg.playlist_id is None
    assert cfg.thumbnail_title == "Tiny Whoop Sessions"
    assert render_title(cfg, cfg.start_index) == "Air75II - Flight #25"
    tracks = [
        SimpleNamespace(title="First", artist="Artist A"),
        SimpleNamespace(title="Second", artist="Artist B"),
    ]
    assert render_description(cfg, 25, tracks) == "Music:\n- First — Artist A\n- Second — Artist B\n"


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_update_example_preserves_other_bytes_and_mode(tmp_path: Path, ending: bytes) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    original = example.read_bytes().replace(b"\n", ending)
    path = tmp_path / "settings.yaml"
    path.write_bytes(original)
    path.chmod(0o640)
    mode = S_IMODE(path.stat().st_mode)

    update_config(path, {"start_index": 40, "title_template": "Flight {n}", "description_template": "{tracklist}\n"})

    assert path.read_bytes() == (
        original.replace(b"start_index: 25", b"start_index: 40")
        .replace(b'"Air75II - Flight #{n}"', b'"Flight {n}"')
        .replace(ending.join((b"|", b"  Music:", b"  {tracklist}")), b'"{tracklist}\\n"')
    )
    assert S_IMODE(path.stat().st_mode) == mode
    cfg = load_config(path)
    assert (cfg.start_index, cfg.title_template, cfg.description_template) == (40, "Flight {n}", "{tracklist}\n")


@pytest.mark.parametrize(("original", "expected"), [
    (b"", b"trim_idle: false\n"),
    (b"# initial comment", b"# initial comment\ntrim_idle: false\n"),
    (b"# first\r\nstart_index: 42 # last", b"# first\r\nstart_index: 42 # last\r\ntrim_idle: false\r\n"),
    (b"---\n# empty document\n...\n", b"---\n# empty document\ntrim_idle: false\n...\n"),
    (b"{} # last\n", b"{trim_idle: false} # last\n"),
])
def test_update_appends_a_missing_key(tmp_path: Path, original: bytes, expected: bytes) -> None:
    path = tmp_path / "settings.yaml"
    path.write_bytes(original)
    update_config(path, {"trim_idle": False})
    assert path.read_bytes() == expected
    assert load_config(path).trim_idle is False


def test_update_keeps_comments_when_editing_scalars(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_bytes(
        b"description_template: >-  # keep header\r\n"
        b"  Music {n}\r\n\r\n"
        b"video_extensions:\r\n# keep before\r\n- .avi  # keep within\r\n- .mov\r\n"
        b"playlist_id: # keep empty\r\n"
    )
    update_config(path, {"description_template": "New {n}", "playlist_id": "42"})
    assert path.read_bytes() == (
        b'description_template: "New {n}"  # keep header\r\n\r\n'
        b"video_extensions:\r\n# keep before\r\n- .avi  # keep within\r\n- .mov\r\n"
        b'playlist_id: "42" # keep empty\r\n'
    )
    assert load_config(path).video_extensions == [".avi", ".mov"]


@pytest.mark.parametrize("changes", [
    {"start_index": 42, "trim_idle": "false"},
    {"start_index": 42, "title_template": "Flight {unknown}"},
    {"start_index": 42, "unknown": True},
    {"start_index": 42, "video_extensions": [".mp4"]},
])
def test_update_invalid_config_leaves_original_in_place(tmp_path: Path, changes: dict) -> None:
    path = tmp_path / "settings.yaml"
    original = b"# keep me\r\nstart_index: 25\r\n"
    path.write_bytes(original)
    inode = path.stat().st_ino
    with pytest.raises(ConfigError):
        update_config(path, changes)
    assert path.read_bytes() == original
    assert path.stat().st_ino == inode
    assert list(tmp_path.iterdir()) == [path]


def test_current_overlay_style(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("overlay_style: current", encoding="utf-8")
    assert load_config(path).overlay_style == "current"


def test_trim_idle_can_be_disabled(tmp_path: Path) -> None:
    path = tmp_path / "custom.yaml"
    path.write_text("trim_idle: false\n", encoding="utf-8")
    assert load_config(path).trim_idle is False


def test_missing_config(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"Copy config\.example\.yaml to config\.yaml"):
        load_config(tmp_path / "config.yaml")


def test_unknown_config_key(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("unknown_key: value", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"Unknown configuration key.*unknown_key"):
        load_config(path)


def test_config_paths_are_relative_to_the_config_directory(tmp_path: Path) -> None:
    folder = tmp_path / "settings"
    folder.mkdir()
    path = folder / "config.yaml"
    absolute = tmp_path / "bin" / "ffprobe.exe"
    path.write_text(
        f"videos_dir: ../custom-videos\nffmpeg_path: tools/ffmpeg.exe\nffprobe_path: '{absolute.as_posix()}'\n",
        encoding="utf-8",
    )
    cfg = load_config(path)

    assert cfg.videos_dir == tmp_path / "custom-videos"
    assert cfg.tracks_file == folder / "tracks.yaml"
    assert cfg.state_file == folder / "state.json"
    assert cfg.ffmpeg_path == folder / "tools" / "ffmpeg.exe"
    assert cfg.ffprobe_path == absolute


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("video_extensions", "[.avi, 1]"),
        ("videos_dir", "null"),
        ("ffmpeg_path", "42"),
        ("playlist_id", "42"),
        ("category_id", "22"),
        ("notify_subscribers", '"true"'),
        ("start_index", "true"),
        ("start_index", "0"),
        ("audio_mode", "shuffle"),
        ("overlay_style", "unknown"),
        ("trim_idle", '"false"'),
        ("crossfade_seconds", "-0.1"),
        ("crossfade_seconds", "false"),
        ("fade_out_seconds", "-1"),
        ("aspect", '"4/3"'),
        ("aspect", '"4_0:30"'),
        ("aspect", '"4:0"'),
        ("aspect", '"-4:3"'),
        ("aspect", '"0:3"'),
    ],
)
def test_invalid_config_values(tmp_path: Path, key: str, value: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"{key}: {value}", encoding="utf-8")
    with pytest.raises(ConfigError, match=key):
        load_config(path)


@pytest.mark.parametrize(
    ("key", "template"),
    [
        ("title_template", "{tracklist}"),
        ("title_template", "{n:{unknown}}"),
        ("description_template", "{title}"),
        ("tracklist_line", "{n}"),
    ],
)
def test_unknown_template_key(tmp_path: Path, key: str, template: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f'{key}: "{template}"', encoding="utf-8")
    with pytest.raises(ConfigError, match=rf"Unknown template key.*{key}"):
        load_config(path)


def test_title_character_limit() -> None:
    assert render_title(Config(title_template="©" * 100), 1) == "©" * 100
    with pytest.raises(ConfigError, match="100 characters"):
        render_title(Config(title_template="©" * 101), 1)


def test_thumbnail_title_wraps_and_uppercases() -> None:
    assert title_lines(Config()) == ["TINY WHOOP", "SESSIONS"]


@pytest.mark.parametrize(
    ("title", "message"),
    [("WHOOP!", "cannot draw"), ("ABCDEFGHIJK", "10 characters"), ("SEVEN EIGHT ELEVEN", "2 lines")],
)
def test_thumbnail_title_rejects_unsupported_text(tmp_path: Path, title: str, message: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f'thumbnail_title: "{title}"', encoding="utf-8")
    with pytest.raises(ConfigError, match=f"thumbnail_title.*{message}"):
        load_config(path)


def test_parse_title_number_with_default_template() -> None:
    cfg = Config()

    assert parse_title_number(cfg, "Air75II - Flight #25") == 25
    assert parse_title_number(cfg, "Air75II - Flight #25 (reupload)") == 25
    assert parse_title_number(cfg, "Air75II - Flight #47 - Acting on impulse") == 47
    assert parse_title_number(cfg, "Air75II - flight #6") == 6
    assert parse_title_number(cfg, "Air75II - Flight #55 - x") == 55
    assert parse_title_number(cfg, "Other drone - Flight #3") is None
    assert parse_title_number(cfg, "Private video") is None


@pytest.mark.parametrize("template", ["Flight #{n:03d}", "Flight {{x}} #{n}", "Air75II. (Flight #{n})", "Flight #{n}1"])
def test_parse_title_number_from_rendered_title(template: str) -> None:
    cfg = Config(title_template=template)
    assert parse_title_number(cfg, render_title(cfg, 7)) == 7


def test_parse_title_number_matches_literal_characters() -> None:
    cfg = Config(title_template="Air75II. (Flight #{n})")
    assert parse_title_number(cfg, "Air75IIx (Flight #7)") is None
    assert parse_title_number(Config(title_template="Flight"), "Flight") is None


def test_description_utf8_byte_limit() -> None:
    assert render_description(Config(description_template="©" * 2500), 1, []) == "©" * 2500
    with pytest.raises(ConfigError, match="5000 UTF-8 bytes"):
        render_description(Config(description_template="©" * 2501), 1, [])


@pytest.mark.parametrize("character", ["<", ">"])
def test_angle_brackets_are_forbidden_in_rendered_metadata(character: str) -> None:
    with pytest.raises(ConfigError, match="disallowed character"):
        render_title(Config(title_template=f"Flight {character}{{n}}"), 1)

    with pytest.raises(ConfigError, match="disallowed character"):
        render_description(Config(), 1, [SimpleNamespace(title=character, artist="Artist")])
