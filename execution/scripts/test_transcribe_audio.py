"""Tests for the proper-noun / stutter post-transcription corrector and its
coverage across every code path that returns a stored transcript: ElevenLabs
single-channel/diarized, ElevenLabs multichannel split/merge, OpenAI Whisper
(single-file and chunked), and the mic+remote two-file merge.

The proper-noun vocabulary is OPERATOR-SPECIFIC and is loaded at runtime from
env / file / a Neotoma entity — this public repo (and these public tests) ship
NO real operator vocabulary. Every test below injects a SYNTHETIC vocabulary
(fictional product names via TRANSCRIBE_PROPER_NOUNS) to exercise the machinery,
so nothing here leaks the operator's meeting terms.

Loads transcribe_audio as a module, stubbing the ``config`` import it expects
(execution/scripts has no config.py in this checkout) so the module can be
imported and exercised directly.
"""

import contextlib
import json
import os
import subprocess
import sys
import types
from itertools import product
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS_DIR))

os.environ.setdefault("DATA_DIR", str(_SCRIPTS_DIR / "_test_data_dir"))

import transcribe_audio as ta  # noqa: E402
from test_transcription_results import complete_result  # noqa: E402


def test_neotoma_store_uses_explicit_cli_runtime(tmp_path, monkeypatch):
    script = tmp_path / "bootstrap.js"
    script.write_text("// synthetic runtime")
    monkeypatch.setenv("NEOTOMA_CLI_SCRIPT", str(script))
    monkeypatch.setenv("NODE_BIN", "/fixture/node")
    monkeypatch.setattr(ta.shutil, "which", lambda value: value if value == "/fixture/node" else None)
    assert ta._neotoma_cli_available()
    argv = ta._neotoma_prod_cli_argv(["store"])
    assert argv[:2] == ["/fixture/node", str(script)]
    assert argv[-1] == "store"


def test_missing_explicit_cli_does_not_fall_back_to_global(monkeypatch):
    monkeypatch.setenv("NEOTOMA_CLI_SCRIPT", "/missing/bootstrap.js")
    monkeypatch.setattr(ta.shutil, "which", lambda value: "/fixture/" + value)
    with patch.object(ta.subprocess, "run") as run:
        assert ta._neotoma_cli_json(["entities", "list"]) is None
    run.assert_not_called()


# A fictional vocabulary used by every test — no operator data. Two products
# ("Vexcorp", "Zolium"), each with a couple of made-up mishears.
_SYNTH_VOCAB = "Vexcorp=Vex Corp|Vexcorb|Vexcore, Zolium=Zolium's|Zolyum|the Zolium"


def test_ffprobe_reads_channel_count_for_non_wav_capture(tmp_path):
    """The audio-driven router can classify the M4A/MP4 files Tyto receives."""
    capture = tmp_path / "synthetic.m4a"
    capture.write_bytes(b"not-real-audio")
    completed = types.SimpleNamespace(returncode=0, stdout="2\n", stderr="")

    with patch.object(ta.shutil, "which", return_value="/usr/bin/ffprobe"), patch.object(
        ta.subprocess, "run", return_value=completed
    ) as run:
        assert ta._ffprobe_channel_count(capture) == 2

    command = run.call_args.args[0]
    assert command[-1] == str(capture)
    assert "stream=channels" in command


@pytest.fixture(autouse=True)
def _synthetic_vocab(monkeypatch):
    """Inject synthetic proper-noun vocabulary and never hit Neotoma in tests."""
    monkeypatch.setenv("TRANSCRIBE_PROPER_NOUNS", _SYNTH_VOCAB)
    monkeypatch.setenv("TRANSCRIBE_DISABLE_NEOTOMA_VOCAB", "1")
    monkeypatch.delenv("TRANSCRIBE_PROPER_NOUNS_FILE", raising=False)
    yield


# --------------------------------------------------------------------------
# Unit tests: _apply_proper_noun_corrections (synthetic vocabulary)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mishear,canonical",
    [
        ("Vexcorb", "Vexcorp"),
        ("Vex Corp", "Vexcorp"),
        ("Vexcore", "Vexcorp"),
        ("Zolyum", "Zolium"),
        ("the Zolium", "Zolium"),
    ],
)
def test_named_mishears_corrected(mishear, canonical):
    text = f"We discussed {mishear} in the call."
    corrected = ta._apply_proper_noun_corrections(text)
    assert canonical in corrected


def test_no_vocabulary_is_a_no_op(monkeypatch):
    # With no env/file/Neotoma vocabulary, the public default corrects nothing.
    monkeypatch.delenv("TRANSCRIBE_PROPER_NOUNS", raising=False)
    text = "Vexcorb and Zolyum shipped it."
    assert ta._apply_proper_noun_corrections(text) == text


def test_mixed_multi_name_text_all_corrected():
    text = "Vexcorb integrates with the Zolium, and Vex Corp's API calls it too."
    corrected = ta._apply_proper_noun_corrections(text)
    assert "Vexcorp" in corrected
    assert "Zolium" in corrected
    assert "Vexcorb" not in corrected
    assert "Zolyum" not in corrected


# --------------------------------------------------------------------------
# Idempotency / already-correct-input edge cases
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "canonical_text",
    [
        "Vexcorp shipped the release.",
        "Zolium stores the memory.",
    ],
)
def test_already_correct_text_is_byte_identical(canonical_text):
    assert ta._apply_proper_noun_corrections(canonical_text) == canonical_text


def test_case_insensitivity():
    assert ta._apply_proper_noun_corrections("vexcorb shipped it.").startswith(
        "Vexcorp"
    )


def test_word_boundary_no_false_positive_substring_rewrite():
    # A variant must not fire inside an unrelated longer token.
    text = "Supervexcorb9000 is unrelated."
    corrected = ta._apply_proper_noun_corrections(text)
    assert corrected == text


def test_empty_and_whitespace_input_unchanged():
    assert ta._apply_proper_noun_corrections("") == ""
    assert ta._apply_proper_noun_corrections("   ") == "   "


# --------------------------------------------------------------------------
# Stutter cleaner: real hyphenated words must survive; stutters must clean.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "real_word_text",
    [
        "re-read the doc",
        "re-record the call",
        "re-review it",
        "co-coordinate the launch",
        "pre-preview mode",
        "de-duplicate rows",
        "non-agentic setup",
        "co-founders met",
    ],
)
def test_stutter_cleaner_keeps_real_prefix_words(real_word_text):
    # A "<real-prefix>-<word>" where the root repeats the prefix (re-read) is a
    # legitimate hyphenated word, not a restart stutter — must not collapse.
    assert ta._clean_stutters(real_word_text) == real_word_text


@pytest.mark.parametrize(
    "stutter,expected_fragment",
    [
        ("b-before it happened", "before it happened"),
        ("topolog-topology diagram", "topology diagram"),
        ("in-interacting with it", "interacting with it"),
        ("s- you know the drill", "you know the drill"),
    ],
)
def test_stutter_cleaner_still_cleans_genuine_restarts(stutter, expected_fragment):
    assert expected_fragment in ta._clean_stutters(stutter)


def test_stutter_cleaner_collapses_immediate_repeats():
    assert ta._clean_stutters("the, the, the plan") == "the plan"
    assert ta._clean_stutters("I I I think so") == "I think so"


