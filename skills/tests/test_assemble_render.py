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
"""Render contract tests for ``scene-machine/scripts/assemble_ad_video.py``.

Every case renders synthetic lavfi media through the real script in a
subprocess and verifies exit codes, one-line JSON errors and warnings on
stderr, stdout summary JSON, stream durations and frame counts, loudness,
overlays, embedded clip audio mixing, resolution handling, and URI safety.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

import pytest

import media_probe
import storyboards
import test_helpers

SUMMARY_KEYS = {
  "status",
  "primary_video",
  "expected_duration_seconds",
  "video_stream_duration_seconds",
  "audio_stream_duration_seconds",
  "video_frames",
  "resolution",
  "integrated_lufs",
  "true_peak_dbtp",
  "overlays_rendered",
  "output_files",
  "mirrored_to",
  "storyboard_json",
  "storyboard_md",
}
DURATION_TOL = 0.05
LUFS_TOL = 1.0


class RenderResult:
  """Captured result of one ``assemble_ad_video.py render`` subprocess."""

  def __init__(
    self,
    name: str,
    proc: subprocess.CompletedProcess[str],
    out_dir: pathlib.Path,
  ) -> None:
    """Stores process output and parsed summary when exit code is 0."""
    self.name = name
    self.rc = proc.returncode
    self.stdout = proc.stdout
    self.stderr = proc.stderr
    self.out_dir = out_dir
    self.summary: dict[str, Any] = (
      test_helpers.parse_summary(proc.stdout) if proc.returncode == 0 else {}
    )

  def video(self, filename: str = "final_video_16x9.mp4") -> pathlib.Path:
    """Returns the output path for ``filename``."""
    return self.out_dir / filename

  def describe(self) -> str:
    """Formats exit status and tail output for assertion messages."""
    return (
      f"{self.name}: exit {self.rc}\n"
      f"STDOUT: {self.stdout[-600:]}\n"
      f"STDERR: {self.stderr[-900:]}"
    )


_CACHE: dict[tuple[str, tuple[str, ...]], RenderResult] = {}


@pytest.fixture(scope="session")
def render_root(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Session-scoped root directory holding cached render outputs."""
  return tmp_path_factory.mktemp("renders")


@pytest.fixture
def render(
  storyboard_dir: pathlib.Path, render_root: pathlib.Path
) -> Callable[..., RenderResult]:
  """Returns a cached helper invoking ``assemble_ad_video.py render``."""

  def _render(
    name: str,
    *extra: str,
    env: dict[str, str] | None = None,
    cache: bool = True,
    block_modules: tuple[str, ...] = (),
  ) -> RenderResult:
    key = (
      name,
      tuple(extra)
      + tuple(sorted((env or {}).items()))
      + ("block:" + ",".join(block_modules),),
    )
    if cache and key in _CACHE:
      return _CACHE[key]
    tag = hashlib.md5(repr(key).encode()).hexdigest()[:8]
    out_dir = render_root / f"{name}_{tag}"
    args = [
      "render",
      "--storyboard",
      str(storyboard_dir / f"{name}.json"),
      "--output-dir",
      str(out_dir),
      *extra,
    ]
    proc = test_helpers.run_py(
      test_helpers.ASSEMBLER,
      args,
      env=env,
      block_modules=block_modules,
    )
    result = RenderResult(name, proc, out_dir)
    if cache:
      _CACHE[key] = result
    return result

  return _render


def _assert_ok(result: RenderResult) -> dict[str, Any]:
  """Asserts exit 0 and exact summary JSON keys."""
  assert result.rc == 0, result.describe()
  assert result.summary.get("status") == "ok", result.describe()
  assert set(result.summary) == SUMMARY_KEYS, (
    f"summary keys mismatch: {sorted(result.summary)}"
  )
  return result.summary


def _assert_duration(
  path: pathlib.Path,
  expected: float,
  frames: int | None = None,
  fps: str = "24/1",
) -> dict[str, Any]:
  """Asserts stream-level video duration, FPS, and optional frame count."""
  info = media_probe.probe(path)
  assert info["video"], info
  video_dur = info["video"]["stream_duration"] or info["duration"]
  assert abs(video_dur - expected) <= DURATION_TOL, (
    f"{path.name}: video stream {video_dur} s != {expected} s"
  )
  assert info["video"]["r_frame_rate"] == fps, info["video"]
  if frames is not None:
    assert info["video"]["nb_frames"] == frames, info["video"]
  return info


def _assert_broadcast_audio(
  path: pathlib.Path, target: float = -14.0, tol: float = LUFS_TOL
) -> dict[str, Any]:
  """Asserts 48 kHz stereo AAC audio normalized near ``target`` LUFS."""
  info = media_probe.probe(path)
  assert info["audio"], f"{path.name} has no audio stream"
  assert info["audio"]["codec_name"] == "aac"
  assert info["audio"]["sample_rate"] == 48000
  assert info["audio"]["channels"] == 2
  loud = media_probe.loudness(path)
  assert loud["integrated_lufs"] is not None, loud
  assert abs(loud["integrated_lufs"] - target) <= tol, loud
  return loud


