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
"""Shared pytest hooks and fixtures for the hermetic scene-machine test suite.

Guarantees for every test:
  * ``google``, ``google.genai``, ``google.genai.types``, and ``google.auth*``
    are replaced in ``sys.modules`` by ``fake_genai.py`` and
    ``urllib.request.urlopen`` is patched - no real client, no credentials.
  * ``socket.create_connection`` and ``socket.socket.connect`` raise.
  * ``PATH`` only contains ffmpeg/ffprobe (no gcloud), ``HOME`` is a temp dir,
    and ``SCENE_MACHINE_*`` / ``GOOGLE_*`` variables are cleared.
  * Bytecode writing is disabled and caches are removed at session start/end.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import socket
import sys
from typing import Any

import pytest

import fake_genai
import lavfi_media
import storyboards
import test_helpers

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def pytest_collection_modifyitems(
  config: pytest.Config, items: list[pytest.Item]
) -> None:
  """Skips opt-in ``determinism`` tests unless ``-m determinism`` is given."""
  expr = config.getoption("-m") or ""
  if "determinism" in expr:
    return
  skip = pytest.mark.skip(reason="opt-in: run with -m determinism")
  for item in items:
    if "determinism" in item.keywords:
      item.add_marker(skip)


def _remove_bytecode_caches() -> None:
  """Deletes any stray ``__pycache__`` directories under the skill package."""
  for base in (
    test_helpers.TESTS_DIR,
    test_helpers.BENCH_DIR,
    test_helpers.SKILL_DIR,
  ):
    if not base.exists():
      continue
    for cache in base.rglob("__pycache__"):
      shutil.rmtree(cache, ignore_errors=True)


def pytest_sessionstart(session: pytest.Session) -> None:
  """Removes caches that pytest may have written before hooks ran."""
  del session
  _remove_bytecode_caches()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
  """Removes any bytecode caches left behind after the test session."""
  del session, exitstatus
  _remove_bytecode_caches()


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Builds all synthetic lavfi media files once per test session."""
  return lavfi_media.build_media(tmp_path_factory.mktemp("media"))


@pytest.fixture(scope="session")
def storyboard_dir(
  media_dir: pathlib.Path, tmp_path_factory: pytest.TempPathFactory
) -> pathlib.Path:
  """Writes all assembler test storyboard JSON files once per session."""
  out = tmp_path_factory.mktemp("storyboards")
  storyboards.write_variants(media_dir, out)
  return out


@pytest.fixture(scope="session")
def fake_media_bytes() -> dict[str, Any]:
  """Pre-renders minimal synthetic payloads returned by ``fake_genai``."""
  return {
    "png": lavfi_media.png_bytes(),
    "jpeg": lavfi_media.jpeg_bytes(),
    "pcm": lavfi_media.pcm_bytes(),
    "wav": lavfi_media.wav_bytes(),
    "mp4": lavfi_media.mp4_bytes,
  }


@pytest.fixture(scope="session")
def tool_path(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Returns a PATH directory exposing only ``ffmpeg`` and ``ffprobe``."""
  shim = tmp_path_factory.mktemp("bin")
  for tool in ("ffmpeg", "ffprobe"):
    real = shutil.which(tool, path=test_helpers.ORIGINAL_PATH)
    if real is None:
      pytest.skip(f"{tool} is required for the test suite")
    os.symlink(real, shim / tool)
  return shim


@pytest.fixture(scope="session")
def empty_path(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
  """Returns an empty directory used as ``PATH`` when testing missing tools."""
  return tmp_path_factory.mktemp("empty_bin")


@pytest.fixture
def fake_sdk(
  monkeypatch: pytest.MonkeyPatch, fake_media_bytes: dict[str, Any]
) -> fake_genai.Recorder:
  """Installs the in-process ``google.genai`` and ``google.auth`` fakes."""
  recorder = fake_genai.Recorder(dict(fake_media_bytes))
  fake_genai.install(monkeypatch, recorder)
  monkeypatch.delitem(sys.modules, "media_backend", raising=False)
  return recorder


@pytest.fixture(autouse=True)
def hermetic(
  monkeypatch: pytest.MonkeyPatch,
  tmp_path: pathlib.Path,
  tool_path: pathlib.Path,
  fake_sdk: fake_genai.Recorder,
) -> fake_genai.Recorder:
  """Blocks sockets, isolates HOME/PATH/CWD, and clears ambient cloud vars."""

  def _deny(*args: Any, **kwargs: Any) -> Any:
    del args, kwargs
    raise RuntimeError(
      "network access is disabled in the scene-machine test suite"
    )

  monkeypatch.setattr(socket, "create_connection", _deny)
  monkeypatch.setattr(socket.socket, "connect", _deny)
  monkeypatch.setattr(socket.socket, "connect_ex", _deny)
  home = tmp_path / "home"
  home.mkdir(exist_ok=True)
  monkeypatch.setenv("HOME", str(home))
  monkeypatch.setenv("PATH", str(tool_path))
  monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
  for var in (
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_CORE_PROJECT",
    "CLOUDSDK_CONFIG",
    "SCENE_MACHINE_WORKDIR",
    "SCENE_MACHINE_MIRROR_DIR",
    "SCENE_MACHINE_DEBUG",
    "CODEX_HOME",
  ):
    monkeypatch.delenv(var, raising=False)
  monkeypatch.chdir(tmp_path)
  return fake_sdk