def test_stutter_cleaner_disabled_by_env(monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_CLEAN_STUTTERS", "0")
    text = "b-before the, the meeting"
    assert ta._clean_stutters(text) == text


# --------------------------------------------------------------------------
# Vocabulary loading: env / file / merge
# --------------------------------------------------------------------------


def test_env_pairs_parse(monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_PROPER_NOUNS", "Widgetco=Widget Co|Wigetco")
    pairs = ta._proper_nouns_from_env()
    assert ("Widgetco", "Widget Co|Wigetco") in pairs


def test_multi_entry_env_format_parses_both(monkeypatch):
    monkeypatch.setenv(
        "TRANSCRIBE_PROPER_NOUNS", "Widgetco=Widget Co|Wigetco, Acme=Ack Me"
    )
    names = {c for c, _ in ta._proper_nouns_from_env()}
    assert names == {"Widgetco", "Acme"}


@pytest.mark.parametrize("raw_value", ["", "NoEqualsSignHere", "   "])
def test_malformed_or_empty_env_yields_no_pairs(monkeypatch, raw_value):
    monkeypatch.setenv("TRANSCRIBE_PROPER_NOUNS", raw_value)
    assert ta._proper_nouns_from_env() == []


def test_file_source_object_shape(tmp_path, monkeypatch):
    import json

    p = tmp_path / "vocab.json"
    p.write_text(
        json.dumps(
            {"corrections": [{"canonical": "Fooco", "variants_regex": "Foo Co|Fuco"}]}
        )
    )
    monkeypatch.setenv("TRANSCRIBE_PROPER_NOUNS_FILE", str(p))
    assert ("Fooco", "Foo Co|Fuco") in ta._proper_nouns_from_file()
    assert "Fooco" in ta._apply_proper_noun_corrections("We use Fuco daily.")


def test_file_source_list_shape(tmp_path, monkeypatch):
    import json

    p = tmp_path / "vocab.json"
    p.write_text(json.dumps([["Barco", "Bar Co|Barko"]]))
    monkeypatch.setenv("TRANSCRIBE_PROPER_NOUNS_FILE", str(p))
    assert ("Barco", "Bar Co|Barko") in ta._proper_nouns_from_file()


def test_neotoma_vocab_disabled_returns_empty(monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_DISABLE_NEOTOMA_VOCAB", "1")
    assert ta._proper_nouns_from_neotoma() == []


def test_coerce_correction_pairs_both_shapes():
    obj = {"corrections": [{"canonical": "A", "variants_regex": "a|aa"}]}
    assert ta._coerce_correction_pairs(obj) == [("A", "a|aa")]
    lst = [["B", "b|bb"], ["C", "c"]]
    assert ta._coerce_correction_pairs(lst) == [("B", "b|bb"), ("C", "c")]


# --------------------------------------------------------------------------
# Per-surface effect tests — assert the RETURNED transcription text is
# corrected, not merely that config loaded.
# --------------------------------------------------------------------------


class _FakeTranscript:
    def __init__(self, text, language="en"):
        self.text = text
        self.language = language


def test_whisper_single_file_returns_corrected_text(tmp_path, monkeypatch):
    audio_path = tmp_path / "call.m4a"
    audio_path.write_bytes(b"fake-audio-bytes")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    # The Whisper path is metered and now requires an explicit key before
    # it will construct a client; OpenAI itself is mocked below.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-a-real-credential")

    with patch.object(ta, "OpenAI") as mock_openai_cls, patch.object(
        ta, "transcribe_with_retry"
    ) as mock_retry, patch.object(ta, "get_audio_duration", return_value=12.0):
        mock_openai_cls.return_value = MagicMock()
        mock_retry.return_value = _FakeTranscript(
            "We discussed Vex Corp's roadmap with Zolyum."
        )
        # `use_diarization=False` used to imply the OpenAI path. It now means
        # only "no ElevenLabs", and the default is the free local backend — so
        # the metered path must be named explicitly to be exercised.
        result = ta.transcribe_audio_file(
            audio_path, language="en", backend="openai"
        )

    assert "Vexcorp" in result["transcription_text"]
    assert "Zolium" in result["transcription_text"]
    assert "Zolyum" not in result["transcription_text"]


def test_whisper_chunked_returns_corrected_text(tmp_path, monkeypatch):
    audio_path = tmp_path / "long_call.m4a"
    audio_path.write_bytes(b"fake-audio-bytes")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    # The Whisper path is metered and now requires an explicit key before
    # it will construct a client; OpenAI itself is mocked below.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-a-real-credential")

    chunk_paths = [tmp_path / "chunk0.m4a", tmp_path / "chunk1.m4a"]
    for c in chunk_paths:
        c.write_bytes(b"fake-chunk-bytes")

    chunk_texts = [
        "First half discusses the Zolium integration.",
        "Second half mentions Vex Corp's API and Vexcorb's release.",
    ]

    with patch.object(ta, "OpenAI") as mock_openai_cls, patch.object(
        ta, "get_audio_duration", return_value=1200.0
    ), patch.object(
        ta, "split_audio_file", return_value=chunk_paths
    ), patch.object(
        ta,
        "transcribe_with_retry",
        side_effect=[_FakeTranscript(t) for t in chunk_texts],
    ):
        mock_openai_cls.return_value = MagicMock()
        with patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value = types.SimpleNamespace(st_size=30 * 1024 * 1024)
            # Names the metered backend explicitly: the default is now local.
            result = ta.transcribe_audio_file(
                audio_path, language="en", backend="openai"
            )

    combined = result["transcription_text"]
    assert "Zolium" in combined
    assert "Vexcorp" in combined
    assert "Vexcorb" not in combined


@pytest.mark.parametrize("override", ["backend", "environment"])
def test_paired_plain_local_override_is_rejected_before_inference(tmp_path, monkeypatch, override):
    monkeypatch.delenv("TRANSCRIBE_BACKEND", raising=False)
    monkeypatch.delenv("RECORD_MEETING_DIARIZE", raising=False)
    backend = "local" if override == "backend" else None
    if override == "environment":
        monkeypatch.setenv("RECORD_MEETING_DIARIZE", "0")
    with patch.object(ta, "transcribe_fluid") as run:
        with pytest.raises(RuntimeError, match="Paired transcription supports"):
            ta.transcribe_two_files(tmp_path / "mic.wav", tmp_path / "system.wav", backend=backend)
    run.assert_not_called()


@pytest.mark.parametrize("override", ["backend", "flag", "environment"])
def test_multichannel_plain_overrides_cannot_downmix(tmp_path, monkeypatch, override):
    audio = tmp_path / "stereo.wav"
    audio.write_bytes(b"synthetic")
    monkeypatch.delenv("TRANSCRIBE_BACKEND", raising=False)
    monkeypatch.delenv("RECORD_MEETING_DIARIZE", raising=False)
    kwargs = {"backend": "local"} if override == "backend" else {"use_diarization": False}
    if override == "environment":
        monkeypatch.setenv("RECORD_MEETING_DIARIZE", "0")
        kwargs = {}
    with patch.object(ta, "get_audio_channel_count", return_value=2), patch.object(ta, "transcribe_local") as run:
        with pytest.raises(RuntimeError, match="Original channels retained"):
            ta.transcribe_audio_file(audio, **kwargs)
    run.assert_not_called()


def test_paired_default_preserves_system_and_mic_raw_events(tmp_path, monkeypatch):
    import local_fluid
    import local_whisper
    import two_track_transcribe as t3
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg", lambda *a, **k: "ffmpeg")
    monkeypatch.delenv("TRANSCRIBE_BACKEND", raising=False)
    monkeypatch.setenv("TRANSCRIBE_PAIRED_ASR", "parakeet")
    mic, system = tmp_path / "mic.wav", tmp_path / "system.wav"
    mic.write_bytes(b"mic")
    system.write_bytes(b"system")
    def native(path, **kwargs):
        return {"raw_response": {"original": path.name, "aligned_words": [
            {"start": .1, "end": .5, "text": path.stem, "speaker": "S1"}
        ]}}
    with patch.object(ta, "transcribe_fluid", side_effect=native) as run, patch.object(ta, "get_audio_duration", return_value=2), \
            patch.object(t3, "to_wav16", lambda ffmpeg, src, dest: dest), \
            patch.object(t3, "frame_levels", side_effect=OSError("level unmeasured")), \
            patch.object(t3, "mix_for_diarization", lambda ffmpeg, s, m, dest: dest), \
            patch.object(local_fluid, "diarize_mono", return_value={"status": "failed", "category": "cli not found"}):
        result = ta.transcribe_two_files(mic, system)
    assert [call.args[0] for call in run.call_args_list] == [system, mic]
    assert result["backend"] == "fluid"
    assert "[System]\nsystem" in result["transcription_text"]
    assert "[Mic]\nmic" in result["transcription_text"]
    assert [track["result"]["original"] for track in result["raw_response"]["tracks"]] == ["system.wav", "mic.wav"]
    assert [word["speaker"] for word in result["raw_response"]["aligned_words"]] == ["System/S1", "Mic/S1"]


def test_transcribe_two_files_delegates_and_preserves_text(tmp_path):
    mic_path = tmp_path / "mic.wav"
    remote_path = tmp_path / "remote.wav"
    mic_path.write_bytes(b"fake-mic-bytes")
    remote_path.write_bytes(b"fake-remote-bytes")
    stereo_path = tmp_path / "combined_stereo.wav"
    stereo_path.write_bytes(b"fake-stereo-bytes")

    fake_el_result = {
        "transcription_text": "Zolium",  # already corrected by the ElevenLabs path
        "language": "en",
        "audio_duration_seconds": 30.0,
        "raw_response": {"transcripts": []},
    }

    with patch.object(
        ta, "_combine_tracks_to_stereo", return_value=(stereo_path, None)
    ), patch.object(
        ta,
        "transcribe_with_elevenlabs_speech_to_text",
        return_value=dict(fake_el_result),
    ) as mock_el, patch.object(ta, "get_audio_duration", return_value=30.0):
        result = ta.transcribe_two_files(mic_path, remote_path, language="en", backend="elevenlabs")

    assert result["transcription_text"] == "Zolium"
    mock_el.assert_called_once()


def test_transcribe_two_files_fallback_concatenation_corrected(tmp_path, monkeypatch):
    mic_path = tmp_path / "mic.wav"
    remote_path = tmp_path / "remote.wav"
    mic_path.write_bytes(b"fake-mic-bytes")
    remote_path.write_bytes(b"fake-remote-bytes")
    stereo_path = tmp_path / "combined_stereo.wav"
    stereo_path.write_bytes(b"fake-stereo-bytes")

    body = {
        "transcripts": [
            {"text": "Vexcorb shipped it.", "language_code": "en", "words": []},
            {"text": "The Zolium too.", "language_code": "en", "words": []},
        ]
    }

    with patch.object(
        ta, "_combine_tracks_to_stereo", return_value=(stereo_path, None)
    ), patch.object(ta, "get_audio_duration", return_value=30.0), patch.object(
        ta, "_post_elevenlabs_stt_raw", return_value=body
    ), patch.object(
        ta, "prepare_elevenlabs_upload_file", return_value=(stereo_path, None)
    ), patch.object(
        ta, "get_audio_channel_count", return_value=2
    ), patch.dict(
        os.environ, {"ELEVENLABS_API_KEY": "fake-key"}
    ):
        result = ta.transcribe_two_files(mic_path, remote_path, language="en", backend="elevenlabs")

    assert "Vexcorp" in result["transcription_text"]
    assert "Vexcorb" not in result["transcription_text"]


# --------------------------------------------------------------------------
# Regression guards for the ElevenLabs single-channel and multichannel paths.
# --------------------------------------------------------------------------


def test_elevenlabs_single_channel_regression_guard():
    body = {
        "text": "We discussed Vexcorb and the Zolium.",
        "language_code": "en",
        "words": [],
    }
    text, _lang = ta._parse_elevenlabs_stt_response(body, "en")
    assert "Vexcorp" in text
    assert "Zolium" in text
    assert "Vexcorb" not in text


def test_elevenlabs_multichannel_regression_guard():
    body = {
        "transcripts": [
            {"text": "Vexcorb launched today.", "language_code": "en", "words": []},
            {"text": "Yes, Vexcorp did.", "language_code": "en", "words": []},
        ]
    }
    text, _lang = ta._parse_elevenlabs_stt_response(body, "en")
    assert "Vexcorp" in text
    assert "Vexcorb" not in text


def _two_channel_body(first_words, second_words, *, second_text=None):
    def channel(words, text):
        return {"text": text, "language_code": "en", "words": [
            {"type": "word", "start": i, "end": i + 0.2, "text": word, "channel_index": index}
            for i, (word, index) in enumerate(words)
        ]}

    return {"transcripts": [
        channel(first_words, " ".join(word for word, _ in first_words)),
        channel(second_words, second_text if second_text is not None else " ".join(word for word, _ in second_words)),
    ]}


def test_multichannel_keeps_both_channels_and_quiet_side():
    # Separate transcript position remains authoritative if a word carries
    # a duplicate channel index from the other side.
    body = _two_channel_body([("remote", 0), ("speaks", 0)], [("yes", 0)])
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[System]\nremote speaks" in text
    assert "[Mic]\nyes" in text
    assert "no speech detected" not in text


@pytest.mark.parametrize("index", [None, "odd", 7, "1"])
def test_multichannel_odd_word_channel_index_keeps_words(index):
    body = _two_channel_body([("remote", 0)], [("micword", index)])
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Mic]\nmicword" in text
    assert "[System]\nremote" in text


def test_multichannel_empty_and_missing_channels_are_visible():
    empty = _two_channel_body([("remote", 0)], [])
    text, _ = ta._parse_elevenlabs_stt_response_raw(empty, "en")
    assert "channel 1 (mic): no speech detected" in text.lower()
    missing = {"transcripts": empty["transcripts"][:1]}
    text, _ = ta._parse_elevenlabs_stt_response_raw(missing, "en")
    assert "channel 1 (mic): transcript missing" in text.lower()


def test_multichannel_text_without_timestamps_is_retained():
    body = _two_channel_body([("remote", 0)], [], second_text="mic text survives")
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[System]\nremote" in text
    assert "[Mic]\nmic text survives" in text


def test_multichannel_partial_words_preserve_provider_text():
    body = _two_channel_body([("remote", 0)], [], second_text="mic says hello")
    body["transcripts"][1]["words"] = [{"type": "word", "text": "mic"}]
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Mic]\nmic says hello" in text
    assert "partial word timing" in text


@pytest.mark.parametrize("mic_text", ["hello again", "hello world"])
def test_multichannel_timed_word_with_longer_text_preserves_provider_text(mic_text):
    body = _two_channel_body([("remote", 0)], [("hello", 1)], second_text=mic_text)
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert f"[Mic]\n{mic_text}" in text
    assert "partial word timing" in text


def test_multichannel_untimed_word_with_longer_text_preserves_provider_text():
    body = _two_channel_body([("remote", 0)], [], second_text="hello world")
    body["transcripts"][1]["words"] = [{"type": "word", "text": "hello"}]
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Mic]\nhello world" in text
    assert "partial word timing" in text


