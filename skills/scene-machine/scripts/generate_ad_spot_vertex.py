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
"""Scene Machine media generator for Vertex AI - dry-run by default.

Flow: parse args -> model registry check -> explicit project check (--execute
only) -> load and validate the storyboard -> print the plan. In dry-run mode
(the default) the script stops there with ``{"status":"dry_run",...}`` and
never imports google-genai or google-auth. With ``--execute`` it generates
keyframes, clips, the voiceover, and the music bed through the adapters in
``media_backend.py`` (per-shot failure isolation, retries, poll timeout, and a
checkpoint in ``work/storyboard_resolved.json`` after every asset) and then
runs ``assemble_ad_video.py render`` as a streamed subprocess.

Exit codes: 0 ok / dry-run, 2 usage, 3 missing input, 4 dependency missing or
tool failed, 5 invalid storyboard, 6 output verification failed (assembler),
7 partial media generation failure (resumable), 130 interrupted by user,
1 unexpected internal error.
Errors are one JSON line on stderr: {"error": ..., "message": ..., "hint": ...}.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import threading
import traceback
import types as pytypes
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

import media_backend
import skill_common

_T = TypeVar("_T")

VERSION = "2.1.0"
SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REGISTRY_PATH = SCRIPT_DIR / "model_registry.json"
ASSEMBLER_PATH = SCRIPT_DIR / "assemble_ad_video.py"

KINDS = ("image", "video", "tts", "music")
DEFAULT_MODELS = pytypes.MappingProxyType(
  {
    "image": "gemini-3.1-flash-image",
    "video": "veo-3.1-fast-generate-001",
    "tts": "gemini-2.5-flash-tts",
    "music": "lyria-002",
  }
)
DEFAULT_UNIT_NOTES = pytypes.MappingProxyType(
  {
    "image": "per image",
    "video": "per second of video",
    "tts": "per text token and second of output audio",
    "music": "per generated clip",
  }
)
SELECTABLE_STATUSES = ("active", "preview")
ASSEMBLER_RESOLUTIONS = frozenset(skill_common.RESOLUTION_DIMENSIONS)


# ---------------------------------------------------------------------------
# Typed data structures
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class ModelEntry:
  """One entry parsed from ``model_registry.json``.

  Attributes:
    id: Public Vertex AI model identifier.
    kind: Media kind (``image``, ``video``, ``tts``, or ``music``).
    api: Adapter family discriminator in ``media_backend.py``.
    status: Lifecycle status (``active``, ``preview``, ``retired``,
      ``successor``).
    default: Whether this model is the default for ``kind``.
    locations: Supported Vertex AI endpoint locations.
    default_location: Preferred endpoint location when ``--location`` is unset.
    last_verified: ISO date when availability was last checked.
    replacement: Suggested replacement model ID for retired/deprecated models.
    retired_on: ISO retirement date for retired entries.
    unit_cost_note: Human-readable pricing unit shown in the dry-run plan.
    notes: Optional implementation or lifecycle notes.
  """

  id: str
  kind: str
  api: str
  status: str
  default: bool = False
  locations: tuple[str, ...] = ()
  default_location: str | None = None
  last_verified: str | None = None
  replacement: str | None = None
  retired_on: str | None = None
  unit_cost_note: str | None = None
  notes: str | None = None

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> ModelEntry:
    """Constructs a ``ModelEntry`` from a registry JSON dictionary.

    Args:
      raw: Raw model mapping from ``model_registry.json``.

    Returns:
      Parsed ``ModelEntry`` instance.
    """
    raw_locations = raw.get("locations") or []
    return cls(
      id=str(raw.get("id", "")),
      kind=str(raw.get("kind", "")),
      api=str(raw.get("api", "")),
      status=str(raw.get("status", "")),
      default=bool(raw.get("default", False)),
      locations=tuple(str(loc) for loc in raw_locations),
      default_location=(
        str(raw["default_location"]) if raw.get("default_location") else None
      ),
      last_verified=(
        str(raw["last_verified"]) if raw.get("last_verified") else None
      ),
      replacement=str(raw["replacement"]) if raw.get("replacement") else None,
      retired_on=str(raw["retired_on"]) if raw.get("retired_on") else None,
      unit_cost_note=(
        str(raw["unit_cost_note"]) if raw.get("unit_cost_note") else None
      ),
      notes=str(raw["notes"]) if raw.get("notes") else None,
    )


@dataclasses.dataclass(frozen=True)
class ModelRegistry:
  """Parsed ``model_registry.json`` document.

  Attributes:
    version: Registry version label.
    last_verified: ISO date of the most recent registry verification.
    models: Tuple of all registered ``ModelEntry`` records.
  """

  version: str
  last_verified: str
  models: tuple[ModelEntry, ...]


@dataclasses.dataclass(frozen=True)
class Prerequisites:
  """Local tooling and credential availability reported in dry-run output."""

  ffmpeg: str | None
  ffprobe: str | None
  pillow: bool
  google_genai_importable: bool
  adc_file_present: bool
  gcloud_default_project_hint: str

  def to_dict(self) -> dict[str, object]:
    """Serialises prerequisites for dry-run JSON output."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class PlanRow:
  """One row in the dry-run and execution call plan."""

  kind: str
  model: str
  location: str
  count: int
  unit_cost_note: str

  def to_dict(self) -> dict[str, object]:
    """Serialises the plan row for JSON output."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ValidationSummary:
  """Summary of upfront storyboard validation checks."""

  schema: str
  voiceover_words: int | None
  language: str | None
  music_prompt_ascii: bool | None
  durations: list[int]

  def to_dict(self) -> dict[str, object]:
    """Serialises the validation summary for dry-run JSON output."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class WarningEvent:
  """Structured warning emitted as a JSON line on stderr."""

  warning: str
  message: str
  hint: str | None = None

  def to_payload(self) -> dict[str, object]:
    """Returns the JSON-serialisable warning payload."""
    payload: dict[str, object] = {
      "warning": self.warning,
      "message": self.message,
    }
    if self.hint is not None:
      payload["hint"] = self.hint
    return payload


@dataclasses.dataclass(frozen=True)
class ExecutionConfig:
  """Typed runtime configuration passed to ``execute`` and ``GenerationRun``.

  Attributes:
    voice: Prebuilt Gemini TTS voice name.
    veo_audio: Whether Veo should generate native audio.
    veo_resolution: Optional resolution passthrough (for example ``1080p``).
    max_workers: Maximum concurrent worker threads.
    poll_interval: Seconds between Veo operation polls.
    poll_timeout: Per-clip Veo polling deadline in seconds.
    output_dir: Root directory for outputs and ``work/`` checkpoint assets.
    skip_assemble: When True, stop after media generation without assembly.
  """

  voice: str
  veo_audio: bool
  veo_resolution: str | None
  max_workers: int
  poll_interval: float
  poll_timeout: float
  output_dir: pathlib.Path
  skip_assemble: bool


@dataclasses.dataclass(frozen=True)
class FailureRecord:
  """One asset-level failure recorded during ``--execute``."""

  shot_index: int | None
  kind: str
  error: str

  def to_dict(self) -> dict[str, object]:
    """Serialises the failure record for checkpoint and summary JSON."""
    return {
      "shotIndex": self.shot_index,
      "kind": self.kind,
      "error": self.error,
    }


# ---------------------------------------------------------------------------
# Structured errors and output helpers
# ---------------------------------------------------------------------------
class CliError(Exception):
  """A failure reported as one JSON line on stderr plus an exit code."""

  def __init__(
    self, exit_code: int, error: str, message: str, **extra: object
  ) -> None:
    """Initialises a structured CLI error.

    Args:
      exit_code: Process exit status code.
      error: Short machine-readable error code.
      message: Single-line error description.
      **extra: Optional extra fields (None values are omitted).
    """
    super().__init__(message)
    self.exit_code = exit_code
    self.error = error
    self.message = message
    self.extra = {
      key: value for key, value in extra.items() if value is not None
    }


