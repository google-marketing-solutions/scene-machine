#!/usr/bin/env python3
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
"""Deterministic FFmpeg assembly pipeline for Scene Machine ad videos.

Normalizes user or generated keyframes and video clips, renders crisp RGBA
brand lower-thirds and closing CTA endcards via Pillow, mixes voiceover,
background music, and optional embedded clip audio with two-pass loudness
normalization (-14.0 LUFS), and exports web-ready MP4 deliverables (+faststart).

Contract: on success the ``render`` command prints one JSON line on stdout
(``status``, ``primary_video``, ``video_stream_duration_seconds``, ...). On
failure one JSON line goes to stderr, ``{"error": ..., "message": ...,
"shotIndex": ..., "hint": ...}``, with exit code 2 (usage), 3 (missing input),
4 (dependency missing or ffmpeg failure), 5 (invalid storyboard), 6 (output
verification failed), or 130 (interrupted by user). Warnings are JSON lines on
stderr as well. Set ``SCENE_MACHINE_DEBUG=1`` to get tracebacks and the failing
ffmpeg log.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Mapping, Sequence
from typing import Any

import skill_common

try:
  from PIL import Image, ImageDraw, ImageFont

  HAS_PILLOW = True
except ImportError:
  Image = None  # type: ignore[assignment]
  ImageDraw = None  # type: ignore[assignment]
  ImageFont = None  # type: ignore[assignment]
  HAS_PILLOW = False

# Re-export shared helpers used directly by callers and unit tests.
one_line = skill_common.one_line
resolve_local_path = skill_common.resolve_local_path

DEFAULT_SHOT_SECONDS = 6.0
DEFAULT_TARGET_LUFS = skill_common.DEFAULT_TARGET_LUFS
DEFAULT_MUSIC_DUCK_VOLUME = skill_common.DEFAULT_MUSIC_DUCK_VOLUME
DEFAULT_CLIP_AUDIO_VOLUME = skill_common.DEFAULT_CLIP_AUDIO_VOLUME
DEFAULT_FADE_OUT_SECONDS = skill_common.DEFAULT_FADE_OUT_SECONDS
DEFAULT_DUCKING_MODE = skill_common.DEFAULT_DUCKING_MODE
LOUDNESS_RANGE_LU = 11.0
TRUE_PEAK_CEILING_DBTP = -1.5
SILENCE_THRESHOLD_LUFS = -70.0
SHORT_CLIP_TOLERANCE_SECONDS = 0.25
DURATION_TOLERANCE_SECONDS = 0.05

MIN_TARGET_LUFS = skill_common.MIN_TARGET_LUFS
MAX_TARGET_LUFS = skill_common.MAX_TARGET_LUFS
MIN_VOLUME = skill_common.MIN_VOLUME
MAX_VOLUME = skill_common.MAX_VOLUME
MIN_FADE_OUT_SECONDS = skill_common.MIN_FADE_OUT_SECONDS
MAX_FADE_OUT_SECONDS = skill_common.MAX_FADE_OUT_SECONDS

DEFAULT_RESOLUTION = skill_common.DEFAULT_RESOLUTION
RESOLUTION_DIMENSIONS = skill_common.RESOLUTION_DIMENSIONS

PILLOW_HINT = "pip install pillow or pass --allow-no-overlays"
FFMPEG_HINT = (
  "install ffmpeg (it provides ffmpeg and ffprobe) and make sure it is on PATH"
)

DEFAULT_PALETTE = skill_common.DEFAULT_PALETTE
HEX_COLOR_RE = skill_common.HEX_COLOR_RE
LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


# ---------------------------------------------------------------------------
# Typed data structures
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class ShotPlan:
  """Validated render specification for one storyboard shot."""

  shot_index: int
  duration: float
  clip: pathlib.Path
  headline: str
  subtext: str


@dataclasses.dataclass(frozen=True)
class EndcardConfig:
  """Validated CTA endcard specification."""

  enabled: bool
  duration_sec: float
  headline: str
  subheadline: str
  cta_text: str
  cta_url: str


@dataclasses.dataclass(frozen=True)
class AudioConfig:
  """Validated audio mixing and mastering specification.

  Attributes:
    voiceover_path: Optional path to the voiceover WAV track.
    music_path: Optional path to the background music WAV track.
    music_duck_volume: Linear gain applied to music under foreground audio in
      constant ducking mode (0.0 to 1.0).
    clip_audio_volume: Linear gain applied to embedded clip audio (0.0 to 1.0).
    target_lufs: Target integrated loudness in LUFS for two-pass loudnorm.
    fade_out_seconds: Closing audio fade-out length in seconds.
    ducking_mode: Music ducking mode (``"constant"`` or ``"sidechain"``).
    clip_audio_volume_explicit: Whether ``clipAudioVolume`` was explicitly set
      in the storyboard JSON.
  """

  voiceover_path: pathlib.Path | None
  music_path: pathlib.Path | None
  music_duck_volume: float
  clip_audio_volume: float
  target_lufs: float
  fade_out_seconds: float
  ducking_mode: str = DEFAULT_DUCKING_MODE
  clip_audio_volume_explicit: bool = False


@dataclasses.dataclass(frozen=True)
class RenderPlan:
  """Complete validated plan for assembling one storyboard.

  Attributes:
    aspect_ratio: Primary render aspect ratio (``"16:9"`` or ``"9:16"``).
    resolution: Output resolution tier (``"720p"`` or ``"1080p"``).
    width: Primary render width in pixels.
    height: Primary render height in pixels.
    palette: Complete four-colour ``#RRGGBB`` brand palette mapping.
    brand_name: Brand display name used on overlays and production sheets.
    endcard: Validated CTA endcard configuration.
    audio: Validated audio mixing and mastering configuration.
    export_square: Whether to also render a 1:1 center-crop of 9:16 output.
    shots: Ordered tuple of validated ``ShotPlan`` entries.
    total_duration: Sum of all shot durations in seconds.
  """

  aspect_ratio: str
  resolution: str
  width: int
  height: int
  palette: dict[str, str]
  brand_name: str
  endcard: EndcardConfig
  audio: AudioConfig
  export_square: bool
  shots: tuple[ShotPlan, ...]
  total_duration: float


@dataclasses.dataclass(frozen=True)
class RenderOptions:
  """Typed CLI options for ``render_storyboard``."""

  storyboard_path: pathlib.Path
  output_dir: pathlib.Path
  allow_no_overlays: bool
  no_overlays: bool
  mirror_dir: pathlib.Path | None
  resolution: str | None


@dataclasses.dataclass(frozen=True)
class OutputMetrics:
  """Stream-level ffprobe metrics of a rendered MP4 deliverable."""

  container_duration: float | None
  video_duration: float | None
  audio_duration: float | None
  video_frames: int | None
  width: int | None
  height: int | None


@dataclasses.dataclass(frozen=True)
class LoudnessMetrics:
  """Pass-1 FFmpeg loudnorm measurement metrics."""

  input_i: float | None = None
  input_tp: float | None = None
  input_lra: float | None = None
  input_thresh: float | None = None
  target_offset: float | None = None

  def is_complete(self) -> bool:
    """Returns True when all five loudnorm metrics were measured."""
    return None not in (
      self.input_i,
      self.input_tp,
      self.input_lra,
      self.input_thresh,
      self.target_offset,
    )


# ---------------------------------------------------------------------------
# Errors and structured stderr output
# ---------------------------------------------------------------------------
class AssemblyError(RuntimeError):
  """Structured failure reported as one JSON line on stderr plus exit code."""

  def __init__(
    self,
    exit_code: int,
    error: str,
    message: str,
    shot_index: int | None = None,
    hint: str | None = None,
    details: str | None = None,
  ) -> None:
    """Initialises a structured assembly failure.

    Args:
      exit_code: Process exit code.
      error: Machine-readable error code.
      message: Human-readable description.
      shot_index: Optional 1-based shot index.
      hint: Optional recovery hint.
      details: Optional verbose FFmpeg stderr printed when debug is enabled.
    """
    super().__init__(message)
    self.exit_code = exit_code
    self.error = error
    self.message = message
    self.shot_index = shot_index
    self.hint = hint
    self.details = details

  def to_payload(self) -> dict[str, Any]:
    """Serialises the error into its one-line JSON stderr payload.

    Returns:
      Dictionary containing ``error``, ``message``, and optional metadata.
    """
    payload: dict[str, Any] = {
      "error": self.error,
      "message": skill_common.one_line(self.message),
    }
    if self.shot_index is not None:
      payload["shotIndex"] = self.shot_index
    if self.hint:
      payload["hint"] = self.hint
    return payload


def _emit_stderr_json(payload: dict[str, Any]) -> None:
  """Writes one JSON line to stderr."""
  print(json.dumps(payload), file=sys.stderr, flush=True)


def _warn(code: str, **fields: object) -> None:
  """Prints a one-line JSON warning on stderr without aborting the render."""
  _emit_stderr_json({"warning": code, **fields})


def _missing_input(
  message: str, shot_index: int | None = None
) -> AssemblyError:
  """Constructs an exit-3 ``missing_input`` ``AssemblyError``."""
  return AssemblyError(
    skill_common.EXIT_MISSING_INPUT,
    "missing_input",
    message,
    shot_index=shot_index,
  )


def _invalid_storyboard(
  message: str, shot_index: int | None = None, hint: str | None = None
) -> AssemblyError:
  """Constructs an exit-5 ``invalid_storyboard`` ``AssemblyError``."""
  return AssemblyError(
    skill_common.EXIT_INVALID_STORYBOARD,
    "invalid_storyboard",
    message,
    shot_index=shot_index,
    hint=hint,
  )


def _dependency_missing(message: str, hint: str | None = None) -> AssemblyError:
  """Constructs an exit-4 ``dependency_missing`` ``AssemblyError``."""
  return AssemblyError(
    skill_common.EXIT_DEPENDENCY, "dependency_missing", message, hint=hint
  )


def _verification_failed(message: str) -> AssemblyError:
  """Constructs an exit-6 ``verification_failed`` ``AssemblyError``."""
  return AssemblyError(
    skill_common.EXIT_VERIFICATION, "verification_failed", message
  )


def _resolve_storyboard_path(
  raw_value: str | None,
  field: str,
  shot_index: int | None = None,
  base_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
  """Resolves a path/URI field, converting invalid URI schemes to exit 5."""
  try:
    return skill_common.resolve_local_path(raw_value, base_dir=base_dir)
  except ValueError as exc:
    raise _invalid_storyboard(f"{field}: {exc}", shot_index=shot_index) from exc


# ---------------------------------------------------------------------------
# Color and Pillow overlay rendering
# ---------------------------------------------------------------------------
def parse_hex_rgba(hex_str: str, alpha: int = 255) -> tuple[int, int, int, int]:
  """Converts a ``#RRGGBB`` colour string into an ``(R, G, B, A)`` tuple.

  Args:
    hex_str: Hexadecimal colour string.
    alpha: Alpha channel value (0..255).

  Returns:
    4-tuple of RGBA integer channels (falls back to dark slate if invalid).
  """
  match = HEX_COLOR_RE.match((hex_str or "").strip())
  if not match:
    return (15, 23, 42, alpha)
  raw = match.group(1)
  return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16), alpha)


def sanitize_hex(hex_str: str | None, fallback: str) -> str:
  """Returns ``hex_str`` when it matches ``#RRGGBB``, else ``fallback``.

  Args:
    hex_str: Candidate hexadecimal colour string.
    fallback: Validated default ``#RRGGBB`` string.

  Returns:
    Validated ``#RRGGBB`` colour string.
  """
  if hex_str and HEX_COLOR_RE.match(hex_str.strip()):
    return hex_str.strip()
  return fallback


def hex_color_arg(value: str) -> str:
  """Argparse type validator accepting only ``#RRGGBB`` strings.

  Args:
    value: Raw CLI colour argument.

  Returns:
    Stripped ``#RRGGBB`` colour string.

  Raises:
    argparse.ArgumentTypeError: If ``value`` is not a valid ``#RRGGBB`` hex.
  """
  if not HEX_COLOR_RE.match((value or "").strip()):
    raise argparse.ArgumentTypeError(
      f"expected a #RRGGBB colour, got {value!r}"
    )
  return value.strip()


def _load_font(candidates: tuple[str, ...], size: int) -> Any:
  """Loads the first available TrueType font, else Pillow's default font."""
  for font_path in candidates:
    if pathlib.Path(font_path).is_file():
      try:
        return ImageFont.truetype(font_path, size=size)
      except OSError:
        continue
  try:
    # Pillow >= 10.1 ships a scalable FreeType default; older versions use
    # a fixed bitmap font.
    return ImageFont.load_default(size=size)
  except TypeError:
    return ImageFont.load_default()