def test_multichannel_conflicting_text_and_words_are_refused():
    body = _two_channel_body([("remote", 0)], [("different", 1)], second_text="hello world")
    with pytest.raises(ta.IncompleteTranscriptionResult, match="channel text and words disagree"):
        ta._parse_elevenlabs_stt_response_raw(body, "en")


def test_lone_mic_transcript_uses_valid_channel_index():
    body = {"transcripts": [_two_channel_body([], [("hello", 1)])["transcripts"][1]]}
    text, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Mic]\nhello" in text
    assert "channel 0 (system): transcript missing" in text.lower()


@pytest.mark.parametrize("indices", [[0, 1], [7, 7], ["unknown", "unknown"], [True, True], [0, None]])
def test_lone_uncertain_transcript_has_unknown_channel(indices):
    words = [(f"word{i}", index) for i, index in enumerate(indices)]
    body = {"transcripts": [_two_channel_body(words, [])["transcripts"][0]]}
    rendered, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Unknown channel]\n" + " ".join(word for word, _ in words) in rendered
    assert "channel could not be identified" in rendered
    assert "channels may be swapped or merged" in rendered
    assert "[System]" not in rendered and "[Mic]" not in rendered
    assert "transcript missing" not in rendered
    assert "no speech detected" not in rendered


def test_lone_untimed_text_without_channel_evidence_is_unknown():
    body = {"transcripts": [{"text": "untimed speech", "words": []}]}
    rendered, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")
    assert "[Unknown channel]\nuntimed speech" in rendered
    assert "channel could not be identified" in rendered
    assert "[System]" not in rendered and "[Mic]" not in rendered


def _transcribe_split_bodies(tmp_path, monkeypatch, bodies):
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"synthetic")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("ELEVENLABS_STT_MULTICHANNEL_MAX_SECONDS", "1")
    with patch.object(ta, "get_audio_channel_count", return_value=2), patch.object(
        ta, "get_audio_duration", return_value=float(max(2, len(bodies)))
    ), patch.object(
        ta, "_ffmpeg_split_audio_segments", return_value=([audio] * len(bodies), tmp_path / "segments")
    ), patch.object(
        ta, "prepare_elevenlabs_upload_file", side_effect=lambda path, **kwargs: (path, None)
    ), patch.object(ta, "_post_elevenlabs_stt_raw", side_effect=bodies), patch.object(
        ta, "save_transcription"
    ) as store:
        try:
            result = ta.transcribe_with_elevenlabs_speech_to_text(audio)
        finally:
            store.assert_not_called()
    return result


@pytest.mark.parametrize("case", ["empty_side", "missing_transcript", "unknown_channel"])
def test_split_result_keeps_words_and_reports_segment_status(tmp_path, monkeypatch, case):
    first = _two_channel_body([("remote", 0)], [("reply", 1)])
    if case == "empty_side":
        second = _two_channel_body([("continued", 0)], [])
    elif case == "missing_transcript":
        second = {"transcripts": _two_channel_body([("continued", 0)], [])["transcripts"][:1]}
    else:
        second = {"transcripts": [{"text": "uncertain", "words": [
            {"type": "word", "start": 0.1, "end": 0.3, "text": "uncertain"}
        ]}]}
    result = _transcribe_split_bodies(tmp_path, monkeypatch, [first, second])
    rendered = result["transcription_text"]
    for word in ("remote", "reply", "continued" if case != "unknown_channel" else "uncertain"):
        assert rendered.count(word) == 1
    if case == "empty_side":
        assert "channel 1 (mic): no speech detected in segment 2" in rendered.lower()
    elif case == "missing_transcript":
        assert "channel 1 (mic): transcript missing in segment 2" in rendered.lower()
    else:
        assert "no speech detected" not in rendered.lower()
        assert "transcript missing" not in rendered.lower()
    if case == "unknown_channel":
        assert "channel identity could not be established in segments 2" in rendered.lower()
    ta._validate_transcription_result(result, paired=False)


@pytest.mark.parametrize("other_channel", ["empty", "absent"])
def test_one_segment_split_reports_known_empty_or_missing(tmp_path, monkeypatch, other_channel):
    body = _two_channel_body([("remote", 0)], [])
    if other_channel == "absent":
        body["transcripts"].pop()
    result = _transcribe_split_bodies(tmp_path, monkeypatch, [body])
    rendered = result["transcription_text"]
    assert rendered.count("remote") == 1
    if other_channel == "empty":
        assert "channel 1 (mic): no speech detected" in rendered.lower()
    else:
        assert "channel 1 (mic): transcript missing in segment 1" in rendered.lower()
    ta._validate_transcription_result(result, paired=False)


def test_one_segment_split_reports_unknown_channel_as_segment(tmp_path, monkeypatch):
    body = {"transcripts": [{"text": "uncertain", "words": [
        {"type": "word", "text": "uncertain", "start": 0.1, "end": 0.3}
    ]}]}
    result = _transcribe_split_bodies(tmp_path, monkeypatch, [body])
    rendered = result["transcription_text"].lower()
    assert "channel identity could not be established in segments 1" in rendered
    assert "one transcript's channel could not be identified" not in rendered
    assert "no speech detected" not in rendered
    assert "transcript missing" not in rendered
    ta._validate_transcription_result(result, paired=False)


_SPLIT_SEGMENT_STATES = {
    "SS": ("HAS_SPEECH", "HAS_SPEECH"),
    "SE": ("HAS_SPEECH", "EMPTY"),
    "ES": ("EMPTY", "HAS_SPEECH"),
    "EE": ("EMPTY", "EMPTY"),
    "SM": ("HAS_SPEECH", "MISSING"),
    "MS": ("MISSING", "HAS_SPEECH"),
    "UU": ("UNKNOWN", "UNKNOWN"),
}


def _split_state_segment(shape, number):
    if shape == "UU":
        return [{"text": f"unidentified{number}", "words": [
            {"type": "word", "text": f"unidentified{number}", "start": 0, "end": 0.2}
        ]}]
    transcripts = []
    for channel, state in enumerate(_SPLIT_SEGMENT_STATES[shape]):
        if state == "MISSING":
            continue
        word = f"channel{channel}segment{number}"
        transcripts.append({"text": word if state == "HAS_SPEECH" else "", "words": [
            {"type": "word", "text": word, "start": 0, "end": 0.2,
             "channel_index": channel}
        ] if state == "HAS_SPEECH" else []})
    return transcripts


def _expected_split_status(shapes):
    """Independent rule oracle; line wording is shared with the renderer."""
    states = [_SPLIT_SEGMENT_STATES[shape] for shape in shapes]
    unknown_numbers = [str(n) for n, pair in enumerate(states, 1) if "UNKNOWN" in pair]
    lines = []
    if unknown_numbers:
        lines.append(f"{ta._SPLIT_UNKNOWN_IDENTITY} {', '.join(unknown_numbers)}")
    for channel, name in ((0, "system"), (1, "mic")):
        channel_states = [pair[channel] for pair in states]
        if all(state == "EMPTY" for state in channel_states):
            lines.append(f"channel {channel} ({name}): {ta._SPLIT_NO_SPEECH}")
        else:
            for number, state in enumerate(channel_states, 1):
                if state == "EMPTY":
                    lines.append(
                        f"channel {channel} ({name}): {ta._SPLIT_NO_SPEECH} in segment {number}"
                    )
                elif state == "MISSING":
                    lines.append(
                        f"channel {channel} ({name}): {ta._SPLIT_TRANSCRIPT_MISSING} in segment {number}"
                    )
    return lines


@pytest.mark.parametrize("shapes", [
    *product(_SPLIT_SEGMENT_STATES, repeat=2),
    *product(_SPLIT_SEGMENT_STATES, repeat=3),
])
def test_split_status_truth_table(shapes):
    batches = [(_split_state_segment(shape, number), float(number - 1))
               for number, shape in enumerate(shapes, 1)]
    rendered = ta._render_multichannel_batches(batches, split=True)
    status = rendered.partition("Transcription status:\n")[2].split("\n\n", 1)[0]
    actual = status.splitlines() if status else []
    assert actual == _expected_split_status(shapes)


def test_empty_then_unidentified_then_speech_reports_only_confirmed_segment():
    shapes = ("ES", "UU", "SS")
    batches = [(_split_state_segment(shape, number), float(number - 1))
               for number, shape in enumerate(shapes, 1)]
    rendered = ta._render_multichannel_batches(batches, split=True)
    assert f"channel 0 (system): {ta._SPLIT_NO_SPEECH} in segment 1" in rendered
    assert f"{ta._SPLIT_UNKNOWN_IDENTITY} 2" in rendered
    assert f"channel 0 (system): {ta._SPLIT_NO_SPEECH}\n" not in rendered
    assert "in segment 2" not in rendered