class AssetFailureError(Exception):
  """Wraps an adapter exception with the asset kind and shot index."""

  def __init__(
    self, kind: str, shot_index: int | None, exc: BaseException
  ) -> None:
    """Initialises an asset failure wrapper.

    Args:
      kind: Asset kind (``image``, ``video``, ``tts``, or ``music``).
      shot_index: 1-based shot index, or ``None`` for audio assets.
      exc: Underlying exception raised by the backend adapter.
    """
    super().__init__(str(exc))
    self.kind = kind
    self.shot_index = shot_index
    self.exc = exc


def _invalid_storyboard(
  message: str, shot_index: int | None = None, hint: str | None = None
) -> CliError:
  """Constructs an exit-5 ``invalid_storyboard`` ``CliError``."""
  return CliError(
    skill_common.EXIT_INVALID_STORYBOARD,
    "invalid_storyboard",
    message,
    shotIndex=shot_index,
    hint=hint,
  )


def emit_json_line(payload: dict[str, Any], stream: Any = None) -> None:
  """Prints one compact JSON object line and flushes the stream.

  Args:
    payload: JSON-serialisable dictionary.
    stream: Target file object; defaults to ``sys.stdout``.
  """
  print(json.dumps(payload), file=stream or sys.stdout, flush=True)


def emit_error(error: str, message: str, **extra: object) -> None:
  """Emits a structured one-line JSON error on stderr.

  Args:
    error: Machine-readable error code.
    message: Human-readable error message.
    **extra: Optional extra fields (None values are omitted).
  """
  payload: dict[str, Any] = {"error": error, "message": message}
  payload.update(
    {key: value for key, value in extra.items() if value is not None}
  )
  emit_json_line(payload, sys.stderr)


def emit_warning(event: WarningEvent) -> None:
  """Emits a structured one-line JSON warning on stderr.

  Args:
    event: Structured warning event to print.
  """
  emit_json_line(event.to_payload(), sys.stderr)


def _log(message: str) -> None:
  """Prints a prefixed progress line to stderr."""
  print(f"[scene-machine] {message}", file=sys.stderr, flush=True)


def _debug_enabled() -> bool:
  """Returns True when ``SCENE_MACHINE_DEBUG=1`` is set."""
  return os.environ.get("SCENE_MACHINE_DEBUG", "").strip() == "1"


# ---------------------------------------------------------------------------
# Prerequisites (data only - no SDK import)
# ---------------------------------------------------------------------------
def collect_prerequisites(gcloud_hint: str | None = None) -> Prerequisites:
  """Collects local tooling and credential status without importing SDKs.

  Args:
    gcloud_hint: Optional precomputed gcloud default project string; when
      ``None``, queries ``gcloud config get-value project``.

  Returns:
    Populated ``Prerequisites`` snapshot.
  """
  hint = (
    gcloud_hint
    if gcloud_hint is not None
    else skill_common.gcloud_default_project_hint()
  )
  return Prerequisites(
    ffmpeg=skill_common.tool_version("ffmpeg"),
    ffprobe=skill_common.tool_version("ffprobe"),
    pillow=skill_common.module_importable("PIL"),
    google_genai_importable=skill_common.module_importable("google.genai"),
    adc_file_present=skill_common.adc_file_present(),
    gcloud_default_project_hint=hint,
  )


def resolve_project(flag_value: str | None) -> tuple[str, str]:
  """Resolves the explicit billing project and its source.

  Never consults ``gcloud`` defaults so no project is ever billed implicitly.

  Args:
    flag_value: Value passed via ``--project``, or empty/None.

  Returns:
    ``(project_id, source)`` where ``source`` is ``"flag"``, ``"env"``, or
    ``"none"``.
  """
  if flag_value and flag_value.strip():
    return flag_value.strip(), "flag"
  env_project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
  if env_project:
    return env_project, "env"
  return "", "none"


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------
def load_registry(path: pathlib.Path = REGISTRY_PATH) -> ModelRegistry:
  """Loads and parses ``model_registry.json``.

  Args:
    path: Path to the registry JSON file.

  Returns:
    Parsed ``ModelRegistry`` object.

  Raises:
    CliError: Exit 4 (``dependency_missing``) if missing or unreadable.
  """
  registry_path = pathlib.Path(path)
  try:
    data = json.loads(registry_path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      f"model registry not found: {registry_path}",
    ) from None
  except (OSError, ValueError) as exc:
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      f"model registry unreadable: {registry_path}: {exc}",
    ) from None
  if not isinstance(data, dict) or not isinstance(data.get("models"), list):
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      f"model registry malformed: {registry_path}",
    )
  entries = tuple(
    ModelEntry.from_dict(item)
    for item in data["models"]
    if isinstance(item, dict)
  )
  return ModelRegistry(
    version=str(data.get("version", "")),
    last_verified=str(data.get("last_verified", "")),
    models=entries,
  )


def selectable_ids(registry: ModelRegistry, kind: str) -> list[str]:
  """Returns all selectable (active/preview) model IDs for ``kind``.

  Args:
    registry: Parsed model registry.
    kind: Model kind (``image``, ``video``, ``tts``, or ``music``).

  Returns:
    List of selectable model ID strings.
  """
  return [
    entry.id
    for entry in registry.models
    if entry.kind == kind and entry.status in SELECTABLE_STATUSES
  ]


def resolve_model(
  registry: ModelRegistry, kind: str, model_id: str
) -> ModelEntry:
  """Resolves and validates a model ID for ``kind`` against the registry.

  Args:
    registry: Parsed model registry.
    kind: Model kind (``image``, ``video``, ``tts``, or ``music``).
    model_id: Requested model identifier.

  Returns:
    Matching selectable ``ModelEntry``.

  Raises:
    CliError: Exit 2 (``usage``) if the model is unknown, retired, or not
      selectable, listing the allowed IDs and any replacement.
  """
  flag = f"--{kind}-model"
  allowed = selectable_ids(registry, kind)
  entry = next(
    (
      item
      for item in registry.models
      if item.id == model_id and item.kind == kind
    ),
    None,
  )
  if entry is None:
    other = next(
      (item for item in registry.models if item.id == model_id), None
    )
    detail = f" (it is registered as a {other.kind} model)" if other else ""
    raise CliError(
      skill_common.EXIT_USAGE,
      "usage",
      f"unknown {kind} model '{model_id}' for {flag}{detail}; "
      f"allowed: {', '.join(allowed)}",
      flag=flag,
      allowed=allowed,
      hint="run --list-models to see the registry",
    )
  if entry.status == "retired":
    since = f" since {entry.retired_on}" if entry.retired_on else ""
    use_msg = f"; use '{entry.replacement}'" if entry.replacement else ""
    raise CliError(
      skill_common.EXIT_USAGE,
      "usage",
      f"{kind} model '{model_id}' is retired{since}{use_msg}; "
      f"allowed: {', '.join(allowed)}",
      flag=flag,
      allowed=allowed,
      replacement=entry.replacement,
      hint=f"pass {flag} {entry.replacement}" if entry.replacement else None,
    )
  if entry.status not in SELECTABLE_STATUSES:
    raise CliError(
      skill_common.EXIT_USAGE,
      "usage",
      f"{kind} model '{model_id}' has status '{entry.status}' "
      f"(api: {entry.api}) and cannot be selected; "
      f"allowed: {', '.join(allowed)}",
      flag=flag,
      allowed=allowed,
      hint=entry.notes,
    )
  return entry