def _assert_single_json_stderr(result: RenderResult) -> dict[str, Any]:
  """Asserts stderr contains only clean JSON lines and no traceback."""
  lines = [line for line in result.stderr.splitlines() if line.strip()]
  assert lines, result.describe()
  assert "Traceback" not in result.stderr, result.describe()
  objs = test_helpers.json_lines(result.stderr)
  assert len(objs) == len(lines), f"non-JSON stderr lines: {lines}"
  err = test_helpers.find_error(result.stderr)
  assert isinstance(err.get("message"), str)
  assert err["message"]
  return err


# ---------------------------------------------------------------------------
# Successful renders
# ---------------------------------------------------------------------------
def test_5x6_16x9_full_contract(render: Callable[..., RenderResult]) -> None:
  result = render("sb_5x6_16x9")
  summary = _assert_ok(result)
  video = result.video()
  assert pathlib.Path(summary["primary_video"]) == video
  assert video.is_file()
  info = _assert_duration(video, 30.0, frames=720)
  assert (info["video"]["width"], info["video"]["height"]) == (1280, 720)
  assert info["video"]["pix_fmt"] == "yuv420p"
  assert info["video"]["codec_name"] == "h264"
  assert (info["video"]["profile"] or "").lower() == "high"
  loud = _assert_broadcast_audio(video)
  assert loud["true_peak_dbtp"] is not None
  assert loud["true_peak_dbtp"] <= -1.0
  assert summary["expected_duration_seconds"] == pytest.approx(30.0)
  assert summary["video_stream_duration_seconds"] == pytest.approx(
    30.0, abs=DURATION_TOL
  )
  assert summary["audio_stream_duration_seconds"] == pytest.approx(
    30.0, abs=0.1
  )
  assert summary["video_frames"] == 720
  assert summary["resolution"] == "1280x720"
  assert abs(float(summary["integrated_lufs"]) - loud["integrated_lufs"]) <= 0.6
  assert float(summary["true_peak_dbtp"]) <= -1.0
  assert summary["overlays_rendered"] is True
  assert summary["mirrored_to"] == []
  names = {pathlib.Path(item).name for item in summary["output_files"]}
  assert {"final_video_16x9.mp4", "storyboard.json", "storyboard.md"} <= names
  assert (result.out_dir / "storyboard.json").is_file()
  assert (result.out_dir / "storyboard.md").is_file()
  markdown = (result.out_dir / "storyboard.md").read_text(encoding="utf-8")
  assert markdown.isascii(), "storyboard.md must be ASCII only"
  assert "workspace_deliverables" not in summary
  assert not test_helpers.find_warnings(result.stderr, "short_clip")


def test_3x6_16x9(render: Callable[..., RenderResult]) -> None:
  result = render("sb_3x6_16x9")
  summary = _assert_ok(result)
  _assert_duration(result.video(), 18.0, frames=432)
  _assert_broadcast_audio(result.video())
  assert summary["video_frames"] == 432
  assert summary["expected_duration_seconds"] == pytest.approx(18.0)


def test_9x16_with_square_crop(render: Callable[..., RenderResult]) -> None:
  result = render("sb_5x6_9x16_square")
  summary = _assert_ok(result)
  tall = result.video("final_video_9x16.mp4")
  square = result.video("final_video_1x1.mp4")
  assert tall.is_file()
  assert square.is_file()
  assert pathlib.Path(summary["primary_video"]) == tall
  assert summary["resolution"] == "720x1280"
  info_tall = _assert_duration(tall, 30.0, frames=720)
  assert (info_tall["video"]["width"], info_tall["video"]["height"]) == (
    720,
    1280,
  )
  info_sq = _assert_duration(square, 30.0)
  assert (info_sq["video"]["width"], info_sq["video"]["height"]) == (720, 720)
  _assert_broadcast_audio(tall)
  _assert_broadcast_audio(square)
  names = {pathlib.Path(item).name for item in summary["output_files"]}
  assert "final_video_1x1.mp4" in names
  assert "final_video_9x16.mp4" in names


def test_1080p_resolution_flag_and_square_crop(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  sb = storyboards.base(
    media_dir,
    num_shots=2,
    aspect="9:16",
    square=True,
    clips=[media_dir / "clip_1080p.mp4", media_dir / "shot_3.mp4"],
  )
  sb_path = storyboards.write_json(tmp_path / "sb_1080.json", sb)
  out_dir = tmp_path / "out_1080"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(out_dir),
      "--resolution",
      "1080p",
    ],
  )
  result = RenderResult("1080p_9x16", proc, out_dir)
  summary = _assert_ok(result)
  assert summary["resolution"] == "1080x1920"
  tall_info = _assert_duration(
    out_dir / "final_video_9x16.mp4", 12.0, frames=288
  )
  assert (tall_info["video"]["width"], tall_info["video"]["height"]) == (
    1080,
    1920,
  )
  sq_info = _assert_duration(out_dir / "final_video_1x1.mp4", 12.0, frames=288)
  assert (sq_info["video"]["width"], sq_info["video"]["height"]) == (
    1080,
    1080,
  )


