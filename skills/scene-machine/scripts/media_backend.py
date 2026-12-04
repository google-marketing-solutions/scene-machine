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
"""Media generation adapters for Scene Machine (Vertex AI via google-genai).

Every ``google.genai`` and ``google.auth`` import in this module is lazy
(inside a function) so that importing the module, ``--help``, ``--dry-run``,
and ``--list-models`` never load an SDK.

Adapters are keyed by the ``api`` discriminator of ``model_registry.json``:

  generate_content_image   Gemini image models (generate_content + ImageConfig)
  generate_videos          Veo (generate_videos + operations.get polling)
  generate_content_audio   Gemini TTS (generate_content + SpeechConfig)
  predict_rest             Lyria (REST :predict with an ADC bearer token)

Error text never contains request headers or tokens.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import json
import pathlib
import re
import threading
import time
import types as pytypes
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

import skill_common

_T = TypeVar("_T")

RETRYABLE_CODES = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_GRPC_CODES = frozenset({8, 13, 14})
_RETRYABLE_STATUS_NAMES = frozenset({"RESOURCE_EXHAUSTED", "UNAVAILABLE"})
_RETRYABLE_STATUS_RE = re.compile(r"\b(?:RESOURCE_EXHAUSTED|UNAVAILABLE)\b")
_RETRYABLE_HTTP_RE = re.compile(
  r"(?:\bHTTP(?:/\d+(?:\.\d+)?)?\s+|\bstatus(?:[\s_]*code)?[\s:=]+)"
  r"(?:429|500|502|503|504)\b",
  re.IGNORECASE,
)
_RETRYABLE_REASON_RE = re.compile(
  r"^\s*(?:429|500|502|503|504)\s*(?:[:.\-]\s*|\s+)"
  r"(?:too\s+many\s+requests|internal(?:\s+server)?\s+error|"
  r"bad\s+gateway|service\s+unavailable|gateway\s+timeout)\b",
  re.IGNORECASE,
)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
TTS_SAMPLE_RATE = 24000
LYRIA_TIMEOUT_SECONDS = 180.0
IMAGE_EXTENSIONS = pytypes.MappingProxyType(
  {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
  }
)
IMAGE_MAGIC = (
  (b"\x89PNG", "image/png"),
  (b"\xff\xd8\xff", "image/jpeg"),
  (b"RIFF", "image/webp"),
)


# ---------------------------------------------------------------------------
# Request dataclasses
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class ImageRequest:
  """Parameters for generating a single storyboard keyframe.

  Attributes:
    api: Registry API discriminator (``generate_content_image``).
    model: Image model identifier.
    prompt: Clean-frame visual description prompt.
    aspect_ratio: Target aspect ratio (``16:9``, ``9:16``, or ``1:1``).
    out_dir: Directory where ``shot_<index>.<ext>`` is written.
    shot_index: 1-based storyboard shot index.
  """

  api: str
  model: str
  prompt: str
  aspect_ratio: str
  out_dir: pathlib.Path
  shot_index: int


@dataclasses.dataclass(frozen=True)
class VideoRequest:
  """Parameters for generating a single video clip via Veo.

  Attributes:
    api: Registry API discriminator (``generate_videos``).
    model: Video model identifier.
    prompt: Three-clause motion prompt.
    keyframe: Optional path to the generated or user keyframe image.
    aspect_ratio: Target aspect ratio (``16:9`` or ``9:16``).
    duration_seconds: Clip duration in seconds (4, 6, or 8).
    out_dir: Directory where ``shot_<index>.mp4`` is written.
    shot_index: 1-based storyboard shot index.
    veo_audio: Whether Veo should synthesize native clip audio.
    resolution: Optional Veo resolution passthrough (``720p`` or ``1080p``).
    poll_interval: Seconds between operation status polls.
    poll_timeout: Per-clip polling deadline in seconds.
  """

  api: str
  model: str
  prompt: str
  keyframe: pathlib.Path | None
  aspect_ratio: str
  duration_seconds: int
  out_dir: pathlib.Path
  shot_index: int
  veo_audio: bool = False
  resolution: str | None = None
  poll_interval: float = 10.0
  poll_timeout: float = 900.0


@dataclasses.dataclass(frozen=True)
class TtsRequest:
  """Parameters for synthesising a voiceover WAV track via Gemini TTS.

  Attributes:
    api: Registry API discriminator (``generate_content_audio``).
    model: Gemini TTS model identifier.
    script: Voiceover script text.
    voice: Prebuilt Gemini TTS voice name (for example ``Kore``).
    out_wav: Destination path for the output WAV file.
    language_code: Optional BCP-47 language tag (for example ``en-US``).
  """

  api: str
  model: str
  script: str
  voice: str
  out_wav: pathlib.Path
  language_code: str | None = None


@dataclasses.dataclass(frozen=True)
class MusicRequest:
  """Parameters for generating a music bed WAV via Lyria REST ``:predict``.

  Attributes:
    api: Registry API discriminator (``predict_rest``).
    project: Google Cloud project ID.
    location: Vertex AI location (``global`` or regional endpoint).
    model: Lyria model identifier.
    prompt: ASCII English instrumental music prompt.
    out_wav: Destination path for the output WAV file.
    timeout: HTTP request timeout in seconds.
    negative_prompt: Optional negative music prompt.
    seed: Optional deterministic generation seed.
  """

  api: str
  project: str
  location: str
  model: str
  prompt: str
  out_wav: pathlib.Path
  timeout: float = LYRIA_TIMEOUT_SECONDS
  negative_prompt: str | None = None
  seed: int | None = None


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class MediaError(Exception):
  """Base class for media generation failures."""

  def __init__(
    self,
    message: str,
    shot_index: int | None = None,
    code: int | None = None,
  ) -> None:
    """Initialises a media generation failure.

    Args:
      message: Human-readable single-line error description.
      shot_index: 1-based shot index, or ``None`` for audio-level assets.
      code: Optional HTTP or operation error code.
    """
    super().__init__(message)
    self.shot_index = shot_index
    self.code: int | None = code


class MediaRefusalError(MediaError):
  """The model returned text (or nothing) instead of the requested media."""

  def __init__(
    self,
    shot_index: int | None,
    text_parts: str | Iterable[str] | None,
    model: str | None = None,
  ) -> None:
    """Initialises a refusal error with any explanatory text from the model.

    Args:
      shot_index: 1-based shot index, or ``None`` for voiceover refusal.
      text_parts: Text parts returned by the model instead of media.
      model: Model identifier that refused the request.
    """
    if isinstance(text_parts, str):
      parts_list = [text_parts]
    else:
      parts_list = [str(part) for part in (text_parts or []) if part]
    self.text_parts = parts_list
    quoted = " ".join(" ".join(part.split()) for part in self.text_parts)
    quoted = quoted or "(no text returned)"
    label = model or "model"
    subject = f"shot {shot_index}" if shot_index is not None else "voiceover"
    super().__init__(
      f"{subject}: {label} returned no media part; model text: {quoted}",
      shot_index,
    )


class PollTimeoutError(MediaError):
  """A long-running operation did not finish within ``--poll-timeout``."""

  def __init__(
    self,
    shot_index: int | None,
    timeout_seconds: float,
    operation_name: str | None = None,
  ) -> None:
    """Initialises a polling timeout error.

    Args:
      shot_index: 1-based shot index, or ``None`` if not shot-scoped.
      timeout_seconds: Deadline that elapsed.
      operation_name: Optional Vertex AI operation resource name.
    """
    self.timeout_seconds = timeout_seconds
    self.operation_name = operation_name
    op_label = f" {operation_name}" if operation_name else ""
    super().__init__(
      f"shot {shot_index}: video operation{op_label} not done after "
      f"{float(timeout_seconds):g} s (poll timeout)",
      shot_index,
    )


class RetryableError(MediaError):
  """A transient failure (quota, 5xx) that ``with_retry()`` may retry."""


class DependencyMissingError(Exception):
  """An optional runtime dependency (google-genai, google-auth) is absent."""

  def __init__(
    self, message: str, hint: str = "pip install -r requirements.txt"
  ) -> None:
    """Initialises a missing dependency error.

    Args:
      message: Description of the missing dependency.
      hint: Actionable installation command for the user.
    """
    super().__init__(message)
    self.hint = hint


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------
def is_retryable(exc: BaseException) -> bool:
  """Returns True for quota or transient server errors (429, 5xx).

  Inspects structured error codes and status names first, then falls back to
  word-boundary matching on status names and HTTP status prefixes so numeric
  operation IDs, support codes, and file paths containing ``429`` or ``503``
  do not trigger false retries.

  Args:
    exc: Exception raised by an SDK or REST call.

  Returns:
    True when the error is transient and safe to retry.
  """
  if isinstance(exc, RetryableError):
    return True
  if isinstance(
    exc, (MediaRefusalError, PollTimeoutError, DependencyMissingError)
  ):
    return False
  code = getattr(exc, "code", None)
  if code is None:
    code = getattr(exc, "status_code", None)
  if code is not None:
    try:
      numeric_code = int(code)
    except (TypeError, ValueError):
      numeric_code = None
    if numeric_code is not None:
      if (
        numeric_code in RETRYABLE_CODES or numeric_code in _RETRYABLE_GRPC_CODES
      ):
        return True
      if 400 <= numeric_code < 500:
        return False
  status = getattr(exc, "status", None)
  if isinstance(status, str) and status.upper() in _RETRYABLE_STATUS_NAMES:
    return True
  text = str(exc)
  return bool(
    _RETRYABLE_STATUS_RE.search(text)
    or _RETRYABLE_HTTP_RE.search(text)
    or _RETRYABLE_REASON_RE.search(text)
  )


def _wait_or_cancel(
  delay: float,
  cancel_event: threading.Event | None,
  sleep_fn: Callable[[float], None] | None = None,
) -> None:
  """Waits ``delay`` seconds, waking immediately when ``cancel_event`` fires."""
  if cancel_event is not None and cancel_event.is_set():
    raise KeyboardInterrupt
  wait_seconds = max(0.0, float(delay))
  if sleep_fn is not None:
    sleep_fn(wait_seconds)
  elif cancel_event is not None and isinstance(
    time.sleep, pytypes.BuiltinFunctionType
  ):
    if cancel_event.wait(wait_seconds):
      raise KeyboardInterrupt
  else:
    time.sleep(wait_seconds)
  if cancel_event is not None and cancel_event.is_set():
    raise KeyboardInterrupt


def with_retry(
  fn: Callable[[], _T],
  attempts: int = 3,
  base: float = 2.0,
  sleep: Callable[[float], None] | None = None,
  on_retry: Callable[[int, float, BaseException], None] | None = None,
  cancel_event: threading.Event | None = None,
) -> _T:
  """Calls ``fn()`` up to ``attempts`` times with exponential backoff.

  Only errors for which ``is_retryable()`` returns True are retried. The sleep
  function defaults to ``time.sleep`` looked up at call time so tests can
  monkeypatch ``time.sleep``.

  Args:
    fn: Zero-argument callable executing one API attempt.
    attempts: Maximum total attempts (clamped to at least 1).
    base: Exponential backoff base in seconds (delay is ``base ** attempt``).
    sleep: Optional sleep callable overriding ``time.sleep``.
    on_retry: Optional callback ``(attempt, delay_seconds, exc)``.
    cancel_event: Optional event signalling user interruption.

  Returns:
    Return value of ``fn()`` on the first successful attempt.

  Raises:
    KeyboardInterrupt: If ``cancel_event`` is set before a retry sleep.
    Exception: Re-raises the last exception when retries are exhausted or
      ``is_retryable()`` is False.
  """
  max_attempts = max(1, int(attempts))
  for attempt in range(1, max_attempts + 1):
    if cancel_event is not None and cancel_event.is_set():
      raise KeyboardInterrupt
    try:
      return fn()
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if attempt >= max_attempts or not is_retryable(exc):
        raise
      if cancel_event is not None and cancel_event.is_set():
        raise KeyboardInterrupt from None
      delay = float(base) ** attempt
      if on_retry is not None:
        on_retry(attempt, delay, exc)
      _wait_or_cancel(delay, cancel_event, sleep_fn=sleep)
  raise AssertionError("unreachable")  # pragma: no cover


# ---------------------------------------------------------------------------
# SDK access and client cache
# ---------------------------------------------------------------------------
_CLIENTS: dict[tuple[str, str], Any] = {}
_CLIENT_LOCK = threading.Lock()


def import_sdk() -> tuple[Any, Any]:
  """Imports ``google.genai`` lazily.

  Returns:
    Tuple of ``(google.genai, google.genai.types)``.

  Raises:
    DependencyMissingError: When ``google-genai`` is not installed.
  """
  try:
    from google import genai  # pylint: disable=import-outside-toplevel
    from google.genai import types  # pylint: disable=import-outside-toplevel
  except ImportError as exc:
    raise DependencyMissingError(
      "google-genai is required for --execute (pip install -r requirements.txt)"
    ) from exc
  return genai, types


def make_client(project: str, location: str) -> Any:
  """Returns one cached ``genai.Client`` per ``(project, location)`` pair.

  Args:
    project: Google Cloud project ID.
    location: Vertex AI location (for example ``global`` or ``us-central1``).

  Returns:
    Configured ``google.genai.Client`` instance targeting Vertex AI.
  """
  key = (project, location)
  with _CLIENT_LOCK:
    client = _CLIENTS.get(key)
    if client is None:
      genai, _ = import_sdk()
      client = genai.Client(enterprise=True, project=project, location=location)
      _CLIENTS[key] = client
    return client


def reset_clients() -> None:
  """Clears the cached ``genai.Client`` instances."""
  with _CLIENT_LOCK:
    _CLIENTS.clear()


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------
def as_bytes(data: object) -> bytes:
  """Normalises SDK media payloads (bytes, bytearray, or base64 text) to bytes.

  Args:
    data: Raw bytes-like object or valid base64-encoded ASCII string.

  Returns:
    Decoded raw media bytes.

  Raises:
    MediaError: When ``data`` is an unsupported type or invalid base64 text.
  """
  if isinstance(data, (bytes, bytearray, memoryview)):
    return bytes(data)
  if isinstance(data, str):
    try:
      return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
      raise MediaError("media payload string is not valid base64") from exc
  raise MediaError(f"unsupported media payload type {type(data).__name__}")


def _image_extension(mime_type: str) -> str:
  """Maps an image MIME type to a file extension (defaults to ``png``)."""
  mime = (mime_type or "").split(";")[0].strip().lower()
  if mime in IMAGE_EXTENSIONS:
    return IMAGE_EXTENSIONS[mime]
  subtype = mime.split("/", 1)[1] if "/" in mime else ""
  subtype = subtype[2:] if subtype.startswith("x-") else subtype
  return subtype or "png"


def _sniff_image_mime(data: bytes) -> str:
  """Infers an image MIME type from leading magic bytes, or ``""``."""
  for magic, mime in IMAGE_MAGIC:
    if data.startswith(magic):
      if mime == "image/webp" and data[8:12] != b"WEBP":
        continue
      return mime
  return ""


def _response_parts(resp: Any) -> list[Any]:
  """Returns ``resp.parts``, falling back to ``candidates[0].content.parts``."""
  parts = None
  try:
    parts = resp.parts
  except (AttributeError, ValueError, TypeError):
    parts = None
  if parts:
    return list(parts)
  candidates = getattr(resp, "candidates", None) or []
  if candidates:
    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) if content is not None else None
  return list(parts or [])


def _part_text(part: Any) -> str:
  """Returns stripped non-empty text from a response part, or ``""``."""
  text = getattr(part, "text", None)
  return str(text) if isinstance(text, str) and text.strip() else ""


def _pcm_sample_rate(
  mime_type: str | None, default: int = TTS_SAMPLE_RATE
) -> int:
  """Extracts ``rate=<hz>`` from PCM MIME strings, else returns ``default``."""
  for token in (mime_type or "").split(";"):
    key, _, value = token.strip().partition("=")
    if key.lower() == "rate" and value.strip().isdigit():
      return int(value.strip())
  return default


def _write_pcm_or_wav(
  audio_bytes: bytes,
  out_wav: pathlib.Path,
  sample_rate: int = TTS_SAMPLE_RATE,
) -> None:
  """Writes audio bytes as RIFF WAV, wrapping raw 16-bit mono PCM if needed."""
  out_wav.parent.mkdir(parents=True, exist_ok=True)
  if audio_bytes[:4] == b"RIFF":
    out_wav.write_bytes(audio_bytes)
    return
  with wave.open(str(out_wav), "wb") as wav_file:
    # pylint: disable=no-member
    wav_file.setnchannels(1)
    wav_file.setsampwidth(2)
    wav_file.setframerate(sample_rate)
    wav_file.writeframes(audio_bytes)
    # pylint: enable=no-member


# ---------------------------------------------------------------------------
# Image adapter (Gemini Image)
# ---------------------------------------------------------------------------
def generate_image(client: Any, request: ImageRequest) -> pathlib.Path:
  """Generates one keyframe image via ``generate_content`` (IMAGE modality).

  Args:
    client: Configured ``google.genai.Client``.
    request: Keyframe generation parameters.

  Returns:
    Path to the written image file (``work_dir/shot_{i}.<png|jpg|webp>``).

  Raises:
    MediaError: If ``request.api`` is unsupported or payload decoding fails.
    MediaRefusalError: If the model returned no image part.
  """
  if request.api != "generate_content_image":
    raise MediaError(
      f"shot {request.shot_index}: no image adapter for api '{request.api}'",
      request.shot_index,
    )
  _, types = import_sdk()
  resp = client.models.generate_content(
    model=request.model,
    contents=request.prompt,
    config=types.GenerateContentConfig(
      response_modalities=["IMAGE"],
      image_config=types.ImageConfig(aspect_ratio=request.aspect_ratio),
    ),
  )
  texts: list[str] = []
  for part in _response_parts(resp):
    blob = getattr(part, "inline_data", None)
    data = getattr(blob, "data", None) if blob is not None else None
    if data:
      mime = str(getattr(blob, "mime_type", None) or "")
      raw = as_bytes(data)
      if not mime:
        mime = _sniff_image_mime(raw)
      if mime.startswith("image/"):
        out = (
          pathlib.Path(request.out_dir)
          / f"shot_{request.shot_index}.{_image_extension(mime)}"
        )
        out.write_bytes(raw)
        return out
    text = _part_text(part)
    if text:
      texts.append(text)
  raise MediaRefusalError(request.shot_index, texts, model=request.model)


# ---------------------------------------------------------------------------
# Video adapter (Veo)
# ---------------------------------------------------------------------------
def poll_operation(
  client: Any,
  operation: Any,
  poll_interval: float,
  poll_timeout: float,
  shot_index: int | None = None,
  cancel_event: threading.Event | None = None,
) -> Any:
  """Polls ``client.operations.get(operation)`` until done or timed out.

  Args:
    client: Configured ``google.genai.Client``.
    operation: Long-running operation handle returned by ``generate_videos``.
    poll_interval: Seconds between polling calls.
    poll_timeout: Maximum total wait time in seconds (monotonic clock).
    shot_index: Optional 1-based shot index included in timeout errors.
    cancel_event: Optional event signalling user interruption.

  Returns:
    Completed operation object.

  Raises:
    PollTimeoutError: When ``poll_timeout`` elapses before ``operation.done``.
    KeyboardInterrupt: When ``cancel_event`` is set during polling.
  """
  start = time.monotonic()
  while not getattr(operation, "done", False):
    if cancel_event is not None and cancel_event.is_set():
      raise KeyboardInterrupt
    elapsed = time.monotonic() - start
    if elapsed >= poll_timeout:
      raise PollTimeoutError(
        shot_index, poll_timeout, getattr(operation, "name", None)
      )
    _wait_or_cancel(
      min(float(poll_interval), poll_timeout - elapsed), cancel_event
    )
    operation = client.operations.get(operation)
  return operation


def generate_video(
  client: Any,
  request: VideoRequest,
  cancel_event: threading.Event | None = None,
) -> pathlib.Path:
  """Generates one MP4 clip via Veo (image-to-video when a keyframe is given).

  Args:
    client: Configured ``google.genai.Client``.
    request: Video generation parameters.
    cancel_event: Optional event signalling user interruption.

  Returns:
    Path to the written MP4 clip (``work_dir/shot_{i}.mp4``).

  Raises:
    MediaError: On unsupported API, operation error, or missing inline bytes.
    PollTimeoutError: When polling exceeds ``request.poll_timeout``.
  """
  if request.api != "generate_videos":
    raise MediaError(
      f"shot {request.shot_index}: no video adapter for api '{request.api}'",
      request.shot_index,
    )
  _, types = import_sdk()
  config_kwargs: dict[str, Any] = {
    "aspect_ratio": request.aspect_ratio,
    "duration_seconds": int(request.duration_seconds),
    "enhance_prompt": True,
    "generate_audio": bool(request.veo_audio),
  }
  if request.resolution:
    config_kwargs["resolution"] = request.resolution
  image = (
    types.Image.from_file(location=str(request.keyframe))
    if request.keyframe
    else None
  )
  operation = client.models.generate_videos(
    model=request.model,
    source=types.GenerateVideosSource(prompt=request.prompt, image=image),
    config=types.GenerateVideosConfig(**config_kwargs),
  )
  operation = poll_operation(
    client,
    operation,
    request.poll_interval,
    request.poll_timeout,
    request.shot_index,
    cancel_event=cancel_event,
  )
  error = getattr(operation, "error", None)
  if error:
    code = (
      error.get("code")
      if isinstance(error, dict)
      else getattr(error, "code", None)
    )
    raise MediaError(
      f"shot {request.shot_index}: video generation failed: "
      f"{skill_common.one_line(error, limit=500)}",
      request.shot_index,
      code=code if isinstance(code, int) else None,
    )
  response = getattr(operation, "response", None) or getattr(
    operation, "result", None
  )
  videos = getattr(response, "generated_videos", None) or []
  if not videos:
    raise MediaError(
      f"shot {request.shot_index}: video operation finished without "
      "generated_videos",
      request.shot_index,
    )
  video = getattr(videos[0], "video", None)
  data = getattr(video, "video_bytes", None) if video is not None else None
  if not data:
    uri = getattr(video, "uri", None) if video is not None else None
    raise MediaError(
      f"shot {request.shot_index}: Veo returned no inline video_bytes "
      f"(uri={uri!r}); generate without output_gcs_uri so bytes are "
      "returned inline",
      request.shot_index,
    )
  out = pathlib.Path(request.out_dir) / f"shot_{request.shot_index}.mp4"
  out.write_bytes(as_bytes(data))
  return out


# ---------------------------------------------------------------------------
# TTS adapter (Gemini TTS)
# ---------------------------------------------------------------------------
def generate_tts(client: Any, request: TtsRequest) -> pathlib.Path:
  """Synthesises a voiceover WAV track via ``generate_content`` (AUDIO).

  Args:
    client: Configured ``google.genai.Client``.
    request: Voiceover synthesis parameters.

  Returns:
    Path to the written WAV file.

  Raises:
    MediaError: On unsupported API or invalid audio payload.
    MediaRefusalError: When the model returns no inline audio part.
  """
  if request.api != "generate_content_audio":
    raise MediaError(f"voiceover: no tts adapter for api '{request.api}'")
  _, types = import_sdk()
  speech_kwargs: dict[str, Any] = {
    "voice_config": types.VoiceConfig(
      prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=request.voice)
    ),
  }
  if request.language_code:
    speech_kwargs["language_code"] = request.language_code
  resp = client.models.generate_content(
    model=request.model,
    contents=request.script,
    config=types.GenerateContentConfig(
      response_modalities=["AUDIO"],
      speech_config=types.SpeechConfig(**speech_kwargs),
    ),
  )
  texts: list[str] = []
  for part in _response_parts(resp):
    blob = getattr(part, "inline_data", None)
    data = getattr(blob, "data", None) if blob is not None else None
    if data:
      rate = _pcm_sample_rate(getattr(blob, "mime_type", None))
      out_path = pathlib.Path(request.out_wav)
      _write_pcm_or_wav(as_bytes(data), out_path, sample_rate=rate)
      return out_path
    text = _part_text(part)
    if text:
      texts.append(text)
  raise MediaRefusalError(None, texts, model=request.model)


# ---------------------------------------------------------------------------
# Music adapter (Lyria, REST :predict)
# ---------------------------------------------------------------------------
def lyria_endpoint(project: str, location: str, model: str) -> str:
  """Builds the Vertex AI REST ``:predict`` URL for a Lyria model.

  Uses ``https://aiplatform.googleapis.com`` for ``global`` and
  ``https://<location>-aiplatform.googleapis.com`` for regional endpoints.

  Args:
    project: Google Cloud project ID.
    location: Vertex AI location.
    model: Lyria model ID.

  Returns:
    Full ``:predict`` endpoint URL.
  """
  if location == "global":
    host = "https://aiplatform.googleapis.com"
  else:
    host = f"https://{location}-aiplatform.googleapis.com"
  return (
    f"{host}/v1/projects/{project}/locations/{location}"
    f"/publishers/google/models/{model}:predict"
  )


def _fetch_adc_token() -> str:
  """Refreshes and returns an ADC OAuth2 bearer token."""
  # pylint: disable=import-outside-toplevel
  try:
    import google.auth
    from google.auth.transport import requests as auth_requests
  except ImportError as exc:
    raise DependencyMissingError(
      "google-auth is required for Lyria (pip install -r requirements.txt)"
    ) from exc
  # pylint: enable=import-outside-toplevel
  creds, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
  creds.refresh(auth_requests.Request())
  return str(creds.token)


def generate_music(request: MusicRequest) -> pathlib.Path:
  """Generates an instrumental music bed WAV via the Vertex REST endpoint.

  Request headers and OAuth bearer tokens are never included in raised error
  messages.

  Args:
    request: Music generation parameters.

  Returns:
    Path to the written WAV file.

  Raises:
    DependencyMissingError: When ``google-auth`` is not installed.
    RetryableError: On HTTP 429 or 5xx responses.
    MediaError: On non-retryable HTTP errors, network errors, or invalid JSON.
  """
  if request.api != "predict_rest":
    raise MediaError(f"music: no music adapter for api '{request.api}'")

  token = _fetch_adc_token()
  url = lyria_endpoint(request.project, request.location, request.model)
  url_path = urllib.parse.urlsplit(url).path

  instance: dict[str, Any] = {"prompt": request.prompt}
  if request.negative_prompt:
    instance["negative_prompt"] = request.negative_prompt
  parameters: dict[str, Any] = {}
  if request.seed is not None:
    instance["seed"] = int(request.seed)
  else:
    parameters["sample_count"] = 1
  body = {"instances": [instance], "parameters": parameters}

  http_req = urllib.request.Request(
    url,
    data=json.dumps(body).encode("utf-8"),
    headers={
      "Authorization": f"Bearer {token}",
      "Content-Type": "application/json; charset=utf-8",
    },
    method="POST",
  )
  try:
    with urllib.request.urlopen(http_req, timeout=request.timeout) as resp:
      raw = resp.read()
  except urllib.error.HTTPError as exc:
    code = int(getattr(exc, "code", 0) or 0)
    reason = skill_common.one_line(getattr(exc, "reason", "") or "", limit=80)
    message = (
      f"Lyria predict failed: HTTP {code} {reason} for {url_path}".rstrip()
    )
    if code in RETRYABLE_CODES:
      raise RetryableError(message, code=code) from None
    raise MediaError(message, code=code) from None
  except urllib.error.URLError as exc:
    reason = skill_common.one_line(getattr(exc, "reason", exc), limit=120)
    raise MediaError(f"Lyria predict failed: {reason} for {url_path}") from None

  try:
    payload = json.loads(raw.decode("utf-8"))
  except (ValueError, UnicodeDecodeError) as exc:
    raise MediaError(
      f"Lyria returned a non-JSON body for {url_path}: {exc}"
    ) from None
  predictions = (
    payload.get("predictions") if isinstance(payload, dict) else None
  )
  if not predictions:
    raise MediaError(f"Lyria returned no predictions for {url_path}")
  first = predictions[0] if isinstance(predictions[0], dict) else {}
  encoded_audio = first.get("audioContent") or first.get("bytesBase64Encoded")
  if not encoded_audio:
    raise MediaError(
      "Lyria prediction has neither audioContent nor bytesBase64Encoded"
    )
  out = pathlib.Path(request.out_wav)
  out.parent.mkdir(parents=True, exist_ok=True)
  out.write_bytes(as_bytes(encoded_audio))
  return out