def print_model_table(registry: ModelRegistry) -> None:
  """Prints the model registry as a formatted ASCII table to stdout.

  Args:
    registry: Parsed model registry.
  """
  headers = (
    "id",
    "kind",
    "api",
    "status",
    "default",
    "locations",
    "last_verified",
    "replacement",
  )
  rows = [
    (
      entry.id,
      entry.kind,
      entry.api,
      entry.status,
      "yes" if entry.default else "",
      ",".join(entry.locations) or "-",
      entry.last_verified or "-",
      entry.replacement or "-",
    )
    for entry in registry.models
  ]
  widths = [
    max(len(header), *(len(row[col]) for row in rows))
    for col, header in enumerate(headers)
  ]
  print(
    f"model_registry.json version {registry.version} "
    f"(last_verified {registry.last_verified}); selectable statuses: "
    + ", ".join(SELECTABLE_STATUSES)
  )
  print(
    " | ".join(
      header.ljust(width) for header, width in zip(headers, widths, strict=True)
    ).rstrip()
  )
  print("-+-".join("-" * width for width in widths))
  for row in rows:
    print(
      " | ".join(
        cell.ljust(width) for cell, width in zip(row, widths, strict=True)
      ).rstrip()
    )


# ---------------------------------------------------------------------------
# Storyboard loading, validation and plan
# ---------------------------------------------------------------------------
def _resolve_media_path(
  value: object,
  field: str,
  base_dir: pathlib.Path | None = None,
  shot_index: int | None = None,
) -> pathlib.Path | None:
  """Validates and resolves a storyboard media path or ``file://`` URI.

  Args:
    value: Raw JSON field value (string path/URI, empty string, or ``None``).
    field: Field name for error messages.
    base_dir: Optional directory for resolving relative paths.
    shot_index: Optional 1-based shot index for error reporting.

  Returns:
    Resolved ``pathlib.Path``, or ``None`` when unset or empty.

  Raises:
    CliError: Exit 5 if ``value`` is not a string or uses a non-local scheme.
  """
  if value is None or value == "":
    return None
  if not isinstance(value, str):
    raise _invalid_storyboard(
      f"{field} must be a path or file:// URI string", shot_index=shot_index
    )
  try:
    return skill_common.resolve_local_path(value, base_dir=base_dir)
  except ValueError as exc:
    raise _invalid_storyboard(f"{field}: {exc}", shot_index=shot_index) from exc


def _existing_media_path(
  value: object,
  field: str,
  base_dir: pathlib.Path | None = None,
  shot_index: int | None = None,
) -> pathlib.Path | None:
  """Returns the resolved local ``Path`` when ``value`` exists on disk."""
  resolved = _resolve_media_path(
    value, field, base_dir=base_dir, shot_index=shot_index
  )
  if resolved is not None and resolved.is_file():
    return resolved
  return None


def _file_exists(value: object, base_dir: pathlib.Path | None = None) -> bool:
  """Returns True when ``value`` resolves to an existing local file."""
  if not isinstance(value, str) or not value.strip():
    return False
  try:
    resolved = skill_common.resolve_local_path(value, base_dir=base_dir)
  except ValueError:
    return False
  return resolved is not None and resolved.is_file()


def load_storyboard(path_text: str) -> dict[str, Any]:
  """Reads and parses a storyboard JSON file.

  Args:
    path_text: Filesystem path to ``storyboard.json``.

  Returns:
    Parsed storyboard dictionary.

  Raises:
    CliError: Exit 3 when missing; exit 5 when unreadable or invalid JSON.
  """
  path = pathlib.Path(path_text).expanduser()
  if not path.is_file():
    raise CliError(
      skill_common.EXIT_MISSING_INPUT,
      "missing_input",
      f"storyboard not found: {path}",
    )
  try:
    text = path.read_text(encoding="utf-8")
  except (OSError, UnicodeDecodeError) as exc:
    raise CliError(
      skill_common.EXIT_INVALID_STORYBOARD,
      "invalid_storyboard",
      f"storyboard unreadable: {path}: {exc}",
    ) from None
  try:
    data = json.loads(text)
  except ValueError as exc:
    raise _invalid_storyboard(
      f"storyboard is not valid JSON "
      f"({skill_common.one_line(exc, limit=160)}): {path}"
    ) from exc
  if not isinstance(data, dict):
    raise _invalid_storyboard("storyboard must be a JSON object")
  return data


def _audio_spec(storyboard: Mapping[str, Any]) -> Mapping[str, Any]:
  """Returns ``storyboard['audioSpec']`` if it is a mapping, else ``{}``."""
  audio = storyboard.get("audioSpec")
  return audio if isinstance(audio, Mapping) else {}


def _voiceover_script(audio: Mapping[str, Any]) -> str:
  """Returns the stripped ``voiceoverScript`` string, or ``""``."""
  script = audio.get("voiceoverScript")
  return script.strip() if isinstance(script, str) else ""


def _music_prompt(audio: Mapping[str, Any]) -> str:
  """Returns the stripped ``musicPrompt`` string, or ``""``."""
  prompt = audio.get("musicPrompt")
  return prompt.strip() if isinstance(prompt, str) else ""


def _needs_image(
  shot: Mapping[str, Any], base_dir: pathlib.Path | None = None
) -> bool:
  """Returns True when ``shot`` does not already reference a keyframe file."""
  return not _file_exists(shot.get("keyframeFile"), base_dir=base_dir)


def _needs_video(
  shot: Mapping[str, Any], base_dir: pathlib.Path | None = None
) -> bool:
  """Returns True when ``shot`` does not already reference a clip file."""
  return not _file_exists(shot.get("clipFile"), base_dir=base_dir)


def _needs_tts(
  audio: Mapping[str, Any], base_dir: pathlib.Path | None = None
) -> bool:
  """Returns True when a voiceover script exists without a WAV file."""
  return bool(_voiceover_script(audio)) and not _file_exists(
    audio.get("voiceoverFile"), base_dir=base_dir
  )


def _needs_music(
  audio: Mapping[str, Any], base_dir: pathlib.Path | None = None
) -> bool:
  """Returns True when a music prompt exists without a WAV file."""
  return bool(_music_prompt(audio)) and not _file_exists(
    audio.get("musicFile"), base_dir=base_dir
  )


def _validate_shots(
  raw_shots: object, base_dir: pathlib.Path | None = None
) -> list[int]:
  """Validates ``shots`` array structure and returns normalized durations."""
  if not isinstance(raw_shots, list) or not raw_shots:
    raise _invalid_storyboard(
      "storyboard needs a non-empty shots array "
      f"({skill_common.MIN_SHOTS}..{skill_common.MAX_SHOTS} shots)"
    )
  if not skill_common.MIN_SHOTS <= len(raw_shots) <= skill_common.MAX_SHOTS:
    raise _invalid_storyboard(
      f"shots must contain {skill_common.MIN_SHOTS}..{skill_common.MAX_SHOTS} "
      f"entries, got {len(raw_shots)}"
    )

  durations: list[int] = []
  seen_indices: set[int] = set()
  for position, shot in enumerate(raw_shots, start=1):
    if not isinstance(shot, dict):
      raise _invalid_storyboard(f"shot #{position} must be an object")
    shot_index = shot.get("shotIndex")
    if (
      isinstance(shot_index, bool)
      or not isinstance(shot_index, int)
      or shot_index < 1
    ):
      raise _invalid_storyboard(
        f"shot #{position}: shotIndex must be a positive integer "
        f"(got {shot_index!r})"
      )
    if shot_index in seen_indices:
      raise _invalid_storyboard(
        f"shotIndex {shot_index} is used more than once",
        shot_index=shot_index,
      )
    seen_indices.add(shot_index)
    for field in ("visualPrompt", "motionPrompt"):
      value = shot.get(field)
      if not isinstance(value, str) or not value.strip():
        raise _invalid_storyboard(
          f"shot {shot_index}: {field} must be a non-empty string",
          shot_index=shot_index,
        )
    duration = skill_common.normalize_duration(shot.get("durationSeconds"))
    if duration is None:
      raise _invalid_storyboard(
        f"shot {shot_index}: durationSeconds must be 4, 6 or 8 "
        f"(got {shot.get('durationSeconds')!r})",
        shot_index=shot_index,
        hint="Veo 3.1 renders 4, 6 or 8 second clips",
      )
    _resolve_media_path(
      shot.get("keyframeFile"),
      "keyframeFile",
      base_dir=base_dir,
      shot_index=shot_index,
    )
    _resolve_media_path(
      shot.get("clipFile"),
      "clipFile",
      base_dir=base_dir,
      shot_index=shot_index,
    )
    typo = shot.get("typoOverlay")
    if typo is not None:
      if not isinstance(typo, dict):
        raise _invalid_storyboard(
          "typoOverlay must be an object or null", shot_index=shot_index
        )
      try:
        skill_common.validate_text_or_empty(
          typo.get("headline"), "typoOverlay.headline"
        )
        skill_common.validate_text_or_empty(
          typo.get("subtext"), "typoOverlay.subtext"
        )
      except ValueError as exc:
        raise _invalid_storyboard(str(exc), shot_index=shot_index) from exc
    durations.append(duration)
  return durations