def test_split_multichannel_result_refuses_conflicting_text_and_words(tmp_path, monkeypatch):
    conflicting = _two_channel_body([("remote", 0)], [("different", 1)], second_text="hello world")
    with pytest.raises(ta.IncompleteTranscriptionResult, match="channel text and words disagree"):
        _transcribe_split_bodies(tmp_path, monkeypatch, [conflicting, conflicting])


def test_split_lone_uncertain_transcript_is_unknown_and_validates(tmp_path, monkeypatch):
    uncertain = {"transcripts": [_two_channel_body([("first", 0), ("second", 1)], [])["transcripts"][0]]}
    normal = _two_channel_body([("remote", 0)], [("mic", 1)])
    result = _transcribe_split_bodies(tmp_path, monkeypatch, [uncertain, normal])
    rendered = result["transcription_text"]
    assert "[Unknown channel]\nfirst second" in rendered
    assert "channel identity could not be established in segments 1" in rendered.lower()
    assert "[System]\nfirst second" not in rendered
    assert "[Mic]\nfirst second" not in rendered
    assert "transcript missing in segment 1" not in rendered
    ta._validate_transcription_result(result, paired=False)


def test_split_multichannel_result_refuses_missing_transcripts(tmp_path, monkeypatch):
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"synthetic")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("ELEVENLABS_STT_MULTICHANNEL_MAX_SECONDS", "1")
    with patch.object(ta, "get_audio_channel_count", return_value=2), patch.object(
        ta, "get_audio_duration", return_value=2.0
    ), patch.object(
        ta, "_ffmpeg_split_audio_segments", return_value=([audio, audio], tmp_path / "segments")
    ), patch.object(
        ta, "prepare_elevenlabs_upload_file", side_effect=lambda path, **kwargs: (path, None)
    ), patch.object(ta, "_post_elevenlabs_stt_raw", side_effect=[_two_channel_body([("remote", 0)], []), {}]):
        with pytest.raises(ta.IncompleteTranscriptionResult, match="missing transcripts"):
            ta.transcribe_with_elevenlabs_speech_to_text(audio)


