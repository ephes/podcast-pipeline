import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline import transcript_chunker as chunker
from podcast_pipeline.entrypoints.draft_pipeline import _ingest_transcript
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
from tests.test_chunk_publication_processes import _initial


def test_chunk_artifacts_keep_exact_utf8_bytes_with_newline_translation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _initial(tmp_path, "fünf eins\nzwei drei vier sechs".encode())
    source = layout.transcript_dir / "transcript.txt"

    def translated_write(path: Path, content: str, *args: Any, **kwargs: Any) -> int:
        path.write_bytes(content.replace("\n", "\r\n").encode("utf-8"))
        return len(content)

    monkeypatch.setattr(Path, "write_text", translated_write)
    config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)
    chunker.write_transcript_chunks(layout=layout, transcript_path=source, config=config)

    directory = layout.transcript_chunks_dir
    manifest_bytes = (directory / "complete.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    for name, digest in manifest["files"].items():
        data = (directory / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest
        assert data.endswith(b"\n") and b"\r" not in data
    assert manifest_bytes.endswith(b"\n") and b"\r" not in manifest_bytes
    assert chunker.discover_complete_chunk_ids(layout, config=config) == [1, 2]


@pytest.mark.parametrize("member", ["chunk_0001.txt", "chunk_0001.json", "complete.json"])
def test_short_stage_write_preserves_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    layout = _initial(tmp_path, "fünf eins zwei drei vier sechs".encode())
    previous_config = chunker.ChunkerConfig(max_tokens=2, overlap_tokens=0)
    destination = layout.transcript_chunks_dir
    before = {path.name: path.read_bytes() for path in destination.iterdir()}
    write_bytes = Path.write_bytes

    def short_write(path: Path, data: bytes) -> int:
        if path.parent.name == "new" and path.name == member:
            data = data[:-2]
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", short_write)
    with pytest.raises(OSError, match=rf"Short write staging .*{member}"):
        chunker.write_transcript_chunks(
            layout=layout,
            transcript_path=layout.transcript_dir / "transcript.txt",
            config=chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0),
        )

    assert chunker.discover_complete_chunk_ids(layout, config=previous_config) == [1, 2, 3]
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == before
    assert not list(destination.parent.glob(".chunks-*"))


def test_alternate_transcript_requires_exact_canonical_bytes(tmp_path: Path) -> None:
    layout = _initial(tmp_path, b"one two three four five six\r\n")
    alternate = tmp_path / "alternate.txt"
    alternate.write_bytes(b"one two three four five six\n")
    previous_config = chunker.ChunkerConfig(max_tokens=2, overlap_tokens=0)
    config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)
    directory = layout.transcript_chunks_dir
    before = {path.name: path.read_bytes() for path in directory.iterdir()}

    with pytest.raises(chunker.ChunkSourceChangedError, match="canonical transcript"):
        chunker.write_transcript_chunks(layout=layout, transcript_path=alternate, config=config)

    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert chunker.discover_complete_chunk_ids(layout, config=previous_config) == [1, 2, 3]

    alternate.write_bytes((layout.transcript_dir / "transcript.txt").read_bytes())
    chunker.write_transcript_chunks(layout=layout, transcript_path=alternate, config=config)
    assert chunker.discover_complete_chunk_ids(layout, config=config) == [1, 2]


def test_failed_restore_preserves_publication_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _initial(tmp_path)
    destination = layout.transcript_chunks_dir
    before = {path.name: path.read_bytes() for path in destination.iterdir()}
    replace = chunker.os.replace
    promotion_error = OSError("promotion refused")
    config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)

    def fail_promotion_and_restore(source: Path, target: Path) -> None:
        if target == destination:
            if source.name == "new":
                raise promotion_error
            if source.name.startswith(".chunks-previous-"):
                raise OSError("restore refused")
        replace(source, target)

    monkeypatch.setattr(chunker.os, "replace", fail_promotion_and_restore)
    with pytest.raises(OSError) as failure:
        chunker.write_transcript_chunks(
            layout=layout, transcript_path=layout.transcript_dir / "transcript.txt", config=config
        )

    assert failure.value is promotion_error
    assert not destination.exists()
    (backup,) = layout.transcript_dir.glob(".chunks-previous-*")
    assert {path.name: path.read_bytes() for path in backup.iterdir()} == before
    assert any("restore refused" in note and str(backup) in note for note in failure.value.__notes__)