def _validate_audio(
  storyboard: Mapping[str, Any],
  total_seconds: int,
  strict_copy: bool,
  base_dir: pathlib.Path | None = None,
) -> tuple[int | None, bool | None, list[WarningEvent]]:
  """Validates ``audioSpec`` bounds, URIs, voiceover words, and music prompt."""
  audio_raw = storyboard.get("audioSpec")
  try:
    skill_common.validate_audio_parameters(audio_raw)
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc
  audio = _audio_spec(storyboard)
  warnings: list[WarningEvent] = []

  try:
    script = skill_common.validate_text_or_empty(
      audio.get("voiceoverScript"), "audioSpec.voiceoverScript"
    ).strip()
    prompt = skill_common.validate_text_or_empty(
      audio.get("musicPrompt"), "audioSpec.musicPrompt"
    ).strip()
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc

  vo_path = _resolve_media_path(
    audio.get("voiceoverFile"), "audioSpec.voiceoverFile", base_dir=base_dir
  )
  music_path = _resolve_media_path(
    audio.get("musicFile"), "audioSpec.musicFile", base_dir=base_dir
  )

  voiceover_words = len(script.split()) if script else None
  if not script and vo_path is not None and not vo_path.is_file():
    raise CliError(
      skill_common.EXIT_MISSING_INPUT,
      "missing_input",
      "audioSpec.voiceoverFile not found and no voiceoverScript to "
      f"regenerate it: {audio.get('voiceoverFile')}",
    )
  if _needs_tts(audio, base_dir=base_dir) and voiceover_words is not None:
    min_words, max_words = skill_common.voiceover_word_bounds(total_seconds)
    if not min_words <= voiceover_words <= max_words:
      message = (
        f"voiceoverScript has {voiceover_words} words; a {total_seconds:g} s "
        f"spot needs {min_words}-{max_words} words"
      )
      if strict_copy:
        raise _invalid_storyboard(
          message,
          hint=(
            "rewrite the script, or pass --no-strict-copy to downgrade "
            "this check to a warning"
          ),
        )
      warnings.append(
        WarningEvent(
          warning="voiceover_length",
          message=message,
          hint="continuing because --no-strict-copy was given",
        )
      )

  music_ascii = prompt.isascii() if prompt else None
  if not prompt and music_path is not None and not music_path.is_file():
    raise CliError(
      skill_common.EXIT_MISSING_INPUT,
      "missing_input",
      "audioSpec.musicFile not found and no musicPrompt to regenerate it: "
      f"{audio.get('musicFile')}",
    )
  if _needs_music(audio, base_dir=base_dir) and not music_ascii:
    raise _invalid_storyboard(
      "musicPrompt must be ASCII English: lyria-002 accepts en-US prompts only",
      hint="write audioSpec.musicPrompt in English without special characters",
    )
  return voiceover_words, music_ascii, warnings


def validate_storyboard(
  storyboard: Mapping[str, Any],
  strict_copy: bool = True,
  base_dir: pathlib.Path | None = None,
) -> tuple[ValidationSummary, list[WarningEvent]]:
  """Validates storyboard contract before any paid call is made.

  Args:
    storyboard: Parsed storyboard dictionary.
    strict_copy: When True, out-of-range voiceover word counts fail with exit 5;
      when False, they emit a ``voiceover_length`` warning.
    base_dir: Optional directory used to resolve relative media paths.

  Returns:
    Tuple of ``(ValidationSummary, list[WarningEvent])``.

  Raises:
    CliError: Exit 5 (``invalid_storyboard``) or exit 3 (``missing_input``).
  """
  durations = _validate_shots(storyboard.get("shots"), base_dir=base_dir)
  aspect = storyboard.get("aspectRatio")
  if aspect == "1:1":
    raise _invalid_storyboard(
      "aspectRatio 1:1 cannot be generated directly "
      "(Veo 3.1 renders 16:9 or 9:16)",
      hint=skill_common.SQUARE_CROP_HINT,
    )
  if aspect not in skill_common.SUPPORTED_ASPECT_RATIOS:
    allowed = ", ".join(skill_common.SUPPORTED_ASPECT_RATIOS)
    raise _invalid_storyboard(
      f"aspectRatio must be one of {allowed} (got {aspect!r})"
    )

  try:
    skill_common.validate_output_resolution(storyboard.get("outputResolution"))
    skill_common.validate_text_or_empty(
      storyboard.get("brandName"), "brandName"
    )
    skill_common.validate_palette(storyboard.get("brandPalette"))
    skill_common.validate_endcard_fields(storyboard.get("endcardSpec"))
  except ValueError as exc:
    raise _invalid_storyboard(str(exc)) from exc

  language = storyboard.get("language")
  if language is not None:
    if not isinstance(language, str) or not skill_common.LANGUAGE_RE.match(
      language
    ):
      raise _invalid_storyboard(
        "language must be a BCP-47 tag such as en-US or de-DE "
        f"(got {language!r})"
      )

  voiceover_words, music_ascii, warnings = _validate_audio(
    storyboard,
    total_seconds=sum(durations),
    strict_copy=strict_copy,
    base_dir=base_dir,
  )
  summary = ValidationSummary(
    schema="ok",
    voiceover_words=voiceover_words,
    language=language,
    music_prompt_ascii=music_ascii,
    durations=durations,
  )
  return summary, warnings


def _default_model_location(entry: ModelEntry) -> str:
  """Returns the default Vertex AI location for ``entry``."""
  if entry.default_location:
    return entry.default_location
  if "us-central1" in entry.locations or not entry.locations:
    return "us-central1"
  return entry.locations[0]


def resolve_locations(
  location_override: str | None,
  music_location: str,
  models: Mapping[str, ModelEntry],
) -> dict[str, str]:
  """Resolves per-kind Vertex AI locations respecting CLI overrides.

  Args:
    location_override: Value of ``--location``, or ``None``.
    music_location: Value of ``--music-location``.
    models: Mapping of asset kind to resolved ``ModelEntry``.

  Returns:
    Mapping of asset kind to Vertex AI location string.
  """
  if location_override is None:
    return {
      "image": _default_model_location(models["image"]),
      "video": _default_model_location(models["video"]),
      "tts": _default_model_location(models["tts"]),
      "music": music_location,
    }
  locations = {
    "image": location_override,
    "video": location_override,
    "music": music_location,
  }
  tts_entry = models["tts"]
  if location_override in tts_entry.locations or not tts_entry.locations:
    locations["tts"] = location_override
  else:
    locations["tts"] = _default_model_location(tts_entry)
  return locations