def _text_size(draw: Any, text: str, font: Any) -> tuple[int, int]:
  """Measures rendered ``(width, height)`` in pixels for one text string."""
  bbox = draw.textbbox((0, 0), text, font=font)
  return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])


def _wrap_text(draw: Any, text: str, font: Any, max_width: int) -> list[str]:
  """Wraps ``text`` into lines fitting within ``max_width`` pixels."""
  words = (text or "").strip().split()
  if not words:
    return []
  lines: list[str] = []
  current = words[0]
  for word in words[1:]:
    candidate = f"{current} {word}"
    width, _ = _text_size(draw, candidate, font)
    if width <= max_width:
      current = candidate
    else:
      lines.append(current)
      current = word
  lines.append(current)
  return lines


def _draw_centered_lines(
  draw: Any,
  lines: list[str],
  font: Any,
  center_x: int,
  cursor_y: int,
  fill: tuple[int, int, int, int],
  line_gap: int,
) -> int:
  """Draws horizontally centred text lines and returns the updated Y cursor."""
  for line in lines:
    line_width, line_height = _text_size(draw, line, font)
    draw.text(
      (center_x - line_width // 2, cursor_y), line, font=font, fill=fill
    )
    cursor_y += line_height + line_gap
  return cursor_y


def _draw_cta_button(
  draw: Any,
  cta_text: str,
  cta_font: Any,
  center_x: int,
  cursor_y: int,
  primary_rgba: tuple[int, int, int, int],
) -> int:
  """Draws a pill-shaped CTA button and returns the updated Y cursor."""
  cta_width, cta_height = _text_size(draw, cta_text, cta_font)
  button_width = cta_width + 56
  button_height = cta_height + 26
  button_left = center_x - button_width // 2
  button_top = cursor_y
  draw.rounded_rectangle(
    [
      button_left,
      button_top,
      button_left + button_width,
      button_top + button_height,
    ],
    radius=button_height // 2,
    fill=primary_rgba,
  )
  luminance = (
    0.299 * primary_rgba[0] + 0.587 * primary_rgba[1] + 0.114 * primary_rgba[2]
  )
  text_fill = (15, 23, 42, 255) if luminance > 155 else (248, 250, 252, 255)
  draw.text(
    (
      center_x - cta_width // 2,
      button_top + (button_height - cta_height) // 2 - 2,
    ),
    cta_text,
    font=cta_font,
    fill=text_fill,
  )
  return cursor_y + button_height + 16


def render_lower_third_png(
  output_png: pathlib.Path,
  width: int,
  height: int,
  headline: str,
  subtext: str,
  palette: dict[str, str],
) -> bool:
  """Renders an anti-aliased RGBA lower-third banner PNG.

  Args:
    output_png: Destination PNG file path.
    width: Video frame width in pixels.
    height: Video frame height in pixels.
    headline: Primary bold overlay text.
    subtext: Secondary regular overlay text.
    palette: Validated ``brandPalette`` hex mapping.

  Returns:
    True when an overlay image was written; False when skipped.
  """
  headline = headline or ""
  subtext = subtext or ""
  if not HAS_PILLOW or (not headline.strip() and not subtext.strip()):
    return False

  canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
  draw = ImageDraw.Draw(canvas)

  is_vertical = height > width
  margin_x = int(width * (0.06 if is_vertical else 0.045))
  margin_bottom = int(height * (0.10 if is_vertical else 0.08))
  max_card_width = int(width * (0.88 if is_vertical else 0.56))

  title_size = max(22, int(height * (0.026 if is_vertical else 0.040)))
  sub_size = max(16, int(height * (0.018 if is_vertical else 0.026)))
  font_bold = _load_font(skill_common.FONT_BOLD_CANDIDATES, title_size)
  font_reg = _load_font(skill_common.FONT_REGULAR_CANDIDATES, sub_size)

  pad_x = 22
  pad_y = 16
  accent_width = 6
  inner_max_width = max_card_width - (pad_x * 2) - accent_width - 12

  head_lines = _wrap_text(draw, headline, font_bold, inner_max_width)[:2]
  sub_lines = _wrap_text(draw, subtext, font_reg, inner_max_width)[:2]

  measured_width = 0
  total_text_height = 0
  line_gap = 6

  for line in head_lines:
    line_width, line_height = _text_size(draw, line, font_bold)
    measured_width = max(measured_width, line_width)
    total_text_height += line_height + line_gap

  if head_lines and sub_lines:
    total_text_height += 4

  for line in sub_lines:
    line_width, line_height = _text_size(draw, line, font_reg)
    measured_width = max(measured_width, line_width)
    total_text_height += line_height + line_gap

  card_width = min(
    max_card_width, measured_width + (pad_x * 2) + accent_width + 16
  )
  card_height = total_text_height + (pad_y * 2)
  left = margin_x
  top = height - margin_bottom - card_height
  right = left + card_width
  bottom = top + card_height

  bg_rgba = parse_hex_rgba(palette["backgroundHex"], alpha=218)
  accent_rgba = parse_hex_rgba(palette["primaryAccentHex"], alpha=255)
  text_rgba = parse_hex_rgba(palette["textLightHex"], alpha=255)
  sub_rgba = (
    max(180, text_rgba[0]),
    max(185, text_rgba[1]),
    max(195, text_rgba[2]),
    230,
  )

  draw.rounded_rectangle([left, top, right, bottom], radius=12, fill=bg_rgba)
  draw.rounded_rectangle(
    [left + 12, top + 12, left + 12 + accent_width, bottom - 12],
    radius=3,
    fill=accent_rgba,
  )

  cursor_x = left + 12 + accent_width + 14
  cursor_y = top + pad_y
  for line in head_lines:
    draw.text((cursor_x, cursor_y), line, font=font_bold, fill=text_rgba)
    _, line_height = _text_size(draw, line, font_bold)
    cursor_y += line_height + line_gap

  if head_lines and sub_lines:
    cursor_y += 4

  for line in sub_lines:
    draw.text((cursor_x, cursor_y), line, font=font_reg, fill=sub_rgba)
    _, line_height = _text_size(draw, line, font_reg)
    cursor_y += line_height + line_gap

  canvas.save(output_png, format="PNG")
  return True


def render_endcard_png(
  output_png: pathlib.Path,
  width: int,
  height: int,
  brand_name: str,
  endcard: EndcardConfig,
  palette: dict[str, str],
) -> bool:
  """Renders a branded CTA endcard overlay PNG.

  Args:
    output_png: Destination PNG file path.
    width: Video frame width in pixels.
    height: Video frame height in pixels.
    brand_name: Brand label displayed above the headline.
    endcard: Validated endcard configuration.
    palette: Validated ``brandPalette`` hex mapping.

  Returns:
    True when an endcard PNG was written; False when disabled or empty.
  """
  if not HAS_PILLOW or not endcard.enabled:
    return False

  headline = (endcard.headline or brand_name or "").strip()
  if not headline:
    return False

  canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
  draw = ImageDraw.Draw(canvas)

  bg_rgba = parse_hex_rgba(palette["backgroundHex"], alpha=224)
  primary_rgba = parse_hex_rgba(palette["primaryAccentHex"], alpha=255)
  secondary_rgba = parse_hex_rgba(palette["secondaryAccentHex"], alpha=255)
  text_rgba = parse_hex_rgba(palette["textLightHex"], alpha=255)

  is_vertical = height > width
  panel_margin_x = int(width * (0.07 if is_vertical else 0.14))
  panel_margin_y = int(height * (0.22 if is_vertical else 0.16))
  panel_left, panel_top = panel_margin_x, panel_margin_y
  panel_right, panel_bottom = width - panel_margin_x, height - panel_margin_y

  draw.rounded_rectangle(
    [panel_left, panel_top, panel_right, panel_bottom],
    radius=20,
    fill=bg_rgba,
    outline=(primary_rgba[0], primary_rgba[1], primary_rgba[2], 150),
    width=2,
  )

  max_text_width = int((panel_right - panel_left) * 0.84)
  brand_font = _load_font(
    skill_common.FONT_BOLD_CANDIDATES, max(16, int(height * 0.022))
  )
  head_font = _load_font(
    skill_common.FONT_BOLD_CANDIDATES,
    max(28, int(height * (0.036 if is_vertical else 0.054))),
  )
  sub_font = _load_font(
    skill_common.FONT_REGULAR_CANDIDATES,
    max(18, int(height * (0.022 if is_vertical else 0.030))),
  )
  cta_font = _load_font(
    skill_common.FONT_BOLD_CANDIDATES,
    max(18, int(height * (0.022 if is_vertical else 0.030))),
  )
  url_font = _load_font(
    skill_common.FONT_REGULAR_CANDIDATES, max(15, int(height * 0.020))
  )

  head_lines = _wrap_text(draw, headline, head_font, max_text_width)[:3]
  sub_lines = _wrap_text(draw, endcard.subheadline, sub_font, max_text_width)[
    :2
  ]

  center_x = (panel_left + panel_right) // 2
  cursor_y = panel_top + int((panel_bottom - panel_top) * 0.14)

  if brand_name.strip():
    cursor_y = _draw_centered_lines(
      draw,
      [brand_name.strip().upper()],
      brand_font,
      center_x,
      cursor_y,
      secondary_rgba,
      line_gap=18,
    )

  cursor_y = _draw_centered_lines(
    draw, head_lines, head_font, center_x, cursor_y, text_rgba, line_gap=10
  )

  if sub_lines:
    cursor_y += 6
    cursor_y = _draw_centered_lines(
      draw,
      sub_lines,
      sub_font,
      center_x,
      cursor_y,
      (text_rgba[0], text_rgba[1], text_rgba[2], 215),
      line_gap=8,
    )

  if endcard.cta_text:
    cursor_y = _draw_cta_button(
      draw, endcard.cta_text, cta_font, center_x, cursor_y + 22, primary_rgba
    )

  if endcard.cta_url:
    _draw_centered_lines(
      draw,
      [endcard.cta_url],
      url_font,
      center_x,
      cursor_y,
      (text_rgba[0], text_rgba[1], text_rgba[2], 200),
      line_gap=0,
    )

  canvas.save(output_png, format="PNG")
  return True


# ---------------------------------------------------------------------------
# FFmpeg / ffprobe subprocess helpers
# ---------------------------------------------------------------------------
def check_tools() -> None:
  """Fails fast (exit 4) when ``ffmpeg`` or ``ffprobe`` is not on ``PATH``.

  Raises:
    AssemblyError: Exit 4 (``dependency_missing``) when a binary is absent.
  """
  for tool in ("ffmpeg", "ffprobe"):
    if shutil.which(tool) is None:
      raise _dependency_missing(f"{tool} not found on PATH", hint=FFMPEG_HINT)


def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
  """Runs an ffmpeg/ffprobe command, raising exit 4 on failure."""
  try:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
  except FileNotFoundError as exc:
    raise _dependency_missing(
      f"{cmd[0]} not found on PATH", hint=FFMPEG_HINT
    ) from exc
  if proc.returncode != 0:
    stderr_lines = [line for line in proc.stderr.splitlines() if line.strip()]
    tail = (
      skill_common.one_line(stderr_lines[-1])[:400]
      if stderr_lines
      else "no stderr output"
    )
    raise AssemblyError(
      skill_common.EXIT_DEPENDENCY,
      "ffmpeg_failed",
      f"{cmd[0]} exited with status {proc.returncode}: {tail}",
      details=f"command: {' '.join(cmd)}\n{proc.stderr.strip()}",
    )
  return proc


def _ffprobe_json(
  media_path: pathlib.Path,
  entries: str,
  extra: list[str] | None = None,
) -> dict[str, Any]:
  """Runs ``ffprobe -of json`` and returns the parsed JSON object."""
  proc = _run_cmd(
    [
      "ffprobe",
      "-v",
      "error",
      *(extra or []),
      "-show_entries",
      entries,
      "-of",
      "json",
      str(media_path),
    ]
  )
  try:
    return json.loads(proc.stdout or "{}")
  except json.JSONDecodeError as exc:
    raise AssemblyError(
      skill_common.EXIT_DEPENDENCY,
      "ffmpeg_failed",
      f"ffprobe returned unreadable output for {media_path}",
    ) from exc


def _to_float(value: object) -> float | None:
  """Converts numeric ffprobe strings to finite float, else ``None``."""
  try:
    result = float(value)  # type: ignore[arg-type]
  except (TypeError, ValueError):
    return None
  if math.isnan(result) or math.isinf(result):
    return None
  return result


def _probe_duration(media_path: pathlib.Path) -> float | None:
  """Returns container duration in seconds via ffprobe, or ``None``."""
  info = _ffprobe_json(media_path, "format=duration")
  return _to_float((info.get("format") or {}).get("duration"))


def _has_audio_stream(media_path: pathlib.Path) -> bool:
  """Returns True when ``media_path`` contains at least one audio stream."""
  proc = _run_cmd(
    [
      "ffprobe",
      "-v",
      "error",
      "-select_streams",
      "a",
      "-show_entries",
      "stream=index",
      "-of",
      "csv=p=0",
      str(media_path),
    ]
  )
  return bool(proc.stdout.strip())


def probe_output(media_path: pathlib.Path) -> OutputMetrics:
  """Measures per-stream durations, frame count, and resolution via ffprobe.

  Args:
    media_path: Path to a rendered MP4 deliverable.

  Returns:
    Populated ``OutputMetrics`` instance.
  """
  info = _ffprobe_json(
    media_path,
    "format=duration:stream=codec_type,duration,nb_frames,width,height",
  )
  streams = info.get("streams") or []
  video = next(
    (stream for stream in streams if stream.get("codec_type") == "video"), None
  )
  audio = next(
    (stream for stream in streams if stream.get("codec_type") == "audio"), None
  )
  frames = _to_float(video.get("nb_frames")) if video else None
  if video is not None and frames is None:
    counted = _ffprobe_json(
      media_path,
      "stream=nb_read_frames",
      ["-select_streams", "v:0", "-count_frames"],
    )
    counted_streams = counted.get("streams") or [{}]
    frames = _to_float(counted_streams[0].get("nb_read_frames"))
  return OutputMetrics(
    container_duration=_to_float((info.get("format") or {}).get("duration")),
    video_duration=_to_float(video.get("duration")) if video else None,
    audio_duration=_to_float(audio.get("duration")) if audio else None,
    video_frames=int(frames) if frames is not None else None,
    width=int(video["width"]) if video and video.get("width") else None,
    height=int(video["height"]) if video and video.get("height") else None,
  )


def measure_loudness(
  media_path: pathlib.Path, target_lufs: float
) -> LoudnessMetrics:
  """Runs pass-1 FFmpeg ``loudnorm`` measurement over the first audio stream.

  Args:
    media_path: Path to an audio or video file with an audio stream.
    target_lufs: Target integrated loudness in LUFS.

  Returns:
    Measured ``LoudnessMetrics`` (fields are ``None`` on pure silence).
  """
  proc = _run_cmd(
    [
      "ffmpeg",
      "-hide_banner",
      "-nostats",
      "-i",
      str(media_path),
      "-map",
      "0:a:0",
      "-af",
      (
        f"loudnorm=I={target_lufs:.1f}:LRA={LOUDNESS_RANGE_LU:.0f}:"
        f"TP={TRUE_PEAK_CEILING_DBTP:.1f}:print_format=json"
      ),
      "-f",
      "null",
      "-",
    ]
  )
  match = LOUDNORM_JSON_RE.search(proc.stderr)
  if not match:
    _warn(
      "loudnorm_parse_failed",
      media=media_path.name,
      message="FFmpeg loudnorm did not emit a parseable JSON block",
    )
    return LoudnessMetrics()
  try:
    raw = json.loads(match.group(0))
  except json.JSONDecodeError as exc:
    _warn(
      "loudnorm_parse_failed",
      media=media_path.name,
      message=f"FFmpeg loudnorm emitted malformed JSON: {exc}",
    )
    return LoudnessMetrics()
  return LoudnessMetrics(
    input_i=_to_float(raw.get("input_i")),
    input_tp=_to_float(raw.get("input_tp")),
    input_lra=_to_float(raw.get("input_lra")),
    input_thresh=_to_float(raw.get("input_thresh")),
    target_offset=_to_float(raw.get("target_offset")),
  )


def _loudnorm_filter(target_lufs: float, measured: LoudnessMetrics) -> str:
  """Builds pass-2 linear loudnorm filter, or single-pass dynamic fallback."""
  base = (
    f"loudnorm=I={target_lufs:.1f}:LRA={LOUDNESS_RANGE_LU:.0f}:"
    f"TP={TRUE_PEAK_CEILING_DBTP:.1f}"
  )
  if not measured.is_complete():
    # Silence measures as -inf: fall back to single-pass dynamic mode.
    return base
  return (
    f"{base}:linear=true"
    f":measured_I={measured.input_i:.2f}"
    f":measured_LRA={measured.input_lra:.2f}"
    f":measured_TP={measured.input_tp:.2f}"
    f":measured_thresh={measured.input_thresh:.2f}"
    f":offset={measured.target_offset:.2f}"
  )


# ---------------------------------------------------------------------------
# Image normalization subcommand
# ---------------------------------------------------------------------------
def normalize_image_cmd(args: argparse.Namespace) -> int:
  """Normalizes an input image to exact 16:9 or 9:16 dimensions.

  Args:
    args: Parsed arguments for the ``normalize-image`` subcommand.

  Returns:
    0 on success.
  """
  check_tools()
  src = _resolve_storyboard_path(args.input, "input")
  if src is None or not src.is_file():
    raise _missing_input(f"input image not found: {args.input}")

  out = pathlib.Path(args.output)
  out.parent.mkdir(parents=True, exist_ok=True)
  width, height = RESOLUTION_DIMENSIONS[DEFAULT_RESOLUTION][args.aspect_ratio]
  bg_hex = sanitize_hex(args.bg_hex, DEFAULT_PALETTE["backgroundHex"])

  video_filter = (
    f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={bg_hex},setsar=1"
  )
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      "-i",
      str(src),
      "-vf",
      video_filter,
      "-frames:v",
      "1",
      str(out),
    ]
  )
  print(
    json.dumps(
      {"status": "ok", "output": str(out), "resolution": f"{width}x{height}"}
    )
  )
  return skill_common.EXIT_OK