@pytest.mark.parametrize("warning_fails", [False, True], ids=["warning-logged", "warning-handler-fails"])
def test_postcommit_retirement_failure_returns_new_generation_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, warning_fails: bool
) -> None:
    layout = _initial(tmp_path)
    before = {p.name: p.read_bytes() for p in layout.transcript_chunks_dir.iterdir()}
    rmtree = chunker.shutil.rmtree
    attempted_warnings: list[logging.LogRecord] = []

    class FailingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            attempted_warnings.append(record)
            raise RuntimeError("warning sink failed")

    def fail_backup(path: Path, *args: object, **kwargs: object) -> None:
        if Path(path).name.startswith(".chunks-previous-"):
            raise OSError("private diagnostic sentinel")
        rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)
    with monkeypatch.context() as patch:
        patch.setattr(chunker.shutil, "rmtree", fail_backup)
        if warning_fails:
            patch.setattr(logging.getLogger(chunker.__name__), "handlers", [FailingHandler()])
        metas = chunker.write_transcript_chunks(
            layout=layout, transcript_path=layout.transcript_dir / "transcript.txt", config=config
        )
    assert [meta.chunk_id for meta in metas] == [1, 2]
    assert [layout.root / meta.text_relpath for meta in metas] == [
        layout.transcript_chunk_text_path(chunk_id) for chunk_id in (1, 2)
    ]
    assert chunker.discover_complete_chunk_ids(layout, config=config) == [1, 2]
    backups = list(layout.transcript_dir.glob(".chunks-previous-*"))
    assert len(backups) == 1
    assert {p.name: p.read_bytes() for p in backups[0].iterdir()} == before
    (warning,) = attempted_warnings if warning_fails else caplog.records
    message = warning.getMessage()
    assert "committed" in message and str(backups[0]) in message
    assert "private diagnostic sentinel" not in message
    # A later success retires only its own backup, never another generation's evidence.
    chunker.write_transcript_chunks(
        layout=layout, transcript_path=layout.transcript_dir / "transcript.txt", config=config
    )
    assert backups[0].exists()


@pytest.mark.parametrize("source_changed", [False, True], ids=["committed", "source-changed"])
def test_stage_cleanup_failure_preserves_publication_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, source_changed: bool
) -> None:
    layout = _initial(tmp_path)
    previous_config = chunker.ChunkerConfig(max_tokens=2, overlap_tokens=0)
    new_config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)
    source = layout.transcript_dir / "transcript.txt"
    rmtree = chunker.shutil.rmtree
    retained: list[Path] = []

    def fail_stage(path: Path, *args: Any, **kwargs: Any) -> None:
        stage = Path(path)
        if (
            stage.parent == layout.transcript_dir
            and stage.name.startswith(".chunks-")
            and not stage.name.startswith(".chunks-previous-")
        ):
            retained.append(stage)
            raise OSError("stage cleanup refused")
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(chunker.shutil, "rmtree", fail_stage)
    if source_changed:
        monkeypatch.setattr(chunker, "sha256_regular_utf8", lambda *args, **kwargs: "changed source digest")
        with pytest.raises(chunker.ChunkSourceChangedError, match="Transcript changed") as failure:
            chunker.write_transcript_chunks(layout=layout, transcript_path=source, config=new_config)
        (stage,) = retained
        assert any(str(stage) in note and "staging directory" in note for note in failure.value.__notes__)
        assert (stage / "new" / "complete.json").is_file()
        assert chunker.discover_complete_chunk_ids(layout, config=previous_config) == [1, 2, 3]
    else:
        metas = chunker.write_transcript_chunks(layout=layout, transcript_path=source, config=new_config)
        (stage,) = retained
        (warning,) = caplog.records
        assert "committed" in warning.getMessage() and str(stage) in warning.getMessage()
        assert stage.is_dir()
        assert [meta.chunk_id for meta in metas] == [1, 2]
        assert chunker.discover_complete_chunk_ids(layout, config=new_config) == [1, 2]


def test_transcript_ingest_retires_retained_backup_so_new_source_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _initial(tmp_path)
    store = EpisodeWorkspaceStore(layout.root)
    store.write_episode_yaml({"episode_id": "test"})
    rmtree = chunker.shutil.rmtree

    def fail_backup(path: Path, *args: object, **kwargs: object) -> None:
        if Path(path).name.startswith(".chunks-previous-"):
            raise OSError("cleanup refused")
        rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    config = chunker.ChunkerConfig(max_tokens=4, overlap_tokens=0)
    with monkeypatch.context() as patch:
        patch.setattr(chunker.shutil, "rmtree", fail_backup)
        chunker.write_transcript_chunks(
            layout=layout, transcript_path=layout.transcript_dir / "transcript.txt", config=config
        )
    assert len(list(layout.transcript_dir.glob(".chunks-previous-*"))) == 1

    source = tmp_path / "new_transcript.txt"
    source.write_text("alpha beta gamma delta epsilon")
    _ingest_transcript(store=store, transcript=source)

    assert not list(layout.transcript_dir.glob(".chunks-previous-*"))
    assert not layout.transcript_chunks_dir.exists()
    assert chunker.discover_complete_chunk_ids(layout, config=config) == []
    metas = chunker.write_transcript_chunks(
        layout=layout, transcript_path=layout.transcript_dir / "transcript.txt", config=config
    )
    assert [meta.chunk_id for meta in metas] == [1, 2]
    assert chunker.discover_complete_chunk_ids(layout, config=config) == [1, 2]