def _split_result(tmp_path, monkeypatch, mic, *, missing_second_mic=False):
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"synthetic")
    first = _two_channel_body([("remote", 0)], [])
    first["transcripts"][1] = mic
    second = _two_channel_body([("continued", 0)], [])
    if missing_second_mic:
        second["transcripts"].pop()
    monkeypatch.setenv("ELEVENLABS_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("ELEVENLABS_STT_MULTICHANNEL_MAX_SECONDS", "1")
    with patch.object(ta, "get_audio_channel_count", return_value=2), patch.object(
        ta, "get_audio_duration", return_value=2.0
    ), patch.object(
        ta, "_ffmpeg_split_audio_segments", return_value=([audio, audio], tmp_path / "segments")
    ), patch.object(
        ta, "prepare_elevenlabs_upload_file", side_effect=lambda path, **kwargs: (path, None)
    ), patch.object(ta, "_post_elevenlabs_stt_raw", side_effect=[first, second]):
        result = ta.transcribe_with_elevenlabs_speech_to_text(audio)
    return audio, result


def _store_split_result(audio, result, monkeypatch):
    captured = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps({"structured": {"entities": [
            {"entity_id": "ent_stored", "entity_type": "transcription"}
        ]}})
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        for i, token in enumerate(cmd):
            if token == "--file":
                captured["entity"] = json.loads(Path(cmd[i + 1]).read_text())[0]
        return _Proc()

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    monkeypatch.setattr(ta, "_neotoma_prod_cli_argv", lambda args: ["neotoma", *args])
    monkeypatch.setattr(ta.shutil, "which", lambda name: "/usr/bin/neotoma")
    monkeypatch.setattr(ta, "_neotoma_auth_preflight", lambda: (True, "ok"))
    monkeypatch.setattr(ta, "_neotoma_cli_json", lambda args: {"snapshot": captured["entity"]})
    monkeypatch.setattr(ta, "_write_transcript_sidecars", lambda *a, **k: None)
    ta._validate_transcription_result(result, paired=False)
    ta.save_transcription(audio, result, attach_audio_file=False)
    return captured["entity"]


@pytest.mark.parametrize("words", [
    [{"type": "word", "text": "mic"}],
    [{"type": "word", "text": "mic", "start": 0, "end": 0.2},
     {"type": "word", "text": "text"}],
    [],
])
def test_split_untimed_text_survives_validation_and_storage(tmp_path, monkeypatch, words):
    audio, result = _split_result(tmp_path, monkeypatch, {"text": "mic text", "words": words})
    stored = _store_split_result(audio, result, monkeypatch)
    assert "[Mic]\nmic text" in stored["transcription_text"]
    assert "partial word timing" in stored["transcription_text"]


@pytest.mark.parametrize("other_channel", ["empty", "partial"])
def test_split_partial_timing_without_other_timed_channel_validates(
    tmp_path, monkeypatch, other_channel
):
    def partial(channel):
        return {"text": f"{channel} text", "words": [
            {"type": "word", "text": channel, "start": 0, "end": 0.2},
            {"type": "word", "text": "text"},
        ]}

    system = partial("system") if other_channel == "partial" else {"text": "", "words": []}
    bodies = [{"transcripts": [system, partial("mic")]} for _ in range(2)]
    result = _transcribe_split_bodies(tmp_path, monkeypatch, bodies)
    rendered = result["transcription_text"]
    ta._validate_transcription_result(result, paired=False)
    assert rendered.count("[Mic]\nmic text") == 2
    if other_channel == "partial":
        assert rendered.count("[System]\nsystem text") == 2
    if other_channel == "empty":
        assert "channel 0 (system): no speech detected" in rendered.lower()
    else:
        assert "no speech detected" not in rendered.lower()
    assert "transcript missing" not in rendered.lower()


_CHANNEL_SHAPES = ("timed", "partial", "untimed", "empty", "missing")


@pytest.mark.parametrize(
    "shapes", [*product(_CHANNEL_SHAPES, repeat=2), *product(_CHANNEL_SHAPES, repeat=4)]
)
def test_multichannel_content_shape_table(shapes):
    """The rendered words and validation decision agree for every channel shape."""
    batches = []
    expected_words = []
    for segment_index in range(len(shapes) // 2):
        transcripts = []
        for channel_index, channel in enumerate(("system", "mic")):
            shape = shapes[2 * segment_index + channel_index]
            if shape == "missing":
                continue
            prefix = f"{channel}{'one' if segment_index == 0 else 'two'}"
            suffix = f"end{'one' if segment_index == 0 else 'two'}{channel}"
            phrase = f"{prefix} {suffix}"
            words = [
                {"type": "word", "text": prefix, "start": 0, "end": 0.2,
                 "channel_index": channel_index},
                {"type": "word", "text": suffix, "start": 0.3, "end": 0.5,
                 "channel_index": channel_index},
            ]
            if shape == "partial":
                words[1].pop("start")
                words[1].pop("end")
            elif shape == "untimed":
                words = []
            elif shape == "empty":
                phrase, words = "", []
            transcripts.append({"text": phrase, "words": words})
            if phrase:
                expected_words.extend((prefix, suffix))
        batches.append((transcripts, float(segment_index)))

    rendered = ta._render_multichannel_batches(batches, split=len(batches) > 1)
    result = {
        "backend": ta.BACKEND_ELEVENLABS, "transcription_engine": "elevenlabs_stt",
        "transcription_model": "synthetic-model", "transcription_text": rendered,
        "language": "en", "audio_duration_seconds": float(len(batches)),
        "file_size_bytes": 9,
        "raw_response": ({"transcripts": batches[0][0]} if len(batches) == 1 else
                         {"segments": [{"transcripts": transcripts} for transcripts, _ in batches]}),
    }
    expected_valid = bool(expected_words) or len(batches) == 1
    if expected_valid:
        ta._validate_transcription_result(result, paired=False)
    else:
        with pytest.raises(ta.IncompleteTranscriptionResult):
            ta._validate_transcription_result(result, paired=False)
    for word in expected_words:
        assert rendered.split().count(word) == 1


@pytest.mark.parametrize("text_present", [False, True])
@pytest.mark.parametrize("word_shape", ["absent", "empty", "untimed", "partial", "timed"])
def test_split_renderer_and_validator_share_channel_acceptance(text_present, word_shape):
    mic = {"text": "mic text" if text_present else ""}
    first = {"type": "word", "text": "mic", "start": 0, "end": 0.2}
    second = {"type": "word", "text": "text", "start": 0.3, "end": 0.5}
    if word_shape != "absent":
        mic["words"] = {
            "empty": [], "untimed": [{"type": "word", "text": "mic"}],
            "partial": [first, {"type": "word", "text": "text"}],
            "timed": [first, second],
        }[word_shape]
    system = _two_channel_body([("remote", 0)], [])["transcripts"][0]
    batches = [([system, mic], 0.0), ([system, {"text": "", "words": []}], 1.0)]
    rendered = ta._render_multichannel_batches(batches, split=True)
    result = {
        "backend": ta.BACKEND_ELEVENLABS, "transcription_engine": "elevenlabs_stt",
        "transcription_model": "synthetic-model", "transcription_text": rendered,
        "language": "en", "audio_duration_seconds": 2.0, "file_size_bytes": 9,
        "raw_response": {"segments": [{"transcripts": transcripts} for transcripts, _ in batches]},
    }
    ta._validate_transcription_result(result, paired=False)
    expected_text = "mic text" if text_present else "mic" if word_shape != "empty" and word_shape != "absent" else ""
    if expected_text:
        assert expected_text in rendered
    else:
        assert "channel 1 (mic): no speech detected" in rendered


def test_split_without_any_timed_evidence_keeps_text():
    raw = {"segments": [{"transcripts": [{"text": "not timestamped"}]}]}
    rendered = ta._render_multichannel_batches([(raw["segments"][0]["transcripts"], 0.0)], split=True)
    assert "not timestamped" in rendered
    result = {
        "backend": ta.BACKEND_ELEVENLABS, "transcription_engine": "elevenlabs_stt",
        "transcription_model": "synthetic-model", "transcription_text": rendered,
        "language": "en", "audio_duration_seconds": 1.0, "file_size_bytes": 9,
        "raw_response": raw,
    }
    ta._validate_transcription_result(result, paired=False)
    assert rendered.count("not timestamped") == 1
    assert "no speech detected" not in rendered.lower()
    assert "transcript missing" not in rendered.lower()


# ---------------------------------------------------------------------------
# Content-addressed transcription idempotency (ateles#625)
#
# The keys used to be sha256(absolute_path). Moving or renaming a recording
# therefore changed its key, so the file silently re-transcribed and re-uploaded:
# duplicate entities plus real API spend, with no error raised. These tests pin
# the property that actually matters — the key follows the BYTES, not the path.
# ---------------------------------------------------------------------------


def _write_audio(path: Path, payload: bytes = b"RIFFfake-audio-bytes-0123456789") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_idempotency_key_survives_a_move(tmp_path):
    """The same bytes at a new path must produce the same key.

    This is the exact migration case: recordings move to a staging dir on their
    way to object storage. Under path-keying this assertion fails and the file
    re-transcribes.
    """
    original = _write_audio(tmp_path / "here" / "meeting.m4a")
    key_before = ta._transcription_idempotency_key(original)

    moved = tmp_path / "there" / "renamed-by-the-migration.m4a"
    moved.parent.mkdir(parents=True, exist_ok=True)
    original.rename(moved)

    assert ta._transcription_idempotency_key(moved) == key_before


def test_file_idempotency_key_survives_a_move(tmp_path):
    """The audio-upload key must be content-addressed too.

    A path-keyed file key re-uploads the same bytes under a second source id.
    """
    original = _write_audio(tmp_path / "a" / "rec.m4a")
    key_before = ta._transcription_file_idempotency_key(original)

    moved = tmp_path / "b" / "rec.m4a"
    moved.parent.mkdir(parents=True, exist_ok=True)
    original.rename(moved)

    assert ta._transcription_file_idempotency_key(moved) == key_before


def test_different_content_gets_a_different_key(tmp_path):
    """Content-addressing must still separate genuinely different recordings."""
    one = _write_audio(tmp_path / "one.m4a", b"first recording bytes")
    two = _write_audio(tmp_path / "two.m4a", b"second recording bytes")

    assert ta._transcription_idempotency_key(one) != ta._transcription_idempotency_key(two)


def test_same_content_at_two_paths_shares_a_key(tmp_path):
    """A copy is the same recording; it must not transcribe twice."""
    payload = b"identical audio payload"
    one = _write_audio(tmp_path / "x" / "rec.m4a", payload)
    two = _write_audio(tmp_path / "y" / "different-name.m4a", payload)

    assert ta._transcription_idempotency_key(one) == ta._transcription_idempotency_key(two)


def test_key_is_stable_across_repeated_calls(tmp_path):
    audio = _write_audio(tmp_path / "rec.m4a")
    assert ta._transcription_idempotency_key(audio) == ta._transcription_idempotency_key(audio)


def test_missing_file_falls_back_to_path_keying(tmp_path):
    """An unreadable file must still yield a key rather than raising.

    Hashing needs bytes; when they are not there, degrade to the old path key
    rather than crashing a transcription run.
    """
    missing = tmp_path / "not-here.m4a"
    key = ta._transcription_idempotency_key(missing)
    assert key.startswith("transcription-audio-")


def test_is_already_transcribed_looks_up_by_content_hash(tmp_path, monkeypatch):
    """The dedupe lookup must query the content hash, not the absolute path.

    Keying the WRITE on content while the READ still asks for the old path means
    every moved file looks new, re-transcribes, and only then collides — which is
    the silent duplicate-spend path this fix exists to close.
    """
    audio = _write_audio(tmp_path / "deep" / "rec.m4a")
    seen = {}

    def fake_cli_json(args):
        seen["args"] = args
        return {"entities": [{"entity_id": "ent_x"}]}

    monkeypatch.setattr(ta, "_neotoma_cli_json", fake_cli_json)
    assert ta.is_already_transcribed(audio) is True

    args = seen["args"]
    identifier = args[args.index("--identifier") + 1]
    by_field = args[args.index("--by") + 1]

    assert identifier == ta._audio_content_hash(audio)
    assert by_field == "audio_content_sha256"
    assert str(audio.resolve()) not in args


def test_is_already_transcribed_finds_a_moved_recording(tmp_path, monkeypatch):
    """End-to-end of the defect: transcribe at path A, move to B, must dedupe.

    The stub stands in for Neotoma, indexing stored recordings by the identifier
    the writer used. Under path-keying the lookup for B misses and the file
    re-transcribes; under content-addressing it hits.
    """
    audio = _write_audio(tmp_path / "orig" / "session.m4a")
    stored = {ta._transcription_idempotency_key(audio): True}

    def fake_cli_json(args):
        identifier = args[args.index("--identifier") + 1]
        key = f"transcription-audio-{identifier}"
        return {"entities": [{"entity_id": "ent_x"}] if key in stored else []}

    monkeypatch.setattr(ta, "_neotoma_cli_json", fake_cli_json)

    moved = tmp_path / "archive" / "2026-09-01-session.m4a"
    moved.parent.mkdir(parents=True, exist_ok=True)
    audio.rename(moved)

    assert ta.is_already_transcribed(moved) is True


@pytest.mark.parametrize("mic_text,expected", [
    ("", "channel 1 (mic): no speech detected"),
    ("hello again", "[Mic]\nhello again"),
])
def test_stored_entity_records_the_content_hash(tmp_path, monkeypatch, mic_text, expected):
    """The hash must be persisted, or the lookup has nothing to match against."""
    audio = _write_audio(tmp_path / "rec.m4a")
    captured = {}
    body = _two_channel_body([("remote", 0)], [], second_text=mic_text)
    if mic_text:
        body["transcripts"][1]["words"] = [
            {"type": "word", "start": 0, "end": 0.2, "text": "hello", "channel_index": 1}
        ]
    transcript, _ = ta._parse_elevenlabs_stt_response_raw(body, "en")

    class _Proc:
        returncode = 0
        stdout = json.dumps(
            {"structured": {"entities": [{"entity_id": "ent_stored", "entity_type": "transcription"}]}}
        )
        stderr = ""

    def fake_run(cmd, *a, **kw):
        for i, tok in enumerate(cmd):
            if tok == "--file":
                captured["entities"] = json.loads(Path(cmd[i + 1]).read_text())
        return _Proc()

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    monkeypatch.setattr(ta, "_neotoma_prod_cli_argv", lambda args: ["neotoma", *args])
    monkeypatch.setattr(ta.shutil, "which", lambda name: "/usr/bin/neotoma")
    monkeypatch.setattr(ta, "_neotoma_auth_preflight", lambda: (True, "ok"))
    monkeypatch.setattr(ta, "_neotoma_cli_json", lambda args: {"snapshot": captured["entities"][0]})
    monkeypatch.setattr(ta, "_write_transcript_sidecars", lambda *a, **k: None)

    ta.save_transcription(
        audio,
        {
            "transcription_text": transcript,
            "language": "en",
            "audio_duration_seconds": 1.0,
            "file_size_bytes": 10,
        },
        attach_audio_file=False,
    )

    entity = captured["entities"][0]
    assert entity["audio_content_sha256"] == ta._audio_content_hash(audio)
    assert expected in entity["transcription_text"]
    if mic_text:
        assert "partial word timing" in entity["transcription_text"]


def test_stored_entity_records_transcription_engine_and_model(tmp_path, monkeypatch):
    """Stored provenance must identify whether audio stayed local or left-device."""
    audio = _write_audio(tmp_path / "rec.m4a")
    captured = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps(
            {"structured": {"entities": [{"entity_id": "ent_stored", "entity_type": "transcription"}]}}
        )
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        for i, token in enumerate(cmd):
            if token == "--file":
                captured["entities"] = json.loads(Path(cmd[i + 1]).read_text())
        return _Proc()

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    monkeypatch.setattr(ta, "_neotoma_prod_cli_argv", lambda args: ["neotoma", *args])
    monkeypatch.setattr(ta.shutil, "which", lambda name: "/usr/bin/neotoma")
    monkeypatch.setattr(ta, "_neotoma_auth_preflight", lambda: (True, "ok"))
    monkeypatch.setattr(ta, "_neotoma_cli_json", lambda args: {"snapshot": captured["entities"][0]})

    ta.save_transcription(
        audio,
        {
            "transcription_text": "hello",
            "language": "en",
            "transcription_engine": "local_whisper_cpp",
            "transcription_model": "ggml-test.bin",
        },
        attach_audio_file=False,
    )

    entity = captured["entities"][0]
    assert entity["transcription_engine"] == "local_whisper_cpp"
    assert entity["transcription_model"] == "ggml-test.bin"


def test_attach_uses_remote_safe_ingest_not_server_local_file_path(tmp_path, monkeypatch):
    """ateles#1083 regression: hosted Neotoma rejects `store --file-path` with
    ERR_FILE_PATH_IS_SERVER_LOCAL because the path only resolves on the
    daemon's own filesystem, not the server's. Attaching audio must go
    through `neotoma ingest --source-file`, which lets the CLI itself decide
    whether to upload bytes (`file_content`) or reference a local path
    (`file_path`) based on the target base URL — never a bare `store
    --file-path` call. This test fails if that call shape reappears.
    """
    audio = _write_audio(tmp_path / "memo.m4a")
    captured = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps(
            {
                "structured": {
                    "entities": [{"entity_id": "ent_stored", "entity_type": "transcription"}]
                },
                "unstructured": {"source_id": "src_stored"},
            }
        )
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        captured["cmd"] = cmd
        for i, token in enumerate(cmd):
            if token == "--entities":
                captured["entities"] = json.loads(Path(cmd[i + 1]).read_text())
        return _Proc()

    def fake_cli_json(args):
        if args[:2] == ["schemas", "get"]:
            return None  # lookup unavailable: every required field is verified
        if args[:2] == ["entities", "get"]:
            return {"snapshot": captured["entities"][0]}
        if args[:2] == ["observations", "list"]:
            return {
                "observations": [
                    {"source_id": "src_stored", "entity_id": "ent_stored"}
                ]
            }
        if args[:2] == ["sources", "get"]:
            return {"source": {"content_hash": captured["entities"][0]["audio_content_sha256"]}}
        raise AssertionError(f"unexpected CLI call in test: {args}")

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    monkeypatch.setattr(ta, "_neotoma_prod_cli_argv", lambda args: ["neotoma", *args])
    monkeypatch.setattr(ta.shutil, "which", lambda name: "/usr/bin/neotoma")
    monkeypatch.setattr(ta, "_neotoma_auth_preflight", lambda: (True, "ok"))
    monkeypatch.setattr(ta, "_neotoma_cli_json", fake_cli_json)
    monkeypatch.setattr(ta, "_write_transcript_sidecars", lambda *a, **k: None)

    ta.save_transcription(
        audio,
        {"transcription_text": "hello from a memo", "language": "en"},
        attach_audio_file=True,
    )

    cmd = captured["cmd"]
    assert "ingest" in cmd, f"attach must use `neotoma ingest`, got: {cmd}"
    assert "--source-file" in cmd
    assert str(audio.resolve()) in cmd
    # The permanent regression: a server-local file_path handed to `store`.
    assert "--file-path" not in cmd, (
        "attach must never pass --file-path to `store` — hosted Neotoma "
        "resolves that path on its OWN filesystem and rejects it with "
        "ERR_FILE_PATH_IS_SERVER_LOCAL (ateles#1083)"
    )
    entity = captured["entities"][0]
    assert entity["transcription_text"] == "hello from a memo"


def test_record_meeting_audio_imports_in_clean_checkout(tmp_path):
    """The recorder must not depend on the gitignored scripts/config.py."""
    script = Path(__file__).with_name("record_meeting_audio.py")
    code = """
import importlib.util, sys, types
numpy = types.ModuleType('numpy')
numpy.ndarray = object
numpy.int16 = object()
sys.modules['numpy'] = numpy
sounddevice = types.ModuleType('sounddevice')
sounddevice.PortAudioError = RuntimeError
sys.modules['sounddevice'] = sounddevice
spec = importlib.util.spec_from_file_location('record_meeting_audio_clean', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.DATA_DIR)
"""
    env = {**os.environ, "DATA_DIR": str(tmp_path / "data")}
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", code, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(tmp_path / "data")


# --- Backend routing: the free local path is the default ---------------------


def test_elevenlabs_without_a_key_raises_rather_than_billing_openai(
    tmp_path, monkeypatch
):
    """Diarization requested but unusable must not silently become a paid call.

    Falling through here would spend money on the metered OpenAI path AND drop
    the diarization the caller asked for — a meeting transcript with every
    speaker merged into one voice looks fine and is wrong.
    """
    import transcribe_audio as ta

    audio = tmp_path / "memo.wav"
    audio.write_bytes(b"RIFF0000WAVE")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-decoy-must-not-be-used")
    monkeypatch.setattr(ta, "get_audio_duration", lambda _p: 5.0)

    with pytest.raises(RuntimeError, match="ELEVENLABS_API_KEY"):
        ta.transcribe_audio_file(audio, use_diarization=True, backend="elevenlabs")


def test_default_routing_uses_the_local_backend(tmp_path, monkeypatch):
    """With both paid keys present, an ordinary memo still goes local (free)."""
    import transcribe_audio as ta

    audio = tmp_path / "memo.wav"
    audio.write_bytes(b"RIFF0000WAVE")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.delenv("RECORD_MEETING_DIARIZE", raising=False)
    monkeypatch.setattr(ta, "get_audio_duration", lambda _p: 5.0)

    seen = {}

    def fake_local(path, **kwargs):
        seen["path"] = path
        return {
            "transcription_text": "Local text.",
            "language": "en",
            "backend": "local",
            "transcription_engine": "local_whisper_cpp",
            "transcription_model": "ggml-test.bin",
            "rms_db": -30.0,
            "silence": False,
        }

    monkeypatch.setattr(ta, "transcribe_local", fake_local)

    result = ta.transcribe_audio_file(audio)

    assert result["backend"] == "local"
    assert result["transcription_engine"] == "local_whisper_cpp"
    assert result["transcription_model"] == "ggml-test.bin"
    assert result["transcription_text"] == "Local text."
    assert seen["path"] == audio


def test_m4a_ffprobe_channel_count_drives_public_backend_routing(tmp_path, monkeypatch):
    """A real public-call path must use ffprobe for compressed multichannel audio."""
    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"not-real-audio")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "configured")
    monkeypatch.delenv("RECORD_MEETING_DIARIZE", raising=False)
    monkeypatch.setattr(ta, "get_audio_duration", lambda _path: 5.0)
    completed = types.SimpleNamespace(returncode=0, stdout="2\n", stderr="")
    monkeypatch.setattr(ta.shutil, "which", lambda name: "/usr/bin/ffprobe")
    monkeypatch.setattr(ta.subprocess, "run", lambda *args, **kwargs: completed)

    def fake_fluid(path, **kwargs):
        assert kwargs["channel_count"] == 2
        return {
            "transcription_text": "Two speakers.",
            "language": "en",
            "audio_duration_seconds": 5.0,
            "file_size_bytes": path.stat().st_size,
            "transcription_engine": "local_fluid_audio",
            "transcription_model": "FluidAudio + Parakeet v3",
        }

    monkeypatch.setattr(ta, "transcribe_fluid", fake_fluid)

    result = ta.transcribe_audio_file(audio)

    assert result["transcription_engine"] == "local_fluid_audio"


