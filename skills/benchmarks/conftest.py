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
"""Fixtures for render benchmarks (``python -m pytest -m bench benchmarks``).

Reuses the lavfi media builder and storyboard generator from ``tests/``.
Tests marked ``bench`` are skipped unless ``-m bench`` is given, so an
accidental ``pytest benchmarks`` stays fast.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys

import pytest

import lavfi_media
import storyboards

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

BENCH_DIR = pathlib.Path(__file__).resolve().parent
ROOT = BENCH_DIR.parent
TESTS_DIR = ROOT / "tests"
ORIGINAL_PATH = os.environ.get("PATH", "/usr/bin:/bin")


def pytest_collection_modifyitems(
  config: pytest.Config, items: list[pytest.Item]
) -> None:
  """Skips ``bench`` tests unless ``-m bench`` is passed explicitly."""
  expr = config.getoption("-m") or ""
  if "bench" in expr:
    return
  skip = pytest.mark.skip(reason="benchmark: run with -m bench")
  for item in items:
    if "bench" in item.keywords:
      item.add_marker(skip)


def _remove_bytecode_caches() -> None:
  """Removes any stray ``__pycache__`` folders under the skill package."""
  for base in (TESTS_DIR, BENCH_DIR, ROOT / "scene-machine"):
    if base.exists():
      for cache in base.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)


def pytest_sessionstart(session: pytest.Session) -> None:
  """Clears any pre-existing bytecode caches at session start."""
  del session
  _remove_bytecode_caches()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
  """Clears any bytecode caches created during the benchmark session."""
  del session, exitstatus
  _remove_bytecode_caches()


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Builds the synthetic lavfi media fixtures once per session."""
  return lavfi_media.build_media(tmp_path_factory.mktemp("media"))


@pytest.fixture(scope="session")
def storyboard_dir(
  media_dir: pathlib.Path, tmp_path_factory: pytest.TempPathFactory
) -> pathlib.Path:
  """Writes all render storyboard JSON variants once per session."""
  out = tmp_path_factory.mktemp("storyboards")
  storyboards.write_variants(media_dir, out)
  return out


@pytest.fixture(scope="session")
def tool_path(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Provides a PATH directory containing only ``ffmpeg`` and ``ffprobe``."""
  shim = tmp_path_factory.mktemp("bin")
  for tool in ("ffmpeg", "ffprobe"):
    real = shutil.which(tool, path=ORIGINAL_PATH)
    if real is None:
      pytest.skip(f"{tool} is required for the benchmarks")
    os.symlink(real, shim / tool)
  return shim


@pytest.fixture(autouse=True)
def bench_env(
  monkeypatch: pytest.MonkeyPatch,
  tmp_path: pathlib.Path,
  tool_path: pathlib.Path,
) -> None:
  """Isolates HOME, PATH, CWD, and environment variables for each benchmark."""
  home = tmp_path / "home"
  home.mkdir(exist_ok=True)
  monkeypatch.setenv("HOME", str(home))
  monkeypatch.setenv("PATH", str(tool_path))
  monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
  for var in (
    "SCENE_MACHINE_WORKDIR",
    "SCENE_MACHINE_MIRROR_DIR",
    "SCENE_MACHINE_DEBUG",
    "GOOGLE_CLOUD_PROJECT",
  ):
    monkeypatch.delenv(var, raising=False)
  monkeypatch.chdir(tmp_path)