# ---------------------------------------------------------------------------
# Audio mixing & two-pass loudness mastering
# ---------------------------------------------------------------------------
def _mix_audio_tracks(
  audio: AudioConfig,
  clip_audio_path: pathlib.Path | None,
  total_duration: float,
  premix_wav: pathlib.Path,
) -> bool:
  """Mixes available voiceover, music, and embedded clip audio into premix WAV.

  Args:
    audio: Validated audio configuration.
    clip_audio_path: Optional concatenated embedded clip audio WAV.
    total_duration: Target spot duration in seconds.
    premix_wav: Output path for the unmastered 32-bit float stereo premix.

  Returns:
    True when at least one audio source was mixed; False when silent.
  """
  has_vo = audio.voiceover_path is not None and audio.voiceover_path.is_file()
  has_music = audio.music_path is not None and audio.music_path.is_file()
  has_clip = clip_audio_path is not None and clip_audio_path.is_file()
  if not (has_vo or has_music or has_clip):
    return False

  stereo48 = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
  inputs: list[str] = []
  filter_nodes: list[str] = []
  mix_labels: list[str] = []
  use_sidechain = (
    has_music
    and (has_vo or has_clip)
    and audio.ducking_mode == "sidechain"
    and audio.music_duck_volume > 0.0
  )
  sidechain_on_vo = use_sidechain and has_vo
  sidechain_on_clip = use_sidechain and not has_vo and has_clip

  if has_vo and audio.voiceover_path is not None:
    idx = len(mix_labels)
    inputs.extend(["-i", str(audio.voiceover_path)])
    if sidechain_on_vo:
      filter_nodes.append(
        f"[{idx}:a]{stereo48},apad=whole_dur={total_duration:.3f},"
        f"atrim=0:{total_duration:.3f},asplit=2[vo][fg_sc]"
      )
    else:
      filter_nodes.append(
        f"[{idx}:a]{stereo48},apad=whole_dur={total_duration:.3f},"
        f"atrim=0:{total_duration:.3f}[vo]"
      )
    mix_labels.append("[vo]")

  if has_clip and clip_audio_path is not None:
    idx = len(mix_labels)
    inputs.extend(["-i", str(clip_audio_path)])
    apply_clip_vol = has_vo or has_music or audio.clip_audio_volume_explicit
    clip_vol_filter = (
      f",volume={audio.clip_audio_volume:.3f}" if apply_clip_vol else ""
    )
    if sidechain_on_clip:
      filter_nodes.append(
        f"[{idx}:a]{stereo48},apad=whole_dur={total_duration:.3f},"
        f"atrim=0:{total_duration:.3f}{clip_vol_filter},asplit=2[clip][fg_sc]"
      )
    else:
      filter_nodes.append(
        f"[{idx}:a]{stereo48},apad=whole_dur={total_duration:.3f},"
        f"atrim=0:{total_duration:.3f}{clip_vol_filter}[clip]"
      )
    mix_labels.append("[clip]")

  if has_music and audio.music_path is not None:
    idx = len(mix_labels)
    inputs.extend(["-stream_loop", "-1", "-i", str(audio.music_path)])
    if use_sidechain:
      filter_nodes.append(
        f"[{idx}:a]{stereo48},atrim=0:{total_duration:.3f}[bed_raw]"
      )
      filter_nodes.append(
        "[bed_raw][fg_sc]sidechaincompress="
        "threshold=0.02:ratio=6:attack=30:release=250:makeup=1[bed]"
      )
    else:
      duck_filter = (
        f",volume={audio.music_duck_volume:.3f}" if (has_vo or has_clip) else ""
      )
      filter_nodes.append(
        f"[{idx}:a]{stereo48},atrim=0:{total_duration:.3f}{duck_filter}[bed]"
      )
    mix_labels.append("[bed]")

  if len(mix_labels) == 1:
    filter_nodes[-1] = filter_nodes[-1].rsplit("[", 1)[0] + "[aout]"
  else:
    joined = "".join(mix_labels)
    filter_nodes.append(
      f"{joined}amix=inputs={len(mix_labels)}:duration=first:normalize=0[aout]"
    )

  _run_cmd(
    [
      "ffmpeg",
      "-y",
      *inputs,
      "-filter_complex",
      ";".join(filter_nodes),
      "-map",
      "[aout]",
      "-ar",
      "48000",
      "-ac",
      "2",
      "-c:a",
      "pcm_f32le",
      "-t",
      f"{total_duration:.3f}",
      str(premix_wav),
    ]
  )
  return True


