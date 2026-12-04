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
"""Shared SDK-free constants and helpers for the scene-machine skill scripts.

Standard library only. Never imports Pillow, google-genai, or google-auth so
that every script can import it safely during ``--help``, ``--dry-run``, and
environment probing.
"""

from __future__ import annotations

import importlib.util
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import types
import unicodedata
import urllib.parse
import urllib.request
from typing import Any

# ---------------------------------------------------------------------------
# Process exit codes shared across generator and assembler scripts
# ---------------------------------------------------------------------------
EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_MISSING_INPUT = 3
EXIT_DEPENDENCY = 4
EXIT_INVALID_STORYBOARD = 5
EXIT_VERIFICATION = 6
EXIT_PARTIAL = 7
EXIT_INTERRUPTED = 130

# ---------------------------------------------------------------------------
# Storyboard contract constants
# ---------------------------------------------------------------------------
MIN_SHOTS = 2
MAX_SHOTS = 6
ALLOWED_DURATIONS = (4, 6, 8)
SUPPORTED_ASPECT_RATIOS = ("16:9", "9:16")
SQUARE_CROP_HINT = (
  "1:1 is produced as a crop of the 9:16 render: "
  "set aspectRatio 9:16 and exportSquareCrop true"
)
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
HEX_COLOR_RE = re.compile(r"^#([0-9A-Fa-f]{6})$")

DEFAULT_RESOLUTION = "720p"
RESOLUTION_DIMENSIONS = types.MappingProxyType(
  {
    "720p": types.MappingProxyType({"16:9": (1280, 720), "9:16": (720, 1280)}),
    "1080p": types.MappingProxyType(
      {"16:9": (1920, 1080), "9:16": (1080, 1920)}
    ),
  }
)
DEFAULT_PALETTE = types.MappingProxyType(
  {
    "backgroundHex": "#0F172A",
    "primaryAccentHex": "#38BDF8",
    "secondaryAccentHex": "#F59E0B",
    "textLightHex": "#F8FAFC",
  }
)

DEFAULT_TARGET_LUFS = -14.0
DEFAULT_MUSIC_DUCK_VOLUME = 0.28
DEFAULT_CLIP_AUDIO_VOLUME = 0.35
DEFAULT_FADE_OUT_SECONDS = 1.5
DEFAULT_DUCKING_MODE = "constant"
SUPPORTED_DUCKING_MODES = frozenset({"constant", "sidechain"})

MIN_TARGET_LUFS = -70.0
MAX_TARGET_LUFS = -5.0
MIN_VOLUME = 0.0
MAX_VOLUME = 1.0
MIN_FADE_OUT_SECONDS = 0.0
MAX_FADE_OUT_SECONDS = 30.0

# Spoken commercial pacing: 50-65 words for a 30 s spot (~1.67-2.17 words/s).
VOICEOVER_MIN_WPS = 50.0 / 30.0
VOICEOVER_MAX_WPS = 65.0 / 30.0

SUBPROCESS_TIMEOUT_SECONDS = 5.0
DEFAULT_WORKDIR_REL = "./.scene_machine"

# Candidate TrueType fonts checked by env_probe.py and assemble_ad_video.py.
FONT_BOLD_CANDIDATES = (
  "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
  "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
  "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
  "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
  "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
  "/Library/Fonts/Arial Bold.ttf",
  "/System/Library/Fonts/Helvetica.ttc",
  "C:/Windows/Fonts/arialbd.ttf",
)
FONT_REGULAR_CANDIDATES = (
  "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
  "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
  "/usr/share/fonts/TTF/DejaVuSans.ttf",
  "/System/Library/Fonts/Supplemental/Arial.ttf",
  "/Library/Fonts/Arial.ttf",
  "/System/Library/Fonts/Helvetica.ttc",
  "C:/Windows/Fonts/arial.ttf",
)

_NON_LOCAL_SCHEMES = frozenset(
  {"http", "https", "gs", "gcs", "s3", "ftp", "ftps", "data"}
)


