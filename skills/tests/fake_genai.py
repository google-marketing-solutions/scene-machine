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
"""In-process fake of ``google.genai``, ``google.auth``, and ``urlopen``.

Mirrors the documented response shapes used by ``media_backend.py``:

* ``client.models.generate_content`` -> object with ``.parts`` and
  ``.candidates[0].content.parts`` carrying ``.text`` or ``.inline_data``.
* ``client.models.generate_videos`` -> operation with ``.done``, ``.error``,
  and ``.response.generated_videos[0].video.video_bytes``;
  ``client.operations.get`` advances it.
* Lyria: ``urlopen(req, timeout=)`` with ``req.full_url`` recorded and JSON
  body ``{"predictions":[{"audioContent": "<b64 wav>", "mimeType": ...}]}``.

Nothing here opens a socket. ``test_sdk_surface.py`` checks the real SDK
still exposes the attribute surface this fake imitates.
"""

from __future__ import annotations

import base64
import email.message
import io
import json
import sys
import threading
import types as pytypes
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

FAKE_TOKEN = "fake-token-SECRET"
FAKE_ADC_PROJECT = "fake-adc-project"
MODULE_NAMES = (
  "google",
  "google.genai",
  "google.genai.types",
  "google.genai.errors",
  "google.auth",
  "google.auth.exceptions",
  "google.auth.transport",
  "google.auth.transport.requests",
)
_CONFIG_TYPE_NAMES = (
  "GenerateContentConfig",
  "SpeechConfig",
  "VoiceConfig",
  "PrebuiltVoiceConfig",
  "GenerateVideosSource",
  "GenerateVideosConfig",
  "ImageConfig",
  "Part",
  "Blob",
  "Content",
  "HttpOptions",
)


class _Cfg:
  """Keyword-argument holder standing in for pydantic config types."""

  def __init__(self, **kwargs: Any) -> None:
    self.__dict__.update(kwargs)

  def __getattr__(self, name: str) -> Any:
    if name.startswith("_"):
      raise AttributeError(name)
    return None

  def model_dump(self, **_: Any) -> dict[str, Any]:
    """Serialises public attributes into a dictionary."""
    return {
      key: value
      for key, value in self.__dict__.items()
      if not key.startswith("_")
    }

  def __repr__(self) -> str:
    return f"{type(self).__name__}({self.model_dump()!r})"


class _FakeImage(_Cfg):
  """Stand-in for ``google.genai.types.Image``."""

  @classmethod
  def from_file(cls, location: str, mime_type: str | None = None) -> _FakeImage:
    """Constructs a fake image handle referencing ``location``."""
    return cls(location=str(location), mime_type=mime_type)

  @classmethod
  def from_bytes(cls, data: bytes, mime_type: str | None = None) -> _FakeImage:
    """Constructs a fake image handle from raw bytes."""
    return cls(image_bytes=data, mime_type=mime_type)


def _part_text(text: str) -> Any:
  """Creates a text-only response part."""
  return pytypes.SimpleNamespace(text=text, inline_data=None)


def _part_blob(mime: str, data: bytes) -> Any:
  """Creates an inline binary blob response part."""
  return pytypes.SimpleNamespace(
    text=None, inline_data=pytypes.SimpleNamespace(mime_type=mime, data=data)
  )


def _response(parts: list[Any]) -> Any:
  """Builds a ``GenerateContentResponse``-shaped namespace."""
  content = pytypes.SimpleNamespace(parts=parts, role="model")
  texts = [part.text for part in parts if getattr(part, "text", None)]
  return pytypes.SimpleNamespace(
    parts=parts,
    candidates=[pytypes.SimpleNamespace(content=content, finish_reason="STOP")],
    text="".join(texts) if texts else None,
  )


def _cfg_dump(cfg: Any) -> Any:
  """Recursively converts ``_Cfg`` trees into plain dicts and lists."""
  if isinstance(cfg, _Cfg):
    return {key: _cfg_dump(val) for key, val in cfg.model_dump().items()}
  if isinstance(cfg, (list, tuple)):
    return [_cfg_dump(val) for val in cfg]
  return cfg