def _normalize_and_fade(
  premix_wav: pathlib.Path,
  master_wav: pathlib.Path,
  audio: AudioConfig,
  total_duration: float,
) -> None:
  """Applies two-pass loudnorm and closing fade-out to ``premix_wav``."""
  fade_out = min(audio.fade_out_seconds, total_duration * 0.4)
  fade_start = max(0.0, total_duration - fade_out)
  measured = measure_loudness(premix_wav, audio.target_lufs)
  af_parts = [_loudnorm_filter(audio.target_lufs, measured)]
  if fade_out > 0.0:
    af_parts.append(f"afade=t=out:st={fade_start:.3f}:d={fade_out:.3f}")
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      "-i",
      str(premix_wav),
      "-af",
      ",".join(af_parts),
      "-ar",
      "48000",
      "-ac",
      "2",
      "-t",
      f"{total_duration:.3f}",
      str(master_wav),
    ]
  )


def build_audio_master(
  audio: AudioConfig,
  total_duration: float,
  scratch_dir: pathlib.Path,
  clip_audio_path: pathlib.Path | None = None,
) -> pathlib.Path:
  """Builds the two-pass loudness-normalized stereo 48 kHz WAV master.

  Args:
    audio: Validated audio mixing configuration.
    total_duration: Total spot length in seconds.
    scratch_dir: Temporary working directory for intermediate WAV files.
    clip_audio_path: Optional concatenated embedded clip audio track.

  Returns:
    Path to ``master_audio.wav``.
  """
  premix_wav = scratch_dir / "premix_audio.wav"
  master_wav = scratch_dir / "master_audio.wav"
  has_audio = _mix_audio_tracks(
    audio, clip_audio_path, total_duration, premix_wav
  )
  if not has_audio:
    _run_cmd(
      [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-t",
        f"{total_duration:.3f}",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(master_wav),
      ]
    )
    return master_wav
  _normalize_and_fade(premix_wav, master_wav, audio, total_duration)
  return master_wav