def location_warnings(
  models: Mapping[str, ModelEntry], locations: Mapping[str, str]
) -> list[WarningEvent]:
  """Builds warnings for any model/location pair unlisted in the registry.

  Args:
    models: Mapping of asset kind to resolved ``ModelEntry``.
    locations: Mapping of asset kind to chosen Vertex AI location.

  Returns:
    List of ``location_unverified`` warning events.
  """
  warnings: list[WarningEvent] = []
  for kind in KINDS:
    entry = models[kind]
    if entry.locations and locations[kind] not in entry.locations:
      warnings.append(
        WarningEvent(
          warning="location_unverified",
          message=(
            f"{entry.id} is not listed for location {locations[kind]} in "
            f"model_registry.json (listed: {', '.join(entry.locations)})"
          ),
          hint=(
            "the call is attempted anyway; pass --location/--music-location "
            "to change it"
          ),
        )
      )
  return warnings


def build_plan(
  storyboard: Mapping[str, Any],
  models: Mapping[str, ModelEntry],
  locations: Mapping[str, str],
  base_dir: pathlib.Path | None = None,
) -> list[PlanRow]:
  """Computes the per-kind call plan for dry-run and execution summaries.

  Args:
    storyboard: Validated storyboard dictionary.
    models: Resolved model entries keyed by kind.
    locations: Resolved locations keyed by kind.
    base_dir: Optional directory used to resolve relative media paths.

  Returns:
    Ordered list of ``PlanRow`` objects (image, video, tts, music).
  """
  shots = storyboard.get("shots") or []
  audio = _audio_spec(storyboard)
  counts = {
    "image": sum(1 for shot in shots if _needs_image(shot, base_dir=base_dir)),
    "video": sum(1 for shot in shots if _needs_video(shot, base_dir=base_dir)),
    "tts": 1 if _needs_tts(audio, base_dir=base_dir) else 0,
    "music": 1 if _needs_music(audio, base_dir=base_dir) else 0,
  }
  return [
    PlanRow(
      kind=kind,
      model=models[kind].id,
      location=locations[kind],
      count=counts[kind],
      unit_cost_note=models[kind].unit_cost_note or DEFAULT_UNIT_NOTES[kind],
    )
    for kind in KINDS
  ]


def _print_prerequisites(prereqs: Prerequisites) -> None:
  """Prints the prerequisite block for dry-run inspection."""
  print("prerequisites:")
  for key, value in prereqs.to_dict().items():
    print(f"  {key}: {json.dumps(value)}")


def _print_project_line(project: str, source: str) -> None:
  """Prints the resolved project and source line."""
  print(f"project: {project or '-'} (source: {source})")


def _print_plan(plan: list[PlanRow], planned_calls: int) -> None:
  """Prints the human-readable call plan table."""
  print("plan (one row per call kind):")
  print("kind | model | location | count | unit_cost_note")
  for row in plan:
    print(
      f"{row.kind} | {row.model} | {row.location} | {row.count} | "
      f"{row.unit_cost_note}"
    )
  print(f"planned_calls: {planned_calls}")


def check_assembly_tools(prereqs: Prerequisites) -> None:
  """Fails fast (exit 4) when assembly tools are missing before paid calls.

  Args:
    prereqs: Local prerequisites snapshot.

  Raises:
    CliError: Exit 4 (``dependency_missing``) when ffmpeg, ffprobe, or Pillow
      is unavailable.
  """
  missing: list[str] = []
  if not prereqs.ffmpeg:
    missing.append("ffmpeg")
  if not prereqs.ffprobe:
    missing.append("ffprobe")
  if missing:
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      f"{' and '.join(missing)} not found on PATH; "
      "required to assemble the video",
      hint="install ffmpeg (it ships ffprobe) or pass --skip-assemble",
    )
  if not prereqs.pillow:
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      "Pillow is required by assemble_ad_video.py for lower-thirds and "
      "the endcard",
      hint="pip install pillow or pass --skip-assemble",
    )


# ---------------------------------------------------------------------------
# Execution (paid calls) - only reached with --execute
# ---------------------------------------------------------------------------
class GenerationRun:
  """Shared thread-safe state for one ``--execute`` run."""

  def __init__(
    self,
    config: ExecutionConfig,
    storyboard: dict[str, Any],
    models: Mapping[str, ModelEntry],
    locations: Mapping[str, str],
    project: str,
    work_dir: pathlib.Path,
    storyboard_dir: pathlib.Path | None = None,
  ) -> None:
    """Initialises mutable run state, counters, and checkpoint paths.

    Args:
      config: Execution options.
      storyboard: Storyboard dictionary updated in place as assets finish.
      models: Resolved model entries keyed by kind.
      locations: Resolved Vertex AI locations keyed by kind.
      project: Explicit Google Cloud project ID.
      work_dir: Working directory holding generated assets and checkpoint.
      storyboard_dir: Optional directory for resolving relative media paths.
    """
    self.config = config
    self.storyboard = storyboard
    self.models = models
    self.locations = locations
    self.project = project
    self.work_dir = work_dir
    self.storyboard_dir = storyboard_dir
    self.resolved_path = work_dir / "storyboard_resolved.json"
    self.lock = threading.Lock()
    self.cancelled = threading.Event()
    self.calls_made: dict[str, int] = {kind: 0 for kind in KINDS}
    self.failed: list[FailureRecord] = []

  def cancel(self) -> None:
    """Signals running workers to stop starting new paid operations."""
    self.cancelled.set()

  def count(self, kind: str) -> None:
    """Increments the call counter for ``kind``."""
    with self.lock:
      self.calls_made[kind] += 1

  def set_asset(self, target: dict[str, Any], key: str, value: str) -> None:
    """Records a completed asset path and rewrites the checkpoint atomically.

    Args:
      target: Shot or audioSpec dict to update.
      key: Asset key name (for example ``keyframeFile`` or ``clipFile``).
      value: Resolved filesystem path string.
    """
    with self.lock:
      target[key] = value
      self._write_checkpoint_locked()

  def checkpoint(self) -> None:
    """Atomically writes ``work/storyboard_resolved.json``."""
    with self.lock:
      self._write_checkpoint_locked()

  def _write_checkpoint_locked(self) -> None:
    """Writes the checkpoint file while holding ``self.lock``."""
    data = dict(self.storyboard)
    if self.failed:
      data["failedShots"] = [record.to_dict() for record in self.failed]
    else:
      data.pop("failedShots", None)
    tmp_path = self.resolved_path.with_name(self.resolved_path.name + ".tmp")
    tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(self.resolved_path)

  def record_failure(
    self, kind: str, shot_index: int | None, exc: BaseException
  ) -> None:
    """Records an asset failure and logs a one-line message to stderr.

    Args:
      kind: Asset kind that failed.
      shot_index: 1-based shot index, or ``None`` for audio assets.
      exc: Underlying exception.
    """
    text = skill_common.one_line(exc) or exc.__class__.__name__
    with self.lock:
      self.failed.append(
        FailureRecord(shot_index=shot_index, kind=kind, error=text)
      )
    subject = f"shot {shot_index}" if shot_index is not None else kind
    _log(f"{subject}: {kind} failed: {text}")
    if _debug_enabled():
      traceback.print_exception(
        type(exc), exc, exc.__traceback__, file=sys.stderr
      )

  def retry_logger(
    self, kind: str, shot_index: int | None
  ) -> Callable[[int, float, BaseException], None]:
    """Creates a retry callback that logs each retry attempt to stderr.

    Args:
      kind: Asset kind being retried.
      shot_index: 1-based shot index, or ``None`` for audio assets.

    Returns:
      Callback compatible with ``media_backend.with_retry(on_retry=...)``.
    """
    subject = f"shot {shot_index}" if shot_index is not None else kind

    def _on_retry(attempt: int, delay: float, exc: BaseException) -> None:
      reason = skill_common.one_line(exc, limit=200)
      _log(
        f"{subject}: {kind} attempt {attempt} failed ({reason}); "
        f"retry in {delay:g} s"
      )

    return _on_retry

  def call(self, kind: str, shot_index: int | None, fn: Callable[[], _T]) -> _T:
    """Executes ``fn`` with attempt counting, retries, and cancel checks.

    Args:
      kind: Asset kind counted in ``calls_made``.
      shot_index: 1-based shot index, or ``None`` for audio assets.
      fn: Zero-argument callable performing one media API call.

    Returns:
      Return value from ``fn()``.
    """

    def _attempt() -> _T:
      if self.cancelled.is_set():
        raise KeyboardInterrupt
      self.count(kind)
      return fn()

    return media_backend.with_retry(
      _attempt,
      on_retry=self.retry_logger(kind, shot_index),
      cancel_event=self.cancelled,
    )


