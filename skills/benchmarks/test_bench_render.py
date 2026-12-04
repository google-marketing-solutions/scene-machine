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
"""Render quality benchmark (``-m bench``): durations, frames, and loudness.

Renders the 5 x 6 s 16:9, 3 x 6 s 16:9, and 9:16 + 1:1 cases with the real
assembler on synthetic lavfi media, records wall time as an informational
metric, writes the JSON report to ``SM_BENCH_OUT`` (defaulting to the
git-ignored ``dist/bench_latest.json``), and gates strictly on deterministic
quality invariants (exit 0, stream duration, exact frame count, resolution,
integrated loudness, and true peak).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import pathlib
import platform
import subprocess
import sys
import time
from typing import Any

import pytest

import media_probe

pytestmark = pytest.mark.bench

BENCH_DIR = pathlib.Path(__file__).resolve().parent
ROOT = BENCH_DIR.parent
ASSEMBLER = ROOT / "scene-machine" / "scripts" / "assemble_ad_video.py"
DEFAULT_BENCH_OUT = ROOT / "dist" / "bench_latest.json"
VERSION = "2.1.0"

DURATION_TOL = 0.05
LUFS_TARGET = -14.0
LUFS_TOL = 1.0
TRUE_PEAK_MAX = -1.0


@dataclasses.dataclass(frozen=True)
class BenchCase:
  """Expected output specification for one benchmark render case."""

  files: dict[str, tuple[int, int]]
  duration: float
  frames: int


CASES: dict[str, BenchCase] = {
  "sb_5x6_16x9": BenchCase(
    files={"final_video_16x9.mp4": (1280, 720)},
    duration=30.0,
    frames=720,
  ),
  "sb_3x6_16x9": BenchCase(
    files={"final_video_16x9.mp4": (1280, 720)},
    duration=18.0,
    frames=432,
  ),
  "sb_5x6_9x16_square": BenchCase(
    files={
      "final_video_9x16.mp4": (720, 1280),
      "final_video_1x1.mp4": (720, 720),
    },
    duration=30.0,
    frames=720,
  ),
}


def _ffmpeg_version() -> str:
  """Returns the first line of ``ffmpeg -version``, or ``unknown``."""
  try:
    out = subprocess.run(
      ["ffmpeg", "-version"], capture_output=True, text=True, check=False
    ).stdout
    return out.splitlines()[0] if out else "unknown"
  except OSError:
    return "unknown"


def _render(
  storyboard: pathlib.Path, out_dir: pathlib.Path
) -> tuple[subprocess.CompletedProcess[str], float]:
  """Runs ``assemble_ad_video.py render`` and returns ``(proc, wall_s)``."""
  env = dict(os.environ)
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  started = time.monotonic()
  proc = subprocess.run(
    [
      sys.executable,
      str(ASSEMBLER),
      "render",
      "--storyboard",
      str(storyboard),
      "--output-dir",
      str(out_dir),
    ],
    capture_output=True,
    text=True,
    check=False,
    env=env,
    timeout=300,
  )
  return proc, round(time.monotonic() - started, 2)


def _measure(path: pathlib.Path) -> dict[str, Any]:
  """Probes stream duration, frame count, geometry, and loudness."""
  info = media_probe.probe(path)
  loud = media_probe.loudness(path) if info.get("audio") else {}
  video = info.get("video") or {}
  return {
    "duration": info.get("duration"),
    "video_stream_duration": video.get("stream_duration"),
    "audio_stream_duration": (info.get("audio") or {}).get("stream_duration"),
    "frames": video.get("nb_frames"),
    "resolution": f"{video.get('width')}x{video.get('height')}",
    "r_frame_rate": video.get("r_frame_rate"),
    "integrated_lufs": loud.get("integrated_lufs"),
    "true_peak_dbtp": loud.get("true_peak_dbtp"),
    "loudnorm_input_i": loud.get("loudnorm_input_i"),
  }


def _fmt(value: object) -> str:
  """Formats a metric cell for the summary table."""
  if value is None:
    return "-"
  if isinstance(value, float):
    return f"{value:.2f}"
  return str(value)


def _check_output_gates(
  case_name: str,
  filename: str,
  expected_size: tuple[int, int],
  spec: BenchCase,
  metrics: dict[str, Any],
) -> list[str]:
  """Validates deterministic duration, frame, resolution, and loudness gates."""
  failures: list[str] = []
  video_dur = metrics["video_stream_duration"] or metrics["duration"] or 0.0
  if abs(video_dur - spec.duration) > DURATION_TOL:
    failures.append(
      f"{case_name}/{filename}: video stream {video_dur} s != {spec.duration} s"
    )
  if metrics["frames"] != spec.frames:
    failures.append(
      f"{case_name}/{filename}: {metrics['frames']} frames != {spec.frames}"
    )
  expected_res = f"{expected_size[0]}x{expected_size[1]}"
  if metrics["resolution"] != expected_res:
    failures.append(
      f"{case_name}/{filename}: resolution {metrics['resolution']} != "
      f"{expected_res}"
    )
  lufs = metrics["integrated_lufs"]
  if lufs is None or abs(lufs - LUFS_TARGET) > LUFS_TOL:
    failures.append(
      f"{case_name}/{filename}: loudness {lufs} outside "
      f"{LUFS_TARGET} +/- {LUFS_TOL}"
    )
  peak = metrics["true_peak_dbtp"]
  if peak is None or peak > TRUE_PEAK_MAX:
    failures.append(
      f"{case_name}/{filename}: true peak {peak} > {TRUE_PEAK_MAX} dBTP"
    )
  return failures


def _evaluate_case(
  case_name: str,
  spec: BenchCase,
  storyboard_dir: pathlib.Path,
  out_root: pathlib.Path,
) -> tuple[dict[str, Any], list[tuple[str, str, str, str]], list[str]]:
  """Renders and evaluates one benchmark case."""
  proc, wall = _render(
    storyboard_dir / f"{case_name}.json", out_root / case_name
  )
  stderr_tail = (proc.stderr.strip().splitlines() or [""])[-1][:300]
  entry: dict[str, Any] = {
    "exit": proc.returncode,
    "wall_seconds": wall,
    "outputs": {},
    "stderr_last_line": stderr_tail,
  }
  failures: list[str] = []
  if proc.returncode != 0:
    failures.append(f"{case_name}: exit {proc.returncode}: {stderr_tail}")
  rows: list[tuple[str, str, str, str]] = [
    (case_name, "-", "wall_seconds", _fmt(wall))
  ]

  for filename, size in spec.files.items():
    path = out_root / case_name / filename
    if not path.is_file():
      failures.append(f"{case_name}: {filename} missing")
      continue
    metrics = _measure(path)
    entry["outputs"][filename] = metrics
    rows.extend(
      [
        (
          case_name,
          filename,
          "duration",
          _fmt(metrics["video_stream_duration"]),
        ),
        (
          case_name,
          filename,
          "integrated_lufs",
          _fmt(metrics["integrated_lufs"]),
        ),
        (
          case_name,
          filename,
          "true_peak_dbtp",
          _fmt(metrics["true_peak_dbtp"]),
        ),
        (case_name, filename, "frames", _fmt(metrics["frames"])),
      ]
    )
    failures.extend(
      _check_output_gates(case_name, filename, size, spec, metrics)
    )
  return entry, rows, failures


def _format_table(rows: list[tuple[str, str, str, str]]) -> str:
  """Formats benchmark metrics as an aligned ASCII table."""
  header = ("case", "file", "metric", f"v{VERSION}")
  all_rows = [header, *rows]
  widths = [max(len(str(row[col])) for row in all_rows) for col in range(4)]
  lines = [
    " | ".join(str(header[col]).ljust(widths[col]) for col in range(4)),
    "-+-".join("-" * width for width in widths),
  ]
  lines.extend(
    " | ".join(str(row[col]).ljust(widths[col]) for col in range(4))
    for row in rows
  )
  return "\n".join(lines)


def _write_report(results: dict[str, Any], failures: list[str]) -> pathlib.Path:
  """Writes the benchmark JSON payload to the configured untracked path."""
  out_path = pathlib.Path(
    os.environ.get("SM_BENCH_OUT", "").strip() or DEFAULT_BENCH_OUT
  )
  report = {
    "version": VERSION,
    "captured_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "environment": {
      "ffmpeg": _ffmpeg_version(),
      "python": platform.python_version(),
      "platform": f"{platform.system()}-{platform.machine()}",
    },
    "gates": {
      "duration_tolerance_s": DURATION_TOL,
      "lufs_target": LUFS_TARGET,
      "lufs_tolerance": LUFS_TOL,
      "true_peak_max_dbtp": TRUE_PEAK_MAX,
    },
    "render_cases": results,
    "failures": failures,
  }
  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
  return out_path


def test_render_benchmark(
  storyboard_dir: pathlib.Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
  """Runs the multi-case render benchmark suite and writes its JSON report."""
  out_root = tmp_path_factory.mktemp("bench")
  results: dict[str, Any] = {}
  all_rows: list[tuple[str, str, str, str]] = []
  all_failures: list[str] = []

  for case_name, spec in CASES.items():
    entry, rows, failures = _evaluate_case(
      case_name, spec, storyboard_dir, out_root
    )
    results[case_name] = entry
    all_rows.extend(rows)
    all_failures.extend(failures)

  report_path = _write_report(results, all_failures)
  print(_format_table(all_rows))
  print(f"wrote {report_path}")
  assert not all_failures, "\n".join(all_failures)