def test_no_speech_marker_is_not_run_through_stutter_cleanup(tmp_path, monkeypatch):
    """The marker is prose we wrote, not a transcript; postprocessing would maul it."""
    import transcribe_audio as ta

    audio = tmp_path / "quiet.wav"
    audio.write_bytes(b"RIFF0000WAVE")
    monkeypatch.setattr(ta, "get_audio_duration", lambda _p: 0.75)

    marker = "[NO SPEECH DETECTED — raw output was '.'. No content.]"
    monkeypatch.setattr(
        ta,
        "transcribe_local",
        lambda path, **kw: {
            "transcription_text": marker,
            "language": "en",
            "backend": "local",
            "rms_db": -31.5,
            "silence": True,
        },
    )

    result = ta.transcribe_audio_file(audio)

    assert result["transcription_text"] == marker
    assert result["silence"] is True


def _stub_chunked_local_memo(monkeypatch, tmp_path, *, chunks, segments=None):
    """Stub whisper binaries and the chunker so a long mono memo runs locally."""
    import chunked_whisper as cw
    import local_whisper as lw

    model = tmp_path / lw.DEFAULT_MODEL_NAME
    model.write_bytes(b"x")
    monkeypatch.setattr(lw, "resolve_whisper_cli", lambda env=None: "/bin/true")
    monkeypatch.setattr(lw, "resolve_ffmpeg", lambda env=None: "/bin/true")
    monkeypatch.setattr(lw, "resolve_model_path", lambda env=None: model)
    monkeypatch.setattr(lw, "measure_sustained_rms_db", lambda *_a, **_k: -30.0)
    def fake_convert(audio_path, dest_dir, **_kw):
        wav = Path(dest_dir) / "x.16k.wav"
        wav.write_bytes(b"RIFF")
        return wav

    monkeypatch.setattr(lw, "convert_to_wav16k_mono", fake_convert)
    monkeypatch.setattr(
        lw, "_wav_duration_seconds", lambda _wav: cw.CHUNK_SECONDS + 1.0
    )
    monkeypatch.setattr(
        cw,
        "whisper_cli_asr",
        lambda *_a, **_k: lambda *_a, **_k: pytest.fail(
            "fake chunker unexpectedly ran ASR"
        ),
    )
    monkeypatch.setattr(
        cw,
        "transcribe_track",
        lambda *_a, **_k: {
            "segments": list(segments or []),
            "chunks": list(chunks),
        },
    )
    monkeypatch.setattr(ta, "get_audio_channel_count", lambda _: 1)
    monkeypatch.setattr(ta, "get_audio_duration", lambda _: 121.0)
    monkeypatch.setenv("RECORD_MEETING_DIARIZE", "0")


def test_all_withheld_chunked_memo_keeps_rejected_text_in_raw_response(
    tmp_path, monkeypatch
):
    """Non-diarized memo: every chunk withheld → markers + text in raw_response."""
    _stub_chunked_local_memo(
        monkeypatch,
        tmp_path,
        chunks=[
            {
                "kind": "chunk",
                "index": 0,
                "start": 0.0,
                "end": 121.0,
                "status": "screened: repeated_phrase",
                "reason": "repeated_phrase",
                "detail": "synthetic loop",
                "withheld_text": "loop loop loop",
            }
        ],
    )
    audio = tmp_path / "all-withheld.m4a"
    audio.write_bytes(b"x")

    result = ta.transcribe_audio_file(audio, backend="local", use_diarization=False)

    assert "[SPEECH WITHHELD" in result["transcription_text"]
    assert "raw_response" in result
    chunk = result["raw_response"]["chunks"][0]
    assert chunk["status"] == "screened: repeated_phrase"
    assert chunk["withheld_text"] == "loop loop loop"
    assert chunk["reason"] == "repeated_phrase"
    ta._validate_transcription_result(result, paired=False)


def test_mixed_kept_and_withheld_chunked_memo_keeps_rejected_text_in_raw_response(
    tmp_path, monkeypatch
):
    """Non-diarized memo: kept + withheld chunks both reach stored raw_response."""
    _stub_chunked_local_memo(
        monkeypatch,
        tmp_path,
        segments=[{"start": 0.0, "end": 2.0, "text": "Usable opening."}],
        chunks=[
            {
                "kind": "chunk",
                "index": 0,
                "start": 0.0,
                "end": 120.0,
                "status": "ok",
            },
            {
                "kind": "chunk",
                "index": 1,
                "start": 120.0,
                "end": 121.0,
                "status": "screened: foreign_diacritic",
                "reason": "foreign_diacritic",
                "detail": "unexpected language",
                "withheld_text": "rejected words",
            },
        ],
    )
    audio = tmp_path / "mixed.m4a"
    audio.write_bytes(b"x")

    result = ta.transcribe_audio_file(audio, backend="local", use_diarization=False)

    assert "Usable opening." in result["transcription_text"]
    assert "[SPEECH WITHHELD" in result["transcription_text"]
    chunks = result["raw_response"]["chunks"]
    assert chunks[0]["status"] == "ok"
    assert chunks[1]["status"] == "screened: foreign_diacritic"
    assert chunks[1]["withheld_text"] == "rejected words"
    ta._validate_transcription_result(result, paired=False)