def run_shot(state: GenerationRun, shot: dict[str, Any]) -> None:
  """Generates keyframe and clip for one shot as needed.

  Args:
    state: Active ``GenerationRun`` state.
    shot: Shot dictionary from the storyboard.

  Raises:
    AssetFailureError: Wrapping any image or video generation error.
  """
  shot_index = int(shot["shotIndex"])
  aspect = str(state.storyboard["aspectRatio"])
  keyframe = _existing_media_path(
    shot.get("keyframeFile"),
    "keyframeFile",
    base_dir=state.storyboard_dir,
    shot_index=shot_index,
  )
  if keyframe is None:
    if state.cancelled.is_set():
      return
    entry = state.models["image"]
    image_request = media_backend.ImageRequest(
      api=entry.api,
      model=entry.id,
      prompt=str(shot["visualPrompt"]),
      aspect_ratio=aspect,
      out_dir=state.work_dir,
      shot_index=shot_index,
    )
    try:
      client = media_backend.make_client(
        state.project, state.locations["image"]
      )
      keyframe = state.call(
        "image",
        shot_index,
        lambda: media_backend.generate_image(client, image_request),
      )
    except KeyboardInterrupt:
      return
    except Exception as exc:
      raise AssetFailureError("image", shot_index, exc) from exc
    state.set_asset(shot, "keyframeFile", str(pathlib.Path(keyframe).resolve()))
    _log(f"shot {shot_index}: keyframe -> {keyframe}")

  if _needs_video(shot, base_dir=state.storyboard_dir):
    if state.cancelled.is_set():
      return
    entry = state.models["video"]
    duration = skill_common.normalize_duration(shot.get("durationSeconds")) or 6
    video_request = media_backend.VideoRequest(
      api=entry.api,
      model=entry.id,
      prompt=str(shot["motionPrompt"]),
      keyframe=keyframe,
      aspect_ratio=aspect,
      duration_seconds=duration,
      out_dir=state.work_dir,
      shot_index=shot_index,
      veo_audio=state.config.veo_audio,
      resolution=state.config.veo_resolution,
      poll_interval=state.config.poll_interval,
      poll_timeout=state.config.poll_timeout,
    )
    try:
      client = media_backend.make_client(
        state.project, state.locations["video"]
      )
      clip = state.call(
        "video",
        shot_index,
        lambda: media_backend.generate_video(
          client, video_request, cancel_event=state.cancelled
        ),
      )
    except KeyboardInterrupt:
      return
    except Exception as exc:
      raise AssetFailureError("video", shot_index, exc) from exc
    state.set_asset(shot, "clipFile", str(pathlib.Path(clip).resolve()))
    _log(f"shot {shot_index}: clip -> {clip}")


def run_tts(state: GenerationRun, audio: dict[str, Any]) -> None:
  """Synthesises the voiceover WAV track and checkpoints it.

  Args:
    state: Active ``GenerationRun`` state.
    audio: Storyboard ``audioSpec`` dictionary.

  Raises:
    AssetFailureError: Wrapping any TTS generation error.
  """
  if state.cancelled.is_set():
    return
  entry = state.models["tts"]
  out_wav = state.work_dir / "voiceover.wav"
  raw_language = state.storyboard.get("language")
  language_code = (
    raw_language if isinstance(raw_language, str) and raw_language else None
  )
  tts_request = media_backend.TtsRequest(
    api=entry.api,
    model=entry.id,
    script=_voiceover_script(audio),
    voice=state.config.voice,
    out_wav=out_wav,
    language_code=language_code,
  )
  try:
    client = media_backend.make_client(state.project, state.locations["tts"])
    path = state.call(
      "tts",
      None,
      lambda: media_backend.generate_tts(client, tts_request),
    )
  except KeyboardInterrupt:
    return
  except Exception as exc:
    raise AssetFailureError("tts", None, exc) from exc
  state.set_asset(audio, "voiceoverFile", str(pathlib.Path(path).resolve()))
  _log(f"voiceover -> {path}")


def run_music(state: GenerationRun, audio: dict[str, Any]) -> None:
  """Generates the Lyria music bed WAV track and checkpoints it.

  Args:
    state: Active ``GenerationRun`` state.
    audio: Storyboard ``audioSpec`` dictionary.

  Raises:
    AssetFailureError: Wrapping any music generation error.
  """
  if state.cancelled.is_set():
    return
  entry = state.models["music"]
  out_wav = state.work_dir / "music_bed.wav"
  music_request = media_backend.MusicRequest(
    api=entry.api,
    project=state.project,
    location=state.locations["music"],
    model=entry.id,
    prompt=_music_prompt(audio),
    out_wav=out_wav,
  )
  try:
    path = state.call(
      "music",
      None,
      lambda: media_backend.generate_music(music_request),
    )
  except KeyboardInterrupt:
    return
  except Exception as exc:
    raise AssetFailureError("music", None, exc) from exc
  state.set_asset(audio, "musicFile", str(pathlib.Path(path).resolve()))
  _log(f"music bed -> {path}")


def run_assembler(
  resolved: pathlib.Path,
  out_dir: pathlib.Path,
  resolution: str | None = None,
) -> int:
  """Streams ``assemble_ad_video.py render`` and returns its exit code.

  Args:
    resolved: Path to ``work/storyboard_resolved.json``.
    out_dir: Output directory for final MP4 deliverables.
    resolution: Optional output resolution (``720p`` or ``1080p``).

  Returns:
    Integer exit code returned by ``assemble_ad_video.py``.

  Raises:
    CliError: Exit 4 when ``assemble_ad_video.py`` is missing.
  """
  if not ASSEMBLER_PATH.is_file():
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      f"assembler not found: {ASSEMBLER_PATH}",
    )
  cmd = [
    sys.executable,
    str(ASSEMBLER_PATH),
    "render",
    "--storyboard",
    str(resolved),
    "--output-dir",
    str(out_dir),
  ]
  if resolution in ASSEMBLER_RESOLUTIONS:
    cmd.extend(["--resolution", resolution])
  _log("assembling: " + " ".join(cmd))
  sys.stdout.flush()
  sys.stderr.flush()
  proc = subprocess.run(cmd, check=False)
  return int(proc.returncode)


def _normalize_existing_media_paths(
  storyboard: dict[str, Any], base_dir: pathlib.Path | None
) -> None:
  """Converts existing relative or ``file://`` media paths to absolute paths."""
  audio = storyboard.get("audioSpec")
  if isinstance(audio, dict):
    for key in ("voiceoverFile", "musicFile"):
      resolved = _existing_media_path(
        audio.get(key), f"audioSpec.{key}", base_dir=base_dir
      )
      if resolved is not None:
        audio[key] = str(resolved.resolve())
  for shot in storyboard.get("shots") or []:
    if not isinstance(shot, dict):
      continue
    shot_index = shot.get("shotIndex")
    idx = shot_index if isinstance(shot_index, int) else None
    for key in ("keyframeFile", "clipFile"):
      resolved = _existing_media_path(
        shot.get(key), key, base_dir=base_dir, shot_index=idx
      )
      if resolved is not None:
        shot[key] = str(resolved.resolve())


