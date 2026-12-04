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

import pathlib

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
  proc = test_helpers.run_py(
    test_helpers.ENV_PROBE,
    ["--json"],
    env={"SCENE_MACHINE_WORKDIR": str(tmp_path / "wd")},
    block_sdk=True,
  )
  assert proc.returncode == 0, proc.stderr
  data = test_helpers.parse_summary(proc.stdout)
  assert KEYS <= set(data), sorted(KEYS - set(data))
  assert (
    pathlib.Path(data["skill_dir"]).resolve()
    == test_helpers.SKILL_DIR.resolve()
  )
  assert data["google_genai_importable"] is False
  assert data["ready_for_execute"] is False
  assert data["gcloud_on_path"] is False
  assert data["gcloud_default_project_hint"] in ("", None)
  assert data["adc_file_present"] is False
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