def test_embedded_clip_audio_is_mixed_with_short_voiceover(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  short_vo = tmp_path / "vo_3s.wav"
  subprocess.run(
    [
      "ffmpeg",
      "-v",
      "error",
      "-y",
      "-f",
      "lavfi",
      "-i",
      "sine=frequency=440:sample_rate=24000:duration=3",
      "-af",
      "volume=-18dB",
      "-ac",
      "1",
      "-c:a",
      "pcm_s16le",
      str(short_vo),
    ],
    check=True,
  )
  sb = storyboards.base(
    media_dir,
    num_shots=2,
    clips=[media_dir / "shot_with_audio.mp4"] * 2,
    vo=False,
    music=False,
  )
  sb["audioSpec"]["voiceoverFile"] = str(short_vo)
  sb_path = storyboards.write_json(tmp_path / "sb_veo_audio.json", sb)
  out_dir = tmp_path / "out_veo_audio"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    ["render", "--storyboard", str(sb_path), "--output-dir", str(out_dir)],
  )
  result = RenderResult("veo_audio_mix", proc, out_dir)
  _assert_ok(result)
  video = out_dir / "final_video_16x9.mp4"
  _assert_duration(video, 12.0, frames=288)
  # After the 3 s voiceover finishes, the embedded clip audio must remain
  # audible rather than dropping to silence (-91 dB).
  tail_db = media_probe.segment_mean_volume_db(video, start=4.0, duration=5.0)
  assert tail_db is not None
  assert tail_db > -45.0, f"clip audio was dropped after voiceover: {tail_db}"


def test_clip_audio_volume_without_vo_and_silent_clip_no_duck(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  # Music + audible clip audio, no VO, both muted -> silent output.
  sb_muted = storyboards.base(
    media_dir,
    num_shots=2,
    clips=[media_dir / "shot_with_audio.mp4"] * 2,
    vo=False,
    music=True,
  )
  sb_muted["audioSpec"]["clipAudioVolume"] = 0.0
  sb_muted["audioSpec"]["musicDuckVolume"] = 0.0
  sb_muted_path = storyboards.write_json(tmp_path / "muted.json", sb_muted)
  out_muted = tmp_path / "out_muted"
  proc_muted = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_muted_path),
      "--output-dir",
      str(out_muted),
    ],
  )
  _assert_ok(RenderResult("muted", proc_muted, out_muted))
  loud_muted = media_probe.loudness(out_muted / "final_video_16x9.mp4")
  assert (
    loud_muted["integrated_lufs"] is None
    or loud_muted["integrated_lufs"] <= -60.0
  ), loud_muted

  # Music + silent clip audio track, no VO, musicDuckVolume=0.0 -> music must
  # NOT be ducked by silent clip audio.
  sb_silent_clip = storyboards.base(
    media_dir,
    num_shots=2,
    clips=[media_dir / "clip_1080p.mp4"] * 2,
    vo=False,
    music=True,
  )
  sb_silent_clip["audioSpec"]["musicDuckVolume"] = 0.0
  sb_silent_path = storyboards.write_json(
    tmp_path / "silent_clip.json", sb_silent_clip
  )
  out_silent = tmp_path / "out_silent"
  proc_silent = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_silent_path),
      "--output-dir",
      str(out_silent),
    ],
  )
  _assert_ok(RenderResult("silent_clip", proc_silent, out_silent))
  _assert_broadcast_audio(out_silent / "final_video_16x9.mp4")

  # Real 3-way mix (short VO + music + audible clip) verifying clipAudioVolume.
  short_vo = tmp_path / "vo_3s_mix.wav"
  subprocess.run(
    [
      "ffmpeg",
      "-v",
      "error",
      "-y",
      "-f",
      "lavfi",
      "-i",
      "sine=frequency=440:sample_rate=24000:duration=3",
      "-af",
      "volume=-18dB",
      "-ac",
      "1",
      "-c:a",
      "pcm_s16le",
      str(short_vo),
    ],
    check=True,
  )
  sb_3way_on = storyboards.base(
    media_dir,
    num_shots=2,
    clips=[media_dir / "shot_with_audio.mp4"] * 2,
    vo=False,
    music=True,
  )
  sb_3way_on["audioSpec"]["voiceoverFile"] = str(short_vo)
  sb_3way_on["audioSpec"]["musicDuckVolume"] = 0.05
  sb_3way_on["audioSpec"]["clipAudioVolume"] = 0.35
  out_on = tmp_path / "out_3way_on"
  proc_on = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboards.write_json(tmp_path / "3way_on.json", sb_3way_on)),
      "--output-dir",
      str(out_on),
    ],
  )
  _assert_ok(RenderResult("3way_on", proc_on, out_on))

  sb_3way_off = json.loads(json.dumps(sb_3way_on))
  sb_3way_off["audioSpec"]["clipAudioVolume"] = 0.0
  out_off = tmp_path / "out_3way_off"
  proc_off = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboards.write_json(tmp_path / "3way_off.json", sb_3way_off)),
      "--output-dir",
      str(out_off),
    ],
  )
  _assert_ok(RenderResult("3way_off", proc_off, out_off))
  tail_on = media_probe.segment_mean_volume_db(
    out_on / "final_video_16x9.mp4", start=4.0, duration=4.0
  )
  tail_off = media_probe.segment_mean_volume_db(
    out_off / "final_video_16x9.mp4", start=4.0, duration=4.0
  )
  assert tail_on is not None
  assert tail_off is not None
  assert tail_on > tail_off + 6.0, (
    f"expected 3-way clip audio louder than muted clip: {tail_on} vs {tail_off}"
  )


