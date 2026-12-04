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
"""Pins the ``google-genai`` attribute surface relied on by adapters and fakes.

Imports the REAL installed SDK (no client is constructed, nothing is called)
and checks signatures and pydantic fields so a dependency bump that changes
the surface fails here instead of silently drifting from ``fake_genai.py``.
"""

from __future__ import annotations

import importlib
import inspect
import sys
from typing import Any

import pytest

import fake_genai


@pytest.fixture
def real_sdk(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
  """Imports the installed ``google.genai`` past the conftest fakes."""
  for name in list(sys.modules):
    if name == "google" or name.startswith("google."):
      monkeypatch.delitem(sys.modules, name, raising=False)
  try:
    genai = importlib.import_module("google.genai")
    types = importlib.import_module("google.genai.types")
  except ImportError:
    pytest.skip("google-genai is not installed in this interpreter")
  return genai, types


def _model_fields(cls: Any) -> set[str]:
  """Returns pydantic ``model_fields`` keys for ``cls``."""
  fields = getattr(cls, "model_fields", None)
  assert fields is not None, f"{cls} is not a pydantic model"
  return set(fields)


def test_client_signature(real_sdk: tuple[Any, Any]) -> None:
  genai, _ = real_sdk
  params = inspect.signature(genai.Client.__init__).parameters
  assert "project" in params
  assert "location" in params
  assert "enterprise" in params


def test_models_methods(real_sdk: tuple[Any, Any]) -> None:
  del real_sdk
  models = importlib.import_module("google.genai.models").Models
  video_params = set(inspect.signature(models.generate_videos).parameters)
  assert "source" in video_params
  assert "config" in video_params
  content_params = set(inspect.signature(models.generate_content).parameters)
  assert {"model", "contents", "config"} <= content_params
  operations = importlib.import_module("google.genai.operations").Operations
  assert "operation" in inspect.signature(operations.get).parameters


def test_config_fields(real_sdk: tuple[Any, Any]) -> None:
  _, types = real_sdk
  assert {
    "duration_seconds",
    "aspect_ratio",
    "enhance_prompt",
    "generate_audio",
    "resolution",
    "number_of_videos",
  } <= _model_fields(types.GenerateVideosConfig)
  assert {"response_modalities", "speech_config", "image_config"} <= (
    _model_fields(types.GenerateContentConfig)
  )
  assert "aspect_ratio" in _model_fields(types.ImageConfig)
  assert {"language_code", "voice_config"} <= _model_fields(types.SpeechConfig)
  assert "prebuilt_voice_config" in _model_fields(types.VoiceConfig)
  assert "voice_name" in _model_fields(types.PrebuiltVoiceConfig)
  assert {"prompt", "image"} <= _model_fields(types.GenerateVideosSource)


def test_response_shapes(real_sdk: tuple[Any, Any]) -> None:
  _, types = real_sdk
  assert isinstance(
    getattr(types.GenerateContentResponse, "parts", None), property
  )
  assert "candidates" in _model_fields(types.GenerateContentResponse)
  assert {"text", "inline_data"} <= _model_fields(types.Part)
  assert {"data", "mime_type"} <= _model_fields(types.Blob)
  assert {"done", "error", "response", "result", "name"} <= _model_fields(
    types.GenerateVideosOperation
  )
  assert "generated_videos" in _model_fields(types.GenerateVideosResponse)
  video_fields = _model_fields(types.Video)
  assert "video_bytes" in video_fields
  assert "uri" in video_fields
  assert "image_bytes" in _model_fields(types.Image)
  assert "location" in inspect.signature(types.Image.from_file).parameters


def test_error_classes(real_sdk: tuple[Any, Any]) -> None:
  del real_sdk
  errors = importlib.import_module("google.genai.errors")
  assert issubclass(errors.APIError, Exception)
  assert hasattr(errors, "ClientError")
  assert hasattr(errors, "ServerError")
  assert "code" in inspect.signature(errors.APIError.__init__).parameters


def test_fake_matches_pinned_surface(
  real_sdk: tuple[Any, Any], fake_media_bytes: dict[str, Any]
) -> None:
  genai, types = real_sdk
  recorder = fake_genai.Recorder(dict(fake_media_bytes))
  fake = fake_genai.build_fake_modules(recorder)
  fake_params = set(
    inspect.signature(fake["google.genai"].Client.__init__).parameters
  )
  assert {"enterprise", "vertexai", "project", "location"} <= fake_params
  real_params = set(inspect.signature(genai.Client.__init__).parameters)
  assert {"enterprise", "project", "location"} <= real_params
  for name in (
    "GenerateContentConfig",
    "SpeechConfig",
    "VoiceConfig",
    "PrebuiltVoiceConfig",
    "GenerateVideosSource",
    "GenerateVideosConfig",
    "ImageConfig",
    "Image",
  ):
    assert hasattr(types, name), name
    assert hasattr(fake["google.genai.types"], name), name
  fake_models = (
    fake["google.genai"]
    .Client(enterprise=True, project="p", location="global")
    .models
  )
  for method in ("generate_content", "generate_videos"):
    assert callable(getattr(fake_models, method))
  assert "source" in inspect.signature(fake_models.generate_videos).parameters
