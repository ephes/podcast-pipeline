from __future__ import annotations

import errno
import json
import re
import shutil
import warnings
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from podcast_pipeline import recorder_zip
from podcast_pipeline.auphonic_payload import build_auphonic_payload
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.produce import produce_lock
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, atomic_write_text

Manifest = dict[str, Any]
SESSION = "5e551011000000000000000000000001"
ADA = "ada00000000000000000000000000001"
BEN = "ben00000000000000000000000000001"
BEN_AGAIN = "ben00000000000000000000000000002"
CLEO = "c1e00000000000000000000000000001"
ORIGIN = 1_790_000_000_000_000_000


def _wav(pcm: bytes, *, rate: int = 48_000) -> bytes:
    fmt = b"".join(
        n.to_bytes(size, "little") for n, size in ((1, 2), (1, 2), (rate, 4), (rate * 3, 4), (3, 2), (24, 2))
    )
    padding = len(pcm) % 2
    return (
        b"RIFF"
        + (36 + len(pcm) + padding).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + fmt
        + b"data"
        + len(pcm).to_bytes(4, "little")
        + pcm
        + bytes(padding)
    )


def _rf64(pcm: bytes) -> bytes:
    plain = _wav(pcm)
    sizes = b"".join(n.to_bytes(8, "little") for n in (72 + len(pcm), len(pcm), len(pcm) // 3)) + bytes(4)
    unset = b"\xff" * 4
    return b"RF64" + unset + b"WAVEds64" + (28).to_bytes(4, "little") + sizes + plain[12:40] + unset + plain[44:]


def _track(take: str, participant: str, name: str, joined: int, pcm: bytes, **extra: Any) -> Manifest:
    """One track with every field the recorder's finalize.go writes."""
    return {
        "takeId": take,
        "participantId": participant,
        "displayName": name,
        "masterKey": f"masters/{SESSION}/{take}.wav",
        "joinedAtUnixNano": ORIGIN + joined,
        "clockOffsetNanos": -1200,
        "startOffsetNanos": joined,
        "pcmBytes": len(pcm),
        "measuredSampleRateHz": 48000.12,
        "driftPpm": 2.5,
        "captureAnchorUnixNano": ORIGIN + joined,
        "driftMeasured": True,
        "timingMarkCount": 12,
        **extra,
    }


PCM = {ADA: b"\x01\x02\x03" * 4801, BEN: b"\x04\x05\x06" * 2000, BEN_AGAIN: bytes(9000) + b"\x07\x08\x09" * 3001}


def _manifest() -> Manifest:
    gaps = [
        {"startFrame": 960, "estimatedLossFrames": 43200, "filledFrames": 40320, "exportFrame": 480},
        {"startFrame": 1920, "estimatedLossFrames": 1920, "filledFrames": 0, "exportFrame": 1920},
    ]
    omitted = [{"exportFrame": 3000, "durationNanos": 32_390_500_000_000}]
    return {
        "schemaVersion": 2,
        "sessionId": SESSION,
        "clockOriginUnixNano": ORIGIN,
        "sampleRate": 48000,
        "bitDepth": 24,
        "channels": 1,
        # Finalize sorts by the random take ID, not by time.
        "tracks": [
            _track(BEN_AGAIN, "p3", "Ben", 9_000, PCM[BEN_AGAIN], omittedSilence=omitted),
            _track(ADA, "p1", "Ada Müller", 1_000, PCM[ADA], audioGaps=gaps, audioGapsOmitted=7),
            _track(BEN, "p2", "Ben", 2_000, PCM[BEN]),
        ],
        "emptyTakes": [{"takeId": CLEO, "participantId": "p4", "displayName": "Cleo"}],
    }


def _files(manifest: Manifest) -> dict[str, bytes]:
    names = {"Ada Müller": "Ada-M-ller", "Ben": "Ben"}
    return {
        f"{names.get(track['displayName'], 'track')}-{track['takeId']}.wav": _wav(PCM[track["takeId"]])
        for track in manifest["tracks"]
    }


def _write_zip(path: Path, manifest: Manifest | bytes, files: dict[str, bytes]) -> Path:
    raw = manifest if isinstance(manifest, bytes) else json.dumps(manifest, ensure_ascii=False).encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", raw)
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def _export(path: Path, change: Callable[[Manifest], None] | None = None) -> Path:
    manifest = _manifest()
    if change is not None:
        change(manifest)
    return _write_zip(path, manifest, _files(manifest))


@pytest.fixture
def store(tmp_path: Path) -> EpisodeWorkspaceStore:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml({"episode_id": "ep_001", "inputs": {}})
    return store


def _ingest(store: EpisodeWorkspaceStore, *args: str | Path) -> Result:
    command = ["ingest", "--workspace", str(store.layout.root), *map(str, args)]
    return CliRunner().invoke(app, command, env={"COLUMNS": "400"})


def _ingested(store: EpisodeWorkspaceStore, *args: str | Path) -> str:
    result = _ingest(store, *args)
    assert result.exit_code == 0, result.output
    return result.output


def _snapshot(store: EpisodeWorkspaceStore) -> dict[str, tuple[bytes, int]]:
    root = store.layout.root
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file() and path.name != ".produce.lock"
    }


def test_ingest_unpacks_tracks_and_describes_the_recording(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = _export(tmp_path / "session.zip")

    output = _ingested(store, "--recorder-zip", source)

    episode = store.read_episode_yaml()
    directory = episode["sources"]["recorder_dir"]
    assert re.fullmatch(r"recorder/recording-[0-9a-f]{12}", directory)
    assert episode["sources"]["recorder_session_id"] == SESSION
    assert episode["tracks"] == [
        {
            "track_id": track_id,
            "label": label,
            "path": f"{directory}/{name}-{take}.wav",
            "recorder_take_id": take,
        }
        for track_id, label, name, take in (
            ("ada_mueller", "Ada Müller", "Ada-M-ller", ADA),
            ("ben", "Ben", "Ben", BEN),
            ("ben_take_2", "Ben (take 2)", "Ben", BEN_AGAIN),
        )
    ]
    root = store.layout.root
    assert [(root / track["path"]).read_bytes() for track in episode["tracks"]] == [
        _wav(PCM[take]) for take in (ADA, BEN, BEN_AGAIN)
    ]
    with zipfile.ZipFile(source) as archive:
        assert (root / directory / "manifest.json").read_bytes() == archive.read("manifest.json")

    findings = [
        "Several takes: Ben has 2 tracks",
        "Ada Müller at 0:00:00.010: up to 0.900 s of sound missing, filled with 0.840 s of silence",
        "Ada Müller at 0:00:00.040: up to 0.040 s of sound missing, not filled with silence",
        "Ada Müller has 7 more, shorter ones that the recorder did not list",
        "Ben (take 2) from 0:00:00.062 on was recorded 8:59:50.500 later than the file says",
        "Cleo joined without recording anything",
    ]
    notes = (root / directory / "recording.md").read_text(encoding="utf-8")
    for finding in findings:
        assert finding in output
        assert finding in notes


def test_ingested_tracks_feed_produce(
    tmp_path: Path, store: EpisodeWorkspaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    _ingested(store, "--recorder-zip", _export(tmp_path / "session.zip"))
    root = store.layout.root

    episode = {**store.read_episode_yaml(), "auphonic": {"preset": "multi"}}
    inputs = build_auphonic_payload(episode_yaml=episode, workspace=root)["multi_input_files"]

    assert [entry["id"] for entry in inputs] == ["ada_mueller", "ben", "ben_take_2"]
    assert all(Path(entry["input_file"]).is_file() for entry in inputs)


def test_same_zip_changes_nothing(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = _export(tmp_path / "session.zip")
    _ingested(store, "--recorder-zip", source)
    # Comments and removed tracks are the producer's; a rewrite would lose them.
    text = store.layout.episode_yaml.read_text(encoding="utf-8")
    atomic_write_text(store.layout.episode_yaml, "# mine\n" + text[: text.index("- label: Ben (take 2)")])
    before = _snapshot(store)

    output = _ingested(store, "--recorder-zip", source)

    assert "episode.yaml is unchanged." in output
    assert "(not used)  Ben" in output
    assert "Omitted silence: Ben (take 2) (not used) from" in output
    assert _snapshot(store) == before


def test_same_zip_restores_a_missing_file(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = _export(tmp_path / "session.zip")
    _ingested(store, "--recorder-zip", source)
    yaml_before = store.layout.episode_yaml.read_bytes()
    edited = store.layout.root / store.read_episode_yaml()["tracks"][1]["path"]
    edited.write_bytes(b"cut by hand")
    missing = store.layout.root / store.read_episode_yaml()["tracks"][0]["path"]
    missing.unlink()

    output = _ingested(store, "--recorder-zip", source)

    assert "Missing files were unpacked again" in output
    assert f"left as it is: {edited.name}" in output
    assert edited.read_bytes() == b"cut by hand"

    assert missing.read_bytes() == _wav(PCM[ADA])
    assert store.layout.episode_yaml.read_bytes() == yaml_before


def test_new_export_of_the_session_keeps_manual_changes(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    with store.update_episode_yaml() as episode:
        old_dir = episode["sources"]["recorder_dir"]
        episode["tracks"][0] |= {"track_id": "host", "label": "Ada", "role": "host", "mic": "SM7"}
        episode["tracks"].append({"track_id": "ben_02", "path": "jingle.wav", "role": "music"})

    def change(manifest: Manifest) -> None:
        manifest["tracks"] = [track for track in manifest["tracks"] if track["takeId"] != BEN]
        manifest["tracks"][0]["driftPpm"] = 2.51

    output = _ingested(store, "--recorder-zip", _export(tmp_path / "new.zip", change))

    episode = store.read_episode_yaml()
    new_dir = episode["sources"]["recorder_dir"]
    assert new_dir != old_dir
    assert episode["tracks"] == [
        {
            "track_id": "host",
            "label": "Ada",
            "role": "host",
            "mic": "SM7",
            "path": f"{new_dir}/Ada-M-ller-{ADA}.wav",
            "recorder_take_id": ADA,
        },
        {
            "track_id": "ben_take_2",
            "label": "Ben (take 2)",
            "path": f"{new_dir}/Ben-{BEN_AGAIN}.wav",
            "recorder_take_id": BEN_AGAIN,
        },
        {"track_id": "ben_02", "path": "jingle.wav", "role": "music"},
    ]
    assert "Omitted silence: Ben (take 2) from" in output
    assert "Gap: Ada at 0:00:00.010" in output
    assert f"Removed: ben  {old_dir}/Ben-{BEN}.wav" in output
    assert "Kept: ben_02  jingle.wav" in output


def test_new_export_leaves_the_old_directory_alone(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    old_dir = store.read_episode_yaml()["sources"]["recorder_dir"]
    directory = store.layout.root / old_dir
    (directory / f"Schnitt-Ada-M-ller-{ADA}.wav").write_bytes(b"own cut")  # named like a file of the export
    (directory / f"Ben-{BEN}.wav").write_bytes(b"cut in place")
    (store.layout.root / "reference.wav").symlink_to(directory / f"Ada-M-ller-{ADA}.wav")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}

    new = _export(tmp_path / "new.zip", lambda manifest: manifest["tracks"][0].update(driftPpm=2.51))
    output = _ingested(store, "--recorder-zip", new)

    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert (store.layout.root / "reference.wav").read_bytes() == _wav(PCM[ADA])
    assert f"The previous recording stays in {old_dir}. Delete it" in output
    assert "previous recording" not in _ingested(store, "--recorder-zip", new)


def test_same_zip_reports_swapped_and_edited_files(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = tmp_path / "session.zip"
    manifest = _manifest()
    files = _files(manifest)
    ada, ben, ben_again = f"Ada-M-ller-{ADA}.wav", f"Ben-{BEN}.wav", f"Ben-{BEN_AGAIN}.wav"
    files[ben] = _wav(b"\x04\x05\x06" * 4801)  # as long as Ada's
    _write_zip(source, manifest, files)
    assert "Changed since" not in _ingested(store, "--recorder-zip", source)
    directory = store.layout.root / store.read_episode_yaml()["sources"]["recorder_dir"]
    (directory / ada).write_bytes(files[ben])
    (directory / ben).write_bytes(files[ada])
    louder = bytes(len(files[ben_again]))
    (directory / ben_again).write_bytes(louder)

    output = _ingested(store, "--recorder-zip", source)

    assert f"left as it is: {ada} (it has the audio of {ben}; were the files swapped?)" in output
    assert f"left as it is: {ben} (it has the audio of {ada}; were the files swapped?)" in output
    assert f"left as it is: {ben_again}\n" in output
    assert (directory / ben_again).read_bytes() == louder


def test_other_session_is_refused_unless_requested(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    old_dir = store.read_episode_yaml()["sources"]["recorder_dir"]
    with store.update_episode_yaml() as episode:
        episode["tracks"][0]["label"] = "Host"
    before = _snapshot(store)
    other = _export(tmp_path / "other.zip", lambda manifest: manifest.update(sessionId="other"))

    for extra in ([], ["--dry-run"]):
        refused = _ingest(store, "--recorder-zip", other, *extra)
        assert refused.exit_code == 2
        assert "another recorder session" in refused.output
        assert _snapshot(store) == before

    _ingested(store, "--recorder-zip", other, "--replace-tracks")

    episode = store.read_episode_yaml()
    assert episode["sources"]["recorder_session_id"] == "other"
    assert [track["label"] for track in episode["tracks"]] == ["Ada Müller", "Ben", "Ben (take 2)"]
    assert (store.layout.root / old_dir / "manifest.json").exists()  # another recording is never deleted


def test_tracks_of_a_reaper_folder_are_refused_unless_requested(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = _export(tmp_path / "session.zip")
    _ingested(store, "--recorder-zip", source)
    stems = tmp_path / "stems"
    stems.mkdir()
    (stems / "ada.flac").write_bytes(b"cut")
    _ingested(store, "--reaper-media-dir", stems)
    before = _snapshot(store)

    refused = _ingest(store, "--recorder-zip", source)
    assert refused.exit_code == 2
    assert "Pass --replace-tracks" in refused.output
    assert _snapshot(store) == before

    assert "Removed: ada  ada.flac" in _ingested(store, "--recorder-zip", source, "--replace-tracks")
    episode = store.read_episode_yaml()
    assert set(episode["sources"]) == {"recorder_dir", "recorder_session_id"}
    assert len(episode["tracks"]) == 3


def test_dry_run_writes_nothing(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    output = _ingested(store, "--recorder-zip", _export(tmp_path / "session.zip"), "--dry-run")

    assert "ada_mueller" in output
    assert "Dry run: nothing was written." in output
    assert [path.name for path in store.layout.root.iterdir()] == ["episode.yaml"]


def _set(key: str, value: object) -> Callable[[Manifest, dict[str, bytes]], None]:
    return lambda manifest, files: manifest.update({key: value})


def _rename(name: str, take: str = BEN) -> Callable[[Manifest, dict[str, bytes]], None]:
    def change(manifest: Manifest, files: dict[str, bytes]) -> None:
        files[name] = files.pop(f"Ben-{take}.wav")

    return change


def _take_id(value: str) -> Callable[[Manifest, dict[str, bytes]], None]:
    def change(manifest: Manifest, files: dict[str, bytes]) -> None:
        manifest["tracks"][2]["takeId"] = value
        files[f"Ben-{value}.wav"] = files.pop(f"Ben-{BEN}.wav")

    return change


def _content(data: bytes) -> Callable[[Manifest, dict[str, bytes]], None]:
    return lambda manifest, files: files.update({f"Ben-{BEN}.wav": data})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set("schemaVersion", 3), "schemaVersion 3"),
        (_set("schemaVersion", True), "schemaVersion True"),
        (_set("sampleRate", 44100), "48000 Hz"),
        (_set("tracks", []), "no track with audio"),
        (_set("tracks", [{"takeId": ADA}]), "not a recorder manifest"),
        (lambda manifest, files: manifest["tracks"].append(manifest["tracks"][0]), "lists a take twice"),
        (lambda manifest, files: files.pop(f"Ben-{BEN}.wav"), "has no WAV"),
        (lambda manifest, files: files.update({"Dana-1.wav": _wav(b"")}), "does not list: 'Dana-1.wav'"),
        (lambda manifest, files: files.update({f"B-{BEN}.wav": _wav(b"")}), "has several WAVs"),
        (_rename(f"../../Ben-{BEN}.wav"), "Unsafe file name"),
        (_rename(f"/tmp/Ben-{BEN}.wav"), "Unsafe file name"),
        (_rename(f"..\\Ben-{BEN}.wav"), "Unsafe file name"),
        (_take_id("../escape"), "not a recorder manifest"),
        (_content(b"no audio"), "is not a WAV file"),
        (_content(_wav(PCM[BEN], rate=44100)), "is not 48000 Hz"),
        (_content(_wav(PCM[BEN])[:-30]), "not as long as its header says"),
        (_content(_wav(PCM[BEN])[:40]), "has no audio data"),
    ],
)
def test_unusable_export_leaves_the_workspace_alone(
    tmp_path: Path,
    store: EpisodeWorkspaceStore,
    change: Callable[[Manifest, dict[str, bytes]], None],
    message: str,
) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    before = _snapshot(store)
    manifest = _manifest()
    files = _files(manifest)
    change(manifest, files)

    result = _ingest(store, "--recorder-zip", _write_zip(tmp_path / "bad.zip", manifest, files))

    assert result.exit_code == 2, result.output
    assert message in result.output
    assert _snapshot(store) == before
    assert {path.name for path in tmp_path.iterdir()} == {"old.zip", "bad.zip", "workspace"}


@pytest.mark.parametrize("damage", ["audio", "cut", "two manifests"])
def test_damaged_zip_leaves_the_workspace_alone(tmp_path: Path, store: EpisodeWorkspaceStore, damage: str) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    before = _snapshot(store)
    manifest = _manifest()
    manifest["tracks"][0]["driftPpm"] = 2.51
    source = tmp_path / "bad.zip"
    if damage == "audio":
        with zipfile.ZipFile(source, "w") as archive:  # stored, so that one changed byte only breaks the CRC
            archive.writestr("manifest.json", json.dumps(manifest))
            for name, data in _files(manifest).items():
                archive.writestr(name, data)
        raw = bytearray(source.read_bytes())
        raw[raw.rindex(PCM[BEN][-9:])] ^= 1
        source.write_bytes(raw)
    else:
        _write_zip(source, manifest, _files(manifest))
        if damage == "cut":
            source.write_bytes(source.read_bytes()[:-200])
        else:
            with warnings.catch_warnings(), zipfile.ZipFile(source, "a") as archive:
                warnings.simplefilter("ignore")
                archive.writestr("manifest.json", "{}")

    result = _ingest(store, "--recorder-zip", source)

    assert result.exit_code == 2, result.output
    assert _snapshot(store) == before


@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()])
def test_interrupted_unpacking_leaves_the_workspace_alone(
    tmp_path: Path, store: EpisodeWorkspaceStore, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip"))
    old_dir = store.read_episode_yaml()["sources"]["recorder_dir"]
    before = _snapshot(store)
    source = _export(tmp_path / "new.zip", lambda manifest: manifest["tracks"][0].update(driftPpm=2.51))
    copied: list[IO[bytes]] = []

    def fail_at_second(source: IO[bytes], target: IO[bytes]) -> None:
        if copied:
            target.write(source.read(10))
            raise error
        copied.append(target)
        shutil.copyfileobj(source, target)

    monkeypatch.setattr(recorder_zip, "_copy", fail_at_second)
    assert _ingest(store, "--recorder-zip", source).exit_code != 0
    assert _snapshot(store) == before

    monkeypatch.undo()
    (store.layout.root / "recorder" / ".incoming-killed").mkdir()  # kill -9 leaves its directory behind
    _ingested(store, "--recorder-zip", source)
    assert Path(store.read_episode_yaml()["sources"]["recorder_dir"]) != Path(old_dir)
    assert not list((store.layout.root / "recorder").glob(".*"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_too_little_space_is_reported_before_unpacking(
    tmp_path: Path, store: EpisodeWorkspaceStore, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=1000))
    before = _snapshot(store)

    result = _ingest(store, "--recorder-zip", _export(tmp_path / "s.zip"), *(["--dry-run"] if dry_run else []))

    assert result.exit_code == 2
    assert "Not enough space" in result.output
    assert _snapshot(store) == before


def test_ingest_waits_for_a_running_production(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    source = _export(tmp_path / "session.zip")
    with produce_lock(store):
        result = _ingest(store, "--recorder-zip", source)
    assert result.exit_code == 2
    assert "is running" in result.output
    assert "tracks" not in store.read_episode_yaml()


def test_rf64_and_many_gaps(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    second = 48_000
    gaps = [
        {"startFrame": n * second, "estimatedLossFrames": 480, "filledFrames": 480, "exportFrame": n * second}
        for n in range(12)
    ]
    # Longer than ten seconds: the recorder leaves it open, the export fills it in front of the chunk.
    gaps[1] |= {"startFrame": second + 100, "estimatedLossFrames": 15 * second, "filledFrames": 0}
    manifest = _manifest()
    manifest["tracks"] = [
        _track(
            BEN,
            "p2",
            "李",
            0,
            PCM[BEN],
            audioGaps=gaps,
            segments=[
                {"startFrame": 0, "wallOffsetNanos": 0},
                {"startFrame": second, "wallOffsetNanos": 15_000_000_000},
            ],
        )
    ]
    source = _write_zip(tmp_path / "long.zip", manifest, {f"track-{BEN}.wav": _rf64(PCM[BEN])})

    output = _ingested(store, "--recorder-zip", source)

    episode = store.read_episode_yaml()
    assert [(track["track_id"], track["label"]) for track in episode["tracks"]] == [("track", "李")]
    assert "the export inserted about 15.000 s of silence 0.002 s before this place" in output
    assert output.count("Gap: 李") == 10
    assert "李 has 2 more, see recording.md" in output
    notes = (store.layout.root / episode["sources"]["recorder_dir"] / "recording.md").read_text(encoding="utf-8")
    assert notes.count("Gap: 李") == 12


def test_findings_tell_equal_labels_apart(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    def only_later_take(manifest: Manifest) -> None:
        manifest["tracks"] = [track for track in manifest["tracks"] if track["takeId"] != BEN]

    _ingested(store, "--recorder-zip", _export(tmp_path / "old.zip", only_later_take))

    output = _ingested(store, "--recorder-zip", _export(tmp_path / "new.zip"))

    assert [track["track_id"] for track in store.read_episode_yaml()["tracks"]] == ["ada_mueller", "ben_02", "ben"]
    assert "Omitted silence: Ben (ben) from" in output


def test_silence_of_a_reload_is_not_counted_for_a_gap_nearby(tmp_path: Path, store: EpisodeWorkspaceStore) -> None:
    second = 48_000

    def change(manifest: Manifest) -> None:
        # The page was reloaded at 10 s. Two seconds of sound later, 40 ms are missing.
        manifest["tracks"][1] |= {
            "audioGaps": [
                {"startFrame": 12 * second, "estimatedLossFrames": 1920, "filledFrames": 0, "exportFrame": 14 * second}
            ],
            "segments": [
                {"startFrame": 0, "wallOffsetNanos": 0},
                {"startFrame": 10 * second, "wallOffsetNanos": 2_000_000_000},
            ],
        }

    output = _ingested(store, "--recorder-zip", _export(tmp_path / "session.zip", change))

    assert (
        "Ada Müller at 0:00:14.000: up to 0.040 s of sound missing, not filled with silence by the recorder; "
        "the export inserted about 2.000 s of silence 2.000 s before this place, "
        "for this gap or for another break such as a reloaded page"
    ) in output


@pytest.mark.parametrize("where", ["global", "episode", "single", "broken", "own"])
def test_restart_is_only_recommended_if_it_uploads_the_tracks(
    tmp_path: Path, store: EpisodeWorkspaceStore, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    config = tmp_path / "config.yaml"
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    old = {"tracks": [{"id": "old", "path": "old.wav"}]}
    cases: dict[str, tuple[Manifest, Manifest, str]] = {
        "global": (old, {}, f"auphonic.tracks in {config}"),
        "episode": ({}, old, "auphonic.tracks in episode.yaml"),
        "single": ({"mode": "single_track"}, {"input_file": "old.wav"}, f"auphonic.mode in {config}"),
        "broken": ({}, {"input_file": "old.wav"}, "auphonic.input_file is set"),
        "own": (old, {"tracks": None}, ""),
    }
    global_section, episode_section, setting = cases[where]
    config.write_text(json.dumps({"auphonic": {"preset": "multi", **global_section}}), encoding="utf-8")
    with store.update_episode_yaml() as episode:
        episode["auphonic"] = episode_section
    atomic_write_text(
        store.layout.state_json,
        json.dumps({"schema_version": 1, "episode_id": "ep_001", "root_dir": ".", "auphonic_production_uuid": "abc"}),
    )
    source = _export(tmp_path / "session.zip")

    preview = _ingested(store, "--recorder-zip", source, "--dry-run")
    output = _ingested(store, "--recorder-zip", source)

    assert "still has the previous tracks" in output
    if where == "own":
        assert "`podcast produce --restart` starts a new (paid) one with these." in output
        payload = build_auphonic_payload(episode_yaml=store.read_episode_yaml(), workspace=store.layout.root)
        assert [entry["id"] for entry in payload["multi_input_files"]] == ["ada_mueller", "ben", "ben_take_2"]
        return
    assert "--restart" not in output
    assert "Do not restart it yet" in output
    for text in (preview, output):
        assert setting in text
    if where != "broken":
        assert f"not these tracks: {store.layout.root.resolve() / 'old.wav'}" in output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Pass either"),
        (["--recorder-zip", "{zip}", "--reaper-media-dir", "{dir}"], "Pass either"),
        (["--recorder-zip", "{zip}", "--tracks-glob", "*.wav"], "--tracks-glob only"),
        (["--reaper-media-dir", "{dir}", "--replace-tracks"], "--replace-tracks only"),
    ],
)
def test_options_that_do_not_fit_together(
    tmp_path: Path, store: EpisodeWorkspaceStore, args: list[str], message: str
) -> None:
    source = _export(tmp_path / "session.zip")
    result = _ingest(store, *(arg.format(zip=source, dir=tmp_path) for arg in args))
    assert result.exit_code == 2
    assert message in result.output