def test_sidechain_ducking_mode_and_validation(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  short_vo = tmp_path / "vo_3s_sc.wav"
  subprocess.run(
    [
      "ffmpeg",
      "-v",
      "error",
      "-y",
      "-f",
      "lavfi",
      "-i",
      "sine=frequency=440:sample_rate=24000:duration=3",
      "-af",
      "volume=-12dB",
      "-ac",
      "1",
      "-c:a",
      "pcm_s16le",
      str(short_vo),
    ],
    check=True,
  )
  sb_sc = storyboards.base(media_dir, num_shots=2, vo=False, music=True)
  sb_sc["audioSpec"]["voiceoverFile"] = str(short_vo)
  sb_sc["audioSpec"]["duckingMode"] = "sidechain"
  out_sc = tmp_path / "out_sc"
  proc_sc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboards.write_json(tmp_path / "sc.json", sb_sc)),
      "--output-dir",
      str(out_sc),
    ],
  )
  _assert_ok(RenderResult("sidechain", proc_sc, out_sc))
  _assert_broadcast_audio(out_sc / "final_video_16x9.mp4")

  sb_const = json.loads(json.dumps(sb_sc))
  sb_const["audioSpec"]["duckingMode"] = "constant"
  sb_const["audioSpec"]["musicDuckVolume"] = 0.15
  out_const = tmp_path / "out_const"
  proc_const = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboards.write_json(tmp_path / "const.json", sb_const)),
      "--output-dir",
      str(out_const),
    ],
  )
  _assert_ok(RenderResult("constant", proc_const, out_const))
  tail_sc = media_probe.segment_mean_volume_db(
    out_sc / "final_video_16x9.mp4", start=4.5, duration=4.0
  )
  tail_const = media_probe.segment_mean_volume_db(
    out_const / "final_video_16x9.mp4", start=4.5, duration=4.0
  )
  assert tail_sc is not None
  assert tail_const is not None
  assert tail_sc > tail_const + 3.0, (
    f"sidechain tail should release louder than constant duck: "
    f"{tail_sc} vs {tail_const}"
  )

  sb_bad = storyboards.base(media_dir, num_shots=2)
  sb_bad["audioSpec"]["duckingMode"] = "invalid_mode"
  proc_bad = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboards.write_json(tmp_path / "bad_duck.json", sb_bad)),
      "--output-dir",
      str(tmp_path / "out_bad_duck"),
    ],
  )
  assert proc_bad.returncode == 5
  assert test_helpers.find_error(proc_bad.stderr)["error"] == (
    "invalid_storyboard"
  )


def test_storyboard_relative_media_paths_and_uppercase_localhost(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  proj_dir = tmp_path / "project"
  clips_dir = proj_dir / "clips"
  clips_dir.mkdir(parents=True)
  shutil.copy2(media_dir / "shot_1.mp4", clips_dir / "s1.mp4")
  shutil.copy2(media_dir / "shot_2.mp4", clips_dir / "s2.mp4")
  shutil.copy2(media_dir / "music.wav", clips_dir / "bed.wav")

  sb = storyboards.base(media_dir, num_shots=2, vo=False, music=False)
  sb["shots"][0]["clipFile"] = "clips/s1.mp4"
  sb["shots"][1]["clipFile"] = f"file://LOCALHOST{clips_dir / 's2.mp4'}"
  sb["audioSpec"]["musicFile"] = "clips/bed.wav"
  sb_path = storyboards.write_json(proj_dir / "storyboard.json", sb)

  other_cwd = tmp_path / "elsewhere"
  other_cwd.mkdir()
  out_dir = tmp_path / "out_rel"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    ["render", "--storyboard", str(sb_path), "--output-dir", str(out_dir)],
    cwd=other_cwd,
  )
  _assert_ok(RenderResult("relative_paths", proc, out_dir))
  _assert_duration(out_dir / "final_video_16x9.mp4", 12.0, frames=288)


@pytest.mark.parametrize(
  ("name", "expect_audio"),
  [
    ("sb_vo_only", "loud"),
    ("sb_music_only", "loud"),
    ("sb_embedded_audio", "loud"),
    ("sb_no_audio", "silent"),
  ],
)
def test_audio_variants(
  render: Callable[..., RenderResult], name: str, expect_audio: str
) -> None:
  result = render(name)
  _assert_ok(result)
  video = result.video()
  _assert_duration(video, 18.0, frames=432)
  info = media_probe.probe(video)
  assert info["audio"], "every render keeps an audio stream"
  loud = media_probe.loudness(video)
  if expect_audio == "loud":
    assert loud["integrated_lufs"] is not None, loud
    assert abs(loud["integrated_lufs"] + 14.0) <= LUFS_TOL, loud
  else:
    assert loud["integrated_lufs"] is None or loud["integrated_lufs"] <= -60.0


def test_pink_noise_voiceover_true_peak(
  render: Callable[..., RenderResult],
) -> None:
  result = render("sb_noise_vo")
  summary = _assert_ok(result)
  loud = _assert_broadcast_audio(result.video())
  assert loud["true_peak_dbtp"] is not None, loud
  assert loud["true_peak_dbtp"] <= -1.0, loud
  assert float(summary["true_peak_dbtp"]) <= -1.0