def test_stored_chunk_evidence_with_seam_records_validates(tmp_path, monkeypatch):
    """The chunker's seam records survive storage and pass the result contract."""
    _stub_chunked_local_memo(
        monkeypatch,
        tmp_path,
        segments=[{"start": 0.0, "end": 2.0, "text": "Usable opening."}],
        chunks=[
            {"kind": "chunk", "index": 0, "start": 0.0, "end": 120.0, "status": "ok"},
            {"kind": "chunk", "index": 1, "start": 120.0, "end": 121.0,
             "status": "screened: foreign_diacritic", "reason": "foreign_diacritic",
             "detail": "unexpected language", "withheld_text": "rejected words"},
            {"kind": "seam", "at": 120.0, "replaced": False},
        ],
    )
    audio = tmp_path / "seam.m4a"
    audio.write_bytes(b"x")

    result = ta.transcribe_audio_file(audio, backend="local", use_diarization=False)

    assert result["raw_response"]["chunks"][2] == {
        "kind": "seam", "at": 120.0, "replaced": False,
    }
    ta._validate_transcription_result(result, paired=False)
    broken = json.loads(json.dumps(result))
    del broken["raw_response"]["chunks"][1]["withheld_text"]
    with pytest.raises(Exception, match="withheld chunk keeps its text and reason"):
        ta._validate_transcription_result(broken, paired=False)


_SIDECAR_RESULT = {
    "transcription_text": "Usable opening.",
    "raw_response": {"chunks": [{
        "kind": "chunk", "index": 0, "start": 0.0, "end": 121.0,
        "status": "screened: repeated_phrase", "reason": "repeated_phrase",
        "detail": "synthetic loop", "withheld_text": "withheld private words",
    }]},
}


def _sidecar_paths(audio):
    return (audio.with_suffix(audio.suffix + ".transcript.txt"),
            audio.with_suffix(audio.suffix + ".stt_raw.json"))


@pytest.mark.parametrize("replace", [False, True])
def test_sidecars_are_no_broader_than_a_private_recording(tmp_path, replace):
    """A 0600 recording yields 0600 sidecars, fresh or replacing a 0644 one."""
    audio = tmp_path / "private.m4a"
    audio.write_bytes(b"synthetic")
    audio.chmod(0o600)
    old_umask = os.umask(0o022)
    try:
        if replace:
            for path in _sidecar_paths(audio):
                path.write_text("stale", encoding="utf-8")
                path.chmod(0o644)
        ta._write_transcript_sidecars(audio, _SIDECAR_RESULT)
    finally:
        os.umask(old_umask)
    txt, raw = _sidecar_paths(audio)
    assert txt.stat().st_mode & 0o777 == 0o600
    assert raw.stat().st_mode & 0o777 == 0o600
    assert txt.read_text(encoding="utf-8") == "Usable opening."
    assert "withheld private words" in raw.read_text(encoding="utf-8")
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [audio.name, txt.name, raw.name])


def test_sidecars_follow_a_group_readable_recording_mode(tmp_path):
    audio = tmp_path / "shared.m4a"
    audio.write_bytes(b"synthetic")
    audio.chmod(0o640)
    ta._write_transcript_sidecars(audio, _SIDECAR_RESULT)
    for path in _sidecar_paths(audio):
        assert path.stat().st_mode & 0o777 == 0o640


def test_sidecars_fall_back_to_0600_when_the_recording_mode_is_unreadable(
    tmp_path, monkeypatch
):
    audio = tmp_path / "unreadable.m4a"
    audio.write_bytes(b"synthetic")
    audio.chmod(0o644)
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if Path(path) == audio:
            raise PermissionError("synthetic")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(ta.os, "stat", fake_stat)
    ta._write_transcript_sidecars(audio, _SIDECAR_RESULT)
    monkeypatch.undo()
    for path in _sidecar_paths(audio):
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('store_only', [False, True])
def test_denied_store_recovers_cached_pair_without_asr(tmp_path, monkeypatch, store_only):
    audio = tmp_path / 'sample remote.wav'
    mic = tmp_path / 'sample mic.wav'
    audio.write_bytes(b'system audio')
    mic.write_bytes(b'microphone audio')
    result = complete_result(audio, mic, text='System/1: hello\nMic/1: yes')
    argv = ['transcribe_audio.py', str(audio), '--mic-file', str(mic),
            '--capture-method', 'platform_native']
    monkeypatch.setattr(sys, 'argv', argv)
    with patch.object(ta, 'transcribe_two_files', return_value=result) as asr, patch.object(
        ta, '_merge_transcription_relate_targets', return_value=([], None)
    ), patch.object(ta, 'save_transcription', side_effect=RuntimeError('capability_denied')):
        with pytest.raises(SystemExit):
            ta.main()
        asr.assert_called_once()
    pending = audio.with_suffix('.wav.pending-store.json')
    assert pending.stat().st_mode & 0o777 == 0o600
    assert json.loads(pending.read_text())['result'] == result
    monkeypatch.setattr(sys, 'argv', argv + (['--store-only'] if store_only else []))
    with patch.object(ta, 'transcribe_two_files', side_effect=AssertionError('ASR repeated')), patch.object(
        ta, 'transcribe_audio_file', side_effect=AssertionError('ASR repeated')
    ), patch.object(ta, '_merge_transcription_relate_targets', return_value=([], None)), patch.object(
        ta, 'save_transcription', return_value={**result, 'entity_id': 'ent_synthetic'}
    ) as store:
        ta.main()
    assert store.call_args.args[:2] == (audio, result)
    assert store.call_args.kwargs['extra_entity_fields']['capture_method'] == 'platform_native'
    assert audio.read_bytes() == b'system audio'
    assert mic.read_bytes() == b'microphone audio'
    assert audio.with_suffix('.wav.stt_raw.json').exists()


@pytest.mark.parametrize('change', ['audio', 'mic', 'context', 'missing'])
def test_store_only_refuses_unbound_pending_result(tmp_path, monkeypatch, change):
    audio = tmp_path / 'sample.wav'
    mic = tmp_path / 'mic.wav'
    audio.write_bytes(b'audio')
    mic.write_bytes(b'mic')
    context = {'capture_method': 'platform_native'}
    ta._write_pending_store(audio, mic, context, complete_result(audio, mic))
    if change == 'audio':
        audio.write_bytes(b'changed')
    elif change == 'mic':
        mic.write_bytes(b'changed')
    elif change == 'context':
        context['capture_method'] = 'unknown'
    else:
        audio.with_suffix('.wav.pending-store.json').unlink()
    with pytest.raises(RuntimeError, match='pending store'):
        ta._read_pending_store(audio, mic, context, required=True)


@pytest.mark.parametrize('setting,value', [
    ('TRANSCRIBE_CLEAN_STUTTERS', '0'), ('TRANSCRIBE_LABEL_MIC', 'Different'),
    ('TRANSCRIBE_UTTERANCE_GAP_SECONDS', '2.8'), ('TRANSCRIBE_WHISPER_MODEL_NAME', 'different.bin'),
    ('TRANSCRIBE_FLUID_COMPUTE_UNITS', 'ane'), ('TRANSCRIBE_DEFAULT_LANGUAGE', 'spa'),
    ('TRANSCRIBE_PROPER_NOUNS', 'Different=variant'),
])
def test_cli_pending_cache_rejects_changed_processing_options(tmp_path, monkeypatch, setting, value):
    audio = tmp_path / 'sample.wav'
    audio.write_bytes(b'audio')
    result = complete_result(audio)
    argv = ['transcribe_audio.py', str(audio)]
    monkeypatch.setattr(sys, 'argv', argv)
    with patch.object(ta, '_merge_transcription_relate_targets', return_value=([], None)), patch.object(
        ta, 'transcribe_audio_file', return_value=result
    ), patch.object(ta, 'save_transcription', side_effect=RuntimeError('capability_denied')):
        with pytest.raises(SystemExit):
            ta.main()
    monkeypatch.setenv(setting, value)
    monkeypatch.setattr(sys, 'argv', argv + ['--store-only'])
    with patch.object(ta, '_merge_transcription_relate_targets', return_value=([], None)), patch.object(
        ta, 'transcribe_audio_file', side_effect=AssertionError('unexpected ASR')
    ) as asr, patch.object(ta, 'save_transcription') as store:
        with pytest.raises(SystemExit):
            ta.main()
        asr.assert_not_called()
        store.assert_not_called()


@pytest.mark.parametrize('source', ['file', 'neotoma'])
def test_cli_pending_cache_binds_resolved_vocabulary(tmp_path, monkeypatch, source):
    audio = tmp_path / 'sample.wav'
    audio.write_bytes(b'audio')
    vocabulary = tmp_path / 'vocabulary.json'
    vocabulary.write_text(json.dumps([['Synthetic', 'old']]))
    monkeypatch.setenv('TRANSCRIBE_PROPER_NOUNS_FILE', str(vocabulary))
    resolved = [('Synthetic', 'old')]
    monkeypatch.setattr(ta, '_proper_nouns_from_neotoma', lambda: list(resolved) if source == 'neotoma' else [])
    argv = ['transcribe_audio.py', str(audio)]
    monkeypatch.setattr(sys, 'argv', argv)
    with patch.object(ta, '_merge_transcription_relate_targets', return_value=([], None)), patch.object(
        ta, 'transcribe_audio_file', return_value=complete_result(audio)
    ), patch.object(ta, 'save_transcription', side_effect=RuntimeError('capability_denied')):
        with pytest.raises(SystemExit):
            ta.main()
    if source == 'file':
        vocabulary.write_text(json.dumps([['Synthetic', 'new']]))
    else:
        resolved[:] = [('Synthetic', 'new')]
    monkeypatch.setattr(sys, 'argv', argv + ['--store-only'])
    with patch.object(ta, '_merge_transcription_relate_targets', return_value=([], None)), patch.object(
        ta, 'transcribe_audio_file', side_effect=AssertionError('unexpected ASR')
    ) as asr, patch.object(ta, 'save_transcription') as store:
        with pytest.raises(SystemExit):
            ta.main()
        asr.assert_not_called()
        store.assert_not_called()


# --------------------------------------------------------------------------
# Unreadable audio: report the errno, and name cloud eviction distinctly.
# Neither message may carry the recording's path or name.
# --------------------------------------------------------------------------


