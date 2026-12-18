import json
import subprocess
from array import array
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.reaper import audio
from podcast_pipeline.reaper.audit import audit
from podcast_pipeline.reaper.precut import precut
from podcast_pipeline.reaper.rpp import Item, Project

RPP = """<REAPER_PROJECT 0.1
  MARKER 9 6 "Inside" 0 0 1 B
  MARKER 10 14 "Later" 0 0 1 B
  <PROJBAY
    ITEM 1 "/old/a.wav" a.wav
    <DATA
      POSITION 99
      <SOURCE WAVE
        FILE "/old/a.wav"
      >
    >
  >
  <TRACK
    <ITEM
      POSITION 0
      LENGTH 20
      FADEIN 1 0.01
      FADEOUT 1 0.01
      IGUID {A}
      IID 1
      SOFFS 2
      PLAYRATE 1 1 0
      GUID {B}
      <SOURCE FLAC
        FILE "Recordings/one.flac"
      >
    >
  >
  <TRACK
    <ITEM
      POSITION 4
      LENGTH 5
      SOFFS 3
      <SOURCE WAVE
        FILE "{absolute}"
      >
    >
    <ITEM
      POSITION 5
      LENGTH 1
      <SOURCE WAVE
        FILE "{absolute}"
      >
    >
  >
>
"""
PLAN = """
cuts:
- {start: 5, end: 7, fixed: true, reason: Suche}
pauses:
- {start: 10, end: 14, keep: 2, reason: Pause}
candidates:
- {start: 15, end: 17, reason: Später}
chapters:
- {start: 18, title: Ende}
"""


@pytest.fixture
def episode(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "REAPER Media" / "pp_08" / "pp_08.RPP"
    media = project.parent / "Recordings"
    media.mkdir(parents=True)
    (media / "one.flac").touch()
    other = media / "two voices.wav"
    other.touch()
    project.write_bytes(RPP.replace("{absolute}", str(other)).replace("\n", "\r\n").encode())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "cuts.yaml").write_text(PLAN)
    return workspace, project, project.with_name("pp_08_original-ungeschnitten.RPP")


def _fake_preview(items: list[Item], clips: list[tuple[float, float]], path: Path) -> None:
    path.write_text(json.dumps(clips))


def test_install_and_recut(episode: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, project, backup = episode
    raw = project.read_bytes()
    monkeypatch.setattr(audio, "preview", _fake_preview)
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stderr=b"")):
        result = CliRunner().invoke(
            app, ["precut", "--workspace", str(workspace), "--project", str(project), "--install"]
        )
        assert result.exit_code == 0, result.output
        assert backup.read_bytes() == raw
        assert b"\r\n" in project.read_bytes()
        text = project.read_text()
        parsed = Project.parse(project.parent, text)
        assert [(i.start, i.end, i.offset) for i in parsed.items] == [
            (0.0, 5.0, 2.0),
            (5.0, 9.0, 9.0),
            (9.0, 16.0, 15.0),
            (4.0, 5.0, 3.0),
            (5.0, 7.0, 6.0),
        ]
        assert [m[1] for m in parsed.markers.values()] == [5.0, 10.0, 14.0, 5.0, 9.0]
        assert 'MARKER 12 5.000000000 "_SCHNITT 1: Suche"' in text
        assert "_PAUSE 2" in text
        assert "POSITION 99" in text and 'FILE "/old/a.wav"' in text
        assert 'FILE "Recordings/two voices.wav"' in text and str(project.parent) not in text
        assert "IID" not in text and "{A}" not in text and "{B}" not in text
        assert len({line for line in text.splitlines() if "GUID" in line}) == 6
        assert text.count("FADEIN 1 0.02") == text.count("FADEOUT 1 0.02") == 5
        out = workspace / "precut"
        data = json.loads((out / "vorschnitt.json").read_text())
        assert data["keeps"] == [[0, 5], [7, 11], [13, 20]]
        assert data["candidates"][0]["new_start"] == 11
        assert json.loads((out / "kandidaten_vorhoeren.mp3").read_text()) == [[7, 16]]
        assert json.loads((out / "schnitte_vorhoeren.mp3").read_text()) == [[0, 11], [3, 15]]
        assert "Später" in (out / "vorschnitt.md").read_text()
        assert not list(workspace.rglob("*.RPP"))
        (workspace / "new.json").write_text('{"cuts":[{"start":1,"end":2,"fixed":true,"reason":"New"}]}')
        precut(workspace, project, Path("new.json"), install=True)
        assert backup.read_bytes() == raw and "_PAUSE" not in project.read_text()
        assert max(i.end for i in Project.parse(project.parent, project.read_text()).items) == 19
        assert not (out / "kandidaten_vorhoeren.mp3").exists()