class FakeAPIError(Exception):
  """Stand-in for ``google.genai.errors.APIError``."""

  def __init__(self, code: int, message: str, status: str = "") -> None:
    """Initialises a fake API error with HTTP code and status name."""
    self.code = code
    self.status = status or {
      429: "RESOURCE_EXHAUSTED",
      500: "INTERNAL",
      503: "UNAVAILABLE",
      403: "PERMISSION_DENIED",
      400: "INVALID_ARGUMENT",
    }.get(code, "UNKNOWN")
    self.message = message
    super().__init__(f"{code} {self.status}. {message}")


class Recorder:
  """Records every fake SDK interaction and holds test behaviour knobs."""

  def __init__(self, media: dict[str, Any]) -> None:
    """Initialises empty call logs and default synthetic media behaviour."""
    self.lock = threading.RLock()
    self.media = media
    self.calls: list[dict[str, Any]] = []
    self.clients: list[dict[str, Any]] = []
    self.polls: dict[str, int] = {}
    self.lyria_requests: list[dict[str, Any]] = []
    self.auth_default_calls = 0
    self.auth_refresh_calls = 0
    self.op_counter = 0
    # Test behaviour knobs.
    self.polls_to_done = 2
    self.image_mode: dict[str, str] = {}
    self.image_raise: dict[str, list[BaseException]] = {}
    self.video_outcomes: dict[str, list[str]] = {}
    self.tts_mode = "pcm"
    self.lyria_key = "audioContent"
    self.lyria_mime = "audio/wav"
    self.lyria_http_error: int | None = None
    self.auth_fail = False
    self.on_poll: Callable[[str, int], None] | None = None

  @staticmethod
  def match_knob(text: str, table: dict[str, Any]) -> Any:
    """Returns the first table value whose key is a substring of ``text``."""
    for key, value in table.items():
      if key in (text or ""):
        return value
    return None

  def kinds(self) -> list[str]:
    """Returns the recorded ``kind`` string for every call in order."""
    return [call["kind"] for call in self.calls]

  def count(self, kind: str) -> int:
    """Returns the number of recorded calls matching ``kind``."""
    return self.kinds().count(kind)

  def of(self, kind: str) -> list[dict[str, Any]]:
    """Returns all recorded call dicts matching ``kind``."""
    return [call for call in self.calls if call["kind"] == kind]

  def record(self, **call: Any) -> None:
    """Appends one recorded call dictionary thread-safely."""
    with self.lock:
      self.calls.append(call)

  def next_op_name(self) -> str:
    """Generates a unique fake operation resource name."""
    with self.lock:
      self.op_counter += 1
      return f"operations/fake-op-{self.op_counter}"

  def mp4(
    self,
    duration: int,
    *,
    resolution: str | None = None,
    aspect_ratio: str | None = None,
    with_audio: bool = False,
  ) -> bytes:
    """Returns cached synthetic MP4 bytes matching duration, size, and audio."""
    if resolution == "1080p":
      size = "1080x1920" if aspect_ratio == "9:16" else "1920x1080"
    else:
      size = "180x320" if aspect_ratio == "9:16" else "320x180"
    cache_key = (int(duration), size, bool(with_audio))
    with self.lock:
      cache = self.media.setdefault("_mp4_cache", {})
      if cache_key not in cache:
        cache[cache_key] = self.media["mp4"](
          int(duration), size=size, with_audio=bool(with_audio)
        )
      return cache[cache_key]