# ---------------------------------------------------------------------------
# Markdown production sheet
# ---------------------------------------------------------------------------
def _md_cell(text: object) -> str:
  """Escapes pipes and collapses whitespace for a Markdown table cell."""
  return " ".join(str(text if text is not None else "").split()).replace(
    "|", "\\|"
  )


def write_storyboard_markdown(
  storyboard: Mapping[str, Any], out_md: pathlib.Path
) -> None:
  """Generates an ASCII Markdown production summary alongside the MP4.

  Args:
    storyboard: Resolved storyboard dictionary.
    out_md: Destination ``storyboard.md`` path.
  """
  brand = storyboard.get("brandName") or "Brand"
  title = storyboard.get("campaignTitle") or f"{brand} Video Ad"
  aspect = storyboard.get("aspectRatio", "16:9")
  total_dur = float(storyboard.get("totalDurationSeconds", 30.0))
  palette = storyboard.get("brandPalette") or {}
  audio_spec = storyboard.get("audioSpec") or {}

  lines = [
    f"# {_md_cell(title)} - Storyboard & Production Sheet",
    "",
    f"- **Brand:** {_md_cell(brand)}",
    f"- **Primary Aspect Ratio:** `{aspect}`",
    f"- **Total Duration:** `{total_dur:.1f}s`",
    (
      "- **Brand Palette:** "
      f"Background `{palette.get('backgroundHex', '#0F172A')}`, "
      f"Primary `{palette.get('primaryAccentHex', '#38BDF8')}`, "
      f"Secondary `{palette.get('secondaryAccentHex', '#F59E0B')}`, "
      f"Text `{palette.get('textLightHex', '#F8FAFC')}`"
    ),
    "",
    "## Scene Breakdown (YouTube ABCD)",
    "",
    (
      "| Scene | Time Window | ABCD Stage | On-Screen Overlay | "
      "Voiceover / Narrative Beat |"
    ),
    "| :--- | :--- | :--- | :--- | :--- |",
  ]

  cursor = 0.0
  for idx, shot in enumerate(storyboard.get("shots") or []):
    dur = float(shot.get("durationSeconds") or DEFAULT_SHOT_SECONDS)
    window = f"{cursor:.1f}s - {cursor + dur:.1f}s"
    cursor += dur
    stage = _md_cell(shot.get("abcdStage") or "")
    overlay = shot.get("typoOverlay") or {}
    overlay_parts = [
      _md_cell(overlay.get("headline") or ""),
      _md_cell(overlay.get("subtext") or ""),
    ]
    overlay_txt = " - ".join(part for part in overlay_parts if part) or "None"
    vo_seg = (
      _md_cell(shot.get("voiceoverSegment") or "") or "Musical visual beat"
    )
    scene_no = shot.get("shotIndex", idx + 1)
    lines.append(
      f"| Scene {_md_cell(scene_no)} | `{window}` | **{stage}** | "
      f"{overlay_txt} | {vo_seg} |"
    )

  if audio_spec.get("voiceoverScript"):
    script_flat = " ".join(str(audio_spec["voiceoverScript"]).split())
    lines.extend(["", "## Full Voiceover Script", "", f"> {script_flat}"])

  if audio_spec.get("musicPrompt"):
    music_flat = " ".join(str(audio_spec["musicPrompt"]).split())
    lines.extend(["", "## Musical Direction", "", f"`{music_flat}`"])

  out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Storyboard loading and upfront validation
# ---------------------------------------------------------------------------
def load_storyboard(sb_path: pathlib.Path) -> Any:
  """Reads and parses ``storyboard.json``.

  Args:
    sb_path: Path to the storyboard JSON file.

  Returns:
    Parsed JSON value.

  Raises:
    AssemblyError: Exit 3 when missing; exit 5 when malformed or non-UTF-8.
  """
  if not sb_path.is_file():
    raise _missing_input(f"storyboard JSON not found: {sb_path}")
  try:
    return json.loads(sb_path.read_text(encoding="utf-8"))
  except UnicodeDecodeError as exc:
    raise _invalid_storyboard(f"storyboard is not UTF-8 text: {exc}") from exc
  except json.JSONDecodeError as exc:
    raise _invalid_storyboard(f"storyboard JSON is malformed: {exc}") from exc


def _text_or_empty(
  value: object, field: str, shot_index: int | None = None
) -> str:
  """Accepts a string or ``None`` (coerced to empty) and rejects other types."""
  try:
    return skill_common.validate_text_or_empty(value, field)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc), shot_index=shot_index) from exc


def _positive_number(
  value: object, field: str, default: float, shot_index: int | None = None
) -> float:
  """Accepts a finite positive number (``None`` -> ``default``)."""
  try:
    return skill_common.validate_positive_number(value, field, default)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc), shot_index=shot_index) from exc


def _validate_palette(raw: object) -> dict[str, str]:
  """Returns a complete ``#RRGGBB`` palette; invalid colours fail exit 5."""
  try:
    return skill_common.validate_palette(raw)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc


def _validate_endcard(raw: object) -> EndcardConfig:
  """Validates ``endcardSpec`` into an ``EndcardConfig`` dataclass."""
  try:
    fields = skill_common.validate_endcard_fields(raw)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc
  return EndcardConfig(
    enabled=bool(fields["enabled"]),
    duration_sec=float(fields["duration_sec"]),
    headline=str(fields["headline"]),
    subheadline=str(fields["subheadline"]),
    cta_text=str(fields["cta_text"]),
    cta_url=str(fields["cta_url"]),
  )


