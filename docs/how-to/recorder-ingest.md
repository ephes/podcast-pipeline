# Ingest a recorder ZIP into a workspace

The podcast recorder exports a session as one ZIP: a WAV per track, all on a common timeline, and a `manifest.json`
that describes them. `podcast ingest --recorder-zip` takes it as it is; do not unpack it yourself.

## 1. Ingest the ZIP

```bash
podcast init --episode-id ep_001 --workspace ./workspaces/ep_001
podcast ingest --workspace ./workspaces/ep_001 --recorder-zip ~/Downloads/session.zip
```

The WAVs are copied into the workspace, so it needs as much free space as they take (about 520 MB per track and hour).
The command prints what you should know before the edit, for example:

```text
Tracks: 3
  ada  Ada, 1:02:10.400, recorder/recording-1f2e3d4c5b6a/Ada-3f0c….wav
  ben  Ben, 0:31:02.000, recorder/recording-1f2e3d4c5b6a/Ben-91ab….wav
  ben_take_2  Ben (take 2), 1:02:08.120, recorder/recording-1f2e3d4c5b6a/Ben-c07d….wav
Several takes: Ben has 2 tracks, probably one person with a new link. …
Gap: Ada at 0:12:03.250: up to 0.900 s of sound missing, filled with 0.840 s of silence
No audio: Cleo joined without recording anything
```

`recorder/recording-…/recording.md` keeps the complete list, and `manifest.json` lies next to it unchanged.

- **Gap**: the recorder noticed that sound is missing. The time is the time in the WAV. Silence that stands in for the
  missing sound keeps the rest in place. Without silence everything after the gap comes too early by up to the
  length given. For gaps the recorder did not fill, the command also names silence that the export inserted shortly
  before that place. It cannot tell whether that silence stands for the gap or for a reloaded page nearby, so listen
  there before you move anything. Silence after a reloaded recording page is not listed as a gap. If a recording has very many gaps, the
  recorder lists the longest and gives the number of the others.
- **Omitted silence**: the recordings lay so far apart that the recorder left out the time in which nobody
  recorded, in all files alike. They still line up.
- **No audio**: somebody joined without recording anything, so there is no track.

`--dry-run` checks the ZIP, prints the same list and writes nothing. It does not read the audio to the end, so damage
inside a WAV only shows when you ingest.

## 2. Several takes of one person

A person who comes back with the same link continues the same track. With a new link they get a second track.
The recorder does not know that both are the same person; the ingest goes by the name. The second track gets the ID
`<name>_take_2` and the label `<Name> (take 2)`, and the command says so.

Auphonic mixes both tracks correctly, since all files start at the same time, and they may differ in length. But it
treats them as two speakers: each is leveled on its own, and the transcript in Auphonic's output shows the
`track_id` as the name. If that matters, put both takes on one track in Reaper and [ingest the exported
stems](reaper-ingest.md) instead. Two people who share a name need nothing but a better `track_id` and `label` in
`episode.yaml`.

## 3. Continue

**Without an edit in Reaper**, only two things are left before `podcast produce`: a transcript and the Auphonic preset.

`podcast transcribe` needs one audio file. With a single track it takes that. With several, mix them, only for the
transcript. Use the directory that the ingest printed; it is also `sources.recorder_dir` in `episode.yaml`:

```bash
cd ./workspaces/ep_001/recorder/recording-1f2e3d4c5b6a
ffmpeg $(printf -- '-i %s ' *.wav) \
  -filter_complex "amix=inputs=$(ls *.wav | wc -l | tr -d ' '):duration=longest:normalize=0,alimiter" \
  -b:a 128k ../../transcription.mp3
```

Then edit `episode.yaml`; replace the line `inputs: {}`:

```yaml
inputs:
  transcription_audio: transcription.mp3
auphonic:
  preset: your-multitrack-preset-uuid   # not needed if the global config names one
```

`podcast produce --workspace ./workspaces/ep_001 --dry-run` shows the tracks that Auphonic will get.

**With an edit in Reaper**, insert all WAVs at the start of a new project, each on its own track, cut, and export the
stems. [Folge schneiden](folge-schneiden.md) describes this; `podcast precut` expects the WAVs in the project's
`Recordings/` directory. Then [ingest the stems](reaper-ingest.md): they replace the recorder tracks in `episode.yaml`.
The recording stays in the workspace.

## Ingest again

| ZIP | What happens |
| --- | --- |
| the same | Nothing changes. Files you deleted from the recording's directory are unpacked again; files you edited stay. The command compares the audio with the ZIP and names files that differ. If a file has the audio of another track, it asks whether they were swapped. |
| a new export of the same session | Its tracks replace the old ones. `track_id`, `label`, `role` and your own fields stay, matched by the recorder's take ID. So do tracks you added yourself. The files of the old export stay in their directory, because you may have cut them or use them in a project. The command names the directory; delete it yourself if you no longer need it. Until then both take up space. |
| another session | Refused. Use a workspace per recording, or pass `--replace-tracks`. |
| any, after you ingested stems from a folder | Refused, because it would replace the edited stems. Pass `--replace-tracks` if you want that. |

`--replace-tracks` replaces all tracks in `episode.yaml`. The files of another recording stay in `recorder/`; delete them
yourself if you no longer need them.

If a production already exists, start a new one with `podcast produce --restart` after the tracks have changed. Plain
`produce` follows the stored one, which has the old tracks.

If `auphonic.tracks` or `auphonic.mode: single_track` is set in `episode.yaml` or in the global configuration,
`produce` uploads those files instead of the ingested tracks. The ingest then names the files and the setting, and does
not recommend the restart. Remove the setting, or put `tracks: null` under `auphonic` in `episode.yaml` to ignore a
global list. `podcast produce --dry-run` shows the files without starting anything.

## When it fails

The files are unpacked and checked in a hidden directory first, and `episode.yaml` changes last. After an error or
Ctrl-C the previous tracks work as before. The command refuses a ZIP that is damaged, that has a missing or
additional file, or a `schemaVersion` other than 2. Save the ZIP again in the recorder, and do not repack it. It also
stops before unpacking if the disk has too little space.
While `podcast produce` runs in the same workspace, the ingest has to wait: start it again afterwards.
