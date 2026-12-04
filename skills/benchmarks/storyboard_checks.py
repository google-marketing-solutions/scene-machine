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
"""Deterministic storyboard checks run before any LLM-judged storyboard eval.

For every storyboard JSON given on the command line:
  schema       validates against the JSON schema embedded in
               ``scene-machine/references/youtube_abcd_and_schema.md``; falls
               back to a built-in minimal schema when absent
  words        ``audioSpec.voiceoverScript`` fits duration-scaled word bounds
               (roughly 1.7-2.2 words/s: 50-65 for 30 s, 30-39 for 18 s)
  durations    every ``shots[].durationSeconds`` is 4, 6, or 8 and totals match
  aspect       ``aspectRatio`` is 16:9 or 9:16
  motion       every ``motionPrompt`` carries the three bracketed clauses
               ``[VISUAL ANCHOR LOCK]``, ``[CAMERA TRAJECTORY]``, and
               ``[LIGHTING & MICRO-PHYSICS]``
  copy         no slogans, URLs, or CTA text inside ``visualPrompt``
  music        ``audioSpec.musicPrompt`` is ASCII (lyria-002 accepts en-US)
  emoji        no emoji anywhere in the storyboard

Prints ``OK <file>`` or ``FAIL <file>: <check>: <reason>`` lines; exit 1 on
any failure.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any

sys.dont_write_bytecode = True

try:
  import jsonschema
except ImportError:  # pragma: no cover - jsonschema is in requirements-dev.txt
  jsonschema = None  # type: ignore[assignment]

try:
  import skill_common
except ImportError:
  sys.path.insert(
    0,
    str(
      pathlib.Path(__file__).resolve().parent.parent
      / "scene-machine"
      / "scripts"
    ),
  )
  import skill_common  # pylint: disable=wrong-import-position

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_SCHEMA_DOC = (
  HERE.parent / "scene-machine" / "references" / "youtube_abcd_and_schema.md"
)
MOTION_RE = re.compile(
  r"\[VISUAL ANCHOR LOCK\].+\[CAMERA TRAJECTORY\].+"
  r"\[LIGHTING\s*&\s*MICRO-PHYSICS\].+",
  re.IGNORECASE | re.DOTALL,
)
COPY_PATTERNS = (
  (re.compile(r"https?://|www\.", re.IGNORECASE), "URL"),
  (
    re.compile(
      r"\b[\w-]+\.(?:com|de|net|org|io|co|shop|example|app)\b", re.IGNORECASE
    ),
    "domain",
  ),
  (
    re.compile(
      r"\b(?:SHOP NOW|BUY NOW|LEARN MORE|ORDER NOW|SIGN UP|JETZT KAUFEN|"
      r"MEHR ERFAHREN|DISCOVER MORE|GET YOURS|CLICK HERE)\b",
      re.IGNORECASE,
    ),
    "call-to-action text",
  ),
  (re.compile(r"[\"\u201c][^\"\u201d]{3,}[\"\u201d]"), "quoted slogan"),
)
BUILTIN_SCHEMA: dict[str, Any] = {
  "$schema": "http://json-schema.org/draft-07/schema#",
  "type": "object",
  "required": ["brandName", "aspectRatio", "shots"],
  "properties": {
    "brandName": {"type": "string", "minLength": 1},
    "aspectRatio": {"type": "string", "enum": ["16:9", "9:16"]},
    "language": {"type": "string"},
    "shots": {
      "type": "array",
      "minItems": 2,
      "maxItems": 6,
      "items": {
        "type": "object",
        "required": [
          "shotIndex",
          "durationSeconds",
          "visualPrompt",
          "motionPrompt",
        ],
        "properties": {
          "shotIndex": {"type": "integer", "minimum": 1},
          "durationSeconds": {"type": "number", "enum": [4, 6, 8]},
          "visualPrompt": {"type": "string", "minLength": 1},
          "motionPrompt": {"type": "string", "minLength": 1},
        },
      },
    },
  },
}


def extract_schema(doc: pathlib.Path) -> dict[str, Any] | None:
  """Extracts the first fenced JSON schema block from a Markdown reference.

  Args:
    doc: Path to the reference Markdown file.

  Returns:
    Parsed JSON schema dictionary, or ``None`` if absent or invalid.
  """
  if not doc.is_file():
    return None
  text = doc.read_text(encoding="utf-8", errors="replace")
  for block in re.findall(r"```json\s*\n(.*?)```", text, re.DOTALL):
    if "$schema" in block or '"properties"' in block:
      try:
        data = json.loads(block)
      except ValueError:
        continue
      if isinstance(data, dict) and "properties" in data:
        return data
  return None


def _check_shots(
  raw_shots: Sequence[Any], problems: list[tuple[str, str]]
) -> float:
  """Validates shot durations, motion clauses, and visual prompts."""
  total_duration = 0.0
  for index, shot in enumerate(raw_shots, start=1):
    if not isinstance(shot, dict):
      problems.append(("schema", f"shots[{index - 1}] is not an object"))
      continue
    shot_index = shot.get("shotIndex", index)
    duration = skill_common.normalize_duration(shot.get("durationSeconds"))
    if duration is None:
      allowed = list(skill_common.ALLOWED_DURATIONS)
      problems.append(
        (
          "durations",
          f"shot {shot_index}: durationSeconds {shot.get('durationSeconds')!r}"
          f" not in {allowed}",
        )
      )
    else:
      total_duration += float(duration)
    motion = str(shot.get("motionPrompt") or "")
    if not MOTION_RE.search(motion):
      problems.append(
        (
          "motion",
          f"shot {shot_index}: motionPrompt lacks the three bracketed clauses",
        )
      )
    visual = str(shot.get("visualPrompt") or "")
    for pattern, label in COPY_PATTERNS:
      match = pattern.search(visual)
      if match:
        problems.append(
          (
            "copy",
            f"shot {shot_index}: visualPrompt contains {label} "
            f"{match.group(0)!r}",
          )
        )
        break
  return total_duration


def check_storyboard(
  storyboard: Any, schema: Mapping[str, Any]
) -> list[tuple[str, str]]:
  """Runs all deterministic storyboard checks and returns any failures.

  Args:
    storyboard: Parsed storyboard JSON value.
    schema: JSON schema dictionary to validate against.

  Returns:
    List of ``(check_name, reason)`` tuples; empty means the storyboard passed.
  """
  problems: list[tuple[str, str]] = []
  if not isinstance(storyboard, dict):
    return [("schema", "storyboard is not a JSON object")]
  if jsonschema is not None:
    validator_cls = jsonschema.validators.validator_for(schema)
    validator = validator_cls(schema)
    for err in sorted(
      validator.iter_errors(storyboard),
      key=lambda item: list(item.absolute_path),
    ):
      path_str = "/".join(str(part) for part in err.absolute_path) or "<root>"
      problems.append(("schema", f"{path_str}: {err.message}"))
  else:
    problems.append(
      ("schema", "jsonschema not installed; schema check skipped")
    )

  aspect = storyboard.get("aspectRatio")
  if aspect not in skill_common.SUPPORTED_ASPECT_RATIOS:
    problems.append(("aspect", f"aspectRatio {aspect!r} is not 16:9 or 9:16"))

  raw_shots = storyboard.get("shots")
  if isinstance(raw_shots, list):
    total_duration = _check_shots(raw_shots, problems)
  else:
    problems.append(("schema", "shots must be a list"))
    total_duration = 0.0
  declared = storyboard.get("totalDurationSeconds")
  if (
    isinstance(declared, (int, float))
    and not isinstance(declared, bool)
    and total_duration
    and abs(float(declared) - total_duration) > 0.01
  ):
    problems.append(
      (
        "durations",
        f"totalDurationSeconds {declared} != sum of shots {total_duration:g}",
      )
    )

  spot_seconds = (
    total_duration
    if total_duration > 0
    else (
      float(declared)
      if isinstance(declared, (int, float)) and not isinstance(declared, bool)
      else 30.0
    )
  )
  raw_audio = storyboard.get("audioSpec")
  if raw_audio is None:
    audio: Mapping[str, Any] = {}
  elif isinstance(raw_audio, dict):
    audio = raw_audio
  else:
    problems.append(("schema", "audioSpec must be an object"))
    audio = {}
  script = str(audio.get("voiceoverScript") or "")
  word_count = len(script.split())
  min_words, max_words = skill_common.voiceover_word_bounds(spot_seconds)
  if script and not min_words <= word_count <= max_words:
    problems.append(
      (
        "words",
        f"voiceoverScript has {word_count} words "
        f"({min_words}-{max_words} required for {spot_seconds:g} s)",
      )
    )
  music = audio.get("musicPrompt")
  if isinstance(music, str) and not music.isascii():
    problems.append(
      ("music", "musicPrompt is not ASCII (lyria-002 accepts en-US prompts)")
    )

  blob = json.dumps(storyboard, ensure_ascii=False)
  bad_emojis = sorted(
    {f"U+{ord(ch):04X}" for ch in blob if skill_common.is_emoji(ch)}
  )
  if bad_emojis:
    problems.append(
      ("emoji", f"emoji code points present: {', '.join(bad_emojis[:5])}")
    )
  return problems


def main(argv: list[str] | None = None) -> int:
  """CLI entrypoint checking one or more storyboard JSON files.

  Args:
    argv: Optional argument list; defaults to ``sys.argv[1:]``.

  Returns:
    0 when all files pass; 1 if any file fails validation or JSON parsing.
  """
  parser = argparse.ArgumentParser(
    description="Deterministic storyboard checks."
  )
  parser.add_argument("files", nargs="+")
  parser.add_argument(
    "--schema-doc",
    default=str(DEFAULT_SCHEMA_DOC),
    help=(
      "markdown file whose first json-schema block is used "
      "(default: the skill reference)"
    ),
  )
  parser.add_argument(
    "--builtin-schema",
    action="store_true",
    help="ignore the reference and use the built-in schema",
  )
  args = parser.parse_args(argv)
  schema = (
    None
    if args.builtin_schema
    else extract_schema(pathlib.Path(args.schema_doc))
  )
  source = "builtin" if schema is None else pathlib.Path(args.schema_doc).name
  if schema is None:
    schema = BUILTIN_SCHEMA
  print(f"schema: {source}")
  return_code = 0
  for raw in args.files:
    path = pathlib.Path(raw)
    try:
      storyboard = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      print(f"FAIL {path}: json: {exc}")
      return_code = 1
      continue
    problems = check_storyboard(storyboard, schema)
    if problems:
      return_code = 1
      for check_name, reason in problems:
        print(f"FAIL {path}: {check_name}: {reason}")
    else:
      print(f"OK {path}")
  return return_code


if __name__ == "__main__":
  sys.exit(main())