def _validate_audio_spec(
  raw: object, base_dir: pathlib.Path | None = None
) -> AudioConfig:
  """Validates ``audioSpec`` file paths, ``duckingMode``, and numeric ranges."""
  try:
    params = skill_common.validate_audio_parameters(raw)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc
  audio_dict = raw if isinstance(raw, dict) else {}

  resolved_files: dict[str, pathlib.Path | None] = {}
  for key in ("voiceoverFile", "musicFile"):
    value = audio_dict.get(key)
    if value is None or value == "":
      resolved_files[key] = None
      continue
    if not isinstance(value, str):
      raise _invalid_storyboard(
        f"audioSpec.{key} must be a path or file:// URI string"
      )
    audio_path = _resolve_storyboard_path(
      value, f"audioSpec.{key}", base_dir=base_dir
    )
    if audio_path is None or not audio_path.is_file():
      raise _missing_input(f"audioSpec.{key} not found: {value}")
    resolved_files[key] = audio_path

  return AudioConfig(
    voiceover_path=resolved_files["voiceoverFile"],
    music_path=resolved_files["musicFile"],
    music_duck_volume=float(params["music_duck_volume"]),
    clip_audio_volume=float(params["clip_audio_volume"]),
    target_lufs=float(params["target_lufs"]),
    fade_out_seconds=float(params["fade_out_seconds"]),
    ducking_mode=str(params["ducking_mode"]),
    clip_audio_volume_explicit=bool(params["clip_audio_volume_explicit"]),
  )


def _validate_shots(
  raw_shots: object, base_dir: pathlib.Path | None = None
) -> tuple[tuple[ShotPlan, ...], float]:
  """Validates every shot entry and returns ``(shots, total_duration)``."""
  if not isinstance(raw_shots, list):
    raise _invalid_storyboard(
      f"shots must be an array of {skill_common.MIN_SHOTS} to "
      f"{skill_common.MAX_SHOTS} shot objects"
    )
  if not skill_common.MIN_SHOTS <= len(raw_shots) <= skill_common.MAX_SHOTS:
    raise _invalid_storyboard(
      f"shots must contain between {skill_common.MIN_SHOTS} and "
      f"{skill_common.MAX_SHOTS} entries (got {len(raw_shots)})"
    )

  plan_shots: list[ShotPlan] = []
  total_duration = 0.0
  for idx, shot in enumerate(raw_shots):
    if not isinstance(shot, dict):
      raise _invalid_storyboard(
        f"shots[{idx}] must be an object", shot_index=idx + 1
      )
    raw_index = shot.get("shotIndex", idx + 1)
    shot_index = (
      raw_index
      if isinstance(raw_index, int) and not isinstance(raw_index, bool)
      else idx + 1
    )
    duration = _positive_number(
      shot.get("durationSeconds"),
      "durationSeconds",
      DEFAULT_SHOT_SECONDS,
      shot_index,
    )
    clip_raw = shot.get("clipFile")
    if clip_raw is not None and not isinstance(clip_raw, str):
      raise _invalid_storyboard(
        "clipFile must be a path or file:// URI string", shot_index=shot_index
      )
    clip_path = _resolve_storyboard_path(
      clip_raw, "clipFile", shot_index=shot_index, base_dir=base_dir
    )
    if clip_path is None or not clip_path.is_file():
      raise _missing_input(
        f"clip not found for shotIndex={shot_index}: "
        f"{clip_raw or '(clipFile not set)'}",
        shot_index=shot_index,
      )
    typo = shot.get("typoOverlay")
    if typo is None:
      typo = {}
    if not isinstance(typo, dict):
      raise _invalid_storyboard(
        "typoOverlay must be an object or null", shot_index=shot_index
      )
    plan_shots.append(
      ShotPlan(
        shot_index=shot_index,
        duration=duration,
        clip=clip_path,
        headline=_text_or_empty(
          typo.get("headline"), "typoOverlay.headline", shot_index
        ),
        subtext=_text_or_empty(
          typo.get("subtext"), "typoOverlay.subtext", shot_index
        ),
      )
    )
    total_duration += duration
  return tuple(plan_shots), total_duration


def _resolve_dimensions(
  aspect_ratio: object, resolution_value: object
) -> tuple[str, str, int, int]:
  """Validates aspect ratio and output resolution into pixel dimensions."""
  if aspect_ratio == "1:1":
    raise _invalid_storyboard(
      "aspectRatio 1:1 is not a render target; "
      "allowed values are 16:9 and 9:16",
      hint=skill_common.SQUARE_CROP_HINT,
    )
  if aspect_ratio not in skill_common.SUPPORTED_ASPECT_RATIOS:
    raise _invalid_storyboard(
      f"unsupported aspectRatio {aspect_ratio!r}; "
      "allowed values are 16:9 and 9:16"
    )
  try:
    resolution = skill_common.validate_output_resolution(resolution_value)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc
  width, height = RESOLUTION_DIMENSIONS[resolution][str(aspect_ratio)]
  return str(aspect_ratio), resolution, width, height


def validate_storyboard(
  storyboard: object,
  resolution_override: str | None = None,
  base_dir: pathlib.Path | None = None,
) -> RenderPlan:
  """Validates a storyboard JSON object before any encoding begins.

  Args:
    storyboard: Parsed JSON object from ``storyboard.json``.
    resolution_override: Optional CLI ``--resolution`` override.
    base_dir: Optional directory used to resolve relative media paths.

  Returns:
    Validated ``RenderPlan`` dataclass.

  Raises:
    AssemblyError: Exit 5 on schema/validation errors or exit 3 on missing
      referenced media files.
  """
  if not isinstance(storyboard, dict):
    raise _invalid_storyboard("storyboard must be a JSON object")

  raw_resolution = (
    resolution_override
    if resolution_override is not None
    else storyboard.get("outputResolution")
  )
  aspect_ratio, resolution, width, height = _resolve_dimensions(
    storyboard.get("aspectRatio", "16:9"),
    raw_resolution,
  )
  palette = _validate_palette(storyboard.get("brandPalette"))
  brand_name = _text_or_empty(storyboard.get("brandName"), "brandName")
  endcard = _validate_endcard(storyboard.get("endcardSpec"))
  audio = _validate_audio_spec(storyboard.get("audioSpec"), base_dir=base_dir)
  shots, total_duration = _validate_shots(
    storyboard.get("shots"), base_dir=base_dir
  )

  return RenderPlan(
    aspect_ratio=aspect_ratio,
    resolution=resolution,
    width=width,
    height=height,
    palette=palette,
    brand_name=brand_name,
    endcard=endcard,
    audio=audio,
    export_square=bool(storyboard.get("exportSquareCrop")),
    shots=shots,
    total_duration=total_duration,
  )


# ---------------------------------------------------------------------------
# Clip probing, normalization, muxing, and verification
# ---------------------------------------------------------------------------
def probe_clips(plan: RenderPlan) -> None:
  """Probes every clip and warns on stderr if any clip is shorter than its slot.

  Args:
    plan: Validated ``RenderPlan``.
  """
  for shot in plan.shots:
    clip_seconds = _probe_duration(shot.clip)
    if clip_seconds is None:
      _warn(
        "clip_duration_unknown",
        shotIndex=shot.shot_index,
        clip=str(shot.clip),
      )
      continue
    if clip_seconds < shot.duration - SHORT_CLIP_TOLERANCE_SECONDS:
      _warn(
        "short_clip",
        shotIndex=shot.shot_index,
        clip_seconds=round(clip_seconds, 3),
        slot_seconds=round(shot.duration, 3),
      )


