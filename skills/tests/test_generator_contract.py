# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Contract tests for ``scene-machine/scripts/generate_ad_spot_vertex.py``.

Hermetic: ``google.genai``, ``google.auth``, and ``urlopen`` are replaced by
``fake_genai.py``, sockets are blocked, PATH has no gcloud, and HOME is empty.
Fake Veo returns real lavfi MP4 bytes so the assembler executes end-to-end.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import signal
import sys
import threading
import time
from typing import Any

import pytest

import fake_genai
import media_probe
import storyboards
import test_helpers

DEFAULTS = test_helpers.default_models()
PREREQ_KEYS = {
  "ffmpeg",
  "ffprobe",
  "pillow",
  "google_genai_importable",
  "adc_file_present",
  "gcloud_default_project_hint",
}
LYRIA_GLOBAL = (
  "https://aiplatform.googleapis.com/v1/projects/{p}/locations/global"
  "/publishers/google/models/lyria-002:predict"
)
LYRIA_REGIONAL = (
  "https://us-central1-aiplatform.googleapis.com/v1/projects/{p}/locations/"
  "us-central1/publishers/google/models/lyria-002:predict"
)


def _write_sb(
  tmp_path: pathlib.Path, name: str = "storyboard.json", **kwargs: Any
) -> pathlib.Path:
  """Writes a valid synthetic generator storyboard into ``tmp_path``."""
  return storyboards.write_json(
    tmp_path / name, storyboards.generator_storyboard(**kwargs)
  )


def _run_gen(
  capfd: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, str, str]:
  """Runs a fresh in-process import of the generator and captures stdio."""
  capfd.readouterr()
  mod = test_helpers.load_script(test_helpers.GENERATOR)
  rc = test_helpers.call_main(mod, argv)
  out, err = capfd.readouterr()
  return rc, out, err


def _dry_json(out: str) -> dict[str, Any]:
  """Parses the final dry-run JSON line and asserts ``status == 'dry_run'``."""
  data = test_helpers.last_json_line(out)
  assert data.get("status") == "dry_run", data
  return data


def _plan_counts(data: dict[str, Any]) -> dict[str, int]:
  """Sums planned calls by asset kind."""
  counts: dict[str, int] = {}
  for row in data.get("plan") or []:
    counts[row["kind"]] = counts.get(row["kind"], 0) + int(row["count"])
  return counts


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
  """Replaces ``time.sleep`` with a fast recorder."""
  calls: list[float] = []
  monkeypatch.setattr(time, "sleep", lambda sec: calls.append(float(sec)))
  return calls