def test_unreadable_audio_hash_logs_errno_without_path(tmp_path, capsys):
    audio = _write_audio(tmp_path / "private-memo-name.m4a")
    audio.chmod(0)
    try:
        if os.access(audio, os.R_OK):
            pytest.skip("running with privileges that bypass file modes")
        assert ta._audio_content_hash(audio) is None
    finally:
        audio.chmod(0o600)
    err = capsys.readouterr().err
    assert "errno=13 (EACCES)" in err
    assert "private-memo-name" not in err
    assert str(tmp_path) not in err


def test_pending_store_identity_names_the_errno(tmp_path):
    audio = _write_audio(tmp_path / "private-memo-name.m4a")
    audio.chmod(0)
    try:
        if os.access(audio, os.R_OK):
            pytest.skip("running with privileges that bypass file modes")
        with pytest.raises(RuntimeError) as info:
            ta._pending_store_identity(audio, None)
    finally:
        audio.chmod(0o600)
    message = str(info.value)
    assert "errno=13 (EACCES)" in message
    assert "private-memo-name" not in message


def test_pending_store_identity_reports_cloud_eviction_distinctly(tmp_path, monkeypatch):
    audio = _write_audio(tmp_path / "private-memo-name.m4a")
    real_open = open

    def evicted_open(path, *args, **kwargs):
        if Path(path) == audio:
            raise OSError(11, "Resource deadlock avoided")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", evicted_open)
    monkeypatch.setattr(ta, "is_cloud_evicted", lambda _p: True)

    with pytest.raises(RuntimeError) as info:
        ta._pending_store_identity(audio, None)
    message = str(info.value)
    assert f"audio unreadable ({ta.AUDIO_EVICTED_BY_CLOUD_STORAGE})." in message
    assert "errno=" not in message
    assert "Download it from iCloud" in message and "then re-run the import." in message
    assert "\n" not in message  # the importer summary shows one line
    assert "private-memo-name" not in message


@pytest.mark.parametrize(
    "extras, expected",
    [
        # Flag set but blocks still allocated: only the SF_DATALESS check
        # can return True here, so this case cannot pass via the fallback.
        ({"st_blocks": 8, "st_flags": 0x40000000}, True),
        ({"st_blocks": 0, "st_flags": 0}, True),            # no blocks, non-empty
        ({"st_blocks": 8, "st_flags": 0}, False),           # resident
    ],
    ids=["dataless-flag", "zero-blocks", "resident"],
)
def test_is_cloud_evicted_detects_placeholders(extras, expected):
    from ateles.runtime_paths import is_cloud_evicted

    # A plain stand-in, not os.stat_result: st_flags is a macOS/BSD-only
    # field that os.stat_result() rejects on Linux.
    st = types.SimpleNamespace(st_size=500, **extras)
    assert is_cloud_evicted(st) is expected


def test_is_cloud_evicted_without_st_flags_uses_the_block_fallback():
    """Linux stat results have no st_flags at all."""
    from ateles.runtime_paths import is_cloud_evicted

    assert is_cloud_evicted(types.SimpleNamespace(st_size=500, st_blocks=0)) is True
    assert is_cloud_evicted(types.SimpleNamespace(st_size=500, st_blocks=8)) is False


def test_is_cloud_evicted_false_for_real_file(tmp_path):
    from ateles.runtime_paths import is_cloud_evicted

    assert is_cloud_evicted(_write_audio(tmp_path / "rec.m4a")) is False
    assert is_cloud_evicted(tmp_path / "missing.m4a") is False


def _guard_events(*rows):
    return [
        {"start": float(i), "end": i + 0.2, "group": group, "text": word}
        for i, (word, group) in enumerate(rows)
    ]


def _guard_patched(monkeypatch, transform):
    original = ta.group_utterances
    monkeypatch.setattr(ta, "group_utterances", lambda events, **kw: transform(original(events, **kw)))


def test_merge_keeps_every_word_of_a_normal_call():
    events = _guard_events(("yes", 0), ("yes", 0), ("hello", 1), ("world", 1), ("yes", 1))
    text = ta._merge_word_events_by_utterance(events, {0: "System", 1: "Mic"})
    assert text == "[System]\nyes yes\n\n[Mic]\nhello world yes"


def test_merge_without_usable_words_falls_back():
    events = [
        {"start": 0.0, "end": 0.2, "group": 0, "text": "  "},
        {"start": 1.0, "end": 1.2, "group": None, "text": "unassigned"},
    ]
    assert ta._merge_word_events_by_utterance(events) is None


def test_merge_accepts_words_arriving_out_of_start_order():
    events = _guard_events(("second", 0), ("first", 0))
    events[0]["start"], events[1]["start"] = events[1]["start"], events[0]["start"]
    assert ta._merge_word_events_by_utterance(events) == "[0]\nfirst second"


def test_merge_keeps_every_word_of_a_diarized_call():
    events = _guard_events(("one", "A"), ("two", "B"), ("three", "A"))
    text = ta._merge_word_events_by_utterance(events, {"A": "Ana", "B": "Bo"})
    assert "one" in text and "two" in text and "three" in text


def test_merge_refuses_a_channel_whose_words_are_lost(monkeypatch):
    _guard_patched(monkeypatch, lambda utterances: [u for u in utterances if u["group"] != 1])
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("remote", 0), ("micword", 1)), {0: "System", 1: "Mic"})


def test_merge_refuses_one_repeated_word_lost(monkeypatch):
    def drop_one_yes(utterances):
        for u in utterances:
            u["text"] = u["text"].replace("yes yes", "yes", 1)
        return utterances

    _guard_patched(monkeypatch, drop_one_yes)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("yes", 0), ("yes", 0)), {0: "System", 1: "Mic"})


def test_merge_refuses_lost_word_offset_by_identical_duplicate(monkeypatch):
    def lose_and_duplicate(utterances):
        utterances[0]["text"] = "yes yes other"
        return utterances

    _guard_patched(monkeypatch, lose_and_duplicate)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("yes", 0), ("other", 0), ("yes", 0)))


def test_merge_refuses_identical_words_exchanged_between_channels(monkeypatch):
    def exchange_words(utterances):
        for utterance in utterances:
            utterance["text"] = "other yes" if utterance["group"] == 0 else "yes later"
        return utterances

    _guard_patched(monkeypatch, exchange_words)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(
            _guard_events(("yes", 0), ("other", 0), ("later", 1), ("yes", 1))
        )


def test_merge_refuses_different_words_swapped_in_one_channel(monkeypatch):
    def swap_words(utterances):
        utterances[0]["text"] = "second first"
        return utterances

    _guard_patched(monkeypatch, swap_words)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("first", 0), ("second", 0)))


def test_merge_refuses_a_duplicated_word(monkeypatch):
    def duplicate_word(utterances):
        utterances[0]["text"] += " remote"
        return utterances

    _guard_patched(monkeypatch, duplicate_word)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("remote", 0), ("micword", 1)))


def test_merge_refuses_an_invented_word_in_a_group(monkeypatch):
    def invent_word(utterances):
        utterances[0]["text"] += " invented"
        return utterances

    _guard_patched(monkeypatch, invent_word)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("remote", 0), ("micword", 1)))


def test_merge_refuses_a_changed_word(monkeypatch):
    def change_word(utterances):
        utterances[0]["text"] = utterances[0]["text"].replace("remote", "altered")
        return utterances

    _guard_patched(monkeypatch, change_word)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("remote", 0), ("micword", 1)))


def test_merge_refuses_words_moved_to_the_other_channel(monkeypatch):
    def move_mic_to_system(utterances):
        for u in utterances:
            if u["group"] == 1:
                u["group"] = 0
        return utterances

    _guard_patched(monkeypatch, move_mic_to_system)
    with pytest.raises(ta.IncompleteTranscriptionResult, match="word count"):
        ta._merge_word_events_by_utterance(_guard_events(("remote", 0), ("micword", 1)), {0: "System", 1: "Mic"})


@pytest.mark.parametrize("route", ["multichannel", "diarized_mono", "split_multichannel"])
def test_lossy_merge_from_cli_never_stores(tmp_path, monkeypatch, capsys, route):
    audio = _write_audio(tmp_path / "synthetic.wav")
    monkeypatch.setattr(sys, "argv", ["transcribe_audio.py", str(audio), "--backend", "elevenlabs"])
    monkeypatch.setenv("ELEVENLABS_API_KEY", "synthetic-key")
    monkeypatch.setenv("ELEVENLABS_STT_MULTICHANNEL_MAX_SECONDS", "3500")
    monkeypatch.setattr(ta, "get_audio_channel_count", lambda path: 1 if route == "diarized_mono" else 2)
    monkeypatch.setattr(ta, "get_audio_duration", lambda path: 3601.0 if route == "split_multichannel" else 30.0)
    monkeypatch.setattr(ta, "prepare_elevenlabs_upload_file", lambda path, **kw: (path, None))
    monkeypatch.setattr(ta, "_merge_transcription_relate_targets", lambda *a: ([], None))
    monkeypatch.setattr(ta, "_find_transcription_by_content", lambda *a: None)
    monkeypatch.setattr(ta, "_content_claim", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr(ta, "_read_pending_store", lambda *a, **kw: None)
    if route == "split_multichannel":
        split_dir = tmp_path / "split"
        split_dir.mkdir()
        monkeypatch.setattr(ta, "_ffmpeg_split_audio_segments", lambda *a, **kw: ([audio], split_dir))

    def word(text, speaker=None):
        return {"start": 0.0, "end": 0.2, "text": text, "type": "word", "speaker_id": speaker}

    if route == "diarized_mono":
        body = {"text": "remote micword", "words": [word("remote", "A"), word("micword", "B")]}
    else:
        body = {"transcripts": [
            {"text": "remote", "words": [word("remote")]},
            {"text": "micword", "words": [word("micword")]},
        ]}
    monkeypatch.setattr(ta, "_post_elevenlabs_stt_raw", lambda *a: body)

    def lose_word(utterances):
        return [u for u in utterances if u["text"] != "micword"]

    _guard_patched(monkeypatch, lose_word)
    with patch.object(ta, "save_transcription") as store, patch.object(
        ta, "_write_pending_store"
    ) as pending:
        with pytest.raises(SystemExit) as exit_info:
            ta.main()
    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "ERR_INCOMPLETE_TRANSCRIPTION_RESULT: merged word count mismatch by channel" in stderr
    assert "remote" not in stderr
    assert "micword" not in stderr
    store.assert_not_called()
    pending.assert_not_called()
    assert {path.name for path in tmp_path.iterdir() if path.is_file()} == {audio.name}