def render_shot(
  shot: ShotPlan,
  idx: int,
  plan: RenderPlan,
  scratch: pathlib.Path,
  overlays_enabled: bool,
) -> tuple[pathlib.Path, int]:
  """Normalizes one clip (24 fps, geometry, padding) and composites overlays.

  Args:
    shot: Validated shot specification.
    idx: Zero-based position in ``plan.shots``.
    plan: Full render plan.
    scratch: Temporary scratch directory.
    overlays_enabled: Whether Pillow overlays should be rendered.

  Returns:
    Tuple of ``(normalized_clip_path, overlay_count)``.
  """
  width, height, palette = plan.width, plan.height, plan.palette
  is_last = idx == len(plan.shots) - 1
  shot_dur = shot.duration
  norm_clip = scratch / f"norm_shot_{idx + 1:02d}.mp4"
  inputs = ["-i", str(shot.clip)]
  # tpad clones the last frame for a full slot length so that any clip shorter
  # than the slot still yields exactly shot_dur seconds after trim.
  bg_hex = palette["backgroundHex"]
  base_vf = (
    f"[0:v]fps=24,"
    f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={bg_hex},"
    f"setsar=1,tpad=stop_mode=clone:stop_duration={shot_dur:.3f},"
    f"trim=duration={shot_dur:.3f},setpts=PTS-STARTPTS,format=rgba[v0]"
  )
  filter_parts = [base_vf]
  current_label = "[v0]"
  input_idx = 1
  overlays = 0

  if overlays_enabled:
    lt_png = scratch / f"lt_{idx + 1:02d}.png"
    if render_lower_third_png(
      lt_png, width, height, shot.headline, shot.subtext, palette
    ):
      inputs.extend(["-loop", "1", "-t", f"{shot_dur:.3f}", "-i", str(lt_png)])
      lt_end = shot_dur - 0.35 if not is_last else max(1.2, shot_dur - 3.2)
      fade_out_st = max(0.5, lt_end - 0.35)
      next_label = f"[v{input_idx}]"
      filter_parts.append(
        f"[{input_idx}:v]format=rgba,"
        f"fade=t=in:st=0.35:d=0.35:alpha=1,"
        f"fade=t=out:st={fade_out_st:.3f}:d=0.35:alpha=1[ov{input_idx}];"
        f"{current_label}[ov{input_idx}]overlay=0:0:format=auto{next_label}"
      )
      current_label = next_label
      input_idx += 1
      overlays += 1

    if is_last:
      ec_png = scratch / "endcard.png"
      if render_endcard_png(
        ec_png, width, height, plan.brand_name, plan.endcard, palette
      ):
        ec_dur = min(plan.endcard.duration_sec, shot_dur - 0.5)
        ec_start = max(0.4, shot_dur - ec_dur)
        inputs.extend(
          ["-loop", "1", "-t", f"{shot_dur:.3f}", "-i", str(ec_png)]
        )
        next_label = f"[v{input_idx}]"
        filter_parts.append(
          f"[{input_idx}:v]format=rgba,"
          f"fade=t=in:st={ec_start:.3f}:d=0.45:alpha=1[ov{input_idx}];"
          f"{current_label}[ov{input_idx}]overlay=0:0:format=auto{next_label}"
        )
        current_label = next_label
        input_idx += 1
        overlays += 1

  filter_parts.append(f"{current_label}format=yuv420p[vout]")
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      *inputs,
      "-filter_complex",
      ";".join(filter_parts),
      "-map",
      "[vout]",
      "-an",
      "-c:v",
      "libx264",
      "-preset",
      "fast",
      "-crf",
      "20",
      "-pix_fmt",
      "yuv420p",
      "-t",
      f"{shot_dur:.3f}",
      str(norm_clip),
    ]
  )
  return norm_clip, overlays


def build_embedded_audio(
  plan: RenderPlan, scratch: pathlib.Path
) -> pathlib.Path | None:
  """Concatenates embedded clip audio across all shots when any clip has audio.

  Shots without an audio stream receive matching silence so timing stays locked
  to the video timeline.

  Args:
    plan: Validated ``RenderPlan``.
    scratch: Temporary scratch directory.

  Returns:
    Path to ``clip_audio.wav``, or ``None`` when no clip has an audio stream.
  """
  stream_flags = [_has_audio_stream(shot.clip) for shot in plan.shots]
  if not any(stream_flags):
    return None

  concat_audio = scratch / "clip_audio.wav"
  clip_inputs: list[str] = []
  filter_nodes: list[str] = []
  for idx, (shot, has_audio) in enumerate(
    zip(plan.shots, stream_flags, strict=True)
  ):
    clip_inputs.extend(["-i", str(shot.clip)])
    if has_audio:
      filter_nodes.append(
        f"[{idx}:a]aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"apad=whole_dur={shot.duration:.3f},"
        f"atrim=0:{shot.duration:.3f}[a{idx}]"
      )
    else:
      filter_nodes.append(
        "anullsrc=channel_layout=stereo:sample_rate=48000,"
        f"atrim=0:{shot.duration:.3f}[a{idx}]"
      )
  concat_inputs = "".join(f"[a{idx}]" for idx in range(len(plan.shots)))
  filter_nodes.append(
    f"{concat_inputs}concat=n={len(plan.shots)}:v=0:a=1[acat]"
  )
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      *clip_inputs,
      "-filter_complex",
      ";".join(filter_nodes),
      "-map",
      "[acat]",
      "-ar",
      "48000",
      "-ac",
      "2",
      str(concat_audio),
    ]
  )
  measured = measure_loudness(concat_audio, plan.audio.target_lufs)
  if measured.input_i is None or measured.input_i <= SILENCE_THRESHOLD_LUFS:
    return None
  return concat_audio


def _mux_final(
  concat_txt: pathlib.Path,
  master_wav: pathlib.Path,
  total_duration: float,
  final_mp4: pathlib.Path,
) -> None:
  """Concatenates normalized clips and muxes the audio master."""
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      "-f",
      "concat",
      "-safe",
      "0",
      "-i",
      str(concat_txt),
      "-i",
      str(master_wav),
      "-map",
      "0:v:0",
      "-map",
      "1:a:0",
      "-c:v",
      "libx264",
      "-profile:v",
      "high",
      "-level:v",
      "4.1",
      "-pix_fmt",
      "yuv420p",
      "-preset",
      "medium",
      "-crf",
      "23",
      "-c:a",
      "aac",
      "-b:a",
      "192k",
      "-ar",
      "48000",
      "-t",
      f"{total_duration:.3f}",
      "-movflags",
      "+faststart",
      str(final_mp4),
    ]
  )


def _crop_square(
  final_mp4: pathlib.Path, square_mp4: pathlib.Path, size: int
) -> None:
  """Center-crops a 9:16 render to a ``size x size`` square deliverable."""
  _run_cmd(
    [
      "ffmpeg",
      "-y",
      "-i",
      str(final_mp4),
      "-vf",
      f"crop={size}:{size}:0:(ih-{size})/2,setsar=1",
      "-c:v",
      "libx264",
      "-profile:v",
      "high",
      "-pix_fmt",
      "yuv420p",
      "-crf",
      "23",
      "-c:a",
      "copy",
      "-movflags",
      "+faststart",
      str(square_mp4),
    ]
  )


def verify_render(
  video_path: pathlib.Path, expected_duration: float
) -> OutputMetrics:
  """Verifies that the video stream duration matches ``expected_duration``.

  Args:
    video_path: Path to the rendered MP4 file.
    expected_duration: Expected storyboard duration in seconds.

  Returns:
    Measured ``OutputMetrics``.

  Raises:
    AssemblyError: Exit 6 (``verification_failed``) if stream duration drifts
      beyond ``DURATION_TOLERANCE_SECONDS``.
  """
  metrics = probe_output(video_path)
  if metrics.video_duration is None:
    raise _verification_failed(
      f"{video_path.name}: no video stream duration reported by ffprobe"
    )
  if abs(metrics.video_duration - expected_duration) > (
    DURATION_TOLERANCE_SECONDS
  ):
    raise _verification_failed(
      f"{video_path.name}: video stream is {metrics.video_duration:.3f} s "
      f"but the storyboard expects {expected_duration:.3f} s "
      f"(tolerance {DURATION_TOLERANCE_SECONDS:.2f} s)"
    )
  return metrics


def _resolve_mirror_dir(flag_value: str | None) -> pathlib.Path | None:
  """Resolves ``--mirror-dir`` over ``SCENE_MACHINE_MIRROR_DIR``."""
  raw = (flag_value or os.environ.get("SCENE_MACHINE_MIRROR_DIR") or "").strip()
  return pathlib.Path(raw) if raw else None


def _mirror_deliverables(
  deliverables: list[pathlib.Path],
  mirror_dir: pathlib.Path | None,
  out_dir: pathlib.Path,
) -> list[str]:
  """Copies deliverables to ``mirror_dir`` when opt-in mirroring is enabled."""
  if mirror_dir is None:
    return []
  mirrored: list[str] = []
  try:
    mirror_dir.mkdir(parents=True, exist_ok=True)
    if mirror_dir.resolve() == out_dir.resolve():
      return []
    for item in deliverables:
      target = mirror_dir / item.name
      shutil.copy2(item, target)
      mirrored.append(str(target))
  except OSError as exc:
    _warn(
      "mirror_failed",
      mirror_dir=str(mirror_dir),
      message=skill_common.one_line(exc),
    )
  return mirrored