def test_file_uri_clips_with_query(
  render: Callable[..., RenderResult],
) -> None:
  result = render("sb_uri_clips")
  summary = _assert_ok(result)
  _assert_duration(result.video(), 30.0, frames=720)
  _assert_broadcast_audio(result.video())
  assert summary["resolution"] == "1280x720"


def test_8s_clip_in_6s_slot_is_trimmed_not_frozen(
  render: Callable[..., RenderResult],
) -> None:
  result = render("sb_long_8s")
  _assert_ok(result)
  video = result.video()
  _assert_duration(video, 18.0, frames=432)
  psnr = media_probe.frame_psnr(video, 10.50, 11.20)
  assert psnr is not None
  assert psnr < 40.0, f"tail of trimmed 8 s clip looks frozen (PSNR {psnr})"


def test_4s_shots_pass_through(render: Callable[..., RenderResult]) -> None:
  result = render("sb_4s_shots")
  summary = _assert_ok(result)
  _assert_duration(result.video(), 20.0, frames=480)
  assert summary["expected_duration_seconds"] == pytest.approx(20.0)
  written = json.loads(
    (result.out_dir / "storyboard.json").read_text(encoding="utf-8")
  )
  assert all(float(shot["durationSeconds"]) == 4.0 for shot in written["shots"])
  assert float(written["totalDurationSeconds"]) == pytest.approx(20.0)


@pytest.mark.parametrize(
  "name",
  [
    "sb_short_2s",
    "sb_short_2s_no_overlay",
    "sb_short_1s",
    "sb_short_1s_no_overlay",
  ],
)
def test_short_clip_fills_full_slot(
  render: Callable[..., RenderResult], name: str
) -> None:
  result = render(name)
  summary = _assert_ok(result)
  _assert_duration(result.video(), 18.0, frames=432)
  assert summary["video_stream_duration_seconds"] == pytest.approx(
    18.0, abs=DURATION_TOL
  )
  warnings = test_helpers.find_warnings(result.stderr, "short_clip")
  assert warnings, f"expected short_clip warning: {result.stderr!r}"
  assert any(item.get("shotIndex") == 2 for item in warnings), warnings
  psnr = media_probe.frame_psnr(result.video(), 10.0, 11.2)
  assert psnr is not None
  assert psnr >= 45.0, f"padded tail is not a frozen clone (PSNR {psnr})"


def test_vfr_30fps_clip_is_normalised(
  render: Callable[..., RenderResult],
) -> None:
  result = render("sb_vfr_30fps")
  _assert_ok(result)
  info = _assert_duration(result.video(), 18.0, frames=432)
  assert (info["video"]["width"], info["video"]["height"]) == (1280, 720)


def test_1080p_clip_with_silent_audio_track(
  render: Callable[..., RenderResult],
) -> None:
  result = render("sb_1080p_silent_audio")
  _assert_ok(result)
  info = _assert_duration(result.video(), 18.0, frames=432)
  assert (info["video"]["width"], info["video"]["height"]) == (1280, 720)
  _assert_broadcast_audio(result.video())


def test_null_headline_is_coerced(render: Callable[..., RenderResult]) -> None:
  result = render("sb_null_headline")
  summary = _assert_ok(result)
  assert summary["overlays_rendered"] is True
  _assert_duration(result.video(), 18.0, frames=432)


def test_overlays_change_flat_gray_regions(
  render: Callable[..., RenderResult],
) -> None:
  with_overlays = render("sb_flat_gray")
  summary_on = _assert_ok(with_overlays)
  assert summary_on["overlays_rendered"] is True

  without = render("sb_flat_gray", "--no-overlays")
  summary_off = _assert_ok(without)
  assert summary_off["overlays_rendered"] is False

  lt_crop = media_probe.lower_third_crop(1280, 720)
  ec_crop = media_probe.endcard_crop(1280, 720)
  lt_on = media_probe.region_luma(with_overlays.video(), 3.0, lt_crop)
  lt_off = media_probe.region_luma(without.video(), 3.0, lt_crop)
  ec_on = media_probe.region_luma(with_overlays.video(), 17.0, ec_crop)
  ec_off = media_probe.region_luma(without.video(), 17.0, ec_crop)
  assert lt_on is not None
  assert lt_off is not None
  assert ec_on is not None
  assert ec_off is not None
  assert abs(lt_on - lt_off) >= 25, (
    f"lower-third not visible: {lt_on} vs {lt_off}"
  )
  assert abs(ec_on - ec_off) >= 25, f"endcard not visible: {ec_on} vs {ec_off}"


def test_mirror_dir_flag_and_env(
  render: Callable[..., RenderResult], tmp_path: pathlib.Path
) -> None:
  mirror = tmp_path / "mirror_flag"
  result = render("sb_3x6_16x9", "--mirror-dir", str(mirror), cache=False)
  summary = _assert_ok(result)
  copied = {pathlib.Path(item).name for item in summary["mirrored_to"]}
  assert {"final_video_16x9.mp4", "storyboard.json", "storyboard.md"} <= copied
  for item in summary["mirrored_to"]:
    assert pathlib.Path(item).is_file()
    assert pathlib.Path(item).parent == mirror

  mirror_env = tmp_path / "mirror_env"
  result_env = render(
    "sb_3x6_16x9",
    env={"SCENE_MACHINE_MIRROR_DIR": str(mirror_env)},
    cache=False,
  )
  summary_env = _assert_ok(result_env)
  assert summary_env["mirrored_to"]
  for item in summary_env["mirrored_to"]:
    assert pathlib.Path(item).parent == mirror_env