def one_line(text: object, limit: int = 600) -> str:
  """Collapses whitespace into a single line and truncates to ``limit`` chars.

  Args:
    text: Any value to stringify and flatten.
    limit: Maximum output length in characters. Non-positive values return "".

  Returns:
    A single-line string of length at most ``limit``.
  """
  flat = " ".join(str(text).split())
  if limit <= 0:
    return ""
  if len(flat) <= limit:
    return flat
  if limit > 3:
    return flat[: limit - 3] + "..."
  return flat[:limit]


def voiceover_word_bounds(total_seconds: float) -> tuple[int, int]:
  """Computes recommended (min_words, max_words) for a given spot duration.

  Scales linearly from the 30 s reference window (50-65 words, roughly
  1.7-2.2 words per second) so shorter (e.g. 18 s -> 30-39 words) and longer
  spots stay naturally paced.

  Args:
    total_seconds: Total storyboard duration in seconds.

  Returns:
    Inclusive ``(min_words, max_words)`` tuple.
  """
  seconds = max(1.0, float(total_seconds))
  min_words = max(1, round(seconds * VOICEOVER_MIN_WPS))
  max_words = max(min_words, round(seconds * VOICEOVER_MAX_WPS))
  return min_words, max_words


def normalize_duration(value: object) -> int | None:
  """Normalises a Veo clip duration (4, 6, or 8 seconds) to ``int``.

  Args:
    value: Raw duration value from storyboard JSON.

  Returns:
    ``4``, ``6``, or ``8`` when valid; ``None`` otherwise (including booleans).
  """
  if isinstance(value, bool):
    return None
  if isinstance(value, int):
    return value if value in ALLOWED_DURATIONS else None
  if isinstance(value, float) and value.is_integer():
    as_int = int(value)
    return as_int if as_int in ALLOWED_DURATIONS else None
  return None


def validate_text_or_empty(value: object, field: str) -> str:
  """Accepts a string or ``None`` (coerced to ``""``) and rejects other types.

  Args:
    value: Raw JSON field value.
    field: Field name for error messages.

  Returns:
    The string value, or ``""`` when ``value`` is ``None``.

  Raises:
    ValueError: If ``value`` is neither ``str`` nor ``None``.
  """
  if value is None:
    return ""
  if isinstance(value, str):
    return value
  raise ValueError(f"{field} must be a string or null")


def validate_positive_number(
  value: object, field: str, default: float
) -> float:
  """Accepts a finite positive number (``None`` falls back to ``default``).

  Args:
    value: Raw JSON field value.
    field: Field name for error messages.
    default: Value used when ``value`` is ``None``.

  Returns:
    Validated positive float.

  Raises:
    ValueError: If ``value`` is non-numeric, boolean, non-finite, or <= 0.
  """
  if value is None:
    return default
  if (
    isinstance(value, bool)
    or not isinstance(value, (int, float))
    or math.isnan(float(value))
    or math.isinf(float(value))
    or float(value) <= 0
  ):
    raise ValueError(f"{field} must be a finite number greater than 0")
  return float(value)


def validate_bounded_number(
  value: object,
  field: str,
  minimum: float,
  maximum: float,
  default: float,
) -> float:
  """Accepts a finite number within ``[minimum, maximum]``.

  Args:
    value: Raw JSON field value.
    field: Field name for error messages.
    minimum: Inclusive lower bound.
    maximum: Inclusive upper bound.
    default: Value used when ``value`` is ``None``.

  Returns:
    Validated float inside ``[minimum, maximum]``.

  Raises:
    ValueError: If ``value`` is non-numeric, boolean, non-finite, or out of
      bounds.
  """
  if value is None:
    return default
  if (
    isinstance(value, bool)
    or not isinstance(value, (int, float))
    or math.isnan(float(value))
    or math.isinf(float(value))
  ):
    raise ValueError(f"{field} must be a finite number")
  numeric = float(value)
  if not minimum <= numeric <= maximum:
    raise ValueError(
      f"{field} must be between {minimum:g} and {maximum:g} (got {numeric:g})"
    )
  return numeric