class _FakeModels:
  """Stand-in for ``google.genai.Client.models``."""

  def __init__(self, client: _FakeClient, recorder: Recorder) -> None:
    self.client = client
    self.recorder = recorder

  def _handle_tts(self, model: str, prompt: str, config: Any) -> Any:
    """Handles ``generate_content`` calls requesting AUDIO modality."""
    speech = getattr(config, "speech_config", None)
    voice_cfg = getattr(speech, "voice_config", None)
    prebuilt = getattr(voice_cfg, "prebuilt_voice_config", None)
    self.recorder.record(
      kind="tts",
      model=model,
      location=self.client.location,
      contents=prompt,
      voice_name=getattr(prebuilt, "voice_name", None),
      language_code=getattr(speech, "language_code", None),
      config=_cfg_dump(config),
    )
    if self.recorder.tts_mode == "raise":
      raise FakeAPIError(500, "Internal error")
    if self.recorder.tts_mode == "refuse":
      return _response([_part_text("I cannot read that script aloud.")])
    if self.recorder.tts_mode == "wav":
      return _response([_part_blob("audio/wav", self.recorder.media["wav"])])
    return _response(
      [_part_blob("audio/L16;codec=pcm;rate=24000", self.recorder.media["pcm"])]
    )

  def _handle_image(self, model: str, prompt: str, config: Any) -> Any:
    """Handles ``generate_content`` calls requesting IMAGE modality."""
    image_cfg = getattr(config, "image_config", None)
    self.recorder.record(
      kind="image",
      api="generate_content_image",
      model=model,
      location=self.client.location,
      prompt=prompt,
      aspect_ratio=getattr(image_cfg, "aspect_ratio", None),
      config=_cfg_dump(config),
    )
    pending = self.recorder.match_knob(prompt, self.recorder.image_raise)
    if pending:
      raise pending.pop(0)
    mode = self.recorder.match_knob(prompt, self.recorder.image_mode) or "png"
    if mode == "refuse":
      return _response(
        [_part_text("I can't create that image. Try a different description.")]
      )
    if mode == "jpeg":
      return _response([_part_blob("image/jpeg", self.recorder.media["jpeg"])])
    if mode == "text_then_png":
      return _response(
        [
          _part_text("Here is the image you asked for."),
          _part_blob("image/png", self.recorder.media["png"]),
        ]
      )
    return _response([_part_blob("image/png", self.recorder.media["png"])])

  def generate_content(
    self, model: str, contents: Any, config: Any = None
  ) -> Any:
    """Dispatches Gemini image and Gemini TTS requests by modality."""
    modalities = [
      str(item).upper()
      for item in (getattr(config, "response_modalities", None) or [])
    ]
    prompt = (
      contents
      if isinstance(contents, str)
      else json.dumps(_cfg_dump(contents), default=str)
    )
    if "AUDIO" in modalities:
      return self._handle_tts(model, prompt, config)
    if "IMAGE" in modalities:
      return self._handle_image(model, prompt, config)
    raise FakeAPIError(
      400, f"fake generate_content: unsupported modalities {modalities}"
    )

  def generate_videos(
    self,
    model: str,
    prompt: Any = None,
    image: Any = None,
    video: Any = None,
    source: Any = None,
    config: Any = None,
  ) -> Any:
    """Records a Veo call and returns a fake long-running operation handle."""
    del video
    if source is not None:
      prompt = getattr(source, "prompt", None)
      image = getattr(source, "image", None)
    duration = getattr(config, "duration_seconds", None) or 6
    self.recorder.record(
      kind="video",
      model=model,
      location=self.client.location,
      prompt=prompt,
      used_source=source is not None,
      image_location=getattr(image, "location", None),
      duration_seconds=duration,
      aspect_ratio=getattr(config, "aspect_ratio", None),
      generate_audio=getattr(config, "generate_audio", None),
      resolution=getattr(config, "resolution", None),
      enhance_prompt=getattr(config, "enhance_prompt", None),
      config=_cfg_dump(config),
    )
    outcomes = self.recorder.match_knob(
      prompt or "", self.recorder.video_outcomes
    )
    outcome = "ok"
    if outcomes:
      outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
    if outcome.startswith("raise:"):
      code = int(outcome.split(":", 1)[1])
      raise FakeAPIError(code, f"fake Veo failure for {prompt!r}")
    return pytypes.SimpleNamespace(
      name=self.recorder.next_op_name(),
      done=False,
      error=None,
      response=None,
      result=None,
      metadata=None,
      _outcome=outcome,
      _ticks=0,
      _duration=int(duration),
      _resolution=getattr(config, "resolution", None),
      _aspect_ratio=getattr(config, "aspect_ratio", None),
      _generate_audio=bool(getattr(config, "generate_audio", False)),
    )


