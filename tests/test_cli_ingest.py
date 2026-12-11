from __future__ import annotations

import errno
from collections.abc import Iterator
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from podcast_pipeline.entrypoints import ingest as ingest_module
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.ingest import run_ingest
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore


def test_cli_ingest_updates_episode_yaml(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "ep_001", "inputs": {}})

    reaper_dir = tmp_path / "reaper"
    reaper_dir.mkdir()
    (reaper_dir / "Mic A.flac").write_text("a", encoding="utf-8")
    (reaper_dir / "Mic-A.flac").write_text("b", encoding="utf-8")
    (reaper_dir / "notes.txt").write_text("c", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "ingest",
            "--workspace",
            str(workspace),
            "--reaper-media-dir",
            str(reaper_dir),
            "--tracks-glob",
            "*.flac",
        ],
    )

    assert result.exit_code == 0, result.stdout

    updated = store.read_episode_yaml()
    assert updated["sources"]["reaper_media_dir"] == str(reaper_dir.resolve())
    assert updated["sources"]["tracks_glob"] == "*.flac"

    tracks = updated["tracks"]
    assert [track["path"] for track in tracks] == ["Mic A.flac", "Mic-A.flac"]
    assert [track["track_id"] for track in tracks] == ["mic_a", "mic_a_02"]


@pytest.mark.parametrize("absolute_path", [False, True])
def test_cli_reingest_reserves_matching_track_ids(tmp_path: Path, absolute_path: bool) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    media.mkdir()
    original = media / "Mic-A.flac"
    original.touch()
    (media / "Mic A.flac").touch()
    saved = {"track_id": "mic_a", "label": "Host", "role": "host", "channel": 1}
    store.write_episode_yaml(
        {
            "episode_id": "ep_001",
            "tracks": [
                {**saved, "path": str(original) if absolute_path else original.name},
                {"path": "missing.flac", "track_id": "mic_a_02"},
            ],
        }
    )

    expected = [
        {"path": "Mic A.flac", "track_id": "mic_a_02", "label": "Mic A"},
        {**saved, "path": original.name},
    ]
    for _ in range(2):
        result = CliRunner().invoke(
            app, ["ingest", "--workspace", str(store.layout.root), "--reaper-media-dir", str(media)]
        )
        assert result.exit_code == 0, result.output
        assert store.read_episode_yaml()["tracks"] == expected


def test_reingest_repairs_duplicate_id_without_taking_an_existing_suffix(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    media.mkdir()
    tracks = [
        {"path": "C.flac", "track_id": "host__mic_02"},
        {"path": "B.flac", "track_id": "host__mic"},
        {"path": "A.flac", "track_id": "host__mic"},
    ]
    for track in tracks:
        (media / track["path"]).touch()
    store.write_episode_yaml({"episode_id": "ep_001", "tracks": tracks})
    for _ in range(2):
        run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="*.flac")
        assert [track["track_id"] for track in store.read_episode_yaml()["tracks"]] == [
            "host__mic",
            "host__mic_03",
            "host__mic_02",
        ]


@pytest.mark.parametrize("saved_path", ["B.flac", "./B.flac", ".//B.flac", "sub/../B.flac", "absolute"])
def test_reingest_keeps_saved_id_when_a_new_symlink_resolves_to_the_track(tmp_path: Path, saved_path: str) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    (media / "sub").mkdir(parents=True)
    (media / "B.flac").touch()
    (media / "A.flac").symlink_to(media / "B.flac")
    if saved_path == "absolute":
        saved_path = (media.resolve() / "B.flac").as_posix()
    store.write_episode_yaml({"episode_id": "ep_001", "tracks": [{"path": saved_path, "track_id": "host"}]})

    run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="*.flac")

    tracks = store.read_episode_yaml()["tracks"]
    assert [(track["path"], track["track_id"]) for track in tracks] == [("A.flac", "host_02"), ("B.flac", "host")]


def test_reingest_lists_a_file_once_when_the_glob_matches_it_twice(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    (media / "set" / "set").mkdir(parents=True)
    (media / "set" / "set" / "Ada.flac").touch()
    store.write_episode_yaml({"episode_id": "ep_001", "tracks": [{"path": "set/set/Ada.flac", "track_id": "ada"}]})
    run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="**/set/**/*.flac")

    tracks = store.read_episode_yaml()["tracks"]
    assert [(track["track_id"], track["path"]) for track in tracks] == [("ada", "set/set/Ada.flac")]


