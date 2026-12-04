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
"""Tests for ``benchmarks/skill_lint.py`` on synthetic packages and the tree.

skill-lint: allow-internal-patterns (writes deliberately bad test fixtures)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
import zipfile
from typing import Any

import pytest

import skill_lint
import test_helpers

HEADER = (
  "# Copyright 2026 Google LLC\n"
  "#\n"
  '# Licensed under the Apache License, Version 2.0 (the "License");\n'
  "# you may not use this file except in compliance with the License.\n"
)
GOOD_README = (
  "# demo\n\nThis is not an officially supported Google product.\n\n"
  "Cost: every --execute run makes paid Vertex AI calls; dry-run is the "
  "default.\n\n"
  "Supported on Linux and macOS; Windows is untested.\n\n"
  "Run `gcloud auth application-default set-quota-project <id>` once.\n"
)
GOOD_REGISTRY = {
  "version": "2026-11-20",
  "models": [
    {
      "id": "img-1",
      "kind": "image",
      "api": "generate_content_image",
      "status": "active",
      "default": True,
      "last_verified": "2026-11-20",
    },
    {
      "id": "img-0",
      "kind": "image",
      "api": "generate_images",
      "status": "retired",
      "replacement": "img-1",
    },
    {
      "id": "vid-1",
      "kind": "video",
      "api": "generate_videos",
      "status": "active",
      "default": True,
      "last_verified": "2026-11-20",
    },
  ],
}


_DEFAULT_REGISTRY = object()


def _make_package(
  tmp_path: pathlib.Path,
  name: str = "demo-skill",
  frontmatter: str | None = None,
  body: str = "",
  readme: str | None = GOOD_README,
  registry: object = _DEFAULT_REGISTRY,
  extra_files: dict[str, str] | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
  """Creates a synthetic skill package tree under ``tmp_path``."""
  if registry is _DEFAULT_REGISTRY:
    registry = GOOD_REGISTRY
  pkg = tmp_path / "pkg"
  skill = pkg / name
  (skill / "scripts").mkdir(parents=True)
  (skill / "references").mkdir()
  fm_block = (
    frontmatter
    if frontmatter is not None
    else (
      f"---\nname: {name}\n"
      "description: Use when asked for a demo. Produces a demo.\n"
      'license: Apache-2.0\nmetadata:\n  version: "1.0.0"\n---\n'
    )
  )
  (skill / "SKILL.md").write_text(
    fm_block
    + "# Demo\n\nSee references/guide.md and scripts/tool.py.\n"
    + body,
    encoding="utf-8",
  )
  (skill / "references" / "guide.md").write_text("# guide\n", encoding="utf-8")
  (skill / "scripts" / "tool.py").write_text(
    HEADER + "print('hi')\n", encoding="utf-8"
  )
  if registry is not None:
    (skill / "scripts" / "model_registry.json").write_text(
      json.dumps(registry), encoding="utf-8"
    )
  if readme is not None:
    (pkg / "README.md").write_text(readme, encoding="utf-8")
  for rel, content in (extra_files or {}).items():
    target = pkg / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
  return pkg, skill


def _run_lint(skill: pathlib.Path, **kwargs: Any) -> skill_lint.Findings:
  """Runs ``skill_lint.lint`` with deterministic date and dry-run disabled."""
  kwargs.setdefault("run_dry_run", False)
  kwargs.setdefault("today", dt.date(2026, 11, 23))
  return skill_lint.lint(skill, **kwargs)


def _messages(findings: skill_lint.Findings, code: str) -> str:
  """Joins all finding messages for ``code``."""
  return "\n".join(
    msg for _, item_code, msg in findings.items if item_code == code
  )


def test_minimal_good_package_passes(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path)
  findings = _run_lint(skill)
  assert findings.fails == 0, [
    item for item in findings.items if item[0] == "FAIL"
  ]
  assert "PD-01" in findings.codes("SKIP")
  assert {
    "FM-01",
    "FM-02",
    "FM-03",
    "FM-04",
    "FM-05",
    "SZ-01",
    "SZ-02",
    "TX-01",
    "TX-02",
    "TX-03",
    "TX-04",
    "PK-01",
    "PK-02",
    "PD-03",
    "PD-04",
  } <= set(findings.codes("PASS"))


def test_name_mismatch_and_bad_description_fail(
  tmp_path: pathlib.Path,
) -> None:
  _, skill = _make_package(
    tmp_path,
    frontmatter=(
      "---\nname: Other_Name\ndescription: ''\nmetadata:\n  version: 1\n---\n"
    ),
  )
  findings = _run_lint(skill)
  assert {"FM-02", "FM-03", "FM-05"} <= set(findings.codes("FAIL"))


def test_unknown_key_warns_and_compatibility_limit(
  tmp_path: pathlib.Path,
) -> None:
  frontmatter = (
    "---\nname: demo-skill\ndescription: d\nfoo: bar\n"
    f"compatibility: {'x' * 501}\n---\n"
  )
  _, skill = _make_package(tmp_path, frontmatter=frontmatter)
  findings = _run_lint(skill)
  assert "FM-04" in findings.codes("WARN")
  assert "FM-05" in findings.codes("FAIL")


def test_missing_frontmatter_fails(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path, frontmatter="no frontmatter here\n")
  assert "FM-01" in _run_lint(skill).codes("FAIL")


def test_skill_md_too_long_fails(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path, body="line\n" * 600)
  assert "SZ-01" in _run_lint(skill).codes("FAIL")
  assert "SZ-01" in _run_lint(skill, max_lines=1000).codes("PASS")


def test_emoji_fails(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path, body="Great \U0001f600 job\n")
  findings = _run_lint(skill)
  assert "TX-01" in findings.codes("FAIL")
  assert "U+1F600" in _messages(findings, "TX-01")


@pytest.mark.parametrize(
  "snippet",
  [
    "path /Users/alice/work",
    "path /home/bob/repo",
    "path /usr/local/org/home/dev/file",
    "host host.corp.example.com",
    "https://wiki.internal.example.com/docs",
    "service app.intranet",
    "portal corp.example.com",
  ],
)
def test_internal_references_fail(tmp_path: pathlib.Path, snippet: str) -> None:
  _, skill = _make_package(tmp_path, body=snippet + "\n")
  findings = _run_lint(skill)
  assert "TX-02" in findings.codes("FAIL"), snippet


def test_custom_internal_terms_fail(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(
    tmp_path, body="see internal-codename-42 for details\n"
  )
  assert "TX-02" not in _run_lint(skill).codes("FAIL")
  findings = _run_lint(skill, internal_terms=("internal-codename-42",))
  assert "TX-02" in findings.codes("FAIL")
  assert "internal-codename-42" in _messages(findings, "TX-02")
  proc = test_helpers.run_py(
    test_helpers.BENCH_DIR / "skill_lint.py",
    [
      str(skill),
      "--no-dry-run-check",
      "--today",
      "2026-11-23",
      "--internal-terms",
      "internal-codename-42",
    ],
  )
  assert proc.returncode == 1
  assert "FAIL TX-02:" in proc.stdout


@pytest.mark.parametrize(
  "snippet",
  [
    "gemini-omni-1.2-flash is the successor",
    "gemini-3-pro-image and lyria-3-clip-preview are public",
    "veo-3.1-fast-generate-001 with generate_audio off",
    "/usr/bin/python3",
    "TODO(owner): revisit later",
    "acmecorp.example",
    "https://example.com/internal/docs",
    "https://corporate.example.com/about",
  ],
)
def test_public_ids_and_lookalikes_are_not_flagged(
  tmp_path: pathlib.Path, snippet: str
) -> None:
  _, skill = _make_package(tmp_path, body=snippet + "\n")
  findings = _run_lint(skill)
  assert "TX-02" not in findings.codes("FAIL"), (
    snippet,
    _messages(findings, "TX-02"),
  )


def test_exempt_marker_skips_internal_scan(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(
    tmp_path,
    extra_files={
      "tests/test_x.py": (
        HEADER
        + "# skill-lint: allow-internal-patterns\n"
        + "X = 'wiki.internal.example.com'\n"
      )
    },
  )
  findings = _run_lint(skill)
  assert "TX-02" not in findings.codes("FAIL")
  assert "exempt" in _messages(findings, "TX-02")


def test_brand_terms_warn(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(
    tmp_path,
    body="Example brand: example-brand coffee at example-brand.example\n",
  )
  findings = _run_lint(skill, brand_terms=("example-brand",))
  assert "TX-04" in findings.codes("WARN")
  assert "TX-04" not in findings.codes("FAIL")
  clean_findings = _run_lint(skill, brand_terms=("acmecorp",))
  assert "TX-04" in clean_findings.codes("PASS")
  default_findings = _run_lint(skill)
  assert "TX-04" in default_findings.codes("PASS")


def test_unresolved_reference_fails(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path, body="Also read references/missing.md\n")
  findings = _run_lint(skill)
  assert "TX-03" in findings.codes("FAIL")
  assert "references/missing.md" in _messages(findings, "TX-03")


def test_pycache_and_media_fail(tmp_path: pathlib.Path) -> None:
  pkg, skill = _make_package(tmp_path)
  (skill / "scripts" / "__pycache__").mkdir()
  (skill / "scripts" / "__pycache__" / "tool.cpython-313.pyc").write_bytes(
    b"\x00"
  )
  (pkg / "tests").mkdir()
  (pkg / "tests" / "clip.mp4").write_bytes(b"\x00\x00")
  findings = _run_lint(skill)
  msgs = _messages(findings, "PK-01")
  assert "PK-01" in findings.codes("FAIL")
  assert "__pycache__" in msgs
  assert "clip.mp4" in msgs


def test_missing_header_fails(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(
    tmp_path,
    extra_files={
      "install.sh": "#!/bin/sh\necho hi\n",
      "benchmarks/x.py": "print(1)\n",
    },
  )
  findings = _run_lint(skill)
  msgs = _messages(findings, "PK-02")
  assert "PK-02" in findings.codes("FAIL")
  assert "install.sh" in msgs
  assert "benchmarks/x.py" in msgs


def test_zip_rules(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path)
  good = tmp_path / "good.zip"
  with zipfile.ZipFile(good, "w") as archive:
    archive.writestr("SKILL.md", "---\nname: demo-skill\n---\n")
    archive.writestr("scripts/tool.py", "print(1)\n")
  assert "PK-03" in _run_lint(skill, zip_path=good).codes("PASS")

  nested = tmp_path / "nested.zip"
  with zipfile.ZipFile(nested, "w") as archive:
    archive.writestr("demo-skill/SKILL.md", "x")
    archive.writestr("demo-skill/scripts/__pycache__/t.pyc", "x")
  nested_findings = _run_lint(skill, zip_path=nested)
  assert "PK-03" in nested_findings.codes("FAIL")
  assert "archive root" in _messages(nested_findings, "PK-03")

  missing_findings = _run_lint(skill, zip_path=tmp_path / "absent.zip")
  assert "PK-03" in missing_findings.codes("FAIL")
  assert "does not exist" in _messages(missing_findings, "PK-03")
  assert "PK-03" in _run_lint(skill).codes("SKIP")


def test_readme_rules(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path, readme="# demo\nnothing here\n")
  findings = _run_lint(skill)
  msgs = _messages(findings, "PD-03")
  assert "PD-03" in findings.codes("FAIL")
  for label in ("disclaimer", "cost", "platform", "quota-project"):
    assert label in msgs, label
  _, skill_no_readme = _make_package(tmp_path / "b", readme=None)
  assert "PD-03" in _run_lint(skill_no_readme).codes("FAIL")


def test_registry_rules(tmp_path: pathlib.Path) -> None:
  retired_default = json.loads(json.dumps(GOOD_REGISTRY))
  retired_default["models"][0]["status"] = "retired"
  _, skill_a = _make_package(tmp_path / "a", registry=retired_default)
  findings_a = _run_lint(skill_a)
  assert "PD-04" in findings_a.codes("FAIL")
  assert "retired default" in _messages(findings_a, "PD-04")

  no_api = json.loads(json.dumps(GOOD_REGISTRY))
  del no_api["models"][2]["api"]
  del no_api["models"][2]["last_verified"]
  _, skill_b = _make_package(tmp_path / "b", registry=no_api)
  msgs = _messages(_run_lint(skill_b), "PD-04")
  assert "lacks api" in msgs
  assert "lacks last_verified" in msgs

  _, skill_c = _make_package(tmp_path / "c", registry=GOOD_REGISTRY)
  findings_c = _run_lint(skill_c, today=dt.date(2027, 6, 1))
  assert "PD-04" in findings_c.codes("WARN")
  assert "PD-04" not in findings_c.codes("FAIL")

  _, skill_d = _make_package(tmp_path / "d", registry=None)
  assert "PD-04" in _run_lint(skill_d).codes("FAIL")


def test_project_id_detection(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(tmp_path)
  gen = skill / "scripts" / "generate_ad_spot_vertex.py"
  gen.write_text(
    HEADER + "P = 'projects/my-real-project-123/locations'\n"
    "X = '--dry-run --execute'\n",
    encoding="utf-8",
  )
  findings = _run_lint(skill)
  assert "PD-02" in findings.codes("FAIL")


def test_cli_output_format_and_exit(tmp_path: pathlib.Path) -> None:
  _, skill = _make_package(
    tmp_path, body="see https://wiki.internal.example.com/leak\n"
  )
  proc = test_helpers.run_py(
    test_helpers.BENCH_DIR / "skill_lint.py",
    [str(skill), "--no-dry-run-check", "--today", "2026-11-23"],
  )
  assert proc.returncode == 1
  lines = proc.stdout.strip().splitlines()
  line_re = re.compile(
    r"^(PASS|FAIL|WARN|SKIP) [A-Z]{2}-\d{2}: .+$|^SUMMARY fails=\d+ warns=\d+$"
  )
  assert all(line_re.match(line) for line in lines), lines
  assert lines[-1].startswith("SUMMARY fails=")
  assert any(line.startswith("FAIL TX-02") for line in lines)


def test_real_tree_prints_rule_lines() -> None:
  proc = test_helpers.run_py(
    test_helpers.BENCH_DIR / "skill_lint.py", [str(test_helpers.SKILL_DIR)]
  )
  seen = {
    line.split()[1].rstrip(":")
    for line in proc.stdout.splitlines()
    if line.split(" ", 1)[0] in {"PASS", "FAIL", "WARN", "SKIP"}
  }
  expected = {
    "FM-01",
    "FM-02",
    "FM-03",
    "FM-04",
    "FM-05",
    "SZ-01",
    "SZ-02",
    "TX-01",
    "TX-02",
    "TX-03",
    "TX-04",
    "PK-01",
    "PK-02",
    "PK-03",
    "PD-01",
    "PD-02",
    "PD-03",
    "PD-04",
  }
  for code in sorted(expected):
    assert code in seen, code
  assert "Traceback" not in proc.stderr


def test_real_tree_passes_lint() -> None:
  proc = test_helpers.run_py(
    test_helpers.BENCH_DIR / "skill_lint.py", [str(test_helpers.SKILL_DIR)]
  )
  fails = [line for line in proc.stdout.splitlines() if line.startswith("FAIL")]
  assert proc.returncode == 0, "\n".join(fails)
  assert not fails, "\n".join(fails)


def test_skill_md_hygiene() -> None:
  text = (test_helpers.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
  assert "/workspace/" not in text
  assert "allowed-tools" not in text.split("---")[1]
  assert text.isascii(), "SKILL.md must use ASCII punctuation"
  assert len(text.splitlines()) <= 200


def test_standalone_skill_lint_without_dontwritebytecode_passes_pk01() -> None:
  env = dict(os.environ)
  env.pop("PYTHONDONTWRITEBYTECODE", None)
  proc = subprocess.run(
    [
      sys.executable,
      str(test_helpers.BENCH_DIR / "skill_lint.py"),
      str(test_helpers.SKILL_DIR),
      "--no-dry-run-check",
    ],
    capture_output=True,
    text=True,
    check=False,
    env=env,
    timeout=60,
  )
  assert proc.returncode == 0, proc.stdout + proc.stderr
  assert "PASS PK-01" in proc.stdout
  assert not (test_helpers.SCRIPTS_DIR / "__pycache__").exists()


def test_tx03_checks_skill_dir_prefixed_script_refs(
  tmp_path: pathlib.Path,
) -> None:
  _, skill = _make_package(
    tmp_path,
    body='Run `python3 "<SKILL_DIR>/scripts/does_not_exist.py"` first.\n',
  )
  findings = _run_lint(skill)
  assert "TX-03" in findings.codes("FAIL")
  assert "scripts/does_not_exist.py" in _messages(findings, "TX-03")


def test_eval_cases_match_rubric_dimensions() -> None:
  evals_dir = test_helpers.BENCH_DIR / "evals"
  storyboard_dims = {
    match.group(1)
    for match in re.finditer(
      r"^\|\s*([a-z0-9_]+)\s*\|",
      (evals_dir / "storyboard_rubric.md").read_text(encoding="utf-8"),
      re.MULTILINE,
    )
  }
  runtime_dims = {
    match.group(1)
    for match in re.finditer(
      r"^\|\s*([a-z0-9_]+)(?:\s*\([^)]+\))?\s*\|",
      (evals_dir / "runtime_detection_rubric.md").read_text(encoding="utf-8"),
      re.MULTILINE,
    )
  }
  all_dims = storyboard_dims | runtime_dims
  assert "voiceover_word_budget" in storyboard_dims
  for case_path in sorted((evals_dir / "cases").glob("*.json")):
    case = json.loads(case_path.read_text(encoding="utf-8"))
    dims = case.get("rubric_dimensions") or []
    assert dims, case_path.name
    unknown = set(dims) - all_dims
    assert not unknown, f"{case_path.name} has unknown rubric dims: {unknown}"
