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
"""Environment probe for the scene-machine skill (first tool call, Path C).

Prints one JSON object (default) or a text table (``--text``) that describes
the prerequisites of the Vertex AI path: the skill directory, Python, ffmpeg
and ffprobe, Pillow, google-genai and google-auth importability, application
default credentials, the gcloud default project (a hint only, never used for
billing), the work directory, and the fonts available for overlays.

Standard library only. Never imports Pillow or google-genai, never creates
directories on disk, never prints secrets, never makes a network call, and
always exits 0 so that an agent can read the result even on a minimal machine.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import platform
import shutil
import tempfile
from collections.abc import Mapping, Sequence

import skill_common


@dataclasses.dataclass(frozen=True)
class ProbeReport:
  """Structured snapshot of local Path C runtime prerequisites.

  Attributes:
    skill_dir: Resolved path to the directory containing ``SKILL.md``.
    python: Running Python version string.
    platform: OS and architecture description string.
    ffmpeg: First line of ``ffmpeg -version``, or ``None`` if unavailable.
    ffprobe: First line of ``ffprobe -version``, or ``None`` if unavailable.
    pillow: Whether Pillow (``PIL``) is importable.
    google_genai_importable: Whether ``google.genai`` is importable.
    google_auth_importable: Whether ``google.auth`` is importable.
    adc_file_present: Whether an Application Default Credentials JSON exists.
    gcloud_on_path: Whether ``gcloud`` is available on ``PATH``.
    gcloud_default_project_hint: Default gcloud project for display only.
    workdir: Resolved target work directory path.
    workdir_writable: Whether ``workdir`` (or its nearest existing ancestor) is
      writable without creating ``workdir``.
    mirror_dir: Configured ``SCENE_MACHINE_MIRROR_DIR``, or ``None``.
    fonts_found: Available TrueType bold font paths for Pillow overlays.
    ready_for_execute: True when all execute prerequisites are satisfied.
    next_step: Single-sentence guidance for the calling agent.
  """

  skill_dir: str
  python: str
  platform: str
  ffmpeg: str | None
  ffprobe: str | None
  pillow: bool
  google_genai_importable: bool
  google_auth_importable: bool
  adc_file_present: bool
  gcloud_on_path: bool
  gcloud_default_project_hint: str
  workdir: str
  workdir_writable: bool
  mirror_dir: str | None
  fonts_found: list[str]
  ready_for_execute: bool
  next_step: str

  def to_dict(self) -> dict[str, object]:
    """Serialises the probe report into a JSON-ready dictionary.

    Returns:
      Dictionary matching the documented env_probe JSON schema.
    """
    return dataclasses.asdict(self)


def find_skill_dir() -> pathlib.Path:
  """Returns the directory that contains ``SKILL.md``.

  Returns:
    Resolved path to the skill root directory.
  """
  here = pathlib.Path(__file__).resolve().parent
  for candidate in (here, *here.parents):
    if (candidate / "SKILL.md").is_file():
      return candidate
  return here.parent


def probe_workdir() -> tuple[str, bool]:
  """Resolves ``SCENE_MACHINE_WORKDIR`` (default ``./.scene_machine``).

  Never creates the directory. Tests write permission in ``workdir`` if it
  already exists, or in its nearest existing ancestor directory otherwise, using
  a temporary file deleted immediately so probing leaves no new directories
  behind.

  Returns:
    A ``(resolved_workdir, is_writable)`` tuple.
  """
  workdir = skill_common.default_workdir().expanduser().resolve()
  target: pathlib.Path | None = None
  for candidate in (workdir, *workdir.parents):
    if candidate.exists():
      target = candidate
      break
  if target is None or not target.is_dir():
    return str(workdir), False
  try:
    with tempfile.NamedTemporaryFile(
      dir=target, prefix=".scene_machine_probe_", delete=True
    ):
      writable = True
  except OSError:
    writable = False
  return str(workdir), writable


def _build_next_step(
  skill_dir: str,
  has_ffmpeg: bool,
  has_ffprobe: bool,
  has_pillow: bool,
  has_genai: bool,
  has_auth: bool,
  has_adc: bool,
  workdir_writable: bool,
) -> str:
  """Formats one actionable next-step sentence for the calling agent."""
  dry_run = (
    f"python3 {skill_dir}/scripts/generate_ad_spot_vertex.py"
    " --storyboard <path>"
  )
  missing: list[str] = []
  if not (has_ffmpeg and has_ffprobe):
    missing.append("ffmpeg and ffprobe from the OS package manager")
  pip_packages: list[str] = []
  if not has_pillow:
    pip_packages.append("pillow")
  if not has_genai:
    pip_packages.append("google-genai")
  if not has_auth:
    pip_packages.append("google-auth")
  if pip_packages:
    missing.append("pip install " + " ".join(pip_packages))
  if missing:
    return (
      "Install the missing prerequisites ("
      + "; ".join(missing)
      + "), then write the storyboard and run the dry-run: "
      + dry_run
      + "."
    )
  if not workdir_writable:
    return (
      "Point SCENE_MACHINE_WORKDIR to a writable directory, then write the "
      "storyboard and run the dry-run: " + dry_run + "."
    )
  if not has_adc:
    return (
      "Write the storyboard and run the dry-run ("
      + dry_run
      + "); without application default credentials this environment is"
      " plan-only and no video can be rendered until"
      " `gcloud auth application-default login` has been run here."
    )
  return (
    "Write the storyboard and run the dry-run ("
    + dry_run
    + "); add `--execute --project <id>` only when the user asked for the"
    " video and named or configured a Google Cloud project."
  )


def collect() -> ProbeReport:
  """Gathers every local prerequisite into a structured ``ProbeReport``.

  Returns:
    Populated ``ProbeReport`` instance.
  """
  skill_dir = str(find_skill_dir())
  workdir, writable = probe_workdir()
  ffmpeg_ver = skill_common.tool_version("ffmpeg")
  ffprobe_ver = skill_common.tool_version("ffprobe")
  has_pillow = skill_common.module_importable("PIL")
  has_genai = skill_common.module_importable("google.genai")
  has_auth = skill_common.module_importable("google.auth")
  has_adc = skill_common.adc_file_present()
  fonts = [
    font_path
    for font_path in skill_common.FONT_BOLD_CANDIDATES
    if pathlib.Path(font_path).is_file()
  ]
  ready = bool(
    ffmpeg_ver
    and ffprobe_ver
    and has_pillow
    and has_genai
    and has_auth
    and has_adc
    and writable
  )
  guidance = _build_next_step(
    skill_dir=skill_dir,
    has_ffmpeg=bool(ffmpeg_ver),
    has_ffprobe=bool(ffprobe_ver),
    has_pillow=has_pillow,
    has_genai=has_genai,
    has_auth=has_auth,
    has_adc=has_adc,
    workdir_writable=writable,
  )
  return ProbeReport(
    skill_dir=skill_dir,
    python=platform.python_version(),
    platform=platform.platform(),
    ffmpeg=ffmpeg_ver,
    ffprobe=ffprobe_ver,
    pillow=has_pillow,
    google_genai_importable=has_genai,
    google_auth_importable=has_auth,
    adc_file_present=has_adc,
    gcloud_on_path=shutil.which("gcloud") is not None,
    gcloud_default_project_hint=skill_common.gcloud_default_project_hint(),
    workdir=workdir,
    workdir_writable=writable,
    mirror_dir=os.environ.get("SCENE_MACHINE_MIRROR_DIR") or None,
    fonts_found=fonts,
    ready_for_execute=ready,
    next_step=guidance,
  )


def format_text(payload: Mapping[str, object]) -> str:
  """Formats a probe payload as a human-readable two-column table.

  Args:
    payload: Probe mapping to format.

  Returns:
    Multi-line aligned table string.
  """
  rows: list[str] = []
  for key, value in payload.items():
    if value is None:
      text = "null"
    elif isinstance(value, bool):
      text = "true" if value else "false"
    elif isinstance(value, list):
      text = ", ".join(str(item) for item in value) if value else "(none)"
    else:
      text = str(value)
    rows.append(f"{key:<28} {text}")
  return "\n".join(rows)


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint for the environment probe.

  Args:
    argv: Optional argument sequence; defaults to ``sys.argv[1:]``.

  Returns:
    Always returns 0 so callers can inspect the output on minimal machines.
  """
  parser = argparse.ArgumentParser(
    description="Print the scene-machine environment probe (exit code 0)."
  )
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument(
    "--json", action="store_true", help="JSON output (default)."
  )
  mode.add_argument("--text", action="store_true", help="Human-readable table.")
  args = parser.parse_args(list(argv) if argv is not None else None)
  try:
    payload = collect().to_dict()
  except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
    # The probe must never fail the caller: report and still exit 0.
    payload = {
      "error": f"probe_failed: {type(exc).__name__}: {exc}",
      "skill_dir": str(pathlib.Path(__file__).resolve().parent.parent),
      "ready_for_execute": False,
      "next_step": (
        "The probe hit an unexpected error; check ffmpeg, Pillow,"
        " google-genai and credentials manually, then run the dry-run."
      ),
    }
  if args.text:
    print(format_text(payload))
  else:
    print(json.dumps(payload, indent=2))
  return skill_common.EXIT_OK


if __name__ == "__main__":
  raise SystemExit(main())
