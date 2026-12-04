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
"""Static conformance lint for the scene-machine Agent Skills package.

Prints one ``PASS|FAIL|WARN|SKIP <CODE>: <message>`` line per finding and a
``SUMMARY fails=N warns=M`` line; exits 1 when anything FAILed.

  FM-01  frontmatter parses as YAML with a closing ``---``
  FM-02  name matches ``^[a-z0-9]+(-[a-z0-9]+)*$``, <= 64 chars, matches dir
  FM-03  description non-empty, <= 1024 chars
  FM-04  only known top-level keys (name, description, license, allowed-tools,
         compatibility, metadata) - WARN otherwise
  FM-05  metadata values are strings; compatibility <= 500 chars
  SZ-01  SKILL.md <= 500 lines (WARN above 35 000-byte internal soft limit)
  SZ-02  body <= 5000 words (WARN)
  TX-01  no emoji code points in any text file (box drawing allowed)
  TX-02  no internal references: local workstation home paths, private or
         corporate hostnames, or custom ``--internal-terms``. Public model ids
         are never flagged. Files with ``skill-lint: allow-internal-patterns``
         are exempt.
  TX-03  every references/, scripts/, assets/ path in SKILL.md resolves
  TX-04  no configured third-party brand terms (``--brand-terms``) - WARN
  PK-01  no __pycache__, .pyc, .DS_Store, venvs or media binaries in the package
  PK-02  Apache-2.0 header in every .py and .sh
  PK-03  with ``--zip``: archive exists, SKILL.md at root, scripts/, no junk
  PD-01  generator offers --dry-run/--execute, dry-run is default without SDK
  PD-02  no hard-coded GCP project ids in scripts/
  PD-03  README contains disclaimer, cost note, platform & quota-project notes
  PD-04  model_registry.json: no retired default, api + last_verified present
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterable

import yaml

sys.dont_write_bytecode = True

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

# skill-lint: allow-internal-patterns (defines the patterns it searches for)

KNOWN_KEYS = frozenset(
  {
    "name",
    "description",
    "license",
    "allowed-tools",
    "compatibility",
    "metadata",
  }
)
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
EXEMPT_MARKER = "skill-lint: allow-internal-patterns"
INTERNAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
  (
    re.compile(
      r"(?:/Users|/home|/usr/local/[A-Za-z0-9_-]+/home)/[A-Za-z0-9._-]+"
    ),
    "local workstation home path",
  ),
  (
    re.compile(
      r"(?i)\b(?:[a-z0-9-]+\.(?:corp|internal|intranet|localdomain)"
      r"(?:\.[a-z]{2,})?|corp\.[a-z0-9-]+\.[a-z]{2,})\b"
    ),
    "private/corporate hostname",
  ),
)
DEFAULT_BRAND_TERMS: tuple[str, ...] = ()
BINARY_EXT = frozenset(
  {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".wav",
    ".mp3",
    ".aac",
    ".m4a",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".zip",
    ".tar",
    ".gz",
  }
)
TEXT_EXT = frozenset(
  {
    ".md",
    ".py",
    ".json",
    ".txt",
    ".yaml",
    ".yml",
    ".toml",
    ".cfg",
    ".ini",
    ".sh",
    ".txtpb",
  }
)
TEXT_NAMES = frozenset(
  {"Makefile", "NOTICE", "LICENSE", "CONTRIBUTING", ".gitignore"}
)
SKIP_DIRS = frozenset(
  {
    "dist",
    ".git",
    ".pytest-tmp",
    ".pytest_cache",
    ".ruff_cache",
    ".scene_machine",
    ".venv",
    "venv",
  }
)
README_RULES = (
  (
    re.compile(r"This is not an officially supported Google product\."),
    "OSS disclaimer sentence",
  ),
  (re.compile(r"(?i)\bcost\b"), "cost note"),
  (re.compile(r"Linux and macOS"), "platform statement"),
  (re.compile(r"set-quota-project"), "ADC quota-project note"),
)
PROJECT_ID_RE = re.compile(
  r"project\s*=\s*[\"'][a-z][a-z0-9-]{4,}[\"']|projects/[a-z][a-z0-9-]{4,}/"
)
HEADER_TOKENS = ("Licensed under the Apache License, Version 2.0", "Copyright")
REGISTRY_MAX_AGE_DAYS = 180
ZIP_MAX_BYTES = 10 * 1024 * 1024

FALLBACK_STORYBOARD = {
  "brandName": "NordicGlow",
  "language": "en-US",
  "aspectRatio": "16:9",
  "totalDurationSeconds": 30,
  "brandPalette": {
    "backgroundHex": "#0F172A",
    "primaryAccentHex": "#38BDF8",
    "secondaryAccentHex": "#F59E0B",
    "textLightHex": "#F8FAFC",
  },
  "endcardSpec": {
    "enabled": True,
    "headline": "Reveal Your Natural Radiance",
    "ctaText": "Discover More",
    "ctaUrl": "nordicglow.example",
  },
  "audioSpec": {
    "voiceoverScript": (
      "Cold mornings leave skin feeling tired and tight. Meet NordicGlow "
      "Radiant Renewal Serum, made with wild Arctic cloudberries and pure "
      "hyaluronic acid. One drop delivers deep, lasting hydration and "
      "restores a luminous, balanced glow in twenty-four hours. "
      "Dermatologically tested, fragrance free, and gentle enough for every "
      "morning. Reveal your natural radiance today with NordicGlow."
    ),
    "musicPrompt": (
      "Modern Scandinavian ambient pop commercial soundtrack, warm synth "
      "arpeggios, instrumental."
    ),
  },
  "shots": [
    {
      "shotIndex": index,
      "abcdStage": stage,
      "durationSeconds": 6,
      "visualPrompt": (
        f"Scene {index}: clean commercial cinema frame with no overlaid text."
      ),
      "motionPrompt": (
        "[VISUAL ANCHOR LOCK] product stays fixed. "
        "[CAMERA TRAJECTORY] Slow Dolly Push-In. "
        "[LIGHTING & MICRO-PHYSICS] warm light drifts gently."
      ),
      "typoOverlay": {"headline": f"Headline {index}", "subtext": "Subtext"},
    }
    for index, stage in enumerate(
      ["Attract", "Brand", "Connect", "Proof", "Direct"], start=1
    )
  ],
}


class Findings:
  """Accumulates structured PASS, FAIL, WARN, and SKIP lint findings."""

  def __init__(self) -> None:
    """Initialises an empty findings list."""
    self.items: list[tuple[str, str, str]] = []

  def add(self, level: str, code: str, message: str) -> None:
    """Appends one finding record.

    Args:
      level: Severity string (``PASS``, ``FAIL``, ``WARN``, or ``SKIP``).
      code: Rule code such as ``FM-01`` or ``TX-02``.
      message: Human-readable finding details.
    """
    self.items.append((level, code, message))

  def fail(self, code: str, message: str) -> None:
    """Records a ``FAIL`` finding."""
    self.add("FAIL", code, message)

  def warn(self, code: str, message: str) -> None:
    """Records a ``WARN`` finding."""
    self.add("WARN", code, message)

  def ok(self, code: str, message: str) -> None:
    """Records a ``PASS`` finding."""
    self.add("PASS", code, message)

  def skip(self, code: str, message: str) -> None:
    """Records a ``SKIP`` finding."""
    self.add("SKIP", code, message)

  @property
  def fails(self) -> int:
    """Returns the total count of ``FAIL`` items."""
    return sum(1 for level, _, _ in self.items if level == "FAIL")

  @property
  def warns(self) -> int:
    """Returns the total count of ``WARN`` items."""
    return sum(1 for level, _, _ in self.items if level == "WARN")

  def codes(self, level: str) -> list[str]:
    """Returns sorted unique rule codes matching ``level``.

    Args:
      level: Severity filter string.

    Returns:
      Sorted list of rule codes.
    """
    return sorted({code for lvl, code, _ in self.items if lvl == level})


def iter_files(root: pathlib.Path) -> Iterable[pathlib.Path]:
  """Yields all files under ``root`` while skipping ignored build directories.

  Args:
    root: Root directory to traverse.

  Yields:
    Deterministic sorted file paths.
  """
  for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
    for filename in sorted(filenames):
      yield pathlib.Path(dirpath) / filename


def is_text(path: pathlib.Path) -> bool:
  """Returns True when ``path`` has a text file extension or known filename.

  Args:
    path: File path to classify.

  Returns:
    True when the file should be scanned as UTF-8 text.
  """
  return path.suffix.lower() in TEXT_EXT or path.name in TEXT_NAMES


def relative_label(path: pathlib.Path, root: pathlib.Path) -> str:
  """Formats ``path`` relative to ``root`` when possible.

  Args:
    path: Target file path.
    root: Base directory.

  Returns:
    Relative path string, or ``str(path)`` if outside ``root``.
  """
  try:
    return str(path.relative_to(root))
  except ValueError:
    return str(path)


# ---------------------------------------------------------------------------
# Rule groups
# ---------------------------------------------------------------------------
def lint_frontmatter(
  findings: Findings, root: pathlib.Path, max_lines: int
) -> str | None:
  """Validates ``SKILL.md`` YAML frontmatter (FM-01..05) and size (SZ-01..02).

  Args:
    findings: Findings collector.
    root: Skill directory containing ``SKILL.md``.
    max_lines: Maximum permitted line count for ``SKILL.md``.

  Returns:
    Full text of ``SKILL.md`` when readable, else ``None``.
  """
  skill_md = root / "SKILL.md"
  if not skill_md.is_file():
    findings.fail("FM-01", f"{skill_md} missing")
    return None
  text = skill_md.read_text(encoding="utf-8")
  match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.DOTALL)
  if not match:
    findings.fail("FM-01", "frontmatter block not found or not closed")
    return text
  try:
    frontmatter = yaml.safe_load(match.group(1)) or {}
  except yaml.YAMLError as exc:
    findings.fail("FM-01", f"frontmatter YAML error: {exc}")
    return text
  if not isinstance(frontmatter, dict):
    findings.fail("FM-01", "frontmatter is not a mapping")
    return text
  findings.ok("FM-01", "frontmatter parses")

  name = str(frontmatter.get("name", "") or "")
  if NAME_RE.match(name) and len(name) <= 64 and name == root.name:
    findings.ok("FM-02", f"name '{name}' valid and equals the directory")
  elif not NAME_RE.match(name) or len(name) > 64:
    findings.fail("FM-02", f"name '{name}' invalid (kebab-case, <= 64 chars)")
  else:
    findings.fail("FM-02", f"name '{name}' != directory '{root.name}'")

  desc = str(frontmatter.get("description", "") or "")
  if desc.strip() and len(desc) <= 1024:
    findings.ok("FM-03", f"description {len(desc)} chars")
  else:
    findings.fail("FM-03", f"description empty or > 1024 chars ({len(desc)})")

  unknown = sorted(set(frontmatter) - KNOWN_KEYS)
  if unknown:
    findings.warn(
      "FM-04", f"unknown frontmatter keys {unknown} (ignored by most runtimes)"
    )
  else:
    findings.ok("FM-04", "only known frontmatter keys")

  meta = frontmatter.get("metadata") or {}
  bad_meta = (
    [key for key, val in meta.items() if not isinstance(val, str)]
    if isinstance(meta, dict)
    else ["metadata"]
  )
  compat = frontmatter.get("compatibility")
  if bad_meta:
    findings.fail("FM-05", f"metadata values must be strings: {bad_meta}")
  elif compat is not None and len(str(compat)) > 500:
    findings.fail(
      "FM-05", f"compatibility is {len(str(compat))} chars (max 500)"
    )
  else:
    suffix = "; compatibility <= 500 chars" if compat else ""
    findings.ok("FM-05", f"metadata values are strings{suffix}")

  line_count = len(text.splitlines())
  byte_count = len(text.encode("utf-8"))
  if line_count > max_lines:
    findings.fail("SZ-01", f"SKILL.md has {line_count} lines (> {max_lines})")
  elif byte_count > 35000:
    findings.warn(
      "SZ-01",
      f"SKILL.md {line_count} lines, {byte_count} bytes "
      "(> 35000-byte internal soft limit)",
    )
  else:
    findings.ok("SZ-01", f"SKILL.md {line_count} lines, {byte_count} bytes")
  word_count = len(text[match.end() :].split())
  if word_count <= 5000:
    findings.ok("SZ-02", f"body {word_count} words")
  else:
    findings.warn("SZ-02", f"body {word_count} words (> 5000)")
  return text


def lint_text_files(
  findings: Findings,
  package_root: pathlib.Path,
  brand_terms: tuple[str, ...],
  internal_terms: tuple[str, ...],
) -> None:
  """Scans all text files for emojis (TX-01), leaks (TX-02), and brands (TX-04).

  Args:
    findings: Findings collector.
    package_root: Root directory of the skill package.
    brand_terms: Optional third-party brand names to warn on.
    internal_terms: Optional custom internal strings to reject.
  """
  emoji_hits: list[str] = []
  internal_hits: list[str] = []
  brand_hits: list[str] = []
  exempt: list[str] = []
  scanned = 0
  for path in iter_files(package_root):
    if not is_text(path):
      continue
    scanned += 1
    try:
      text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
      continue
    rel_path = relative_label(path, package_root)
    is_exempt = EXEMPT_MARKER in text
    if is_exempt:
      exempt.append(rel_path)
    for line_num, line in enumerate(text.splitlines(), start=1):
      if any(skill_common.is_emoji(ch) for ch in line):
        codepoints = ",".join(
          f"U+{ord(ch):04X}" for ch in line if skill_common.is_emoji(ch)
        )
        emoji_hits.append(f"{rel_path}:{line_num} {codepoints}")
      if is_exempt:
        continue
      lower_line = line.lower()
      for term in brand_terms:
        if term and term.lower() in lower_line:
          brand_hits.append(f"{rel_path}:{line_num} '{term}'")
      for pattern, label in INTERNAL_PATTERNS:
        if pattern.search(line):
          internal_hits.append(
            f"{rel_path}:{line_num} {label}: {line.strip()[:100]}"
          )
      for term in internal_terms:
        if term and term in line:
          internal_hits.append(f"{rel_path}:{line_num} internal term '{term}'")
  if emoji_hits:
    for hit in emoji_hits[:20]:
      findings.fail("TX-01", f"emoji in {hit}")
  else:
    findings.ok("TX-01", f"no emoji in {scanned} text files")
  if internal_hits:
    for hit in internal_hits[:40]:
      findings.fail("TX-02", hit)
  else:
    note = (
      f" ({len(exempt)} file(s) exempt by marker: {', '.join(exempt)})"
      if exempt
      else ""
    )
    findings.ok(
      "TX-02", f"no internal references in {scanned} text files{note}"
    )
  if brand_hits:
    for hit in brand_hits[:20]:
      findings.warn("TX-04", f"third-party brand in {hit}")
  elif brand_terms:
    findings.ok(
      "TX-04", f"no third-party brand terms ({', '.join(brand_terms)})"
    )
  else:
    findings.ok("TX-04", "no configured brand terms found")


def lint_references(
  findings: Findings, root: pathlib.Path, skill_text: str | None
) -> None:
  """Verifies every relative asset/script/reference path in ``SKILL.md``.

  Args:
    findings: Findings collector.
    root: Skill root directory.
    skill_text: Contents of ``SKILL.md``, or ``None``.
  """
  if skill_text is None:
    return
  raw_refs = sorted(
    set(
      re.findall(
        r"(?:<SKILL_DIR>/|(?<![\w/]))((?:references|scripts|assets)/[\w./-]+)",
        skill_text,
      )
    )
  )
  refs = [ref.rstrip(".,;:)") for ref in raw_refs]
  if not refs:
    findings.warn(
      "TX-03", "SKILL.md mentions no references/, scripts/ or assets/ path"
    )
  for ref in refs:
    if (root / ref).exists():
      findings.ok("TX-03", f"{ref} resolves")
    else:
      findings.fail(
        "TX-03",
        f"{ref} mentioned in SKILL.md does not resolve under {root.name}/",
      )


def lint_package_hygiene(
  findings: Findings, root: pathlib.Path, package_root: pathlib.Path
) -> None:
  """Checks package cleanliness (PK-01) and Apache-2.0 headers (PK-02).

  Args:
    findings: Findings collector.
    root: Skill directory.
    package_root: Parent skills package root directory.
  """
  stray: list[str] = []
  binaries: list[str] = []
  for path in iter_files(package_root):
    rel_path = relative_label(path, package_root)
    parts = set(path.relative_to(package_root).parts)
    if (
      "__pycache__" in parts
      or path.suffix in {".pyc", ".pyo"}
      or path.name == ".DS_Store"
    ):
      stray.append(rel_path)
    elif parts & {"venv", ".venv", "site-packages"}:
      stray.append(rel_path)
    elif path.suffix.lower() in BINARY_EXT:
      binaries.append(rel_path)
  for item in stray[:20]:
    findings.fail("PK-01", f"stray artifact {item}")
  if not stray:
    findings.ok(
      "PK-01",
      f"no __pycache__, .pyc, .DS_Store or venv under {package_root.name}/",
    )
  for item in binaries[:20]:
    findings.fail("PK-01", f"binary/media file {item} must not ship")
  if not binaries:
    findings.ok("PK-01", f"no media binaries under {package_root.name}/")

  header_dirs = (root, package_root / "tests", package_root / "benchmarks")
  candidates: list[pathlib.Path] = []
  for base in header_dirs:
    if base.is_dir():
      candidates.extend(
        item for item in iter_files(base) if item.suffix in {".py", ".sh"}
      )
  install_sh = package_root / "install.sh"
  if install_sh.is_file():
    candidates.append(install_sh)

  unique_candidates = sorted(set(candidates))
  missing_header = []
  for path in unique_candidates:
    head = path.read_text(encoding="utf-8", errors="replace")[:1500]
    if not all(token in head for token in HEADER_TOKENS):
      missing_header.append(relative_label(path, package_root))
  for rel_path in missing_header:
    findings.fail("PK-02", f"{rel_path} lacks the Apache-2.0 header")
  if not missing_header:
    findings.ok(
      "PK-02",
      f"Apache-2.0 header present in {len(unique_candidates)} .py/.sh files",
    )


def lint_zip(findings: Findings, zip_path: pathlib.Path | None) -> None:
  """Validates the uploadable Gemini Enterprise zip artifact (PK-03).

  Args:
    findings: Findings collector.
    zip_path: Path to ``dist/scene-machine.zip``, or ``None`` to skip.
  """
  if zip_path is None:
    findings.skip(
      "PK-03", "zip layout not checked (pass --zip dist/scene-machine.zip)"
    )
    return
  if not zip_path.is_file():
    findings.fail("PK-03", f"{zip_path} does not exist (run make zip first)")
    return
  size = zip_path.stat().st_size
  try:
    with zipfile.ZipFile(zip_path) as archive:
      names = archive.namelist()
  except zipfile.BadZipFile as exc:
    findings.fail("PK-03", f"{zip_path} is not a zip file: {exc}")
    return
  problems: list[str] = []
  if "SKILL.md" not in names:
    problems.append(f"SKILL.md not at the archive root (entries: {names[:5]})")
  if not any(
    name.startswith("scripts/") and name.endswith(".py") for name in names
  ):
    problems.append("no scripts/*.py in the archive")
  junk = [
    name
    for name in names
    if "__pycache__" in name
    or name.endswith(".pyc")
    or ".DS_Store" in name
    or pathlib.Path(name).suffix.lower() in BINARY_EXT - {".zip"}
  ]
  if junk:
    problems.append(f"junk entries {junk[:5]}")
  if size >= ZIP_MAX_BYTES:
    problems.append(f"archive is {size} bytes (>= 10 MB)")
  for problem in problems:
    findings.fail("PK-03", problem)
  if not problems:
    findings.ok(
      "PK-03",
      f"{zip_path.name}: SKILL.md at root, {len(names)} entries, {size} bytes",
    )


def lint_generator(
  findings: Findings, root: pathlib.Path, run_dry_run: bool
) -> None:
  """Validates generator dry-run contract (PD-01) and project hygiene (PD-02).

  Args:
    findings: Findings collector.
    root: Skill root directory.
    run_dry_run: When True, runs an SDK-blocked subprocess dry-run.
  """
  gen = root / "scripts" / "generate_ad_spot_vertex.py"
  if not gen.is_file():
    findings.skip("PD-01", "scripts/generate_ad_spot_vertex.py not present")
    findings.skip("PD-02", "no generator script to scan")
    return
  src = gen.read_text(encoding="utf-8", errors="replace")
  if "--dry-run" not in src or "--execute" not in src:
    findings.fail(
      "PD-01", "generator source does not define both --dry-run and --execute"
    )
    return
  findings.ok("PD-01", "generator defines --dry-run and --execute")
  scripts_src = "\n".join(
    path.read_text(encoding="utf-8", errors="replace")
    for path in sorted((root / "scripts").glob("*.py"))
  )
  hardcoded = PROJECT_ID_RE.findall(scripts_src)
  if hardcoded:
    findings.fail(
      "PD-02", f"hard-coded project id(s): {sorted(set(hardcoded))[:5]}"
    )
  else:
    findings.ok("PD-02", "no hard-coded project ids in scripts/")
  if not run_dry_run:
    findings.skip(
      "PD-01", "dry-run subprocess check disabled (--no-dry-run-check)"
    )
    return

  example = root / "assets" / "examples" / "storyboard_5x6.json"
  with tempfile.TemporaryDirectory(prefix="skill_lint_") as tmp:
    tmp_dir = pathlib.Path(tmp)
    if not example.is_file():
      example = tmp_dir / "storyboard.json"
      example.write_text(
        json.dumps(FALLBACK_STORYBOARD, indent=2), encoding="utf-8"
      )
    bootstrap = (
      "import sys, runpy; "
      f"sys.path.insert(0, {str(gen.parent)!r}); "
      "sys.modules['google'] = None; "
      "sys.modules['google.genai'] = None; "
      "sys.modules['google.auth'] = None; "
      f"sys.argv = [{str(gen)!r}] + sys.argv[1:]; "
      f"runpy.run_path({str(gen)!r}, run_name='__main__')"
    )
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SCENE_MACHINE_WORKDIR"] = str(tmp_dir / "wd")
    env.pop("GOOGLE_CLOUD_PROJECT", None)
    try:
      helper = subprocess.run(
        [sys.executable, "-c", bootstrap, "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
      )
      proc = subprocess.run(
        [
          sys.executable,
          "-c",
          bootstrap,
          "--storyboard",
          str(example),
          "--output-dir",
          str(tmp_dir / "out"),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
      )
    except subprocess.TimeoutExpired:
      findings.fail("PD-01", "dry-run subprocess timed out")
      return
  if (
    helper.returncode != 0
    or "--dry-run" not in helper.stdout
    or "--execute" not in helper.stdout
  ):
    findings.fail(
      "PD-01",
      f"--help without google-genai failed (exit {helper.returncode}) "
      "or lacks --dry-run/--execute",
    )
    return
  lines = [line for line in proc.stdout.splitlines() if line.strip()]
  payload = None
  if lines:
    try:
      payload = json.loads(lines[-1])
    except ValueError:
      payload = None
  if (
    proc.returncode != 0
    or not isinstance(payload, dict)
    or payload.get("status") != "dry_run"
  ):
    tail = (proc.stderr.strip().splitlines() or [""])[-1][:160]
    findings.fail(
      "PD-01",
      f"default run is not a dry-run without google-genai "
      f"(exit {proc.returncode}): {tail}",
    )
  elif payload.get("rendered") is not False or "primary_video" in payload:
    findings.fail(
      "PD-01", "dry-run JSON must say rendered=false and carry no primary_video"
    )
  else:
    findings.ok(
      "PD-01",
      "default mode is dry-run without google-genai "
      f"(planned_calls={payload.get('planned_calls')})",
    )


def lint_readme(findings: Findings, package_root: pathlib.Path) -> None:
  """Verifies required OSS disclosures and operational notes in README (PD-03).

  Args:
    findings: Findings collector.
    package_root: Root directory containing ``README.md``.
  """
  readme = package_root / "README.md"
  if not readme.is_file():
    findings.fail("PD-03", f"{readme} missing")
    return
  text = readme.read_text(encoding="utf-8", errors="replace")
  missing = [
    label for pattern, label in README_RULES if not pattern.search(text)
  ]
  for label in missing:
    findings.fail("PD-03", f"README.md lacks the {label}")
  if not missing:
    findings.ok(
      "PD-03",
      "README has the disclaimer, cost note, platform statement "
      "and quota-project note",
    )


def lint_registry(
  findings: Findings, root: pathlib.Path, today: dt.date
) -> None:
  """Checks ``model_registry.json`` invariants and verification age (PD-04).

  Args:
    findings: Findings collector.
    root: Skill root directory.
    today: Reference date for the 180-day freshness check.
  """
  reg_path = root / "scripts" / "model_registry.json"
  if not reg_path.is_file():
    findings.fail("PD-04", "scripts/model_registry.json missing")
    return
  try:
    registry = json.loads(reg_path.read_text(encoding="utf-8"))
    models = registry["models"]
  except (ValueError, KeyError, TypeError) as exc:
    findings.fail("PD-04", f"model_registry.json unreadable: {exc}")
    return
  problems: list[str] = []
  stale: list[str] = []
  defaults: dict[str, list[str]] = {}
  for entry in models:
    model_id = entry.get("id", "?")
    status = entry.get("status")
    if entry.get("default"):
      defaults.setdefault(entry.get("kind", "?"), []).append(model_id)
      if status == "retired":
        problems.append(f"{model_id} is a retired default")
    if status in {"active", "preview"} or entry.get("default"):
      if not entry.get("api"):
        problems.append(f"{model_id} lacks api")
      if not entry.get("last_verified"):
        problems.append(f"{model_id} lacks last_verified")
      else:
        try:
          verified_date = dt.date.fromisoformat(str(entry["last_verified"]))
          age = (today - verified_date).days
        except ValueError:
          problems.append(f"{model_id} last_verified is not YYYY-MM-DD")
          continue
        if age >= REGISTRY_MAX_AGE_DAYS:
          stale.append(f"{model_id} ({age} days)")
  for kind, ids in defaults.items():
    if len(ids) > 1:
      problems.append(f"kind {kind} has several defaults {ids}")
  for problem in problems:
    findings.fail("PD-04", problem)
  if stale:
    findings.warn(
      "PD-04",
      f"last_verified older than {REGISTRY_MAX_AGE_DAYS} days: "
      f"{', '.join(stale)} - re-verify",
    )
  if not problems and not stale:
    findings.ok(
      "PD-04",
      f"registry has {len(models)} models, defaults {sorted(defaults)}, "
      "all verified recently",
    )


def lint(
  skill_dir: pathlib.Path,
  package_root: pathlib.Path | None = None,
  zip_path: pathlib.Path | None = None,
  today: dt.date | None = None,
  brand_terms: tuple[str, ...] = DEFAULT_BRAND_TERMS,
  internal_terms: tuple[str, ...] = (),
  max_lines: int = 500,
  run_dry_run: bool = True,
) -> Findings:
  """Runs all conformance lint rules against ``skill_dir``.

  Args:
    skill_dir: Path to the skill folder containing ``SKILL.md``.
    package_root: Optional parent package directory; defaults to
      ``skill_dir.parent``.
    zip_path: Optional zip artifact to validate under PK-03.
    today: Optional date override for PD-04 staleness checks.
    brand_terms: Optional third-party brand terms that emit TX-04 warnings.
    internal_terms: Optional custom internal strings that fail TX-02.
    max_lines: Line budget for ``SKILL.md`` (SZ-01).
    run_dry_run: Whether to execute the SDK-blocked subprocess check (PD-01).

  Returns:
    Populated ``Findings`` object.
  """
  root = pathlib.Path(skill_dir).resolve()
  resolved_pkg = (
    pathlib.Path(package_root).resolve() if package_root else root.parent
  )
  check_date = today or dt.date.today()
  findings = Findings()
  skill_text = lint_frontmatter(findings, root, max_lines)
  lint_text_files(findings, resolved_pkg, brand_terms, internal_terms)
  lint_references(findings, root, skill_text)
  lint_package_hygiene(findings, root, resolved_pkg)
  lint_zip(findings, zip_path)
  lint_generator(findings, root, run_dry_run)
  lint_readme(findings, resolved_pkg)
  lint_registry(findings, root, check_date)
  return findings


def main(argv: list[str] | None = None) -> int:
  """CLI entrypoint running the conformance lint and printing findings.

  Args:
    argv: Optional argument list; defaults to ``sys.argv[1:]``.

  Returns:
    0 when zero rules fail; 1 otherwise.
  """
  parser = argparse.ArgumentParser(
    description="Static conformance lint for the scene-machine skill package."
  )
  parser.add_argument("skill_dir")
  parser.add_argument(
    "--zip", default=None, help="dist/scene-machine.zip to check (PK-03)"
  )
  parser.add_argument(
    "--package-root",
    default=None,
    help="package root (default: parent of skill_dir)",
  )
  parser.add_argument(
    "--today",
    default=None,
    help="override today's date for PD-04 (YYYY-MM-DD)",
  )
  parser.add_argument("--brand-terms", default=",".join(DEFAULT_BRAND_TERMS))
  parser.add_argument("--internal-terms", default="")
  parser.add_argument("--max-lines", type=int, default=500)
  parser.add_argument("--no-dry-run-check", action="store_true")
  args = parser.parse_args(argv)
  today = dt.date.fromisoformat(args.today) if args.today else None
  findings = lint(
    skill_dir=pathlib.Path(args.skill_dir),
    package_root=(
      pathlib.Path(args.package_root) if args.package_root else None
    ),
    zip_path=pathlib.Path(args.zip) if args.zip else None,
    today=today,
    brand_terms=tuple(term for term in args.brand_terms.split(",") if term),
    internal_terms=tuple(
      term for term in args.internal_terms.split(",") if term
    ),
    max_lines=args.max_lines,
    run_dry_run=not args.no_dry_run_check,
  )
  for level, code, message in findings.items:
    print(f"{level} {code}: {message}")
  print(f"SUMMARY fails={findings.fails} warns={findings.warns}")
  return 1 if findings.fails else 0


if __name__ == "__main__":
  sys.exit(main())