def test_default_output_dir_follows_workdir_env(
  storyboard_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  workdir = tmp_path / "wd"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    ["render", "--storyboard", str(storyboard_dir / "sb_3x6_16x9.json")],
    env={"SCENE_MACHINE_WORKDIR": str(workdir)},
    cwd=tmp_path,
  )
  assert proc.returncode == 0, proc.stderr[-800:]
  summary = test_helpers.parse_summary(proc.stdout)
  assert (
    pathlib.Path(summary["primary_video"]).resolve()
    == (workdir / "output" / "final_video_16x9.mp4").resolve()
  )
  assert not (tmp_path / "output").exists()
  assert not pathlib.Path("/workspace/deliverables").exists()


def test_render_help_lists_contract_flags() -> None:
  proc = test_helpers.run_py(test_helpers.ASSEMBLER, ["render", "--help"])
  assert proc.returncode == 0
  for flag in (
    "--storyboard",
    "--output-dir",
    "--resolution",
    "--allow-no-overlays",
    "--no-overlays",
    "--mirror-dir",
  ):
    assert flag in proc.stdout, flag


@pytest.mark.determinism
def test_two_renders_are_byte_identical(
  render: Callable[..., RenderResult],
) -> None:
  first = render("sb_3x6_16x9", cache=False)
  second = render("sb_3x6_16x9", cache=False)
  _assert_ok(first)
  _assert_ok(second)
  assert (
    hashlib.md5(first.video().read_bytes()).hexdigest()
    == hashlib.md5(second.video().read_bytes()).hexdigest()
  )


# ---------------------------------------------------------------------------
# Failure modes: exit codes, URI safety, audio bounds, and JSON errors
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
  ("name", "exit_code", "error", "shot_index", "hint"),
  [
    ("sb_missing_clip", 3, "missing_input", 4, None),
    ("malformed", 5, "invalid_storyboard", None, None),
    ("sb_one_shot", 5, "invalid_storyboard", None, None),
    ("sb_seven_shots", 5, "invalid_storyboard", None, None),
    ("sb_bad_aspect", 5, "invalid_storyboard", None, None),
    ("sb_1x1", 5, "invalid_storyboard", None, test_helpers.SQUARE_HINT),
    ("sb_bad_hex", 5, "invalid_storyboard", None, None),
    ("sb_zero_duration", 5, "invalid_storyboard", None, None),
  ],
)
def test_failure_exit_codes(
  render: Callable[..., RenderResult],
  name: str,
  exit_code: int,
  error: str,
  shot_index: int | None,
  hint: str | None,
) -> None:
  result = render(name)
  assert result.rc == exit_code, result.describe()
  assert result.stdout.strip() == "", "failures print nothing on stdout"
  err = _assert_single_json_stderr(result)
  assert err["error"] == error, err
  if shot_index is not None:
    assert err.get("shotIndex") == shot_index, err
  if hint is not None:
    assert err.get("hint") == hint, err
  assert not result.out_dir.exists() or not list(result.out_dir.glob("*.mp4"))


@pytest.mark.parametrize(
  ("field", "value"),
  [
    ("fadeOutSeconds", -1),
    ("fadeOutSeconds", 60),
    ("targetLufs", 5),
    ("targetLufs", -80),
    ("musicDuckVolume", -3),
    ("musicDuckVolume", 1.5),
    ("clipAudioVolume", -0.2),
    ("clipAudioVolume", 2.0),
  ],
)
def test_out_of_range_audio_params_exit_5(
  media_dir: pathlib.Path,
  tmp_path: pathlib.Path,
  field: str,
  value: float,
) -> None:
  sb = storyboards.base(media_dir, num_shots=2)
  sb["audioSpec"][field] = value
  sb_path = storyboards.write_json(tmp_path / f"bad_{field}.json", sb)
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(tmp_path / "o"),
    ],
  )
  assert proc.returncode == 5, proc.stderr
  err = test_helpers.find_error(proc.stderr)
  assert err["error"] == "invalid_storyboard"
  assert field in err["message"]


@pytest.mark.parametrize(
  "remote_uri",
  [
    "gs://bucket/clips/shot_1.mp4",
    "https://example.com/a.mp4?x=1",
    "http://example.com/clip.mp4",
    "file://remote-host/clips/shot_1.mp4",
  ],
)
def test_remote_uris_in_storyboard_exit_5(
  media_dir: pathlib.Path, tmp_path: pathlib.Path, remote_uri: str
) -> None:
  sb = storyboards.base(media_dir, num_shots=2)
  sb["shots"][0]["clipFile"] = remote_uri
  sb_path = storyboards.write_json(tmp_path / "remote_uri.json", sb)
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(tmp_path / "o"),
    ],
  )
  assert proc.returncode == 5, proc.stderr
  err = test_helpers.find_error(proc.stderr)
  assert err["error"] == "invalid_storyboard"
  assert err.get("shotIndex") == 1


