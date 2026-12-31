"""Corrections of misheard names: proposed by a model, decided by the sound."""

from __future__ import annotations

import json
import wave
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from podcast_pipeline import transcript_check
from podcast_pipeline.entrypoints import transcript_check as entrypoint
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.transcript_check import (
    TranscriptCheckError,
    check_transcript,
    propose,
    read_cues,
    voxhelm_scorer,
)

VTT = """WEBVTT

00:00:01.000 --> 00:00:05.000
<v Ada>Wir reden auf Byton &amp; Tango, denn Byton ist schön.</v>

00:00:05.500 --> 00:00:09.000
<v Ben>Das schneide ich mit Aphonic.</v>

00:00:09.500 --> 00:00:12.000
<v Ada>Eine Symphony für den Podcast.</v>
"""


class Runner:
    def __init__(self, *proposals: tuple[int, str, str]) -> None:
        self.proposals = proposals
        self.prompts: list[str] = []

    def run(self, prompt_text: str) -> dict[str, Any]:
        self.prompts.append(prompt_text)
        return {"vorschlaege": [{"zeile": line, "alt": old, "neu": new} for line, old, new in self.proposals]}


@pytest.fixture
def files(tmp_path: Path) -> tuple[Path, Path]:
    transcript, audio = tmp_path / "episode.vtt", tmp_path / "episode.wav"
    transcript.write_text(VTT, encoding="utf-8")
    with wave.open(str(audio), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(bytes(2 * 16000 * 13))
    return transcript, audio


def scores(**by_word: float) -> Any:
    """A scorer that gives each text with one of the words that word's score, and all others -50."""

    def score(clip: bytes, texts: Sequence[str]) -> list[float]:
        assert clip.startswith(b"RIFF")
        return [-50.0 + sum(value for word, value in by_word.items() if word in text) for text in texts]

    return score


def test_only_corrections_that_fit_the_sound_are_used(files: tuple[Path, Path]) -> None:
    runner = Runner((0, "Tango", "Django"), (1, "Aphonic", "Auphonic"), (2, "Symphony", "Oper"))

    text, checked = check_transcript(*files, "", runner=runner, scorer=scores(Django=-1, Auphonic=2, Oper=-9))

    assert text == VTT.replace("Tango", "Django").replace("Aphonic", "Auphonic")
    assert [(item.correction.new, item.score, item.used) for item in checked] == [
        ("Django", -1.0, True),
        ("Auphonic", 2.0, True),
        ("Oper", -9.0, False),
    ]


def test_a_name_from_the_show_notes_may_fit_less_well(files: tuple[Path, Path]) -> None:
    runner = Runner((1, "Aphonic.", "Auphonic"))
    scorer = scores(Auphonic=-15)

    assert "Auphonic" not in check_transcript(*files, "Schnitt", runner=runner, scorer=scorer)[0]
    assert "mit Auphonic.</v>" in check_transcript(*files, "Schnitt: Auphonic", runner=runner, scorer=scorer)[0]


def test_every_place_of_a_repeated_word_is_checked_by_itself(files: tuple[Path, Path]) -> None:
    runner = Runner((0, "Byton", "Python"), (0, "Byton", "Python"), (0, "Byton", "Python"))

    text, checked = check_transcript(*files, "", runner=runner, scorer=scores(Python=0))

    assert "auf Python &amp; Tango, denn Python ist" in text
    assert len(checked) == 2


def test_the_sound_decides_which_of_two_equal_words_was_meant(files: tuple[Path, Path]) -> None:
    def scorer(clip: bytes, texts: Sequence[str]) -> list[float]:
        return [3.0 if "denn Python" in text else 1.0 if "auf Python" in text else 0.0 for text in texts]

    text, checked = check_transcript(*files, "", runner=Runner((0, "Byton", "Python")), scorer=scorer)

    assert "auf Byton &amp; Tango, denn Python ist" in text
    assert [item.used for item in checked] == [False, True]


def test_an_alternative_does_not_take_the_place_nobody_meant(files: tuple[Path, Path]) -> None:
    runner = Runner((0, "Byton", "Python"), (0, "Byton", "Beton"))

    text, _checked = check_transcript(*files, "", runner=runner, scorer=scores(Python=5, Beton=4))

    assert "Beton" not in text
    assert text.count("Byton") == text.count("Python") == 1


def test_a_file_name_keeps_one_dot(files: tuple[Path, Path]) -> None:
    transcript, audio = files
    transcript.write_text(VTT.replace("Aphonic.", "einer .pi Datei."), encoding="utf-8")

    text, _checked = check_transcript(transcript, audio, "", runner=Runner((1, ".pi", ".py")), scorer=scores(py=0))

    assert "mit einer .py Datei.</v>" in text


def test_the_clip_covers_a_cue_that_an_interjection_interrupts(files: tuple[Path, Path]) -> None:
    transcript, audio = files
    transcript.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:12.000\nWir reden auf Byton.\n\n00:00:03.000 --> 00:00:04.000\nJa.\n",
        encoding="utf-8",
    )
    lengths: list[float] = []

    def scorer(clip: bytes, texts: Sequence[str]) -> list[float]:
        with wave.open(BytesIO(clip)) as reader:
            lengths.append(reader.getnframes() / reader.getframerate())
        return [0.0] * len(texts)

    check_transcript(transcript, audio, "", runner=Runner((0, "Byton", "Python")), scorer=scorer)

    assert lengths == [11.0]


def test_windows_line_ends_and_a_leading_dot_stay(files: tuple[Path, Path]) -> None:
    transcript, audio = files
    transcript.write_bytes(VTT.replace("\n", "\r\n").encode())

    text, _checked = check_transcript(
        transcript, audio, "", runner=Runner((1, "Aphonic.", ".NET.")), scorer=scores(NET=0)
    )

    assert text == VTT.replace("Aphonic", ".NET").replace("\n", "\r\n")