def _submit_tasks(
  pool: ThreadPoolExecutor,
  state: GenerationRun,
  storyboard: dict[str, Any],
) -> list[tuple[Future[None], str, int | None]]:
  """Submits TTS, music, and per-shot generation tasks to ``pool``."""
  audio = storyboard.setdefault("audioSpec", {})
  tasks: list[tuple[Future[None], str, int | None]] = []
  if _needs_tts(audio, base_dir=state.storyboard_dir):
    tasks.append((pool.submit(run_tts, state, audio), "tts", None))
  if _needs_music(audio, base_dir=state.storyboard_dir):
    tasks.append((pool.submit(run_music, state, audio), "music", None))
  for shot in storyboard["shots"]:
    shot_index = int(shot["shotIndex"])
    tasks.append((pool.submit(run_shot, state, shot), "shot", shot_index))
  return tasks


def _wait_future(future: Future[None], poll_step: float = 0.05) -> None:
  """Waits for ``future`` in short slices so ``SIGINT`` interrupts promptly."""
  while True:
    try:
      future.result(timeout=poll_step)
      return
    except TimeoutError:
      continue


def _collect_results(
  tasks: list[tuple[Future[None], str, int | None]],
  state: GenerationRun,
) -> None:
  """Waits for submitted futures and records any isolated asset failures."""
  for future, kind, shot_index in tasks:
    try:
      _wait_future(future)
    except AssetFailureError as failure:
      state.record_failure(failure.kind, failure.shot_index, failure.exc)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      # Defensive: adapter bugs must not abort other shots.
      state.record_failure(kind, shot_index, exc)


def _emit_execution_result(
  config: ExecutionConfig,
  state: GenerationRun,
  project: str,
  project_source: str,
) -> int:
  """Emits final JSON outcome and optionally runs the assembler."""
  summary: dict[str, Any] = {
    "project": project,
    "project_source": project_source,
    "calls_made": dict(state.calls_made),
  }
  if state.failed:
    emit_error(
      "partial_failure",
      f"{len(state.failed)} asset(s) failed; finished assets are kept under "
      f"{state.work_dir}",
      hint=(
        f"fix the cause, then re-run with --storyboard {state.resolved_path} "
        "to resume"
      ),
    )
    emit_json_line(
      {
        "status": "partial",
        "rendered": False,
        "failed_shots": [record.to_dict() for record in state.failed],
        **summary,
        "resolved_storyboard": str(state.resolved_path),
      }
    )
    return skill_common.EXIT_PARTIAL

  if config.skip_assemble:
    emit_json_line(
      {
        "status": "ok",
        "rendered": False,
        **summary,
        "output_dir": str(config.output_dir),
        "resolved_storyboard": str(state.resolved_path),
      }
    )
    return skill_common.EXIT_OK

  assembler_rc = run_assembler(
    state.resolved_path, config.output_dir, resolution=config.veo_resolution
  )
  if assembler_rc != 0:
    emit_error(
      "assembler_failed",
      f"assemble_ad_video.py exited with code {assembler_rc}; "
      "see its output above",
      exit_code=assembler_rc,
      resolved_storyboard=str(state.resolved_path),
    )
    return assembler_rc

  emit_json_line(
    {
      "status": "ok",
      "rendered": True,
      **summary,
      "output_dir": str(config.output_dir),
      "resolved_storyboard": str(state.resolved_path),
    }
  )
  return skill_common.EXIT_OK


def execute(
  config: ExecutionConfig,
  storyboard: dict[str, Any],
  models: Mapping[str, ModelEntry],
  locations: Mapping[str, str],
  project: str,
  project_source: str,
  storyboard_dir: pathlib.Path | None = None,
) -> int:
  """Runs paid media generation with checkpointing and optional assembly.

  Manages the worker pool explicitly so a ``KeyboardInterrupt`` cancels all
  queued futures immediately (``shutdown(wait=False, cancel_futures=True)``),
  writes the checkpoint, and exits 130 without starting further paid calls.

  Args:
    config: Typed execution configuration.
    storyboard: Validated storyboard dictionary.
    models: Resolved model entries keyed by kind.
    locations: Resolved Vertex AI locations keyed by kind.
    project: Explicit Google Cloud project ID.
    project_source: ``"flag"`` or ``"env"``.
    storyboard_dir: Optional directory for resolving relative media paths.

  Returns:
    Process exit code (0 ok, 7 partial failure, 130 interrupted, or assembler
    exit code).
  """
  media_backend.import_sdk()
  if _needs_music(
    _audio_spec(storyboard), base_dir=storyboard_dir
  ) and not skill_common.module_importable("google.auth"):
    raise CliError(
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      "google-auth is required for the Lyria music bed (predict_rest adapter)",
      hint="pip install -r requirements.txt",
    )
  media_backend.reset_clients()

  work_dir = config.output_dir / "work"
  work_dir.mkdir(parents=True, exist_ok=True)
  storyboard.pop("failedShots", None)
  _normalize_existing_media_paths(storyboard, base_dir=storyboard_dir)
  if config.veo_resolution in ASSEMBLER_RESOLUTIONS:
    storyboard["outputResolution"] = config.veo_resolution

  state = GenerationRun(
    config=config,
    storyboard=storyboard,
    models=models,
    locations=locations,
    project=project,
    work_dir=work_dir,
    storyboard_dir=storyboard_dir,
  )
  state.checkpoint()

  pool = ThreadPoolExecutor(max_workers=max(1, config.max_workers))
  interrupted = False
  try:
    tasks = _submit_tasks(pool, state, storyboard)
    _collect_results(tasks, state)
  except KeyboardInterrupt:
    interrupted = True
    state.cancel()
    pool.shutdown(wait=False, cancel_futures=True)
    state.checkpoint()
    emit_error(
      "interrupted",
      "interrupted by user; queued calls cancelled and checkpoint saved",
      resolved_storyboard=str(state.resolved_path),
    )
    return skill_common.EXIT_INTERRUPTED
  finally:
    if not interrupted:
      pool.shutdown(wait=True)

  state.checkpoint()
  return _emit_execution_result(config, state, project, project_source)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
  """Constructs the command-line argument parser.

  Returns:
    Configured ``argparse.ArgumentParser``.
  """
  parser = argparse.ArgumentParser(
    prog="generate_ad_spot_vertex.py",
    description=(
      "Generate Scene Machine ad assets on Vertex AI and assemble the MP4. "
      "Dry-run by default: validates the storyboard and prints the call plan "
      "without importing an SDK or billing anything; --execute performs the "
      "calls."
    ),
    epilog=(
      "Exit codes: 0 ok/dry-run, 2 usage, 3 missing input, 4 dependency "
      "missing, 5 invalid storyboard, 6 verification failed, 7 partial "
      "generation failure (resumable: re-run with --storyboard "
      "<output-dir>/work/storyboard_resolved.json), 130 interrupted."
    ),
  )
  parser.add_argument(
    "--storyboard",
    help="Path to storyboard.json (required unless --list-models).",
  )
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument(
    "--dry-run",
    action="store_true",
    default=True,
    help="Validate and print the plan without any API call (default).",
  )
  mode.add_argument(
    "--execute",
    action="store_true",
    help=(
      "Perform the paid generation calls; needs --project or "
      "GOOGLE_CLOUD_PROJECT."
    ),
  )
  parser.add_argument(
    "--project",
    default="",
    help=(
      "Google Cloud project with Vertex AI enabled. Falls back to "
      "GOOGLE_CLOUD_PROJECT; the gcloud default project is shown as a hint "
      "only and never billed implicitly."
    ),
  )
  parser.add_argument(
    "--location",
    default=None,
    help=(
      "Vertex AI location override for image and video models (and TTS when "
      "supported); defaults to each model's default_location in "
      "model_registry.json."
    ),
  )
  parser.add_argument(
    "--music-location",
    default="global",
    help=(
      "Location for the Lyria :predict endpoint (global or a region such as "
      "us-central1)."
    ),
  )
  parser.add_argument(
    "--image-model", default=DEFAULT_MODELS["image"], help="Image model id."
  )
  parser.add_argument(
    "--video-model", default=DEFAULT_MODELS["video"], help="Video model id."
  )
  parser.add_argument(
    "--tts-model", default=DEFAULT_MODELS["tts"], help="TTS model id."
  )
  parser.add_argument(
    "--music-model", default=DEFAULT_MODELS["music"], help="Music model id."
  )
  parser.add_argument(
    "--voice",
    default="Kore",
    help="Prebuilt Gemini TTS voice (Kore, Puck, ...).",
  )
  parser.add_argument(
    "--veo-audio",
    action="store_true",
    help=(
      "Let Veo generate native audio (billed at the with-audio rate; mixed "
      "with voiceover/music during assembly; off by default)."
    ),
  )
  parser.add_argument(
    "--veo-resolution",
    default=None,
    help=(
      "Optional Veo and assembly resolution target (720p or 1080p; "
      "preserved through assembly)."
    ),
  )
  parser.add_argument(
    "--max-workers",
    type=int,
    default=3,
    help="Parallel shots/assets (default 3).",
  )
  parser.add_argument(
    "--poll-interval",
    type=float,
    default=10.0,
    help="Veo polling interval in seconds.",
  )
  parser.add_argument(
    "--poll-timeout",
    type=float,
    default=900.0,
    help="Per-clip Veo deadline in seconds.",
  )
  parser.add_argument(
    "--list-models",
    action="store_true",
    help="Print the model registry table and exit.",
  )
  parser.add_argument(
    "--no-strict-copy",
    action="store_true",
    help="Downgrade the duration-scaled voiceover word check to a warning.",
  )
  parser.add_argument(
    "--output-dir",
    default=skill_common.default_output_dir(),
    help=(
      "Output root (default ${SCENE_MACHINE_WORKDIR:-./.scene_machine}/output)."
    ),
  )
  parser.add_argument(
    "--skip-assemble",
    action="store_true",
    help="Generate assets only; do not run assemble_ad_video.py.",
  )
  parser.add_argument(
    "--version", action="version", version=f"%(prog)s {VERSION}"
  )
  return parser