class _FakeClock:
  """Thread-safe monotonic clock + sleep pair for polling timeout tests."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self.now = 1000.0
    self.sleeps: list[float] = []

  def monotonic(self) -> float:
    with self._lock:
      return self.now

  def sleep(self, seconds: float) -> None:
    with self._lock:
      self.sleeps.append(float(seconds))
      self.now += max(float(seconds), 0.0)


def _exec_args(
  sb: pathlib.Path,
  out: pathlib.Path,
  *extra: str,
  project: str | None = "fake-project",
) -> list[str]:
  """Builds CLI args for ``--execute`` tests."""
  args = [
    "--storyboard",
    str(sb),
    "--execute",
    "--output-dir",
    str(out),
    *extra,
  ]
  if project:
    args += ["--project", project]
  return args


# ---------------------------------------------------------------------------
# help / dry-run
# ---------------------------------------------------------------------------
def test_help_lists_every_contract_flag() -> None:
  proc = test_helpers.run_py(test_helpers.GENERATOR, ["--help"], block_sdk=True)
  assert proc.returncode == 0, proc.stderr
  for flag in (
    "--storyboard",
    "--dry-run",
    "--execute",
    "--project",
    "--location",
    "--music-location",
    "--image-model",
    "--video-model",
    "--tts-model",
    "--music-model",
    "--voice",
    "--veo-audio",
    "--veo-resolution",
    "--max-workers",
    "--poll-interval",
    "--poll-timeout",
    "--list-models",
    "--no-strict-copy",
    "--output-dir",
    "--skip-assemble",
  ):
    assert flag in proc.stdout, f"--help lacks {flag}"


def test_dry_run_is_default_and_needs_no_sdk(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
  fake_sdk: fake_genai.Recorder,
) -> None:
  monkeypatch.setitem(sys.modules, "google.genai", None)
  sb = _write_sb(tmp_path)
  rc, out, err = _run_gen(
    capfd, ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 0, err
  data = _dry_json(out)
  assert data["rendered"] is False
  assert "primary_video" not in data
  assert data["planned_calls"] == 12
  assert data["project"] == ""
  assert data["project_source"] == "none"
  assert PREREQ_KEYS <= set(data["prerequisites"]), data["prerequisites"]
  assert data["prerequisites"]["google_genai_importable"] is False
  validation = data["validation"]
  assert validation["schema"] == "ok"
  assert validation["voiceover_words"] == 57
  assert validation["language"] == "en-US"
  assert validation["music_prompt_ascii"] is True
  assert validation["durations"] == [6, 6, 6, 6, 6]
  assert _plan_counts(data) == {"image": 5, "video": 5, "tts": 1, "music": 1}
  by_kind = {row["kind"]: row for row in data["plan"]}
  for kind, model in DEFAULTS.items():
    assert by_kind[kind]["model"] == model, by_kind[kind]
    assert by_kind[kind]["unit_cost_note"], kind
  assert by_kind["image"]["location"] == "global"
  assert by_kind["video"]["location"] == "us-central1"
  assert by_kind["tts"]["location"] == "global"
  assert by_kind["music"]["location"] == "global"
  table = out[: out.rfind("\n{")] if "\n{" in out else out
  for token in (
    "image",
    "video",
    "tts",
    "music",
    DEFAULTS["video"],
    "us-central1",
  ):
    assert token in table, f"plan table lacks {token!r}"
  assert fake_sdk.clients == []
  assert fake_sdk.lyria_requests == []
  assert fake_sdk.auth_default_calls == 0


def test_dry_run_subprocess_with_sdk_blocked(tmp_path: pathlib.Path) -> None:
  sb = _write_sb(tmp_path)
  proc = test_helpers.run_py(
    test_helpers.GENERATOR,
    ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")],
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  data = _dry_json(proc.stdout)
  assert data["prerequisites"]["google_genai_importable"] is False
  assert data["planned_calls"] == 12
  assert "Traceback" not in proc.stderr


def test_dry_run_reports_env_project_as_hint_only(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
  fake_sdk: fake_genai.Recorder,
) -> None:
  monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "env-project")
  sb = _write_sb(tmp_path)
  rc, out, _ = _run_gen(
    capfd, ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 0
  data = _dry_json(out)
  assert data["project"] == "env-project"
  assert data["project_source"] == "env"
  assert fake_sdk.clients == []

  rc, out, _ = _run_gen(
    capfd,
    [
      "--storyboard",
      str(sb),
      "--project",
      "flag-project",
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert rc == 0
  data = _dry_json(out)
  assert data["project"] == "flag-project"
  assert data["project_source"] == "flag"
  assert fake_sdk.clients == []


def test_dry_run_durations_pass_through(
  tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
  sb = _write_sb(tmp_path, num_shots=2, durations=[4, 8])
  rc, out, _ = _run_gen(
    capfd, ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 0
  data = _dry_json(out)
  assert data["validation"]["durations"] == [4, 8]
  assert _plan_counts(data) == {"image": 2, "video": 2, "tts": 1, "music": 1}


# ---------------------------------------------------------------------------
# explicit project rule, models, registry
# ---------------------------------------------------------------------------
def test_execute_without_project_exits_2_before_any_client(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
) -> None:
  sb = _write_sb(tmp_path)
  rc, out, err = _run_gen(
    capfd,
    [
      "--storyboard",
      str(sb),
      "--execute",
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert rc == 2, (out, err)
  assert "--project" in err
  assert "GOOGLE_CLOUD_PROJECT" in err
  assert fake_sdk.clients == []
  assert fake_sdk.auth_default_calls == 0
  assert fake_sdk.lyria_requests == []
  assert "Traceback" not in err


def test_execute_without_sdk_exits_4(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setitem(sys.modules, "google.genai", None)
  monkeypatch.setitem(sys.modules, "google", None)
  sb = _write_sb(tmp_path, num_shots=2)
  rc, _, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", "--skip-assemble")
  )
  assert rc == 4, err
  assert test_helpers.find_error(err)["error"] == "dependency_missing"


def _unselectable_model_cases() -> list[tuple[str, str, str | None]]:
  """Builds test cases dynamically from ``model_registry.json``."""
  registry = test_helpers.load_registry()
  cases: list[tuple[str, str, str | None]] = [
    ("--image-model", "no-such-model-123", None),
  ]
  for entry in registry["models"]:
    status = entry["status"]
    flag = f"--{entry['kind']}-model"
    if status == "retired":
      cases.append((flag, entry["id"], entry.get("replacement")))
    elif status == "successor":
      cases.append((flag, entry["id"], None))
  return cases


@pytest.mark.parametrize(
  ("flag", "value", "replacement"), _unselectable_model_cases()
)
def test_unknown_or_unselectable_models_exit_2(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  flag: str,
  value: str,
  replacement: str | None,
) -> None:
  sb = _write_sb(tmp_path)
  rc, out, err = _run_gen(
    capfd,
    [
      "--storyboard",
      str(sb),
      flag,
      value,
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert rc == 2, (out, err)
  error = test_helpers.find_error(err)
  assert error["error"] == "usage"
  text = json.dumps(error)
  if replacement:
    assert replacement in text, error
  else:
    assert DEFAULTS[flag.split("-")[2]] in text, error
  assert fake_sdk.clients == []


def test_list_models_prints_registry(
  capfd: pytest.CaptureFixture[str],
) -> None:
  rc, out, _ = _run_gen(capfd, ["--list-models"])
  assert rc == 0
  for model_id in test_helpers.registry_model_ids():
    assert model_id in out, model_id
  for token in (
    "retired",
    "active",
    "preview",
    "successor",
    "default",
    "last_verified",
    "replacement",
    "generate_videos",
    "predict_rest",
    "interactions",
  ):
    assert token in out, token


def test_selectable_models_and_location_override(
  tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
  registry = test_helpers.load_registry()
  alt_by_kind: dict[str, dict[str, Any]] = {}
  for entry in registry["models"]:
    if (
      entry["status"] in ("active", "preview")
      and not entry.get("default")
      and entry["kind"] not in alt_by_kind
    ):
      alt_by_kind[entry["kind"]] = entry

  sb = _write_sb(tmp_path)
  argv = ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")]
  for kind, entry in alt_by_kind.items():
    argv.extend([f"--{kind}-model", entry["id"]])
  rc, out, err = _run_gen(capfd, argv)
  assert rc == 0, (out, err)
  assert err.strip() == "", err
  by_kind = {row["kind"]: row for row in _dry_json(out)["plan"]}
  for kind, entry in alt_by_kind.items():
    assert by_kind[kind]["model"] == entry["id"]

  rc_loc, out_loc, err_loc = _run_gen(
    capfd,
    [
      "--storyboard",
      str(sb),
      "--location",
      "europe-west4",
      "--output-dir",
      str(tmp_path / "out2"),
    ],
  )
  assert rc_loc == 0
  by_kind_loc = {row["kind"]: row for row in _dry_json(out_loc)["plan"]}
  assert by_kind_loc["image"]["location"] == "europe-west4"
  assert by_kind_loc["video"]["location"] == "europe-west4"
  assert by_kind_loc["tts"]["location"] == "global"
  assert "location_unverified" in err_loc


# ---------------------------------------------------------------------------
# storyboard validation (including duration-scaled word bounds)
# ---------------------------------------------------------------------------
def _invalid_cases() -> list[tuple[str, dict[str, Any], str | None]]:
  bad_duration = storyboards.generator_storyboard(num_shots=2)
  bad_duration["shots"][1]["durationSeconds"] = 5
  square = storyboards.generator_storyboard(num_shots=2, aspect="1:1")
  short_vo = storyboards.generator_storyboard(num_shots=2, voiceover_words=10)
  long_vo = storyboards.generator_storyboard(num_shots=2, voiceover_words=40)
  overstuffed_18s = storyboards.generator_storyboard(
    num_shots=3, voiceover_words=52
  )
  german_music = storyboards.generator_storyboard(
    num_shots=2,
    music_prompt="Fr\u00f6hliche Weihnachtsmusik mit Gl\u00f6ckchen",
  )
  no_visual = storyboards.generator_storyboard(num_shots=2)
  del no_visual["shots"][1]["visualPrompt"]
  no_shots = storyboards.generator_storyboard(num_shots=2)
  no_shots["shots"] = []
  seven = storyboards.generator_storyboard(num_shots=7)
  bad_aspect = storyboards.generator_storyboard(num_shots=2, aspect="4:3")
  return [
    ("duration_5", bad_duration, None),
    ("aspect_1x1", square, test_helpers.SQUARE_HINT),
    ("voiceover_10_words_12s", short_vo, None),
    ("voiceover_40_words_12s", long_vo, None),
    ("voiceover_52_words_18s", overstuffed_18s, "18 s"),
    ("non_ascii_music_prompt", german_music, "lyria-002 accepts en-US prompts"),
    ("missing_visual_prompt", no_visual, None),
    ("zero_shots", no_shots, None),
    ("seven_shots", seven, None),
    ("aspect_4x3", bad_aspect, None),
  ]


@pytest.mark.parametrize(
  ("case", "sb", "expect_text"),
  _invalid_cases(),
  ids=lambda item: item if isinstance(item, str) else "",
)
@pytest.mark.parametrize("mode", ["dry-run", "execute"])
def test_invalid_storyboard_exits_5(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  case: str,
  sb: dict[str, Any],
  expect_text: str | None,
  mode: str,
) -> None:
  path = storyboards.write_json(tmp_path / f"{case}.json", sb)
  argv = ["--storyboard", str(path), "--output-dir", str(tmp_path / "out")]
  if mode == "execute":
    argv += ["--execute", "--project", "fake-project"]
  rc, out, err = _run_gen(capfd, argv)
  assert rc == 5, (case, out, err)
  error = test_helpers.find_error(err)
  assert error["error"] == "invalid_storyboard", error
  if expect_text:
    assert expect_text in json.dumps(error), error
  assert not [
    obj
    for obj in test_helpers.json_lines(out)
    if obj.get("status") == "dry_run"
  ]
  assert fake_sdk.clients == []
  assert fake_sdk.lyria_requests == []
  assert fake_sdk.calls == []
  assert "Traceback" not in err


@pytest.mark.parametrize(
  ("durations", "word_count"),
  [
    ([4, 4], 15),
    ([6, 6, 6], 35),
    ([6, 6, 6, 6, 6], 58),
    ([8, 8, 8, 8, 8, 8], 92),
  ],
)
def test_duration_scaled_voiceover_accepts_valid_lengths(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  durations: list[int],
  word_count: int,
) -> None:
  sb = _write_sb(
    tmp_path,
    num_shots=len(durations),
    durations=durations,
    voiceover_words=word_count,
  )
  rc, out, err = _run_gen(
    capfd, ["--storyboard", str(sb), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 0, err
  assert _dry_json(out)["validation"]["voiceover_words"] == word_count


def test_no_strict_copy_downgrades_voiceover_length(
  tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
  sb = _write_sb(tmp_path, num_shots=2, voiceover_words=10)
  rc, out, err = _run_gen(
    capfd,
    [
      "--storyboard",
      str(sb),
      "--no-strict-copy",
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert rc == 0, err
  assert test_helpers.find_warnings(err, "voiceover_length"), err
  assert _dry_json(out)["validation"]["voiceover_words"] == 10


def test_missing_storyboard_exits_3(
  tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
  rc, _, err = _run_gen(
    capfd,
    [
      "--storyboard",
      str(tmp_path / "nope.json"),
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert rc == 3, err
  assert test_helpers.find_error(err)["error"] == "missing_input"


# ---------------------------------------------------------------------------
# --execute flows against the fake SDK
# ---------------------------------------------------------------------------
def test_end_to_end_with_fakes_5_scenes(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  sb = _write_sb(tmp_path)
  out_dir = tmp_path / "out"
  rc, out, err = _run_gen(capfd, _exec_args(sb, out_dir))
  assert rc == 0, (out[-800:], err[-800:])
  final = test_helpers.last_json_line(out)
  assert final["status"] == "ok"
  assert final["rendered"] is True
  assert final["project"] == "fake-project"
  assert final["project_source"] == "flag"
  assert final["calls_made"] == {"image": 5, "video": 5, "tts": 1, "music": 1}
  assert pathlib.Path(final["output_dir"]).resolve() == out_dir.resolve()

  assert fake_sdk.count("image") == 5
  assert fake_sdk.count("video") == 5
  assert fake_sdk.count("tts") == 1
  for call in fake_sdk.of("image"):
    assert call["api"] == "generate_content_image"
    assert call["model"] == DEFAULTS["image"]
    assert call["aspect_ratio"] == "16:9"
    assert call["location"] == "global"
  for call in fake_sdk.of("video"):
    assert call["model"] == DEFAULTS["video"]
    assert call["location"] == "us-central1"
    assert call["duration_seconds"] == 6
    assert call["aspect_ratio"] == "16:9"
    assert call["generate_audio"] is False
    assert call["used_source"] is True
    assert call["image_location"]
    assert pathlib.Path(call["image_location"]).name.startswith("shot_")
  tts = fake_sdk.of("tts")[0]
  assert tts["model"] == DEFAULTS["tts"]
  assert tts["location"] == "global"
  assert tts["voice_name"] == "Kore"
  assert tts["language_code"] == "en-US"

  locations = [client.get("location") for client in fake_sdk.clients]
  assert set(locations) == {"us-central1", "global"}
  assert len(locations) == len(set(locations))
  for client in fake_sdk.clients:
    assert client.get("project") == "fake-project"
    assert client.get("enterprise") is True

  assert len(fake_sdk.lyria_requests) == 1
  req = fake_sdk.lyria_requests[0]
  assert req["url"] == LYRIA_GLOBAL.format(p="fake-project")
  assert req["payload"]["instances"][0]["prompt"] == storyboards.MUSIC_PROMPT
  assert req["headers"].get("Authorization", "").startswith("Bearer ")
  assert "Bearer " not in out + err
  assert fake_genai.FAKE_TOKEN not in out + err

  work = out_dir / "work"
  names = sorted(item.name for item in work.iterdir())
  expected = sorted(
    [f"shot_{index}.png" for index in range(1, 6)]
    + [f"shot_{index}.mp4" for index in range(1, 6)]
    + ["voiceover.wav", "music_bed.wav", "storyboard_resolved.json"]
  )
  assert names == expected, names
  resolved = json.loads(
    (work / "storyboard_resolved.json").read_text(encoding="utf-8")
  )
  for shot in resolved["shots"]:
    assert pathlib.Path(shot["clipFile"]).is_file()
    assert pathlib.Path(shot["keyframeFile"]).is_file()
  assert pathlib.Path(resolved["audioSpec"]["voiceoverFile"]).is_file()
  assert pathlib.Path(resolved["audioSpec"]["musicFile"]).is_file()
  final_mp4 = out_dir / "final_video_16x9.mp4"
  assert final_mp4.is_file()
  info = media_probe.probe(final_mp4)
  assert abs((info["video"]["stream_duration"] or info["duration"]) - 30.0) <= (
    0.05
  )
  assert info["video"]["nb_frames"] == 720


def test_keyboard_interrupt_cancels_queued_calls_and_exits_130(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
) -> None:
  sb = storyboards.generator_storyboard(num_shots=4)
  sb["audioSpec"] = {}
  sb_path = storyboards.write_json(tmp_path / "sb.json", sb)
  out_dir = tmp_path / "out"

  fake_sdk.polls_to_done = 50
  interrupted_once = threading.Event()

  def _on_poll(_name: str, ticks: int) -> None:
    if ticks == 1 and not interrupted_once.is_set():
      interrupted_once.set()
      signal.raise_signal(signal.SIGINT)

  fake_sdk.on_poll = _on_poll

  mod = test_helpers.load_script(test_helpers.GENERATOR)
  capfd.readouterr()
  rc = test_helpers.call_main(
    mod,
    _exec_args(
      sb_path,
      out_dir,
      "--skip-assemble",
      "--max-workers",
      "1",
      "--poll-interval",
      "0.05",
      "--poll-timeout",
      "30",
    ),
  )
  _, err = capfd.readouterr()

  assert rc == 130, err
  assert test_helpers.find_error(err)["error"] == "interrupted"
  assert fake_sdk.count("image") == 1
  assert fake_sdk.count("video") == 1
  assert (out_dir / "work" / "storyboard_resolved.json").is_file()


def test_veo_resolution_1080p_persists_through_assembly(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  sb = _write_sb(tmp_path, num_shots=2)
  out_dir = tmp_path / "out_1080"
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, out_dir, "--veo-resolution", "1080p")
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert all(call["resolution"] == "1080p" for call in fake_sdk.of("video"))
  resolved = json.loads(
    (out_dir / "work" / "storyboard_resolved.json").read_text(encoding="utf-8")
  )
  assert resolved["outputResolution"] == "1080p"
  clip_info = media_probe.probe(pathlib.Path(resolved["shots"][0]["clipFile"]))
  assert (clip_info["video"]["width"], clip_info["video"]["height"]) == (
    1920,
    1080,
  )
  info = media_probe.probe(out_dir / "final_video_16x9.mp4")
  assert (info["video"]["width"], info["video"]["height"]) == (1920, 1080)


def test_veo_audio_end_to_end_produces_audible_final_mp4(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  sb = storyboards.generator_storyboard(num_shots=2)
  sb["audioSpec"] = {}
  sb_path = storyboards.write_json(tmp_path / "sb_veo_audio.json", sb)
  out_dir = tmp_path / "out_veo_audio"
  rc, out, err = _run_gen(capfd, _exec_args(sb_path, out_dir, "--veo-audio"))
  assert rc == 0, (out[-500:], err[-500:])
  assert all(call["generate_audio"] is True for call in fake_sdk.of("video"))
  loud = media_probe.loudness(out_dir / "final_video_16x9.mp4")
  assert loud["integrated_lufs"] is not None
  assert abs(loud["integrated_lufs"] + 14.0) <= 1.0


@pytest.mark.parametrize(
  "mutate",
  [
    lambda sb: sb.update({"outputResolution": "4k"}),
    lambda sb: sb.update({"outputResolution": ""}),
    lambda sb: sb["brandPalette"].update({"backgroundHex": "not-a-hex"}),
    lambda sb: sb["audioSpec"].update({"targetLufs": 5}),
    lambda sb: sb["audioSpec"].update({"fadeOutSeconds": -1}),
    lambda sb: sb["audioSpec"].update({"musicDuckVolume": -3}),
    lambda sb: sb["audioSpec"].update({"duckingMode": "bogus"}),
    lambda sb: sb["audioSpec"].update({"voiceoverScript": 12345}),
    lambda sb: sb["audioSpec"].update({"musicPrompt": ["not", "a", "str"]}),
    lambda sb: sb["shots"][0].update({"clipFile": "gs://bucket/clip.mp4"}),
    lambda sb: sb["shots"][0].update({"keyframeFile": "https://example.com/a"}),
  ],
)
def test_upfront_validation_rejects_bad_assembly_fields_and_remote_uris(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  mutate: Any,
) -> None:
  sb = storyboards.generator_storyboard(num_shots=2)
  mutate(sb)
  sb_path = storyboards.write_json(tmp_path / "bad.json", sb)
  rc, _, err = _run_gen(
    capfd, ["--storyboard", str(sb_path), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 5, err
  assert test_helpers.find_error(err)["error"] == "invalid_storyboard"
  assert fake_sdk.calls == []


def test_dry_run_reuses_file_uri_and_relative_paths(
  media_dir: pathlib.Path,
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  proj = tmp_path / "proj"
  clips = proj / "clips"
  clips.mkdir(parents=True)
  shutil.copy2(media_dir / "shot_1.mp4", clips / "s1.mp4")
  shutil.copy2(media_dir / "shot_2.mp4", clips / "s2.mp4")
  shutil.copy2(media_dir / "keyframe_800x600.png", clips / "k1.png")
  shutil.copy2(media_dir / "keyframe_800x600.png", clips / "k2.png")

  sb = storyboards.generator_storyboard(num_shots=2)
  sb["audioSpec"] = {}
  sb["shots"][0]["keyframeFile"] = "clips/k1.png"
  sb["shots"][0]["clipFile"] = "clips/s1.mp4"
  sb["shots"][1]["keyframeFile"] = f"file://LOCALHOST{clips / 'k2.png'}"
  sb["shots"][1]["clipFile"] = f"file://{clips / 's2.mp4'}"
  sb_path = storyboards.write_json(proj / "sb.json", sb)

  other_cwd = tmp_path / "other"
  other_cwd.mkdir()
  monkeypatch.chdir(other_cwd)
  rc, out, err = _run_gen(
    capfd, ["--storyboard", str(sb_path), "--output-dir", str(tmp_path / "out")]
  )
  assert rc == 0, err
  assert _dry_json(out)["planned_calls"] == 0


def test_assembler_failed_propagates_exit_code_and_error(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  del no_sleep, fake_sdk
  sb = _write_sb(tmp_path, num_shots=2)
  out_dir = tmp_path / "out"
  mod = test_helpers.load_script(test_helpers.GENERATOR)
  monkeypatch.setattr(mod, "run_assembler", lambda *_a, **_kw: 6)
  capfd.readouterr()
  rc = test_helpers.call_main(mod, _exec_args(sb, out_dir))
  _, err = capfd.readouterr()
  assert rc == 6, err
  payload = test_helpers.find_error(err)
  assert payload["error"] == "assembler_failed"
  assert payload["exit_code"] == 6


def test_image_parts_mime_decide_extension(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.image_mode = {"Scene 1.": "jpeg", "Scene 2.": "text_then_png"}
  sb = _write_sb(tmp_path, num_shots=2)
  out_dir = tmp_path / "out"
  rc, out, err = _run_gen(capfd, _exec_args(sb, out_dir, "--skip-assemble"))
  assert rc == 0, (out[-500:], err[-500:])
  work = out_dir / "work"
  assert (work / "shot_1.jpg").is_file()
  assert (work / "shot_2.png").is_file()
  assert not (work / "shot_1.png").exists()
  resolved = json.loads(
    (work / "storyboard_resolved.json").read_text(encoding="utf-8")
  )
  assert pathlib.Path(resolved["shots"][0]["keyframeFile"]).name == "shot_1.jpg"
  assert not (out_dir / "final_video_16x9.mp4").exists()


@pytest.mark.parametrize(
  ("location", "template"),
  [("global", LYRIA_GLOBAL), ("us-central1", LYRIA_REGIONAL)],
)
def test_lyria_host_follows_music_location(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
  location: str,
  template: str,
) -> None:
  del no_sleep
  sb = _write_sb(tmp_path, num_shots=2)
  extra = ["--skip-assemble"]
  if location != "global":
    extra.extend(["--music-location", location])
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", *extra, project="proj-x")
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert [req["url"] for req in fake_sdk.lyria_requests] == [
    template.format(p="proj-x")
  ]
  assert fake_sdk.lyria_requests[0]["timeout"] is not None
  assert (tmp_path / "out" / "work" / "music_bed.wav").read_bytes()[
    :4
  ] == b"RIFF"


def test_lyria_bytes_base64_alias_is_tolerated(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.lyria_key = "bytesBase64Encoded"
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", "--skip-assemble")
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert (tmp_path / "out" / "work" / "music_bed.wav").read_bytes()[
    :4
  ] == b"RIFF"


def test_image_refusal_is_partial_failure_exit_7(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.image_mode = {"Scene 2.": "refuse"}
  sb = _write_sb(tmp_path)
  out_dir = tmp_path / "out"
  rc, out, err = _run_gen(capfd, _exec_args(sb, out_dir))
  assert rc == 7, (out[-500:], err[-500:])
  final = test_helpers.last_json_line(out)
  assert final["status"] == "partial"
  assert final["rendered"] is False
  assert [item["shotIndex"] for item in final["failed_shots"]] == [2]
  assert "can't create that image" in final["failed_shots"][0]["error"]
  assert final["project"] == "fake-project"
  assert final["project_source"] == "flag"
  assert final["calls_made"]["image"] == 5
  assert final["calls_made"]["video"] == 4
  assert fake_sdk.count("image") == 5
  assert fake_sdk.count("video") == 4
  work = out_dir / "work"
  assert {f"shot_{index}.mp4" for index in (1, 3, 4, 5)} <= {
    item.name for item in work.iterdir()
  }
  assert not (work / "shot_2.mp4").exists()
  assert (work / "storyboard_resolved.json").is_file()
  assert not (out_dir / "final_video_16x9.mp4").exists()
  assert "Traceback" not in err


def test_existing_assets_are_reused(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
  media_dir: pathlib.Path,
) -> None:
  del no_sleep
  sb = storyboards.generator_storyboard(num_shots=2)
  sb["shots"][0]["keyframeFile"] = str(media_dir / "keyframe_800x600.png")
  sb["shots"][0]["clipFile"] = str(media_dir / "shot_1.mp4")
  path = storyboards.write_json(tmp_path / "sb.json", sb)
  rc, out, err = _run_gen(
    capfd, _exec_args(path, tmp_path / "out", "--skip-assemble")
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert fake_sdk.count("image") == 1
  assert fake_sdk.count("video") == 1
  assert test_helpers.last_json_line(out)["calls_made"] == {
    "image": 1,
    "video": 1,
    "tts": 1,
    "music": 1,
  }


def test_permanent_video_failure_then_resume(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.video_outcomes = {"mp2": ["error:3"]}
  sb = _write_sb(tmp_path, num_shots=3)
  out_dir = tmp_path / "out"
  rc, out, err = _run_gen(capfd, _exec_args(sb, out_dir))
  assert rc == 7, (out[-500:], err[-500:])
  final = test_helpers.last_json_line(out)
  assert final["status"] == "partial"
  assert [item["shotIndex"] for item in final["failed_shots"]] == [2]
  mp2_calls = [
    call for call in fake_sdk.of("video") if "mp2" in (call["prompt"] or "")
  ]
  assert len(mp2_calls) == 1
  work = out_dir / "work"
  assert (work / "shot_1.mp4").is_file()
  assert (work / "shot_3.mp4").is_file()
  assert not (work / "shot_2.mp4").exists()
  assert (work / "shot_2.png").is_file()
  resolved = json.loads(
    (work / "storyboard_resolved.json").read_text(encoding="utf-8")
  )
  for shot in resolved["shots"]:
    if shot["shotIndex"] == 2:
      assert (
        not shot.get("clipFile") or not pathlib.Path(shot["clipFile"]).is_file()
      )
    else:
      assert pathlib.Path(shot["clipFile"]).is_file()
  assert resolved.get("failedShots")
  assert (
    pathlib.Path(final["resolved_storyboard"])
    == work / "storyboard_resolved.json"
  )

  # Resume from checkpoint: finished assets must not be regenerated.
  fake_sdk.video_outcomes = {}
  fake_sdk.calls.clear()
  fake_sdk.lyria_requests.clear()
  rc, out, err = _run_gen(
    capfd, _exec_args(work / "storyboard_resolved.json", out_dir)
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert fake_sdk.count("image") == 0
  assert fake_sdk.count("video") == 1
  assert fake_sdk.count("tts") == 0
  assert fake_sdk.lyria_requests == []
  final = test_helpers.last_json_line(out)
  assert final["status"] == "ok"
  assert final["rendered"] is True
  assert final["calls_made"] == {"image": 0, "video": 1, "tts": 0, "music": 0}
  info = media_probe.probe(out_dir / "final_video_16x9.mp4")
  assert abs((info["video"]["stream_duration"] or info["duration"]) - 18.0) <= (
    0.05
  )
  resolved = json.loads(
    (work / "storyboard_resolved.json").read_text(encoding="utf-8")
  )
  assert not resolved.get("failedShots")


def test_transient_veo_error_is_retried(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  fake_sdk.video_outcomes = {"mp2": ["raise:503", "ok"]}
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", "--skip-assemble")
  )
  assert rc == 0, (out[-500:], err[-500:])
  mp2_calls = [
    call for call in fake_sdk.of("video") if "mp2" in (call["prompt"] or "")
  ]
  assert len(mp2_calls) == 2
  assert no_sleep
  assert all(sec >= 0 for sec in no_sleep)


def test_non_retryable_veo_error_is_not_retried(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.video_outcomes = {"mp1": ["raise:400"]}
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", "--skip-assemble")
  )
  assert rc == 7, (out[-500:], err[-500:])
  mp1_calls = [
    call for call in fake_sdk.of("video") if "mp1" in (call["prompt"] or "")
  ]
  assert len(mp1_calls) == 1
  assert [
    item["shotIndex"]
    for item in test_helpers.last_json_line(out)["failed_shots"]
  ] == [1]


def test_poll_timeout_exits_7_without_infinite_loop(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  clock = _FakeClock()
  monkeypatch.setattr(time, "monotonic", clock.monotonic)
  monkeypatch.setattr(time, "sleep", clock.sleep)
  fake_sdk.video_outcomes = {"mp1": ["never"]}
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd,
    _exec_args(
      sb,
      tmp_path / "out",
      "--skip-assemble",
      "--poll-interval",
      "10",
      "--poll-timeout",
      "30",
    ),
  )
  assert clock.sleeps
  assert rc == 7, (out[-500:], err[-500:])
  final = test_helpers.last_json_line(out)
  failed = [item for item in final["failed_shots"] if item["shotIndex"] == 1]
  assert failed
  assert "timeout" in failed[0]["error"].lower()
  never_ops = [name for name, count in fake_sdk.polls.items() if count > 2]
  assert never_ops
  assert max(fake_sdk.polls[name] for name in never_ops) <= 6


def test_no_secrets_in_outputs(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  fake_sdk.lyria_http_error = 403
  fake_sdk.image_raise = {
    "Scene 1.": [fake_genai.FakeAPIError(500, "Internal error")] * 4
  }
  sb = _write_sb(tmp_path, num_shots=2)
  out_dir = tmp_path / "out"
  rc, out, err = _run_gen(capfd, _exec_args(sb, out_dir))
  assert rc == 7, (out[-500:], err[-500:])
  assert fake_sdk.lyria_requests
  assert fake_sdk.lyria_requests[0]["headers"].get("Authorization")
  blob = out + err
  for json_file in (out_dir / "work").glob("*.json"):
    blob += json_file.read_text(encoding="utf-8")
  assert "Bearer " not in blob
  assert fake_genai.FAKE_TOKEN not in blob
  final = test_helpers.last_json_line(out)
  assert final["status"] == "partial"
  assert any(item["shotIndex"] == 1 for item in final["failed_shots"])


def test_client_uses_enterprise_kwarg(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out1", "--skip-assemble")
  )
  assert rc == 0, (out[-500:], err[-500:])
  assert fake_sdk.clients
  for client in fake_sdk.clients:
    assert client.get("enterprise") is True
    assert "vertexai" not in client


def test_veo_audio_resolution_language_and_durations(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
) -> None:
  del no_sleep
  sb = _write_sb(
    tmp_path, num_shots=2, durations=[4, 8], language="de-DE", aspect="9:16"
  )
  rc, out, err = _run_gen(
    capfd,
    _exec_args(
      sb,
      tmp_path / "out",
      "--skip-assemble",
      "--veo-audio",
      "--veo-resolution",
      "1080p",
      "--voice",
      "Puck",
    ),
  )
  assert rc == 0, (out[-500:], err[-500:])
  videos = sorted(fake_sdk.of("video"), key=lambda call: call["prompt"] or "")
  assert [call["duration_seconds"] for call in videos] == [4, 8]
  for call in videos:
    assert call["generate_audio"] is True
    assert call["resolution"] == "1080p"
    assert call["aspect_ratio"] == "9:16"
  for call in fake_sdk.of("image"):
    assert call["aspect_ratio"] == "9:16"
  tts = fake_sdk.of("tts")[0]
  assert tts["language_code"] == "de-DE"
  assert tts["voice_name"] == "Puck"


def test_project_from_env_in_execute(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  fake_sdk: fake_genai.Recorder,
  no_sleep: list[float],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  del no_sleep
  monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "env-project")
  sb = _write_sb(tmp_path, num_shots=2)
  rc, out, err = _run_gen(
    capfd, _exec_args(sb, tmp_path / "out", "--skip-assemble", project=None)
  )
  assert rc == 0, (out[-500:], err[-500:])
  final = test_helpers.last_json_line(out)
  assert final["project"] == "env-project"
  assert final["project_source"] == "env"
  for client in fake_sdk.clients:
    assert client.get("project") == "env-project"
  assert fake_sdk.lyria_requests[0]["url"] == LYRIA_GLOBAL.format(
    p="env-project"
  )


def test_no_pycache_in_scripts_dir() -> None:
  cache = test_helpers.GENERATOR.parent / "__pycache__"
  assert not cache.exists() or not any(cache.iterdir()), (
    "tests must not leave bytecode caches in the tree"
  )