def validate_output_resolution(raw: object) -> str:
  """Validates ``outputResolution`` without coercing falsy non-``None`` values.

  Args:
    raw: Raw ``outputResolution`` value (or ``None`` for default ``720p``).

  Returns:
    Validated resolution label (``"720p"`` or ``"1080p"``).

  Raises:
    ValueError: If ``raw`` is not ``None`` and not a supported resolution label.
  """
  if raw is None:
    return DEFAULT_RESOLUTION
  allowed = ", ".join(sorted(RESOLUTION_DIMENSIONS))
  if not isinstance(raw, str):
    raise ValueError(
      f"unsupported outputResolution {raw!r}; allowed values: {allowed}"
    )
  cleaned = raw.strip()
  if cleaned not in RESOLUTION_DIMENSIONS:
    raise ValueError(
      f"unsupported outputResolution {raw!r}; allowed values: {allowed}"
    )
  return cleaned


def validate_palette(raw: object) -> dict[str, str]:
  """Returns a complete ``#RRGGBB`` palette; invalid colours raise ValueError.

  Args:
    raw: Raw ``brandPalette`` object, or ``None`` for defaults.

  Returns:
    Dictionary containing all four required ``#RRGGBB`` palette entries.

  Raises:
    ValueError: If ``raw`` is not a mapping or contains invalid hex values.
  """
  if raw is None:
    raw = {}
  if not isinstance(raw, dict):
    raise ValueError("brandPalette must be an object")
  palette: dict[str, str] = {}
  for key, default in DEFAULT_PALETTE.items():
    value = raw.get(key)
    if value is None or value == "":
      palette[key] = default
      continue
    if not isinstance(value, str) or not HEX_COLOR_RE.match(value.strip()):
      raise ValueError(
        f"brandPalette.{key} must be a #RRGGBB colour (got {value!r})"
      )
    palette[key] = value.strip()
  return palette


def validate_endcard_fields(raw: object) -> dict[str, Any]:
  """Validates ``endcardSpec`` fields into a normalized dictionary.

  Args:
    raw: Raw ``endcardSpec`` mapping or ``None``.

  Returns:
    Validated dictionary with ``enabled``, ``duration_sec``, ``headline``,
    ``subheadline``, ``cta_text``, and ``cta_url``.

  Raises:
    ValueError: If ``raw`` is not a mapping or any field has an invalid type.
  """
  if raw is None:
    raw = {"enabled": True}
  if not isinstance(raw, dict):
    raise ValueError("endcardSpec must be an object")
  enabled_raw = raw.get("enabled", True)
  if not isinstance(enabled_raw, bool):
    raise ValueError("endcardSpec.enabled must be a boolean")
  return {
    "enabled": enabled_raw,
    "duration_sec": validate_positive_number(
      raw.get("durationSec"), "endcardSpec.durationSec", 3.0
    ),
    "headline": validate_text_or_empty(
      raw.get("headline"), "endcardSpec.headline"
    ),
    "subheadline": validate_text_or_empty(
      raw.get("subheadline"), "endcardSpec.subheadline"
    ),
    "cta_text": (
      validate_text_or_empty(raw.get("ctaText"), "endcardSpec.ctaText").strip()
      or "Learn More"
    ),
    "cta_url": validate_text_or_empty(
      raw.get("ctaUrl"), "endcardSpec.ctaUrl"
    ).strip(),
  }