class _FakeOperations:
  """Stand-in for ``google.genai.Client.operations``."""

  def __init__(self, recorder: Recorder) -> None:
    self.recorder = recorder

  def get(self, operation: Any, config: Any = None) -> Any:
    """Advances a fake long-running Veo operation by one poll tick."""
    del config
    # pylint: disable=protected-access
    operation._ticks += 1
    ticks = operation._ticks
    with self.recorder.lock:
      self.recorder.polls[operation.name] = ticks
    self.recorder.record(kind="poll", name=operation.name)
    if self.recorder.on_poll is not None:
      self.recorder.on_poll(operation.name, ticks)
    outcome = operation._outcome
    if outcome == "never":
      return operation
    if ticks >= self.recorder.polls_to_done:
      operation.done = True
      if outcome.startswith("error:"):
        code = int(outcome.split(":", 1)[1])
        operation.error = {
          "code": code,
          "message": f"fake operation error code {code}",
        }
      else:
        vid = pytypes.SimpleNamespace(
          video_bytes=self.recorder.mp4(
            operation._duration,
            resolution=operation._resolution,
            aspect_ratio=operation._aspect_ratio,
            with_audio=operation._generate_audio,
          ),
          uri=None,
          mime_type="video/mp4",
        )
        operation.response = pytypes.SimpleNamespace(
          generated_videos=[pytypes.SimpleNamespace(video=vid)],
          rai_media_filtered_count=0,
        )
        operation.result = operation.response
    # pylint: enable=protected-access
    return operation


class _FakeClient:
  """Stand-in for ``google.genai.Client`` bound to a ``Recorder``."""

  _recorder: Recorder

  def __init__(
    self,
    *,
    enterprise: bool | None = None,
    vertexai: bool | None = None,
    api_key: str | None = None,
    credentials: Any = None,
    project: str | None = None,
    location: str | None = None,
    debug_config: Any = None,
    http_options: Any = None,
  ) -> None:
    del debug_config
    kwargs = {
      key: val
      for key, val in {
        "enterprise": enterprise,
        "vertexai": vertexai,
        "api_key": api_key,
        "credentials": credentials,
        "project": project,
        "location": location,
        "http_options": http_options,
      }.items()
      if val is not None
    }
    with self._recorder.lock:
      self._recorder.clients.append(kwargs)
    self.project = kwargs.get("project")
    self.location = kwargs.get("location")
    self.models = _FakeModels(self, self._recorder)
    self.operations = _FakeOperations(self._recorder)


def _build_types_module() -> pytypes.ModuleType:
  """Creates the fake ``google.genai.types`` module."""
  types_mod = pytypes.ModuleType("google.genai.types")
  for name in _CONFIG_TYPE_NAMES:
    setattr(types_mod, name, type(name, (_Cfg,), {}))
  types_mod.Image = _FakeImage
  return types_mod


def _build_errors_module() -> pytypes.ModuleType:
  """Creates the fake ``google.genai.errors`` module."""
  errors_mod = pytypes.ModuleType("google.genai.errors")
  errors_mod.APIError = FakeAPIError
  errors_mod.ClientError = type("ClientError", (FakeAPIError,), {})
  errors_mod.ServerError = type("ServerError", (FakeAPIError,), {})
  return errors_mod


def _build_auth_modules(recorder: Recorder) -> dict[str, pytypes.ModuleType]:
  """Creates fake ``google.auth*`` modules backed by ``recorder``."""
  auth_exc = pytypes.ModuleType("google.auth.exceptions")
  default_creds_error = type("DefaultCredentialsError", (Exception,), {})
  auth_exc.DefaultCredentialsError = default_creds_error
  auth_exc.RefreshError = type("RefreshError", (Exception,), {})
  auth_exc.GoogleAuthError = type("GoogleAuthError", (Exception,), {})

  class _FakeCredentials:
    """Minimal ADC credentials stub."""

    def __init__(self) -> None:
      self.token = FAKE_TOKEN
      self.valid = True
      self.expired = False

    def refresh(self, request: Any) -> None:
      """Increments the refresh counter."""
      del request
      recorder.auth_refresh_calls += 1

  def auth_default(
    scopes: Any = None, request: Any = None, quota_project_id: Any = None
  ) -> tuple[_FakeCredentials, str]:
    del scopes, request, quota_project_id
    recorder.auth_default_calls += 1
    if recorder.auth_fail:
      raise default_creds_error("Your default credentials were not found")
    return _FakeCredentials(), FAKE_ADC_PROJECT

  requests_mod = pytypes.ModuleType("google.auth.transport.requests")
  requests_mod.Request = type(
    "Request", (), {"__call__": lambda self, *a, **k: None}
  )
  transport_mod = pytypes.ModuleType("google.auth.transport")
  transport_mod.requests = requests_mod
  transport_mod.__path__ = []
  auth_mod = pytypes.ModuleType("google.auth")
  auth_mod.default = auth_default
  auth_mod.exceptions = auth_exc
  auth_mod.transport = transport_mod
  auth_mod.__path__ = []
  return {
    "google.auth": auth_mod,
    "google.auth.exceptions": auth_exc,
    "google.auth.transport": transport_mod,
    "google.auth.transport.requests": requests_mod,
  }