def test_resolve_local_path_preserves_question_mark_and_rejects_remote() -> (
  None
):
  mod = test_helpers.load_script(test_helpers.ASSEMBLER)
  assert mod.resolve_local_path("clips/what?.mp4") == pathlib.Path(
    "clips/what?.mp4"
  )
  assert mod.resolve_local_path("file:///tmp/a.mp4?x=1") == pathlib.Path(
    "/tmp/a.mp4"
  )
  assert mod.resolve_local_path("file://localhost/tmp/a.mp4") == pathlib.Path(
    "/tmp/a.mp4"
  )
  for bad in (
    "gs://bucket/clips/shot_1.mp4",
    "https://example.com/a.png?x=1",
    "file://otherhost/tmp/a.mp4",
  ):
    with pytest.raises(ValueError):
      mod.resolve_local_path(bad)


def test_missing_storyboard_file_exit_3(tmp_path: pathlib.Path) -> None:
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(tmp_path / "nope.json"),
      "--output-dir",
      str(tmp_path / "o"),
    ],
  )
  assert proc.returncode == 3, proc.stderr
  assert test_helpers.find_error(proc.stderr)["error"] == "missing_input"


def test_ffmpeg_absent_exit_4(
  storyboard_dir: pathlib.Path,
  empty_path: pathlib.Path,
  tmp_path: pathlib.Path,
) -> None:
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboard_dir / "sb_3x6_16x9.json"),
      "--output-dir",
      str(tmp_path / "o"),
    ],
    env={"PATH": str(empty_path)},
  )
  assert proc.returncode == 4, proc.stderr
  err = test_helpers.find_error(proc.stderr)
  assert err["error"] == "dependency_missing", err
  assert (
    "ffmpeg" in err["message"].lower() or "ffprobe" in err["message"].lower()
  )
  assert "Traceback" not in proc.stderr


def test_pillow_absent_exit_4_unless_allowed(
  storyboard_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  sb = str(storyboard_dir / "sb_3x6_16x9.json")
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    ["render", "--storyboard", sb, "--output-dir", str(tmp_path / "o1")],
    block_modules=("PIL",),
  )
  assert proc.returncode == 4, proc.stderr
  err = test_helpers.find_error(proc.stderr)
  assert err["error"] == "dependency_missing"
  assert "pillow" in err["message"].lower()
  assert "allow-no-overlays" in (err.get("hint") or "")
  if (tmp_path / "o1").exists():
    assert not list((tmp_path / "o1").glob("*.mp4"))

  proc_allowed = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      sb,
      "--output-dir",
      str(tmp_path / "o2"),
      "--allow-no-overlays",
    ],
    block_modules=("PIL",),
  )
  assert proc_allowed.returncode == 0, proc_allowed.stderr[-800:]
  summary = test_helpers.parse_summary(proc_allowed.stdout)
  assert summary["overlays_rendered"] is False
  _assert_duration(tmp_path / "o2" / "final_video_16x9.mp4", 18.0, frames=432)


def test_debug_env_adds_traceback_but_keeps_json(
  storyboard_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(storyboard_dir / "malformed.json"),
      "--output-dir",
      str(tmp_path / "o"),
    ],
    env={"SCENE_MACHINE_DEBUG": "1"},
  )
  assert proc.returncode == 5
  assert "Traceback" in proc.stderr
  assert test_helpers.find_error(proc.stderr)["error"] == "invalid_storyboard"


@pytest.mark.parametrize("bad_res", ["", 0, False, "4k"])
def test_output_resolution_falsy_and_invalid_values_exit_5(
  media_dir: pathlib.Path, tmp_path: pathlib.Path, bad_res: Any
) -> None:
  sb = storyboards.base(media_dir, num_shots=2)
  sb["outputResolution"] = bad_res
  sb_path = storyboards.write_json(tmp_path / "bad_res.json", sb)
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert proc.returncode == 5, proc.stderr
  err = test_helpers.find_error(proc.stderr)
  assert err["error"] == "invalid_storyboard"
  assert "outputResolution" in err["message"]