def validate_audio_parameters(raw: object) -> dict[str, Any]:
  """Validates numeric bounds and ``duckingMode`` on ``audioSpec``.

  Args:
    raw: Raw ``audioSpec`` mapping or ``None``.

  Returns:
    Dictionary with validated ``music_duck_volume``, ``clip_audio_volume``,
    ``clip_audio_volume_explicit``, ``fade_out_seconds``, ``target_lufs``,
    and ``ducking_mode``.

  Raises:
    ValueError: If ``raw`` is not a mapping or any field is out of range or
      invalid.
  """
  if raw is None:
    raw = {}
  if not isinstance(raw, dict):
    raise ValueError("audioSpec must be an object")

  duck_volume = validate_bounded_number(
    raw.get("musicDuckVolume"),
    "audioSpec.musicDuckVolume",
    MIN_VOLUME,
    MAX_VOLUME,
    DEFAULT_MUSIC_DUCK_VOLUME,
  )
  clip_raw = raw.get("clipAudioVolume")
  clip_audio_volume = validate_bounded_number(
    clip_raw,
    "audioSpec.clipAudioVolume",
    MIN_VOLUME,
    MAX_VOLUME,
    DEFAULT_CLIP_AUDIO_VOLUME,
  )
  fade_out_seconds = validate_bounded_number(
    raw.get("fadeOutSeconds"),
    "audioSpec.fadeOutSeconds",
    MIN_FADE_OUT_SECONDS,
    MAX_FADE_OUT_SECONDS,
    DEFAULT_FADE_OUT_SECONDS,
  )
  target_lufs = validate_bounded_number(
    raw.get("targetLufs"),
    "audioSpec.targetLufs",
    MIN_TARGET_LUFS,
    MAX_TARGET_LUFS,
    DEFAULT_TARGET_LUFS,
  )
  ducking_raw = raw.get("duckingMode")
  if ducking_raw is None:
    ducking_mode = DEFAULT_DUCKING_MODE
  else:
    if (
      not isinstance(ducking_raw, str)
      or ducking_raw not in SUPPORTED_DUCKING_MODES
    ):
      allowed = ", ".join(sorted(SUPPORTED_DUCKING_MODES))
      raise ValueError(
        f"audioSpec.duckingMode must be one of {allowed} (got {ducking_raw!r})"
      )
    ducking_mode = ducking_raw

  return {
    "music_duck_volume": duck_volume,
    "clip_audio_volume": clip_audio_volume,
    "clip_audio_volume_explicit": clip_raw is not None,
    "fade_out_seconds": fade_out_seconds,
    "target_lufs": target_lufs,
    "ducking_mode": ducking_mode,
  }


def is_emoji(character: str) -> bool:
  """Returns True when ``character`` is an emoji or pictographic symbol.

  Box-drawing characters (U+2500..U+257F) are explicitly allowed.

  Args:
    character: Single Unicode character.

  Returns:
    True if the character should be flagged as an emoji.
  """
  codepoint = ord(character)
  if (
    0x1F000 <= codepoint <= 0x1FAFF
    or 0x2600 <= codepoint <= 0x27BF
    or codepoint in (0x2705, 0x274C, 0x2B50, 0x203C, 0x2049)
  ):
    return True
  return unicodedata.category(character) == "So" and not (
    0x2500 <= codepoint <= 0x257F
  )


