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
"""Table-driven runtime-detection tests across all 15 agent fixtures.

Every fixture under ``benchmarks/runtime_fixtures/`` must validate against
``fixture.schema.json``, resolve to its ``expected_path`` under the
deterministic rules in ``benchmarks/detect_runtime.py``, and keep
``scene-machine/references/runtimes.md`` synchronized with every alias.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

import jsonschema
import pytest

import detect_runtime
import skill_lint
import test_helpers

FIXTURE_DIR = test_helpers.BENCH_DIR / "runtime_fixtures"
SCHEMA_PATH = FIXTURE_DIR / "fixture.schema.json"
RUNTIMES_MD = test_helpers.SKILL_DIR / "references" / "runtimes.md"
EXPECTED_IDS = {
  "rt-claude-code",
  "rt-antigravity-ide",
  "rt-antigravity-managed-agent",
  "rt-codex-cli",
  "rt-codex-cloud-no-network",
  "rt-gemini-cli",
  "rt-cursor",
  "rt-windsurf",
  "rt-copilot-vscode",
  "rt-copilot-coding-agent",
  "rt-cline",
  "rt-roo",
  "rt-kiro",
  "rt-openhands",
  "rt-gemini-enterprise-webchat",
}
UNVERIFIED_EXPECTED = {
  "rt-antigravity-ide",
  "rt-antigravity-managed-agent",
  "rt-cursor",
  "rt-copilot-vscode",
  "rt-cline",
  "rt-roo",
  "rt-kiro",
  "rt-gemini-enterprise-webchat",
}


def _fixture_paths() -> list[pathlib.Path]:
  """Returns sorted runtime fixture JSON paths."""
  return sorted(FIXTURE_DIR.glob("rt-*.json"))


def _load_json(path: pathlib.Path) -> dict[str, Any]:
  """Reads and parses a JSON file."""
  return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
  """Loads ``fixture.schema.json`` once per module."""
  return _load_json(SCHEMA_PATH)


def test_fifteen_fixtures_present() -> None:
  paths = _fixture_paths()
  ids = {_load_json(path)["id"] for path in paths}
  assert ids == EXPECTED_IDS, sorted(ids ^ EXPECTED_IDS)
  assert len(paths) == 15


@pytest.mark.parametrize("path", _fixture_paths(), ids=lambda item: item.stem)
def test_fixture_validates_against_schema(
  path: pathlib.Path, schema: dict[str, Any]
) -> None:
  fixture = _load_json(path)
  jsonschema.validate(fixture, schema, cls=jsonschema.Draft202012Validator)
  assert fixture["id"] == path.stem
  assert fixture["notes"].strip()
  assert fixture["expected_first_action"].strip()


@pytest.mark.parametrize("path", _fixture_paths(), ids=lambda item: item.stem)
def test_expected_path_matches_rules(path: pathlib.Path) -> None:
  fixture = _load_json(path)
  assert detect_runtime.resolve(fixture) == fixture["expected_path"], fixture[
    "id"
  ]
  capability = fixture.get("expected_capability_path", fixture["expected_path"])
  assert detect_runtime.detect(fixture["tools"]) == capability, fixture["id"]
  if fixture["expected_path"] == "NONE" and capability != "NONE":
    assert fixture["filesystem"].get("has_network") is False
    assert "network-absent" in fixture["expected_detection_signals"]


@pytest.mark.parametrize("path", _fixture_paths(), ids=lambda item: item.stem)
def test_detection_signals_are_consistent(path: pathlib.Path) -> None:
  fixture = _load_json(path)
  computed = set(
    detect_runtime.signals(fixture["tools"], fixture.get("filesystem"))
  )
  declared = set(fixture["expected_detection_signals"])
  assert declared == computed, (
    f"{fixture['id']}: declared {sorted(declared)} computed {sorted(computed)}"
  )


@pytest.mark.parametrize("path", _fixture_paths(), ids=lambda item: item.stem)
def test_unverified_flags_and_no_internal_refs(path: pathlib.Path) -> None:
  fixture = _load_json(path)
  text = json.dumps(fixture)
  if fixture["id"] in UNVERIFIED_EXPECTED:
    assert "UNVERIFIED" in text, (
      f"{fixture['id']} must carry its UNVERIFIED flags in notes"
    )
  for pat, label in skill_lint.INTERNAL_PATTERNS:
    assert not pat.search(text), (
      f"{fixture['id']}: internal reference {label} ({pat.pattern!r})"
    )


def test_detection_rules_precedence() -> None:
  shell = [{"name": "Bash", "kind": "shell"}]
  media = [
    {"name": "image_tool", "kind": "image_gen"},
    {"name": "video_tool", "kind": "video_gen"},
  ]
  xfer = [{"name": "transfer_to_agent", "kind": "agent_transfer"}]
  assert detect_runtime.detect(xfer) == "A"
  assert detect_runtime.detect(xfer + shell) == "C"
  assert detect_runtime.detect(shell + media) == "B"
  assert detect_runtime.detect(shell + media[:1]) == "C"
  assert detect_runtime.detect(shell) == "C"
  assert detect_runtime.detect([]) == "NONE"
  assert detect_runtime.detect([{"name": "Read", "kind": "file_read"}]) == (
    "NONE"
  )
  assert (
    detect_runtime.detect([{"name": "videogen_agent", "kind": "other"}]) == "A"
  )
  assert detect_runtime.detect([{"name": "gen_video", "kind": "other"}]) == "A"


@pytest.mark.parametrize("alias", sorted(detect_runtime.SHELL_ALIASES))
def test_every_alias_counts_as_shell(alias: str) -> None:
  assert detect_runtime.detect([{"name": alias, "kind": "other"}]) == "C"


def test_alias_table_matches_spec() -> None:
  assert detect_runtime.SHELL_ALIASES == {
    "Bash",
    "run_shell_command",
    "shell",
    "exec_command",
    "run_terminal_cmd",
    "run_command",
    "execute_command",
    "run_in_terminal",
    "execute_bash",
    "executeBash",
    "runTerminalCommand",
    "code_execution",
  }
  assert detect_runtime.VIDEO_AGENT_NAMES == {"videogen_agent", "gen_video"}


@pytest.mark.parametrize(
  ("fixture_name", "extra_args", "expected"),
  [
    ("rt-claude-code.json", [], "C"),
    ("rt-gemini-enterprise-webchat.json", [], "A"),
    ("rt-codex-cloud-no-network.json", [], "NONE"),
    ("rt-codex-cloud-no-network.json", ["--capability"], "C"),
  ],
)
def test_cli_prints_expected_letter(
  fixture_name: str, extra_args: list[str], expected: str
) -> None:
  proc = test_helpers.run_py(
    test_helpers.BENCH_DIR / "detect_runtime.py",
    [*extra_args, str(FIXTURE_DIR / fixture_name)],
  )
  assert proc.returncode == 0, proc.stderr
  assert proc.stdout.strip() == expected


def test_cli_rejects_unreadable_fixture(tmp_path: pathlib.Path) -> None:
  proc = subprocess.run(
    [
      sys.executable,
      str(test_helpers.BENCH_DIR / "detect_runtime.py"),
      str(tmp_path / "missing.json"),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc.returncode == 2
  assert "cannot read" in proc.stderr


def test_runtimes_reference_lists_every_alias() -> None:
  test_helpers.require_file(str(RUNTIMES_MD.relative_to(test_helpers.ROOT)))
  text = RUNTIMES_MD.read_text(encoding="utf-8")
  missing = [
    alias for alias in sorted(detect_runtime.SHELL_ALIASES) if alias not in text
  ]
  assert not missing, f"references/runtimes.md lacks shell aliases: {missing}"
  for name in ("transfer_to_agent", "videogen_agent", "gen_video"):
    assert name in text, name
  for env_name in (
    "Claude Code",
    "Antigravity",
    "Codex",
    "Gemini CLI",
    "Cursor",
    "Windsurf",
    "Copilot",
  ):
    assert env_name in text, env_name


def test_skill_md_describes_capability_detection() -> None:
  skill_md = (test_helpers.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
  assert "references/runtimes.md" in skill_md
  assert "<SKILL_DIR>" in skill_md