def test_preview_only_and_dry_run(episode: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, project, backup = episode
    raw = project.read_bytes()
    monkeypatch.setattr(audio, "preview", _fake_preview)
    (workspace / "cuts.yaml").write_text("candidates: [{start: 1, end: 5, reason: Frage}]")
    args = ["precut", "--workspace", str(workspace), "--project", str(project)]
    result = CliRunner().invoke(app, [*args, "--dry-run"])
    assert result.exit_code == 0 and "Frage" in result.output
    assert not (workspace / "precut").exists()
    assert CliRunner().invoke(app, args).exit_code == 0
    assert (workspace / "precut/kandidaten_vorhoeren.mp3").exists()
    assert not backup.exists() and project.read_bytes() == raw


@pytest.mark.parametrize(
    "plan",
    [
        "cuts: [{start: 5, end: 4, reason: bad}]",
        "candidates: [{start: 1, end: 21, reason: bad}]",
        "cuts: [{start: .nan, end: 3, reason: bad}]",
        "pauses: [{start: 1, end: 2, keep: 2, reason: bad}]",
        PLAN.replace("start: 15", "start: 6"),
        PLAN.replace("fixed: true", "fixd: true"),
    ],
)
def test_bad_plan(episode: tuple[Path, Path, Path], plan: str) -> None:
    workspace, project, _ = episode
    (workspace / "cuts.yaml").write_text(plan)
    with pytest.raises(ValueError):
        precut(workspace, project, Path("cuts.yaml"), dry_run=True)


def test_fixed_start_recheck_overlap(episode: tuple[Path, Path, Path]) -> None:
    workspace, project, _ = episode
    (workspace / "cuts.yaml").write_text(
        PLAN.replace("fixed: true", "fixed: start").replace("start: 15", "start: 14.5")
    )
    with patch.object(audio, "snap", return_value=11.2) as snap, pytest.raises(ValueError, match="overlap"):
        precut(workspace, project, Path("cuts.yaml"), dry_run=True)
    assert snap.call_count == 1 and snap.call_args.args[1] == 7


def test_snap_adds_levels_across_tracks() -> None:
    # First track silent near 1 s, second only quiet in the earlier shared gap.
    a, b = (array("f", [v]) * (70 * audio.FRAME) for v in (1.0, -1.0))
    for i in range(10 * audio.FRAME, 15 * audio.FRAME):
        a[i] = b[i] = 0
    for i in range(32 * audio.FRAME, 38 * audio.FRAME):
        a[i] = 0
    with patch.object(audio, "_windows", return_value=[(0, a), (0, b)]):
        assert audio.snap([], 1.0, 2.0) == pytest.approx(0.775)


def test_lock_and_running_process(episode: tuple[Path, Path, Path]) -> None:
    workspace, project, backup = episode
    lock = project.with_suffix(".RPP.lock")
    lock.touch()
    with pytest.raises(ValueError, match="lock"):
        precut(workspace, project, Path("cuts.yaml"), install=True)
    lock.unlink()
    with (
        patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
        pytest.raises(ValueError, match="REAPER"),
    ):
        precut(workspace, project, Path("cuts.yaml"), install=True)
    assert not backup.exists()


@pytest.mark.parametrize("race", ["backup", "live"])
def test_changed_during_preview(episode: tuple[Path, Path, Path], race: str) -> None:
    workspace, project, backup = episode
    raw = project.read_bytes()

    def change(items: list[Item], clips: list[tuple[float, float]], path: Path) -> None:
        (backup if race == "backup" else project).write_bytes(b"edited")
        _fake_preview(items, clips, path)

    with (
        patch("podcast_pipeline.reaper.precut._closed"),
        patch.object(audio, "preview", change),
        pytest.raises((ValueError, FileExistsError)),
    ):
        precut(workspace, project, Path("cuts.yaml"), install=True)
    if race == "backup":
        assert backup.read_bytes() == b"edited" and project.read_bytes() == raw
    else:
        assert not backup.exists() and project.read_bytes() == b"edited"


def test_audit_paths_and_snapshot(tmp_path: Path) -> None:
    old = tmp_path / "pp68"
    old.mkdir()
    media = old / "a b.flac"
    media.touch()
    (old / "pp68.rpp").write_text('<REAPER_PROJECT\n FILE "a b.flac"\n>\n')
    (tmp_path / "mix.wav").touch()
    (tmp_path / "orphan.flac").touch()
    (tmp_path / "maybe.wav").touch()
    (tmp_path / "other.RPP").write_text(f"""<REAPER_PROJECT
  <PROJBAY
    ITEM 1 "{media}" a.wav
    ITEM 3 01234 orphan.flac
    <DATA
      FILE "{media}"
    >
  >
  FILE "missing/maybe.wav"
>
""")
    (tmp_path / "old.rpp-bak").write_text("<REAPER_PROJECT\n FILE mix.wav\n>")
    original = list(tmp_path.rglob("*"))
    result = CliRunner().invoke(app, ["reaper-audit", "--root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert list(tmp_path.rglob("*")) == original
    assert data["unreferenced_loose"] == ["maybe.wav", "orphan.flac"]
    assert data["possible_missing_matches"] == ["maybe.wav"]
    moves = data["conditional_moves"]
    assert moves["pp68/pp68.rpp"] == "_verworfen/pp_68/pp_68.RPP"
    assert moves["orphan.flac"] == "_aufraeumen/orphan.flac" and "maybe.wav" not in moves
    bay = next(r for r in data["references"] if r["kind"] == "PROJBAY")
    assert bay["lines"] == [3, 6] and bay["replace_with"] == str(tmp_path / "_verworfen/pp_68/Recordings/a b.flac")
    assert any(r.get("replace_with") == "Recordings/a b.flac" for r in data["references"])
    snapshot = {e["episode"]: e for e in data["episodes"]}
    assert snapshot[68]["recorded"] and snapshot[68]["feed_count"] == 0
    assert {n for n, row in snapshot.items() if row["discarded"]} == {68, 69, 70, 71}
    assert snapshot[42]["feed_count"] == 2 and snapshot[2]["other_filename"]


def test_protected_and_ambiguous_projects(tmp_path: Path) -> None:
    for name in ("pp67", "pp_73", "pp_40", "pp_40_2", "pp_70"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "Recordings").mkdir()
        (folder / "Recordings/track.wav").touch()
        (folder / (name + ".RPP")).write_text('<REAPER_PROJECT\n FILE "Recordings/track.wav"\n>')
    (tmp_path / "pp_73/pp_73.RPP").write_text('<REAPER_PROJECT\n FILE "../pp67/Recordings/track.wav"\n>')
    backup = tmp_path / "pp_70/backup"
    backup.mkdir()
    (backup / "early.rpp-bak").write_text('<REAPER_PROJECT\n FILE "Recordings/track.wav"\n>')
    data = audit(tmp_path)
    assert data["conditional_moves"] == {
        "pp_70/pp_70.RPP": "_verworfen/pp_70/pp_70.RPP",
        "pp_70/Recordings/track.wav": "_verworfen/pp_70/Recordings/track.wav",
        "pp_70/backup/early.rpp-bak": "_aufraeumen/pp_70/backup/early.rpp-bak",
    }
    early = next(r for r in data["references"] if r["backup_parent"])
    assert early["replace_with"] == "../../../_verworfen/pp_70/Recordings/track.wav"
    assert all(r["questions"] for r in data["entries"] if r["episode"] != 70)
    assert any(r["backup_parent"] and not r["missing"] for r in data["references"])
    assert not any("replace_with" in r for r in data["references"] if r["project"].startswith("pp_73"))


def test_windows_media_in_old_project(tmp_path: Path) -> None:
    folder = tmp_path / "python-podcast-episode18"
    folder.mkdir()
    (folder / "mic.wav").touch()
    external = r"X:\Recordings\other.flac"
    (folder / "episode18.RPP").write_text(f'<REAPER_PROJECT\n FILE "{external}"\n FILE ".\\mic.wav"\n>')
    remote, local = audit(tmp_path)["references"]
    assert remote["external"] and remote["missing"] and remote["target"] == external
    assert "replace_with" not in remote
    assert not local["missing"] and local["replace_with"] == "Recordings/mic.wav"


def test_invalid_backup_stops_audit_with_path(tmp_path: Path) -> None:
    (tmp_path / "broken.rpp-bak").write_text("<REAPER_PROJECT\n")
    with pytest.raises(ValueError, match=r"broken.rpp-bak: Incomplete RPP"):
        audit(tmp_path)


@pytest.mark.parametrize("chunk", ["TEMPOENVEX", "VOLENV2", "MUTEENV"])
def test_automation_cannot_go_out_of_sync(episode: tuple[Path, Path, Path], chunk: str) -> None:
    workspace, project, backup = episode
    tag = "<REAPER_PROJECT 0.1" if chunk == "TEMPOENVEX" else "<TRACK"
    project.write_text(project.read_text().replace(tag, f"{tag}\n  <{chunk}\n    PT 0 1\n    PT 10 0\n  >"))
    with pytest.raises(ValueError, match="automation"):
        precut(workspace, project, Path("cuts.yaml"), dry_run=True)
    assert not backup.exists()


def test_discarded_projects_retain_sources_and_cross_references(tmp_path: Path) -> None:
    for folder in ("pp67", "pp_69", "pp_70", "pp_73"):
        recordings = tmp_path / folder / "Recordings"
        recordings.mkdir(parents=True)
        (recordings / "mic.flac").touch()
        (recordings.parent / f"{folder}.RPP").write_text("<REAPER_PROJECT\n FILE Recordings/mic.flac\n>")
    old = tmp_path / "pp67/Recordings/mic.flac"
    moved = tmp_path / "pp_69/Recordings/mic.flac"
    (tmp_path / "pp_73/pp_73.RPP").write_text(f'<REAPER_PROJECT\n <PROJBAY\n ITEM 1 "{old}"\n >\n>')
    (tmp_path / "pp_69/pp_69_original-ungeschnitten.RPP").write_text("<REAPER_PROJECT\n FILE Recordings/mic.flac\n>")
    (tmp_path / "pp_70/pp_70.RPP").write_text(f"""<REAPER_PROJECT
 FILE Recordings/mic.flac
 FILE ../pp67/Recordings/mic.flac
 <PROJBAY
  ITEM 1 "{old}"
  ITEM 1 "{moved}"
  <DATA
   FILE "{moved}"
  >
 >
>""")
    data = audit(tmp_path)
    entries = {row["path"]: row for row in data["entries"]}
    assert entries["pp_69"]["discarded"] and entries["pp_70"]["discarded"]
    assert entries["pp_70"]["candidate_project"] == "_verworfen/pp_70/pp_70.RPP"
    assert not entries["pp_73"]["discarded"] and entries["pp67"]["candidate_project"] == "pp_67/pp_67.RPP"
    moves = data["conditional_moves"]
    assert len(moves) == 5 and all(v == f"_verworfen/{k}" for k, v in moves.items())
    changed = {ref["path"]: ref["replace_with"] for ref in data["references"] if "replace_with" in ref}
    assert changed == {
        "../pp67/Recordings/mic.flac": "../../pp67/Recordings/mic.flac",
        str(moved): str(tmp_path / "_verworfen/pp_69/Recordings/mic.flac"),
    }


def test_archived_recordings_stay_visible_and_block_collisions(tmp_path: Path) -> None:
    archived = tmp_path / "_verworfen/pp_71"
    archived.mkdir(parents=True)
    (archived / "pp_71.RPP").write_text("<REAPER_PROJECT\n FILE mic.wav\n>")
    (archived / "mic.wav").touch()
    (tmp_path / "_verworfen/pp_68").mkdir()
    (tmp_path / "pp68").mkdir()
    (tmp_path / "pp68/pp68.RPP").write_text("<REAPER_PROJECT\n>")
    data = audit(tmp_path)
    assert not data["conditional_moves"]
    assert next(row for row in data["episodes"] if row["episode"] == 71)["recorded"]
    assert next(row for row in data["entries"] if row["path"] == "pp68")["questions"]
    assert not data["references"][0]["missing"]


def test_archive_collision_is_scoped_to_affected_episode(tmp_path: Path) -> None:
    for number in (68, 69):
        folder = tmp_path / f"pp_{number}"
        folder.mkdir()
        (folder / f"pp_{number}.RPP").write_text("<REAPER_PROJECT\n>")
        (folder / "old.rpp-bak").write_text("<REAPER_PROJECT\n>")
    existing = tmp_path / "_aufraeumen/pp_68/old.rpp-bak"
    existing.parent.mkdir(parents=True)
    existing.write_text("<REAPER_PROJECT\n>")
    data = audit(tmp_path)
    assert data["conditional_moves"] == {
        "pp_69/pp_69.RPP": "_verworfen/pp_69/pp_69.RPP",
        "pp_69/old.rpp-bak": "_aufraeumen/pp_69/old.rpp-bak",
    }


def test_case_only_folder_rename_keeps_protected_project_untouched(tmp_path: Path) -> None:
    for folder in ("PP_12", "PP_73"):
        source = tmp_path / folder
        source.mkdir()
        (source / "mic.flac").touch()
        (source / f"{folder}.rpp").write_text("<REAPER_PROJECT\n FILE mic.flac\n>")
    data = audit(tmp_path)
    assert data["conditional_moves"] == {
        "PP_12/PP_12.rpp": "pp_12/pp_12.RPP",
        "PP_12/mic.flac": "pp_12/Recordings/mic.flac",
    }
    assert [r["replace_with"] for r in data["references"] if "replace_with" in r] == ["Recordings/mic.flac"]