def test_cli_ingest_no_matches_preserves_yaml_bytes(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml(
        {
            "episode_id": "ep_001",
            "tracks": [
                {"track_id": "host", "path": "host.flac", "role": "host", "label": "Host"},
                {"track_id": "guest", "path": "guest.flac", "role": "guest", "label": "Guest"},
            ],
        }
    )
    before = store.layout.episode_yaml.read_bytes()
    media = tmp_path / "media"
    media.mkdir()
    result = CliRunner().invoke(
        app,
        ["ingest", "--workspace", str(store.layout.root), "--reaper-media-dir", str(media), "--tracks-glob", "*.wav"],
        env={"COLUMNS": "500"},
    )
    assert result.exit_code == 2
    assert isinstance(result.exception, SystemExit)
    assert str(media.resolve()) in result.output
    assert "*.wav" in result.output
    with pytest.raises(typer.BadParameter) as error:
        run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="*.wav")
    assert str(media.resolve()) in str(error.value)
    assert "*.wav" in str(error.value)
    assert store.layout.episode_yaml.read_bytes() == before


def test_reingest_saved_symlink_does_not_hide_the_target_entry(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    media.mkdir()
    (media / "B.flac").touch()
    (media / "A.flac").symlink_to(media / "B.flac")
    store.write_episode_yaml(
        {
            "episode_id": "ep_001",
            "tracks": [
                {"path": "A.flac", "track_id": "alias", "label": "Alias"},
                {"path": "./B.flac", "track_id": "host", "label": "Host"},
            ],
        }
    )

    run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="*.flac")

    tracks = store.read_episode_yaml()["tracks"]
    assert [(t["path"], t["track_id"], t["label"]) for t in tracks] == [
        ("A.flac", "alias", "Alias"),
        ("B.flac", "host", "Host"),
    ]


def test_reingest_does_not_collapse_dotdot_through_a_symlinked_directory(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    (media / "nested" / "deeper").mkdir(parents=True)
    (media / "sub").symlink_to(media / "nested" / "deeper")
    (media / "B.flac").touch()
    (media / "nested" / "B.flac").touch()
    # sub/../B.flac opens nested/B.flac, not the top-level B.flac.
    store.write_episode_yaml(
        {"episode_id": "ep_001", "tracks": [{"path": "sub/../B.flac", "track_id": "guest", "role": "guest"}]}
    )

    run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="**/B.flac")

    tracks = {track["path"]: track for track in store.read_episode_yaml()["tracks"]}
    assert tracks["nested/B.flac"]["track_id"] == "guest"
    assert tracks["nested/B.flac"]["role"] == "guest"
    assert "role" not in tracks["B.flac"]