def render_storyboard(options: RenderOptions) -> int:
  """Executes validation, clip normalization, overlays, audio mix, and muxing.

  Args:
    options: Typed CLI render options.

  Returns:
    0 on success.
  """
  check_tools()
  if not HAS_PILLOW and not (options.allow_no_overlays or options.no_overlays):
    raise _dependency_missing(
      "Pillow is required for lower-thirds and the endcard", hint=PILLOW_HINT
    )
  overlays_enabled = HAS_PILLOW and not options.no_overlays

  storyboard = load_storyboard(options.storyboard_path)
  storyboard_dir = options.storyboard_path.expanduser().resolve().parent
  plan = validate_storyboard(
    storyboard,
    resolution_override=options.resolution,
    base_dir=storyboard_dir,
  )
  probe_clips(plan)

  storyboard["brandPalette"] = plan.palette
  storyboard["totalDurationSeconds"] = round(plan.total_duration, 3)

  options.output_dir.mkdir(parents=True, exist_ok=True)

  with tempfile.TemporaryDirectory(prefix="scene_machine_") as tmp_str:
    scratch = pathlib.Path(tmp_str)
    normalized_clips: list[pathlib.Path] = []
    overlay_count = 0
    for idx, shot in enumerate(plan.shots):
      norm_clip, overlays = render_shot(
        shot, idx, plan, scratch, overlays_enabled
      )
      normalized_clips.append(norm_clip)
      overlay_count += overlays

    concat_txt = scratch / "concat_list.txt"
    concat_txt.write_text(
      "\n".join(f"file '{clip.name}'" for clip in normalized_clips) + "\n",
      encoding="utf-8",
    )

    clip_audio = build_embedded_audio(plan, scratch)
    master_wav = build_audio_master(
      plan.audio,
      plan.total_duration,
      scratch,
      clip_audio_path=clip_audio,
    )

    suffix = "16x9" if plan.aspect_ratio == "16:9" else "9x16"
    final_mp4 = options.output_dir / f"final_video_{suffix}.mp4"
    _mux_final(concat_txt, master_wav, plan.total_duration, final_mp4)
    deliverables = [final_mp4]

    if plan.export_square and plan.aspect_ratio == "9:16":
      square_mp4 = options.output_dir / "final_video_1x1.mp4"
      _crop_square(final_mp4, square_mp4, size=plan.width)
      deliverables.append(square_mp4)

    out_sb_json = options.output_dir / "storyboard.json"
    out_sb_md = options.output_dir / "storyboard.md"
    out_sb_json.write_text(
      json.dumps(storyboard, indent=2) + "\n", encoding="utf-8"
    )
    write_storyboard_markdown(storyboard, out_sb_md)
    deliverables.extend([out_sb_json, out_sb_md])

  primary = verify_render(final_mp4, plan.total_duration)
  for extra_video in deliverables[1:]:
    if extra_video.suffix == ".mp4":
      verify_render(extra_video, plan.total_duration)

  loudness = (
    measure_loudness(final_mp4, plan.audio.target_lufs)
    if _has_audio_stream(final_mp4)
    else LoudnessMetrics()
  )
  mirrored = _mirror_deliverables(
    deliverables, options.mirror_dir, options.output_dir
  )

  video_duration = primary.video_duration or 0.0
  summary = {
    "status": "ok",
    "primary_video": str(final_mp4),
    "expected_duration_seconds": round(plan.total_duration, 3),
    "video_stream_duration_seconds": round(video_duration, 3),
    "audio_stream_duration_seconds": (
      round(primary.audio_duration, 3)
      if primary.audio_duration is not None
      else None
    ),
    "video_frames": primary.video_frames,
    "resolution": f"{plan.width}x{plan.height}",
    "integrated_lufs": loudness.input_i,
    "true_peak_dbtp": loudness.input_tp,
    "overlays_rendered": overlay_count > 0,
    "output_files": [str(item) for item in deliverables],
    "mirrored_to": mirrored,
    "storyboard_json": str(out_sb_json),
    "storyboard_md": str(out_sb_md),
  }
  print(json.dumps(summary), flush=True)
  return skill_common.EXIT_OK


def render_storyboard_cmd(args: argparse.Namespace) -> int:
  """Adapts parsed CLI args into ``RenderOptions`` and renders the storyboard.

  Args:
    args: Parsed arguments for the ``render`` subcommand.

  Returns:
    0 on success.
  """
  options = RenderOptions(
    storyboard_path=pathlib.Path(args.storyboard),
    output_dir=pathlib.Path(args.output_dir),
    allow_no_overlays=bool(args.allow_no_overlays),
    no_overlays=bool(args.no_overlays),
    mirror_dir=_resolve_mirror_dir(args.mirror_dir),
    resolution=args.resolution,
  )
  return render_storyboard(options)


def build_parser() -> argparse.ArgumentParser:
  """Constructs the command-line parser for ``assemble_ad_video.py``.

  Returns:
    Configured ``argparse.ArgumentParser``.
  """
  parser = argparse.ArgumentParser(
    description="Scene Machine FFmpeg assembly and normalization CLI.",
    epilog=(
      "Exit codes: 0 ok, 2 usage, 3 missing input, 4 dependency missing or "
      "ffmpeg failed, 5 invalid storyboard, 6 output verification failed, "
      "130 interrupted. Errors and warnings are one-line JSON objects on "
      "stderr; SCENE_MACHINE_DEBUG=1 adds tracebacks."
    ),
  )
  subparsers = parser.add_subparsers(dest="command", required=True)

  norm_parser = subparsers.add_parser(
    "normalize-image",
    help=(
      "Letterbox/pillarbox an input image to 1280x720 (16:9) or 720x1280 "
      "(9:16)."
    ),
  )
  norm_parser.add_argument(
    "--input", required=True, help="Source image path or file:// URI."
  )
  norm_parser.add_argument(
    "--output", required=True, help="Target normalized PNG/JPG path."
  )
  norm_parser.add_argument(
    "--aspect-ratio",
    choices=list(skill_common.SUPPORTED_ASPECT_RATIOS),
    default="16:9",
    help="Target aspect ratio.",
  )
  norm_parser.add_argument(
    "--bg-hex",
    type=hex_color_arg,
    default=DEFAULT_PALETTE["backgroundHex"],
    help="Padding background color in #RRGGBB format.",
  )
  norm_parser.set_defaults(func=normalize_image_cmd)

  render_parser = subparsers.add_parser(
    "render",
    help="Render final commercial MP4 video from storyboard.json.",
  )
  render_parser.add_argument(
    "--storyboard", required=True, help="Path to storyboard.json."
  )
  render_parser.add_argument(
    "--output-dir",
    default=skill_common.default_output_dir(),
    help=(
      "Output directory for the final MP4 and storyboard deliverables "
      "(default: ${SCENE_MACHINE_WORKDIR:-./.scene_machine}/output)."
    ),
  )
  render_parser.add_argument(
    "--resolution",
    choices=sorted(RESOLUTION_DIMENSIONS),
    default=None,
    help=(
      "Target output resolution (720p or 1080p; defaults to storyboard "
      "outputResolution or 720p)."
    ),
  )
  render_parser.add_argument(
    "--allow-no-overlays",
    action="store_true",
    help=(
      "Render even when Pillow is not installed (no lower-thirds, no "
      "endcard). Without this flag a missing Pillow is an error (exit 4)."
    ),
  )
  render_parser.add_argument(
    "--no-overlays",
    action="store_true",
    help=(
      "Skip lower-thirds and the endcard even when Pillow is available "
      "(implies --allow-no-overlays)."
    ),
  )
  render_parser.add_argument(
    "--mirror-dir",
    default=None,
    help=(
      "Optional folder that receives a copy of every deliverable "
      "(also read from SCENE_MACHINE_MIRROR_DIR)."
    ),
  )
  render_parser.set_defaults(func=render_storyboard_cmd)
  return parser


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint with structured JSON error reporting.

  Args:
    argv: Optional argument sequence; defaults to ``sys.argv[1:]``.

  Returns:
    Process exit status code.
  """
  parser = build_parser()
  args = parser.parse_args(list(argv) if argv is not None else None)
  debug = os.environ.get("SCENE_MACHINE_DEBUG") == "1"
  try:
    return int(args.func(args))
  except AssemblyError as err:
    if debug:
      traceback.print_exc()
      if err.details:
        print(err.details, file=sys.stderr)
    _emit_stderr_json(err.to_payload())
    return err.exit_code
  except KeyboardInterrupt:
    _emit_stderr_json(
      {"error": "interrupted", "message": "interrupted by user"}
    )
    return skill_common.EXIT_INTERRUPTED
  except Exception as err:  # pylint: disable=broad-exception-caught
    # Unexpected bug: still emit one JSON line, never a bare traceback.
    if debug:
      traceback.print_exc()
    _emit_stderr_json(
      {
        "error": "internal_error",
        "message": skill_common.one_line(f"{type(err).__name__}: {err}"),
      }
    )
    return skill_common.EXIT_INTERNAL


if __name__ == "__main__":
  sys.exit(main())