def test_the_scorer_gets_the_sound_around_the_place(files: tuple[Path, Path]) -> None:
    transcript, audio = files
    late = "\n00:00:12.500 --> 00:00:13.000\nEnde.\n"
    transcript.write_text(VTT.replace("00:00:09.500 --> 00:00:12", "00:00:09.500 --> 00:00:11") + late)
    clips: list[tuple[float, list[str]]] = []

    def scorer(clip: bytes, texts: Sequence[str]) -> list[float]:
        with wave.open(BytesIO(clip)) as reader:
            clips.append((reader.getnframes() / reader.getframerate(), list(texts)))
        return [0.0] * len(texts)

    check_transcript(transcript, audio, "", runner=Runner((1, "Aphonic", "Auphonic")), scorer=scorer)

    assert clips == [(12.0, [clips[0][1][0], clips[0][1][0].replace("Aphonic", "Auphonic")])]
    assert clips[0][1][0].startswith("Wir reden") and clips[0][1][0].endswith("Ende.")


def test_of_two_proposals_for_one_place_the_better_one_is_used(files: tuple[Path, Path]) -> None:
    runner = Runner((2, "Symphony", "Symfony"), (2, "Eine Symphony", "Ein Symbol"))

    text, _checked = check_transcript(*files, "", runner=runner, scorer=scores(Symfony=-3, Symbol=-1))

    assert "<v Ada>Ein Symbol für den Podcast.</v>" in text


def test_proposals_without_a_place_or_without_a_change_are_left_out() -> None:
    cues = read_cues(VTT.split("\n"))
    runner = Runner((0, "Bytons", "Python"), (9, "Byton", "Python"), (2, "Symphony", "symphony"), (2, "Podcast", ""))

    assert propose(cues, "", runner) == []
    assert "0: Wir reden auf Byton & Tango" in runner.prompts[0]


def test_a_long_transcript_goes_to_the_model_in_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transcript_check, "_PROMPT_WORDS", 12)
    cues = read_cues(VTT.split("\n"))
    runner = Runner()

    propose(cues, "", runner)

    listed = [[line for line in prompt.splitlines() if line[:2] in {"0:", "1:", "2:"}] for prompt in runner.prompts]
    assert [len(lines) for lines in listed] == [1, 2]


def test_a_transcript_of_another_recording_is_refused(files: tuple[Path, Path]) -> None:
    transcript, audio = files
    transcript.write_text(VTT.replace("00:00:0", "00:40:0").replace("00:00:12", "00:40:12"), encoding="utf-8")

    with pytest.raises(TranscriptCheckError, match="another recording"):
        check_transcript(transcript, audio, "", runner=Runner((1, "Aphonic", "Auphonic")), scorer=scores())


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (404, {}, "too old"),
        (503, {"error": {"message": "Cohere is not configured."}}, "not configured"),
        (200, {"scores": [1.0]}, "one score per text"),
    ],
)
def test_voxhelm_problems_are_named(
    status: int, body: dict[str, Any], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcript_check, "_RETRY_SECONDS", (0.0,))
    transport = httpx.MockTransport(lambda _request: httpx.Response(status, json=body))

    with (
        httpx.Client(base_url="http://voxhelm.example/", transport=transport) as client,
        pytest.raises(TranscriptCheckError, match=message),
    ):
        voxhelm_scorer(client)(b"RIFF", ["a", "b"])


def test_the_request_to_voxhelm_is_repeated_after_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transcript_check, "_RETRY_SECONDS", (0.0,))
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"scores": [-1, -2.5]}) if len(requests) > 1 else httpx.Response(503)

    with httpx.Client(base_url="http://voxhelm.example/", transport=httpx.MockTransport(answer)) as client:
        assert voxhelm_scorer(client)(b"RIFF", ["für", "b"]) == [-1.0, -2.5]

    assert requests[1].url == "http://voxhelm.example/v1/audio/text-scores"
    body = requests[1].read()
    assert b'name="file"' in body and b'name="language"\r\n\r\nde' in body
    assert json.dumps(["für", "b"]).encode() in body


def test_a_key_that_is_no_header_is_not_shown() -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError("Illegal header value b'Bearer secret'")

    with (
        httpx.Client(base_url="http://voxhelm.example/", transport=httpx.MockTransport(refuse)) as client,
        pytest.raises(TranscriptCheckError) as caught,
    ):
        voxhelm_scorer(client)(b"RIFF", ["a", "b"])
    assert "secret" not in str(caught.value)


def test_the_command_writes_a_new_file_and_the_list(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VOXHELM_API_BASE", "http://voxhelm.example")
    monkeypatch.setenv("VOXHELM_API_KEY", "token")
    monkeypatch.setattr(entrypoint, "workspace_drafter", lambda _workspace: Runner((1, "Aphonic", "Auphonic")))
    monkeypatch.setattr(entrypoint, "voxhelm_scorer", lambda _client: scores(Auphonic=1))
    transcript, audio = files

    result = CliRunner().invoke(app, ["transcript-check", str(transcript), "--audio", str(audio)])

    assert result.exit_code == 0, result.output
    assert "00:00:05  Aphonic -> Auphonic" in result.output
    assert transcript.read_text(encoding="utf-8") == VTT
    assert "Auphonic" in (tmp_path / "episode.checked.vtt").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "episode.checked.proposals.json").read_text(encoding="utf-8"))[0]["used"] is True

    again = CliRunner().invoke(app, ["transcript-check", str(transcript), "--audio", str(audio)])
    assert again.exit_code == 2
    assert "--force" in again.output
