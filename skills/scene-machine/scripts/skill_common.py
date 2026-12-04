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
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request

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


def resolve_local_path(raw_uri_or_path: str | None) -> pathlib.Path | None:
  """Resolves a local filesystem path or ``file://`` URI to a ``Path``.

  Plain filesystem paths are returned verbatim (preserving ``?`` characters in
  filenames). Only ``file://`` URIs with an empty or ``localhost`` host are
  converted; remote URI schemes such as ``gs://`` or ``https://`` raise
  ``ValueError``.

  Args:
    raw_uri_or_path: Local path string, ``file://`` URI, or ``None``/blank.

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
    if parsed.netloc not in ("", "localhost"):
      raise ValueError(
        f"remote file:// URI host {parsed.netloc!r} is not supported: {cleaned}"
      )
    local_str = urllib.request.url2pathname(parsed.path)
    if not local_str:
      raise ValueError(f"file:// URI has an empty path: {cleaned}")
    return pathlib.Path(local_str)

  has_uri_authority = "://" in cleaned and len(scheme) > 1
  if has_uri_authority or scheme in _NON_LOCAL_SCHEMES:
    raise ValueError(
      f"unsupported URI scheme {scheme!r} in {cleaned!r}; "
      "only local file paths and file:// URIs are supported"
    )

  return pathlib.Path(cleaned)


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