def _validate_cli_flags(
  args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
  """Validates CLI argument combinations via ``parser.error``."""
  if not args.storyboard:
    parser.error("--storyboard is required (or use --list-models)")
  if args.max_workers < 1:
    parser.error("--max-workers must be >= 1")
  if args.poll_interval <= 0:
    parser.error("--poll-interval must be > 0")
  if args.poll_timeout <= 0:
    parser.error("--poll-timeout must be > 0")


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
  """Executes the dry-run or live generation flow for parsed CLI arguments.

  Args:
    args: Parsed command-line arguments.
    parser: Argument parser used for usage error reporting.

  Returns:
    Process exit status code.
  """
  registry = load_registry()
  if args.list_models:
    print_model_table(registry)
    return skill_common.EXIT_OK
  _validate_cli_flags(args, parser)

  models = {
    kind: resolve_model(registry, kind, getattr(args, f"{kind}_model"))
    for kind in KINDS
  }
  project, project_source = resolve_project(args.project)
  if args.execute and project_source == "none":
    hint = skill_common.gcloud_default_project_hint()
    parser.error(
      "--execute needs an explicit project: pass --project <id> or set "
      "GOOGLE_CLOUD_PROJECT (gcloud default project hint: "
      f"{hint or 'none'}; the hint is never used for billing)"
    )

  storyboard = load_storyboard(args.storyboard)
  storyboard_dir = pathlib.Path(args.storyboard).expanduser().resolve().parent
  validation, warnings = validate_storyboard(
    storyboard, strict_copy=not args.no_strict_copy, base_dir=storyboard_dir
  )
  for warning_event in warnings:
    emit_warning(warning_event)
  locations = resolve_locations(args.location, args.music_location, models)
  for warning_event in location_warnings(models, locations):
    emit_warning(warning_event)
  if args.veo_resolution and args.veo_resolution not in ASSEMBLER_RESOLUTIONS:
    emit_warning(
      WarningEvent(
        warning="resolution_unverified",
        message=(
          f"--veo-resolution {args.veo_resolution!r} is passed through to Veo "
          "but assembly renders at 720p unless 720p or 1080p is requested"
        ),
      )
    )

  plan = build_plan(storyboard, models, locations, base_dir=storyboard_dir)
  planned_calls = sum(row.count for row in plan)

  if not args.execute:
    prereqs = collect_prerequisites()
    print(
      f"scene-machine generator {VERSION}: dry run "
      "(no API call, nothing billed)"
    )
    _print_prerequisites(prereqs)
    _print_project_line(project, project_source)
    _print_plan(plan, planned_calls)
    emit_json_line(
      {
        "status": "dry_run",
        "rendered": False,
        "planned_calls": planned_calls,
        "project": project,
        "project_source": project_source,
        "prerequisites": prereqs.to_dict(),
        "validation": validation.to_dict(),
        "plan": [row.to_dict() for row in plan],
      }
    )
    return skill_common.EXIT_OK

  print(
    f"scene-machine generator {VERSION}: execute "
    f"({planned_calls} planned calls)"
  )
  _print_project_line(project, project_source)
  _print_plan(plan, planned_calls)
  if not args.skip_assemble:
    prereqs = collect_prerequisites(gcloud_hint="")
    check_assembly_tools(prereqs)

  config = ExecutionConfig(
    voice=args.voice,
    veo_audio=bool(args.veo_audio),
    veo_resolution=args.veo_resolution,
    max_workers=int(args.max_workers),
    poll_interval=float(args.poll_interval),
    poll_timeout=float(args.poll_timeout),
    output_dir=pathlib.Path(args.output_dir).expanduser(),
    skip_assemble=bool(args.skip_assemble),
  )
  return execute(
    config,
    storyboard,
    models,
    locations,
    project,
    project_source,
    storyboard_dir=storyboard_dir,
  )


def classify_exception(exc: BaseException) -> tuple[int, str, str | None]:
  """Maps an unexpected exception to ``(exit_code, error_code, hint)``.

  Args:
    exc: Unhandled exception caught by ``main()``.

  Returns:
    Tuple of exit code, machine-readable error code, and optional hint string.
  """
  if isinstance(exc, media_backend.DependencyMissingError):
    return skill_common.EXIT_DEPENDENCY, "dependency_missing", exc.hint
  if isinstance(exc, ImportError):
    return (
      skill_common.EXIT_DEPENDENCY,
      "dependency_missing",
      "pip install -r requirements.txt",
    )
  if isinstance(exc, FileNotFoundError):
    return skill_common.EXIT_MISSING_INPUT, "missing_input", None
  if isinstance(exc, OSError):
    return skill_common.EXIT_DEPENDENCY, "io_failed", None
  return (
    skill_common.EXIT_INTERNAL,
    "internal",
    "set SCENE_MACHINE_DEBUG=1 for a traceback",
  )


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint wrapping ``run()`` with structured JSON error reporting.

  Args:
    argv: Optional argument sequence; defaults to ``sys.argv[1:]``.

  Returns:
    Process exit status code.
  """
  parser = build_parser()
  args = parser.parse_args(list(argv) if argv is not None else None)
  try:
    return run(args, parser)
  except CliError as exc:
    emit_error(exc.error, exc.message, **exc.extra)
    return exc.exit_code
  except KeyboardInterrupt:
    emit_error("interrupted", "interrupted by user")
    return skill_common.EXIT_INTERRUPTED
  except Exception as exc:  # pylint: disable=broad-exception-caught
    # Last resort: never emit a bare traceback unless SCENE_MACHINE_DEBUG=1.
    if _debug_enabled():
      traceback.print_exc()
    code, error, hint = classify_exception(exc)
    emit_error(
      error, skill_common.one_line(exc) or exc.__class__.__name__, hint=hint
    )
    return code


if __name__ == "__main__":
  sys.exit(main())