def test_corrupt_clip_exits_4_ffmpeg_failed(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  corrupt = tmp_path / "corrupt.mp4"
  corrupt.write_bytes(b"not a valid mp4 stream")
  sb = storyboards.base(media_dir, num_shots=2, vo=False, music=False)
  sb["shots"][0]["clipFile"] = str(corrupt)
  sb_path = storyboards.write_json(tmp_path / "corrupt_sb.json", sb)
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  assert proc.returncode == 4, proc.stderr
  assert test_helpers.find_error(proc.stderr)["error"] == "ffmpeg_failed"


def test_verification_failed_exits_6(
  media_dir: pathlib.Path,
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  mod = test_helpers.load_script(test_helpers.ASSEMBLER)
  sb = storyboards.base(media_dir, num_shots=2, vo=False, music=False)
  sb_path = storyboards.write_json(tmp_path / "sb.json", sb)
  out_dir = tmp_path / "out"

  monkeypatch.setattr(
    mod,
    "probe_output",
    lambda _path: mod.OutputMetrics(
      container_duration=10.0,
      video_duration=10.0,
      audio_duration=10.0,
      video_frames=240,
      width=1280,
      height=720,
    ),
  )
  capfd.readouterr()
  rc = test_helpers.call_main(
    mod,
    [
      "render",
      "--storyboard",
      str(sb_path),
      "--output-dir",
      str(out_dir),
      "--no-overlays",
    ],
  )
  _, err = capfd.readouterr()
  assert rc == 6, err
  assert test_helpers.find_error(err)["error"] == "verification_failed"


def test_assembler_keyboard_interrupt_exits_130_with_json(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  mod = test_helpers.load_script(test_helpers.ASSEMBLER)
  monkeypatch.setattr(
    mod,
    "render_storyboard",
    lambda _opts: (_ for _ in ()).throw(KeyboardInterrupt()),
  )
  capfd.readouterr()
  rc = test_helpers.call_main(
    mod,
    [
      "render",
      "--storyboard",
      str(tmp_path / "sb.json"),
      "--output-dir",
      str(tmp_path / "out"),
    ],
  )
  _, err = capfd.readouterr()
  assert rc == 130
  assert test_helpers.find_error(err)["error"] == "interrupted"


def test_loudnorm_parse_failure_and_missing_duration_emit_warnings(
  tmp_path: pathlib.Path,
  capfd: pytest.CaptureFixture[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  mod = test_helpers.load_script(test_helpers.ASSEMBLER)
  fake_proc = subprocess.CompletedProcess(
    args=["ffmpeg"], returncode=0, stdout="", stderr="no json here"
  )
  monkeypatch.setattr(mod, "_run_cmd", lambda _cmd: fake_proc)
  capfd.readouterr()
  metrics = mod.measure_loudness(tmp_path / "a.wav", -14.0)
  _, err = capfd.readouterr()
  assert not metrics.is_complete()
  assert test_helpers.find_warnings(err, "loudnorm_parse_failed")

  monkeypatch.setattr(mod, "_probe_duration", lambda _path: None)
  plan = mod.RenderPlan(
    aspect_ratio="16:9",
    resolution="720p",
    width=1280,
    height=720,
    palette=dict(mod.DEFAULT_PALETTE),
    brand_name="NordicGlow",
    endcard=mod.EndcardConfig(True, 3.0, "", "", "Learn More", ""),
    audio=mod.AudioConfig(None, None, 0.28, 0.35, -14.0, 1.5),
    export_square=False,
    shots=(mod.ShotPlan(1, 6.0, tmp_path / "s1.mp4", "", ""),),
    total_duration=6.0,
  )
  capfd.readouterr()
  mod.probe_clips(plan)
  _, err2 = capfd.readouterr()
  assert test_helpers.find_warnings(err2, "clip_duration_unknown")


# ---------------------------------------------------------------------------
# normalize-image
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
  ("aspect", "size"), [("16:9", (1280, 720)), ("9:16", (720, 1280))]
)
def test_normalize_image(
  media_dir: pathlib.Path,
  tmp_path: pathlib.Path,
  aspect: str,
  size: tuple[int, int],
) -> None:
  out = tmp_path / f"norm_{aspect.replace(':', 'x')}.png"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "normalize-image",
      "--input",
      str(media_dir / "keyframe_800x600.png"),
      "--output",
      str(out),
      "--aspect-ratio",
      aspect,
    ],
  )
  assert proc.returncode == 0, proc.stderr
  info = media_probe.probe(out)
  assert (info["video"]["width"], info["video"]["height"]) == size
  result = test_helpers.parse_summary(proc.stdout)
  assert result["status"] == "ok"
  assert result["resolution"] == f"{size[0]}x{size[1]}"


def test_normalize_image_uri_input(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  out = tmp_path / "norm_uri.png"
  uri = "file://" + str(media_dir / "keyframe_800x600.png") + "?encoding=base64"
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    ["normalize-image", "--input", uri, "--output", str(out)],
  )
  assert proc.returncode == 0, proc.stderr
  assert media_probe.probe(out)["video"]["width"] == 1280


def test_normalize_image_bad_hex_exit_2(
  media_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
  proc = test_helpers.run_py(
    test_helpers.ASSEMBLER,
    [
      "normalize-image",
      "--input",
      str(media_dir / "keyframe_800x600.png"),
      "--output",
      str(tmp_path / "x.png"),
      "--bg-hex",
      "notahex",
    ],
  )
  assert proc.returncode == 2, proc.stderr
  assert "bg-hex" in proc.stderr or "hex" in proc.stderr.lower()


def test_one_line_collapses_whitespace_and_truncates() -> None:
  mod = test_helpers.load_script(test_helpers.ASSEMBLER)
  assert mod.one_line("  hello\n\tworld\r\nagain  ") == "hello world again"
  capped = mod.one_line("x" * 700)
  assert len(capped) == 600
  assert capped.endswith("...")
  assert mod.one_line("abcdef", limit=5) == "ab..."
  assert mod.one_line("abcdef", limit=2) == "ab"
  assert mod.one_line("abcdef", limit=0) == ""


def test_no_pycache_left_by_renders() -> None:
  scripts = test_helpers.ASSEMBLER.parent
  assert not (scripts / "__pycache__").exists() or not any(
    (scripts / "__pycache__").iterdir()
  )
  assert os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"
  shutil.rmtree(scripts / "__pycache__", ignore_errors=True)