def resolve_local_path(
  raw_uri_or_path: str | None,
  base_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
  """Resolves a local filesystem path or ``file://`` URI to a ``Path``.

  Plain filesystem paths are expanded for ``~`` and preserved verbatim
  (preserving ``?`` characters in filenames). Relative paths are resolved
  against ``base_dir`` when provided. Only ``file://`` URIs with an empty or
  ``localhost`` host (case-insensitive) are converted; remote URI schemes such
  as ``gs://`` or ``https://`` raise ``ValueError``.

  Args:
    raw_uri_or_path: Local path string, ``file://`` URI, or ``None``/blank.
    base_dir: Optional directory used to resolve relative local paths (such as
      ``storyboard_path.parent``).

  Returns:
    Resolved ``pathlib.Path``, or ``None`` when input is empty or ``None``.

  Raises:
    ValueError: If the input uses a non-local URI scheme or a remote
      ``file://`` host.
  """
  if not raw_uri_or_path:
    return None
  cleaned = raw_uri_or_path.strip()
  if not cleaned:
    return None

  parsed = urllib.parse.urlparse(cleaned)
  scheme = parsed.scheme.lower()
  if scheme == "file":
    if parsed.netloc.lower() not in ("", "localhost"):
      raise ValueError(
        f"remote file:// URI host {parsed.netloc!r} is not supported: {cleaned}"
      )
    local_str = urllib.request.url2pathname(parsed.path)
    if not local_str:
      raise ValueError(f"file:// URI has an empty path: {cleaned}")
    resolved = pathlib.Path(local_str)
  else:
    has_uri_authority = "://" in cleaned and len(scheme) > 1
    if has_uri_authority or scheme in _NON_LOCAL_SCHEMES:
      raise ValueError(
        f"unsupported URI scheme {scheme!r} in {cleaned!r}; "
        "only local file paths and file:// URIs are supported"
      )
    resolved = pathlib.Path(cleaned).expanduser()

  if not resolved.is_absolute() and base_dir is not None:
    return base_dir / resolved
  return resolved


def default_workdir() -> pathlib.Path:
  """Returns the configured work directory path (not yet created)."""
  raw = os.environ.get("SCENE_MACHINE_WORKDIR", "").strip()
  return pathlib.Path(raw or DEFAULT_WORKDIR_REL)


def default_output_dir() -> str:
  """Returns the default output directory string under the work directory."""
  return str(default_workdir() / "output")


def tool_version(
  name: str, timeout: float = SUBPROCESS_TIMEOUT_SECONDS
) -> str | None:
  """Returns the first line of ``<name> -version``, or ``None`` if absent.

  Returns ``None`` whenever the executable is not found, cannot be launched, or
  exits with a non-zero return code.

  Args:
    name: Executable name to look up on ``PATH``.
    timeout: Subprocess timeout in seconds.

  Returns:
    First non-empty version line, a fallback description when output is empty,
    or ``None`` if the binary is not on ``PATH`` or fails to run.
  """
  executable = shutil.which(name)
  if not executable:
    return None
  try:
    proc = subprocess.run(
      [executable, "-version"],
      capture_output=True,
      text=True,
      timeout=timeout,
      check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return None
  if proc.returncode != 0:
    return None
  lines = (proc.stdout or proc.stderr or "").strip().splitlines()
  return lines[0].strip() if lines else f"{name} (version unknown)"


def module_importable(name: str) -> bool:
  """Returns True when ``name`` can be imported, honouring ``sys.modules``.

  Never raises on missing parent packages, invalid names, or broken finders.
  Entries explicitly set to ``None`` in ``sys.modules`` return ``False``.

  Args:
    name: Dotted Python module name.

  Returns:
    True when the module is importable.
  """
  if name in sys.modules:
    return sys.modules[name] is not None
  try:
    return importlib.util.find_spec(name) is not None
  except (ImportError, AttributeError, ValueError, TypeError):
    return False


def adc_file_present() -> bool:
  """Returns True when an Application Default Credentials JSON file exists.

  When ``GOOGLE_APPLICATION_CREDENTIALS`` is set and non-empty, only that
  explicit path is checked (no silent fallback to gcloud defaults). Otherwise
  ``CLOUDSDK_CONFIG``, ``~/.config/gcloud``, and ``%APPDATA%/gcloud`` are
  checked.

  Returns:
    True if a usable ADC credentials file exists on disk.
  """
  env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
  if env_path:
    return pathlib.Path(env_path).expanduser().is_file()

  candidates: list[pathlib.Path] = []
  config_dir = os.environ.get("CLOUDSDK_CONFIG", "").strip()
  if config_dir:
    candidates.append(pathlib.Path(config_dir).expanduser())
  try:
    candidates.append(pathlib.Path.home() / ".config" / "gcloud")
  except (RuntimeError, OSError):
    pass
  appdata = os.environ.get("APPDATA", "").strip()
  if appdata:
    candidates.append(pathlib.Path(appdata) / "gcloud")
  return any(
    (directory / "application_default_credentials.json").is_file()
    for directory in candidates
  )


def gcloud_default_project_hint(
  timeout: float = SUBPROCESS_TIMEOUT_SECONDS,
) -> str:
  """Returns ``gcloud config get-value project`` for display only.

  Args:
    timeout: Subprocess timeout in seconds.

  Returns:
    The configured gcloud project string, or ``""`` when unavailable or unset.
  """
  executable = shutil.which("gcloud")
  if not executable:
    return ""
  env = dict(os.environ, CLOUDSDK_CORE_DISABLE_PROMPTS="1")
  try:
    proc = subprocess.run(
      [executable, "config", "get-value", "project"],
      capture_output=True,
      text=True,
      timeout=timeout,
      check=False,
      env=env,
    )
  except (OSError, subprocess.SubprocessError):
    return ""
  if proc.returncode != 0:
    return ""
  lines = [
    line.strip() for line in (proc.stdout or "").splitlines() if line.strip()
  ]
  value = lines[-1] if lines else ""
  if not value or value.startswith("("):
    return ""
  return value