def build_fake_modules(recorder: Recorder) -> dict[str, pytypes.ModuleType]:
  """Creates the fake ``google.*`` module tree without installing it.

  Args:
    recorder: ``Recorder`` collecting calls and controlling outcomes.

  Returns:
    Mapping from dotted module name to fake module object.
  """
  types_mod = _build_types_module()
  errors_mod = _build_errors_module()
  auth_modules = _build_auth_modules(recorder)

  bound_client = type("Client", (_FakeClient,), {"_recorder": recorder})
  genai = pytypes.ModuleType("google.genai")
  genai.Client = bound_client
  genai.types = types_mod
  genai.errors = errors_mod
  genai.__version__ = "0.0.0-fake"
  genai.__path__ = []

  google_mod = pytypes.ModuleType("google")
  google_mod.genai = genai
  google_mod.auth = auth_modules["google.auth"]
  google_mod.__path__ = []

  return {
    "google": google_mod,
    "google.genai": genai,
    "google.genai.types": types_mod,
    "google.genai.errors": errors_mod,
    **auth_modules,
  }


class _FakeHTTPResponse:
  """Context-manager HTTP response stub for ``fake_urlopen``."""

  def __init__(self, body: bytes, status: int = 200) -> None:
    self._body = body
    self.status = status
    self.headers = email.message.Message()

  def read(self) -> bytes:
    """Returns the response payload bytes."""
    return self._body

  def getcode(self) -> int:
    """Returns the HTTP status code."""
    return self.status

  def __enter__(self) -> _FakeHTTPResponse:
    return self

  def __exit__(self, *exc: Any) -> bool:
    del exc
    return False


def make_fake_urlopen(recorder: Recorder) -> Callable[..., Any]:
  """Builds a ``urllib.request.urlopen`` replacement backed by ``recorder``.

  Args:
    recorder: ``Recorder`` capturing Lyria REST calls and error knobs.

  Returns:
    Replacement callable for ``urllib.request.urlopen``.
  """

  def fake_urlopen(
    req: Any, data: Any = None, timeout: Any = None, **_: Any
  ) -> _FakeHTTPResponse:
    url = req.full_url if hasattr(req, "full_url") else str(req)
    raw = req.data if hasattr(req, "data") else data
    headers = dict(req.header_items()) if hasattr(req, "header_items") else {}
    try:
      payload = json.loads(raw) if raw else None
    except (TypeError, ValueError):
      payload = raw
    with recorder.lock:
      recorder.lyria_requests.append(
        {"url": url, "payload": payload, "headers": headers, "timeout": timeout}
      )
    if recorder.lyria_http_error:
      code = int(recorder.lyria_http_error)
      body = json.dumps(
        {
          "error": {
            "code": code,
            "message": "Permission denied on resource project",
            "status": "PERMISSION_DENIED",
          }
        }
      ).encode("utf-8")
      raise urllib.error.HTTPError(
        url, code, "Forbidden", email.message.Message(), io.BytesIO(body)
      )
    b64 = base64.b64encode(recorder.media["wav"]).decode("ascii")
    body = json.dumps(
      {
        "predictions": [
          {recorder.lyria_key: b64, "mimeType": recorder.lyria_mime}
        ]
      }
    ).encode("utf-8")
    return _FakeHTTPResponse(body)

  return fake_urlopen


def install(
  monkeypatch: Any, recorder: Recorder
) -> dict[str, pytypes.ModuleType]:
  """Installs fake modules into ``sys.modules`` and patches ``urlopen``.

  Args:
    monkeypatch: Active pytest ``MonkeyPatch`` instance.
    recorder: ``Recorder`` instance for the current test.

  Returns:
    Installed module mapping.
  """
  modules = build_fake_modules(recorder)
  for name in list(sys.modules):
    if name == "google" or name.startswith("google."):
      monkeypatch.delitem(sys.modules, name, raising=False)
  for name, mod in modules.items():
    monkeypatch.setitem(sys.modules, name, mod)
  monkeypatch.setattr(urllib.request, "urlopen", make_fake_urlopen(recorder))
  return modules
