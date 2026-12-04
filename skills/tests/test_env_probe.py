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
"""Contract tests for ``scene-machine/scripts/env_probe.py``."""

from __future__ import annotations

import os
import pathlib
import stat

import pytest

import skill_common
import storyboards
import test_helpers

KEYS = {
  "skill_dir",
  "python",
  "platform",
  "ffmpeg",
  "ffprobe",
  "pillow",
  "google_genai_importable",
  "google_auth_importable",
  "adc_file_present",
  "gcloud_on_path",
  "gcloud_default_project_hint",
  "workdir",
  "workdir_writable",
  "mirror_dir",
  "fonts_found",
  "ready_for_execute",
  "next_step",
}


def test_env_probe_json(tmp_path: pathlib.Path) -> None:
  workdir = tmp_path / "wd"
  proc = test_helpers.run_py(
    test_helpers.ENV_PROBE,
    ["--json"],
    env={"SCENE_MACHINE_WORKDIR": str(workdir)},
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  data = test_helpers.parse_summary(proc.stdout)
  assert set(data) == KEYS
  assert (
    pathlib.Path(data["skill_dir"]).resolve()
    == test_helpers.SKILL_DIR.resolve()
  )
  assert isinstance(data["python"], str)
  assert data["python"]
  assert isinstance(data["platform"], str)
  assert data["platform"]
  assert isinstance(data["ffmpeg"], str)
  assert data["ffmpeg"]
  assert isinstance(data["ffprobe"], str)
  assert data["ffprobe"]
  assert isinstance(data["pillow"], bool)
  assert data["google_genai_importable"] is False
  assert data["google_auth_importable"] is False
  assert data["adc_file_present"] is False
  assert data["gcloud_on_path"] is False
  assert data["gcloud_default_project_hint"] == ""
  assert pathlib.Path(data["workdir"]).resolve() == workdir.resolve()
  assert data["workdir_writable"] is True
  assert not workdir.exists(), "env_probe must not create workdir on disk"
  assert data["mirror_dir"] is None
  assert isinstance(data["fonts_found"], list)
  assert data["ready_for_execute"] is False
  assert isinstance(data["next_step"], str)
  assert data["next_step"]
  assert "Bearer " not in proc.stdout


def test_env_probe_text_mode(tmp_path: pathlib.Path) -> None:
  proc = test_helpers.run_py(
    test_helpers.ENV_PROBE,
    ["--text"],
    env={"SCENE_MACHINE_WORKDIR": str(tmp_path / "wd")},
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  assert "ffmpeg" in proc.stdout, proc.stdout
  assert "next_step" in proc.stdout or "next step" in proc.stdout.lower()


def test_env_probe_default_mode_outputs_json(tmp_path: pathlib.Path) -> None:
  proc = test_helpers.run_py(
    test_helpers.ENV_PROBE,
    [],
    env={"SCENE_MACHINE_WORKDIR": str(tmp_path / "wd")},
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  data = test_helpers.parse_summary(proc.stdout)
  assert KEYS <= set(data)


def test_adc_detection_matches_generator_when_env_missing_file(
  tmp_path: pathlib.Path,
) -> None:
  gcloud_dir = tmp_path / "home" / ".config" / "gcloud"
  gcloud_dir.mkdir(parents=True, exist_ok=True)
  (gcloud_dir / "application_default_credentials.json").write_text(
    "{}\n", encoding="utf-8"
  )
  env = {
    "SCENE_MACHINE_WORKDIR": str(tmp_path / "wd"),
    "GOOGLE_APPLICATION_CREDENTIALS": str(tmp_path / "does_not_exist.json"),
  }
  probe_proc = test_helpers.run_py(
    test_helpers.ENV_PROBE, ["--json"], env=env, block_sdk=True
  )
  assert probe_proc.returncode == 0, probe_proc.stderr
  probe_data = test_helpers.parse_summary(probe_proc.stdout)
  assert probe_data["adc_file_present"] is False

  sb_path = storyboards.write_json(
    tmp_path / "sb.json", storyboards.generator_storyboard()
  )
  gen_proc = test_helpers.run_py(
    test_helpers.GENERATOR,
    ["--storyboard", str(sb_path), "--output-dir", str(tmp_path / "out")],
    env=env,
    block_sdk=True,
  )
  assert gen_proc.returncode == 0, gen_proc.stderr
  gen_data = test_helpers.last_json_line(gen_proc.stdout)
  assert gen_data["prerequisites"]["adc_file_present"] is False


def test_adc_detection_honours_cloudsdk_config(tmp_path: pathlib.Path) -> None:
  custom_cfg = tmp_path / "custom_gcloud"
  custom_cfg.mkdir(parents=True, exist_ok=True)
  (custom_cfg / "application_default_credentials.json").write_text(
    "{}\n", encoding="utf-8"
  )
  env = {
    "SCENE_MACHINE_WORKDIR": str(tmp_path / "wd"),
    "CLOUDSDK_CONFIG": str(custom_cfg),
  }
  probe_proc = test_helpers.run_py(
    test_helpers.ENV_PROBE, ["--json"], env=env, block_sdk=True
  )
  assert probe_proc.returncode == 0, probe_proc.stderr
  probe_data = test_helpers.parse_summary(probe_proc.stdout)
  assert probe_data["adc_file_present"] is True

  sb_path = storyboards.write_json(
    tmp_path / "sb.json", storyboards.generator_storyboard()
  )
  gen_proc = test_helpers.run_py(
    test_helpers.GENERATOR,
    ["--storyboard", str(sb_path), "--output-dir", str(tmp_path / "out")],
    env=env,
    block_sdk=True,
  )
  assert gen_proc.returncode == 0, gen_proc.stderr
  gen_data = test_helpers.last_json_line(gen_proc.stdout)
  assert gen_data["prerequisites"]["adc_file_present"] is True


def test_broken_ffmpeg_returns_none_and_unready(tmp_path: pathlib.Path) -> None:
  broken_bin = tmp_path / "broken_bin"
  broken_bin.mkdir()
  for name in ("ffmpeg", "ffprobe"):
    shim = broken_bin / name
    shim.write_text("#!/bin/sh\necho 'missing lib.so' >&2\nexit 127\n")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
  proc = test_helpers.run_py(
    test_helpers.ENV_PROBE,
    ["--json"],
    env={"PATH": str(broken_bin), "SCENE_MACHINE_WORKDIR": str(tmp_path / "w")},
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  data = test_helpers.parse_summary(proc.stdout)
  assert data["ffmpeg"] is None
  assert data["ffprobe"] is None
  assert data["ready_for_execute"] is False


def test_ready_for_execute_requires_google_auth_and_writable_workdir(
  monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
  mod = test_helpers.load_script(test_helpers.ENV_PROBE)
  monkeypatch.setattr(skill_common, "tool_version", lambda name: f"{name} 7.0")
  monkeypatch.setattr(skill_common, "adc_file_present", lambda: True)
  monkeypatch.setattr(
    skill_common,
    "module_importable",
    lambda name: name in {"PIL", "google.genai"},
  )
  monkeypatch.setattr(
    mod, "probe_workdir", lambda: (str(tmp_path / "wd"), True)
  )
  report_no_auth = mod.collect()
  assert report_no_auth.google_auth_importable is False
  assert report_no_auth.ready_for_execute is False
  assert "google-auth" in report_no_auth.next_step

  monkeypatch.setattr(skill_common, "module_importable", lambda name: True)
  monkeypatch.setattr(
    mod, "probe_workdir", lambda: (str(tmp_path / "wd"), False)
  )
  report_ro = mod.collect()
  assert report_ro.workdir_writable is False
  assert report_ro.ready_for_execute is False
  assert "writable" in report_ro.next_step

  monkeypatch.setattr(
    mod, "probe_workdir", lambda: (str(tmp_path / "wd"), True)
  )
  report_ok = mod.collect()
  assert report_ok.ready_for_execute is True
  assert not (tmp_path / "wd").exists()
  assert os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"
