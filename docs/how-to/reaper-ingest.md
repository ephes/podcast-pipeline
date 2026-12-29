# Ingest Reaper media into a workspace

This guide shows how to scan a Reaper media directory and populate `episode.yaml` without copying audio.
For the ZIP of the podcast recorder, see [Ingest a recorder ZIP](recorder-ingest.md).

## 1. Create a workspace

```bash
podcast init --episode-id ep_001 --workspace ./workspaces/ep_001
```

Notes:

- `--workspace` must not exist; the command creates it.
- The workspace root will contain `episode.yaml` and `state.json`.

## 2. Run ingest

```bash
podcast ingest \
  --workspace ./workspaces/ep_001 \
  --reaper-media-dir /path/to/ReaperMedia \
  --tracks-glob "*.flac"
```

Notes:

- `--reaper-media-dir` must exist and point at the Reaper media folder.
- `--tracks-glob` defaults to `*.flac`.
- Ingest refuses a glob that matches no files and reports the resolved media directory and glob.
  The existing `episode.yaml` remains byte-for-byte unchanged; clearing tracks requires an explicit edit.

Before changing the glob, preview the track list with the same media directory and the proposed pattern:

```bash
podcast ingest --workspace ./workspaces/ep_001 --reaper-media-dir /path/to/ReaperMedia --tracks-glob 'Ada*.flac' --dry-run
```

The preview lists added and retained tracks in import order with their resulting IDs and relative paths,
then lists removed tracks with their saved IDs and paths. It leaves the workspace untouched. A removed
track drops out of the episode configuration when you apply the import. Its audio stays on disk.
Repeat the command without `--dry-run` to apply it using the files and configuration present at that time.

If a directory needed by the pattern cannot be read, both preview and import stop with the failing path.
The saved track configuration stays intact. Restore access and rerun the same command.
A recursive pattern such as `**/*.wav` includes hidden directories. To scan only the recordings
on a volume, point `--reaper-media-dir` at their folder or use a pattern such as `stems/**/*.wav`.
Preview a narrower pattern before applying it, since tracks outside its scope will be removed.

## 3. Review `episode.yaml`

`podcast ingest` updates `episode.yaml` with the source directory and discovered tracks:

```yaml
episode_id: ep_001
schema_version: 1
sources:
  reaper_media_dir: /absolute/path/to/ReaperMedia
  tracks_glob: "*.flac"
tracks:
  - track_id: ada_01
    path: "Ada 1.flac"
    label: "Ada 1"
```

Details:

- `tracks[].path` is stored relative to `sources.reaper_media_dir`; the audio stays in place.
- `track_id` values are stable for a given path and must match `^[a-z][a-z0-9_]*$`.
- The ingest heuristics convert filenames like `Ada-02.flac` into `track_id: ada_02` and `label: Ada 2`.
- On re-import, matching tracks keep their valid IDs, labels, roles and custom fields. If a new
  filename generates an ID already in use, it gets the first free suffix starting at `_02`.
  When matching tracks compete for the same saved ID, a file saved under exactly its own path
  (`./` segments ignored) wins first, then a file reached without a symlink, then a symlink that
  only resolves to a saved file; within the same rank the first in path order keeps the ID and the
  others get a free suffix. So a new symlink to an already assigned file never takes its ID.
- A file that the glob matches more than once (for example with several `**` segments) is listed once.
- Without an explicit `auphonic.tracks` list, `podcast produce` sends these tracks to Auphonic as the stems of a
  multitrack production (tracks with a `mix`/`master`/`final`/`mixdown` role are skipped). Auphonic needs per-speaker
  stems that are synced, the same length and trimmed as in the project, so ingest the stems you exported from
  Reaper/Ultraschall rather than raw recordings that were edited afterwards, or list the stems in `auphonic.tracks`.

For initialization failures, cleanup and retry behavior, see
[Initialize a workspace](../tutorials/episode-workflow.md#1-initialize-a-workspace-init).
