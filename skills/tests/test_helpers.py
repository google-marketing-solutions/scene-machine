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
"""Plain helper module shared across the hermetic scene-machine test suite."""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import skill_common

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
SKILL_DIR = ROOT / "scene-machine"
SCRIPTS_DIR = SKILL_DIR / "scripts"
BENCH_DIR = ROOT / "benchmarks"
ASSEMBLER = SCRIPTS_DIR / "assemble_ad_video.py"
GENERATOR = SCRIPTS_DIR / "generate_ad_spot_vertex.py"
MEDIA_BACKEND = SCRIPTS_DIR / "media_backend.py"
REGISTRY = SCRIPTS_DIR / "model_registry.json"
ENV_PROBE = SCRIPTS_DIR / "env_probe.py"
INSTALL_SH = ROOT / "install.sh"
ORIGINAL_PATH = os.environ.get("PATH", "/usr/bin:/bin")
SQUARE_HINT = skill_common.SQUARE_CROP_HINT

_module_counter = itertools.count()


def require_file(rel: str) -> pathlib.Path:
  """Returns ``ROOT / rel`` and asserts that the packaged file exists.

  Args:
    rel: Relative path under ``skills/``.

  Returns:
    Path to the verified file.
  """
  path = ROOT / rel
  assert path.exists(), f"package file missing: {rel}"
  return path


def load_registry() -> dict[str, Any]:
  """Loads and returns the parsed ``model_registry.json`` document."""
  require_file("scene-machine/scripts/model_registry.json")
  return json.loads(REGISTRY.read_text(encoding="utf-8"))


def default_models() -> dict[str, str]:
  """Returns ``{kind: model_id}`` for every default model in the registry."""
  registry = load_registry()
  return {
    str(entry["kind"]): str(entry["id"])
    for entry in registry["models"]
    if entry.get("default")
  }


def registry_model_ids(status: str | None = None) -> set[str]:
  """Returns model IDs from ``model_registry.json``, optionally by status.

  Args:
    status: Optional status filter (``active``, ``preview``, ``retired``,
      ``successor``).

  Returns:
    Set of matching model IDs.
  """
  registry = load_registry()
  return {
    str(entry["id"])
    for entry in registry["models"]
    if status is None or entry.get("status") == status
  }


def shell_env(**overrides: str) -> dict[str, str]:
  """Builds an environment for subprocesses that need standard shell tools.

  Args:
    **overrides: Extra environment variables to overlay.

  Returns:
    Environment dictionary with full original ``PATH`` and bytecode disabled.
  """
  env = dict(os.environ)
  env["PATH"] = ORIGINAL_PATH
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  env.update(overrides)
  return env


def run_py(
  script: pathlib.Path,
  args: list[str],
  env: dict[str, str] | None = None,
  cwd: pathlib.Path | None = None,
  timeout: float = 240.0,
  python: str | None = None,
  block_sdk: bool = False,
  block_modules: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
  """Runs a package script in a subprocess with optional module blocking.

  Args:
    script: Script file path to execute.
    args: Command-line arguments passed to ``script``.
    env: Optional extra environment variables.
    cwd: Optional working directory.
    timeout: Subprocess timeout in seconds.
    python: Optional interpreter path; defaults to ``sys.executable``.
    block_sdk: When True, blocks ``google``, ``google.genai``, and
      ``google.auth`` in ``sys.modules``.
    block_modules: Additional module names to block in ``sys.modules``.

  Returns:
    Completed subprocess result with captured stdout and stderr.
  """
  base_env = dict(os.environ)
  base_env["PYTHONDONTWRITEBYTECODE"] = "1"
  if env:
    base_env.update(env)
  exe = python or sys.executable

  blocked: list[str] = list(block_modules)
  if block_sdk:
    blocked.extend(["google", "google.genai", "google.auth"])

  if blocked:
    block_lines = "; ".join(f"sys.modules[{name!r}] = None" for name in blocked)
    bootstrap = (
      "import sys, runpy; "
      f"sys.path.insert(0, {str(script.parent)!r}); "
      f"{block_lines}; "
      f"sys.argv = [{str(script)!r}] + sys.argv[1:]; "
      f"runpy.run_path({str(script)!r}, run_name='__main__')"
    )
    cmd = [exe, "-c", bootstrap, *args]
  else:
    cmd = [exe, str(script), *args]
  return subprocess.run(
    cmd,
    capture_output=True,
    text=True,
    check=False,
    env=base_env,
    cwd=str(cwd) if cwd else None,
    timeout=timeout,
  )


def load_script(path: pathlib.Path) -> Any:
  """Imports a script file as a fresh uniquely-named module.

  Args:
    path: Path to the Python script file.

  Returns:
    Loaded module object.
  """
  sys.modules.pop("media_backend", None)
  name = f"sm_{path.stem}_{next(_module_counter)}"
  spec = importlib.util.spec_from_file_location(name, path)
  assert spec is not None
  assert spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  sys.modules[name] = mod
  spec.loader.exec_module(mod)
  return mod


def call_main(mod: Any, argv: list[str]) -> int:
  """Calls ``mod.main(argv)`` and normalises ``SystemExit`` to an int code.

  Args:
    mod: Imported script module exposing ``main(argv)``.
    argv: Argument list to pass.

  Returns:
    Integer process exit code.
  """
  old_argv = sys.argv
  sys.argv = [str(getattr(mod, "__file__", "script.py")), *argv]
  try:
    try:
      result = mod.main(list(argv))
    except SystemExit as exc:
      result = exc.code
  finally:
    sys.argv = old_argv
  if result is None or result is True:
    return 0
  if isinstance(result, int):
    return result
  return 1


def json_lines(text: str) -> list[dict[str, Any]]:
  """Parses every JSON-object line in ``text``."""
  objects: list[dict[str, Any]] = []
  for line in (text or "").splitlines():
    stripped = line.strip()
    if not stripped.startswith("{"):
      continue
    try:
      value = json.loads(stripped)
    except ValueError:
      continue
    if isinstance(value, dict):
      objects.append(value)
  return objects


def last_json_line(text: str) -> dict[str, Any]:
  """Parses the last non-empty stdout line as a JSON object."""
  lines = [line for line in (text or "").splitlines() if line.strip()]
  assert lines, "no output to parse"
  try:
    value = json.loads(lines[-1])
  except ValueError as exc:
    raise AssertionError(f"last line is not JSON: {lines[-1][:200]!r}") from exc
  assert isinstance(value, dict), value
  return value


def parse_summary(stdout: str) -> dict[str, Any]:
  """Parses a single-object JSON output (one-line or pretty-printed)."""
  text = (stdout or "").strip()
  try:
    value = json.loads(text)
    if isinstance(value, dict):
      return value
  except ValueError:
    pass
  objects = json_lines(text)
  if objects:
    return objects[-1]
  raise AssertionError(f"no JSON summary in stdout: {text[-300:]!r}")


def find_error(stderr: str) -> dict[str, Any]:
  """Returns the last structured JSON error object printed on stderr."""
  errors = [obj for obj in json_lines(stderr) if "error" in obj]
  assert errors, f"no JSON error object on stderr: {stderr[-500:]!r}"
  return errors[-1]


def find_warnings(stderr: str, code: str | None = None) -> list[dict[str, Any]]:
  """Returns structured JSON warning objects printed on stderr."""
  warnings = [obj for obj in json_lines(stderr) if "warning" in obj]
  return [
    item for item in warnings if code is None or item.get("warning") == code
  ]
