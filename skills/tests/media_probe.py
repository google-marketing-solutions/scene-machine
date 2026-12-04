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
"""Measurement helpers for render tests and benchmarks (ffprobe/ffmpeg only).

All functions shell out to ffprobe/ffmpeg and never touch the network.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import subprocess
from typing import Any

PROBE_ENTRIES = (
  "format=duration:stream=index,codec_type,codec_name,profile,width,height,"
  "r_frame_rate,avg_frame_rate,pix_fmt,sample_rate,channels,duration,nb_frames"
)


def _env() -> dict[str, str]:
  """Returns an environment with bytecode caching disabled."""
  env = dict(os.environ)
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  return env


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
  """Runs an ffprobe/ffmpeg subprocess capturing text output."""
  return subprocess.run(
    cmd, capture_output=True, text=True, check=False, env=_env()
  )


def _to_float(value: Any) -> float | None:
  """Converts ``value`` to float, returning ``None`` on failure."""
  try:
    return float(value)
  except (TypeError, ValueError):
    return None


def _to_int(value: Any) -> int | None:
  """Converts ``value`` to int, returning ``None`` on failure."""
  try:
    return int(value)
  except (TypeError, ValueError):
    return None


def probe(path: pathlib.Path | str) -> dict[str, Any]:
  """Returns container duration plus first video and audio stream metadata.

  Args:
    path: Path to a media file.

  Returns:
    Dictionary with ``duration``, ``video``, and ``audio`` keys.
  """
  proc = _run(
    [
      "ffprobe",
      "-v",
      "error",
      "-show_entries",
      PROBE_ENTRIES,
      "-of",
      "json",
      str(path),
    ]
  )
  if proc.returncode != 0:
    return {
      "error": proc.stderr.strip(),
      "duration": None,
      "video": None,
      "audio": None,
    }
  data = json.loads(proc.stdout or "{}")
  streams = data.get("streams") or []
  video = next(
    (stream for stream in streams if stream.get("codec_type") == "video"), None
  )
  audio = next(
    (stream for stream in streams if stream.get("codec_type") == "audio"), None
  )
  out: dict[str, Any] = {
    "duration": _to_float((data.get("format") or {}).get("duration")),
    "video": None,
    "audio": None,
  }
  if video:
    out["video"] = {
      "codec_name": video.get("codec_name"),
      "profile": video.get("profile"),
      "width": _to_int(video.get("width")),
      "height": _to_int(video.get("height")),
      "r_frame_rate": video.get("r_frame_rate"),
      "avg_frame_rate": video.get("avg_frame_rate"),
      "pix_fmt": video.get("pix_fmt"),
      "stream_duration": _to_float(video.get("duration")),
      "nb_frames": _to_int(video.get("nb_frames")),
    }
  if audio:
    out["audio"] = {
      "codec_name": audio.get("codec_name"),
      "sample_rate": _to_int(audio.get("sample_rate")),
      "channels": _to_int(audio.get("channels")),
      "stream_duration": _to_float(audio.get("duration")),
    }
  return out


def count_frames(path: pathlib.Path | str) -> int | None:
  """Counts decoded video frames for ``path``."""
  proc = _run(
    [
      "ffprobe",
      "-v",
      "error",
      "-select_streams",
      "v:0",
      "-count_frames",
      "-show_entries",
      "stream=nb_read_frames",
      "-of",
      "csv=p=0",
      str(path),
    ]
  )
  if proc.returncode != 0:
    return None
  return _to_int(proc.stdout.strip().split(",")[0])


def loudness(path: pathlib.Path | str) -> dict[str, Any]:
  """Measures integrated loudness and true peak via ebur128 and loudnorm."""
  proc = _run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-i",
      str(path),
      "-map",
      "0:a:0",
      "-af",
      "ebur128=peak=true",
      "-f",
      "null",
      "-",
    ]
  )
  txt = proc.stderr
  summary = txt[txt.rfind("Summary:") :] if "Summary:" in txt else ""
  match_i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
  match_lra = re.search(r"LRA:\s+(-?[\d.]+) LU", summary)
  match_tp = re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
  proc2 = _run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-i",
      str(path),
      "-map",
      "0:a:0",
      "-af",
      "loudnorm=I=-14:LRA=11:TP=-1.5:print_format=json",
      "-f",
      "null",
      "-",
    ]
  )
  loudnorm_data: dict[str, Any] = {}
  match_json = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc2.stderr, re.S)
  if match_json:
    loudnorm_data = json.loads(match_json.group(0))

  def _num(value: Any) -> float | None:
    if value in (None, "-inf", "inf"):
      return None
    return _to_float(value)

  return {
    "integrated_lufs": _num(match_i.group(1)) if match_i else None,
    "lra": _num(match_lra.group(1)) if match_lra else None,
    "true_peak_dbtp": _num(match_tp.group(1)) if match_tp else None,
    "loudnorm_input_i": _num(loudnorm_data.get("input_i")),
    "loudnorm_input_tp": _num(loudnorm_data.get("input_tp")),
  }


def segment_mean_volume_db(
  path: pathlib.Path | str, start: float, duration: float
) -> float | None:
  """Measures mean audio volume (dB) over a ``[start, start + duration]`` slice.

  Args:
    path: Path to an audio/video file.
    start: Slice start timestamp in seconds.
    duration: Slice length in seconds.

  Returns:
    Mean volume in dBFS, or ``None`` if unavailable.
  """
  proc = _run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-ss",
      f"{start:.3f}",
      "-t",
      f"{duration:.3f}",
      "-i",
      str(path),
      "-map",
      "0:a:0",
      "-af",
      "volumedetect",
      "-f",
      "null",
      "-",
    ]
  )
  match = re.search(r"mean_volume:\s+(-?[\d.]+)\s+dB", proc.stderr)
  return float(match.group(1)) if match else None


def region_luma(
  path: pathlib.Path | str, timestamp: float, crop: str
) -> float | None:
  """Measures mean luma (YAVG) of one frame at ``timestamp`` after cropping."""
  proc = _run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-ss",
      f"{timestamp:.3f}",
      "-i",
      str(path),
      "-frames:v",
      "1",
      "-vf",
      (
        f"crop={crop},signalstats,"
        "metadata=print:key=lavfi.signalstats.YAVG:file=-"
      ),
      "-f",
      "null",
      "-",
    ]
  )
  match = re.search(r"lavfi\.signalstats\.YAVG=([\d.]+)", proc.stdout)
  return float(match.group(1)) if match else None


def frame_luma(path: pathlib.Path | str, timestamp: float) -> float | None:
  """Measures whole-frame mean luma at ``timestamp``."""
  info = probe(path)
  if not info.get("video"):
    return None
  width = info["video"]["width"]
  height = info["video"]["height"]
  return region_luma(path, timestamp, f"{width}:{height}:0:0")


def lower_third_crop(width: int, height: int) -> str:
  """Returns an FFmpeg crop spec covering the lower-third card region."""
  if height > width:
    return (
      f"{int(width * 0.86)}:{int(height * 0.10)}:"
      f"{int(width * 0.06)}:{int(height * 0.80)}"
    )
  if width == height:
    return (
      f"{int(width * 0.86)}:{int(height * 0.16)}:"
      f"{int(width * 0.06)}:{int(height * 0.76)}"
    )
  return "240:100:50:570"


def endcard_crop(width: int, height: int) -> str:
  """Returns an FFmpeg crop spec covering the centred endcard panel."""
  if height > width or width == height:
    return (
      f"{int(width * 0.6)}:{int(height * 0.3)}:"
      f"{int(width * 0.2)}:{int(height * 0.35)}"
    )
  return "600:300:340:210"


def frame_digest(path: pathlib.Path | str, timestamp: float) -> str | None:
  """Computes the MD5 digest of the decoded frame at ``timestamp``."""
  proc = _run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-ss",
      f"{timestamp:.3f}",
      "-i",
      str(path),
      "-frames:v",
      "1",
      "-f",
      "md5",
      "-",
    ]
  )
  match = re.search(r"MD5=([0-9a-f]+)", proc.stdout)
  return match.group(1) if match else None


def frame_luma_plane(path: pathlib.Path | str, timestamp: float) -> bytes:
  """Extracts the raw 8-bit luma plane of the frame at ``timestamp``."""
  proc = subprocess.run(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-ss",
      f"{timestamp:.3f}",
      "-i",
      str(path),
      "-frames:v",
      "1",
      "-f",
      "rawvideo",
      "-pix_fmt",
      "gray",
      "-",
    ],
    capture_output=True,
    check=False,
    env=_env(),
  )
  return proc.stdout if proc.returncode == 0 else b""


def frame_psnr(
  path: pathlib.Path | str, timestamp_a: float, timestamp_b: float
) -> float | None:
  """Computes luma PSNR (dB) between two decoded video frames.

  ``inf`` means identical; ``>= 45 dB`` indicates a cloned frame after lossy
  re-encoding.
  """
  plane_a = frame_luma_plane(path, timestamp_a)
  plane_b = frame_luma_plane(path, timestamp_b)
  if not plane_a or len(plane_a) != len(plane_b):
    return None
  diff_sq = sum(
    (left - right) * (left - right)
    for left, right in zip(plane_a, plane_b, strict=True)
  )
  if diff_sq == 0:
    return float("inf")
  return 10.0 * math.log10(255.0 * 255.0 * len(plane_a) / diff_sq)