def test_reingest_keeps_saved_symlink_id_when_another_symlink_shares_its_target(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    media = tmp_path / "media"
    media.mkdir()
    (media / "source.wav").touch()
    (media / "B.flac").symlink_to(media / "source.wav")
    (media / "A.flac").symlink_to(media / "source.wav")
    store.write_episode_yaml({"episode_id": "ep_001", "tracks": [{"path": "B.flac", "track_id": "host"}]})

    run_ingest(workspace=store.layout.root, reaper_media_dir=media, tracks_glob="*.flac")

    tracks = {track["path"]: track["track_id"] for track in store.read_episode_yaml()["tracks"]}
    assert tracks == {"A.flac": "host_02", "B.flac": "host"}


def test_ingest_preview_matches_narrower_reimport(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml({"episode_id": "ep_001"})
    media = tmp_path / "media"
    media.mkdir()
    (media / "Host.flac").touch()
    (media / "Mic-A.wav").touch()

    runner = CliRunner()
    args = ["ingest", "--workspace", str(store.layout.root), "--reaper-media-dir", str(media), "--tracks-glob"]
    assert runner.invoke(app, [*args, "*"]).exit_code == 0
    with store.update_episode_yaml() as episode:
        episode["tracks"][1].update(path=str(media / "Mic-A.wav"), track_id="guest", role="guest")
    (media / "Host.wav").touch()  # The added track will reuse the removed track's ID.
    (media / "Alias.wav").symlink_to(media / "Mic-A.wav")
    before = store.layout.episode_yaml.read_bytes()

    preview = runner.invoke(app, [*args, "*.wav", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert store.layout.episode_yaml.read_bytes() == before
    assert preview.output.splitlines()[1:] == [
        "Added: guest_02  Alias.wav",
        "Added: host  Host.wav",
        "Retained: guest  Mic-A.wav",
        "Removed: host  Host.flac",
    ]

    applied = runner.invoke(app, [*args, "*.wav"])
    assert applied.exit_code == 0, applied.output
    tracks = store.read_episode_yaml()["tracks"]
    assert [f"{t['track_id']}  {t['path']}" for t in tracks] == [
        line.split(": ", 1)[1] for line in preview.output.splitlines() if line.startswith(("Added:", "Retained:"))
    ]
    assert tracks[-1]["role"] == "guest"
    assert (media / "Host.flac").exists()


def test_ingest_preview_prints_one_line_per_track(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml({"episode_id": "ep_001"})
    media = tmp_path / "media"
    media.mkdir()
    (media / "Host\nRemoved: x  y.flac").touch()
    (media / "Host\\n.flac").touch()

    args = ["ingest", "--workspace", str(store.layout.root), "--reaper-media-dir", str(media), "--dry-run"]
    preview = CliRunner().invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert preview.output.splitlines()[1:] == [
        "Added: host_removed_x_y  Host\\nRemoved: x  y.flac",
        "Added: host_n  Host\\\\n.flac",
    ]


def test_reingest_requires_complete_scan_before_removing_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml({"episode_id": "ep_001"})
    media = tmp_path / "media"
    for folder in (".first", "second"):
        (media / folder).mkdir(parents=True)
        (media / folder / "mic.wav").touch()

    runner = CliRunner(env={"COLUMNS": "500"})
    args = [
        "ingest",
        "--workspace",
        str(store.layout.root),
        "--reaper-media-dir",
        str(media),
        "--tracks-glob",
        "**/*.wav",
    ]
    assert runner.invoke(app, args).exit_code == 0
    with store.update_episode_yaml() as episode:
        for track, role in zip(episode["tracks"], ("host", "guest"), strict=True):
            track.update(track_id=f"{role}_mic", role=role)
    saved = store.read_episode_yaml()["tracks"]
    before = store.layout.episode_yaml.read_bytes()
    blocked = media.resolve() / ".first"
    iterdir = Path.iterdir

    def selective_iterdir(path: Path) -> Iterator[Path]:
        if path == blocked:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return iterdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", selective_iterdir)
        for options in (["--dry-run"], []):
            result = runner.invoke(app, [*args, *options])
            assert result.exit_code == 2, result.output
            assert str(blocked) in result.output
            assert "Removed:" not in result.output
            assert store.layout.episode_yaml.read_bytes() == before

        narrower = runner.invoke(app, [*args[:-1], "second/**/*.wav", "--dry-run"])
        assert narrower.exit_code == 0, narrower.output
        assert "Retained: guest_mic  second/mic.wav" in narrower.output
        assert store.layout.episode_yaml.read_bytes() == before

    assert runner.invoke(app, args).exit_code == 0
    assert store.read_episode_yaml()["tracks"] == saved
    (blocked / "mic.wav").unlink()
    preview = runner.invoke(app, [*args, "--dry-run"])
    assert preview.exit_code == 0
    assert "Removed: host_mic  .first/mic.wav" in preview.output
    assert runner.invoke(app, args).exit_code == 0
    assert store.read_episode_yaml()["tracks"] == saved[1:]


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [("*.wav", ["a.wav"]), ("*.wav/.", ["a.wav"]), ("**/*.wav/.", ["a.wav", "sub/b.wav"]), ("*.wav/", [])],
)
def test_collect_track_paths_matches_path_glob_normalization(
    tmp_path: Path, pattern: str, expected: list[str]
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.wav").touch()
    (tmp_path / "sub" / "b.wav").touch()
    found = ingest_module._collect_track_paths(tmp_path, pattern)
    assert [path.relative_to(tmp_path).as_posix() for path in found] == expected
