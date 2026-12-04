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
"""Unit tests for ``media_backend.py`` and ``model_registry.json``."""

from __future__ import annotations

import base64
import datetime as dt
import inspect
import pathlib
import threading
import time
from typing import Any

import pytest

import fake_genai
import test_helpers


@pytest.fixture
def backend() -> Any:
  """Loads a fresh ``media_backend`` module instance."""
  test_helpers.require_file("scene-machine/scripts/media_backend.py")
  return test_helpers.load_script(test_helpers.MEDIA_BACKEND)


class _StubError(Exception):
  """Minimal exception stub carrying optional HTTP code attributes."""

  def __init__(
    self,
    message: str,
    code: int | None = None,
    status_code: int | None = None,
  ) -> None:
    super().__init__(message)
    if code is not None:
      self.code = code
    if status_code is not None:
      self.status_code = status_code


def test_public_api_names(backend: Any) -> None:
  for name in (
    "MediaError",
    "MediaRefusalError",
    "PollTimeoutError",
    "DependencyMissingError",
    "is_retryable",
    "with_retry",
    "make_client",
    "as_bytes",
  ):
    assert hasattr(backend, name), name
  assert issubclass(backend.MediaRefusalError, backend.MediaError)
  assert issubclass(backend.PollTimeoutError, backend.MediaError)
  err = backend.MediaError("boom")
  assert err.code is None
  params = inspect.signature(backend.with_retry).parameters
  assert params["attempts"].default == 3
  assert params["base"].default == 2.0


@pytest.mark.parametrize(
  ("exc", "expected"),
  [
    (_StubError("quota", code=429), True),
    (_StubError("server", status_code=503), True),
    (_StubError("internal", code=500), True),
    (_StubError("bad gateway", code=502), True),
    (_StubError("gateway timeout", code=504), True),
    (_StubError("RESOURCE_EXHAUSTED: too many requests"), True),
    (_StubError("503 UNAVAILABLE"), True),
    (_StubError("HTTP 429 Too Many Requests"), True),
    (_StubError("HTTP/1.1 503 Service Unavailable"), True),
    (_StubError("HTTP/2 429 Too Many Requests"), True),
    (_StubError("503 Service Unavailable"), True),
    (_StubError("status_code=503 upstream"), True),
    (_StubError("operation quota", code=8), True),
    (_StubError("operation unavailable", code=14), True),
    (_StubError("bad request", code=400), False),
    (_StubError("PERMISSION_DENIED", code=403), False),
    (_StubError("Invalid argument: operation 8429031"), False),
    (_StubError("Prompt blocked (support code 15036243)"), False),
    (ValueError("503 files failed validation"), False),
    (ValueError("failed to read /tmp/run_5031/shot_1.png"), False),
    (ValueError("failed to read /tmp/run_503/shot_1.png"), False),
    (_StubError("count 429 exceeded limit", code=400), False),
    (ValueError("plain failure"), False),
  ],
)
def test_is_retryable(backend: Any, exc: BaseException, expected: bool) -> None:
  assert backend.is_retryable(exc) is expected


def test_refusal_and_timeout_are_not_retryable(backend: Any) -> None:
  refusal = backend.MediaRefusalError(2, ["I cannot do that"])
  timeout = backend.PollTimeoutError(2, 900.0)
  assert backend.is_retryable(refusal) is False
  assert backend.is_retryable(timeout) is False


def test_with_retry_succeeds_after_transient_errors(
  backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
  sleeps: list[float] = []
  monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(float(sec)))
  attempts: list[int] = []

  def flaky() -> str:
    attempts.append(1)
    if len(attempts) < 3:
      raise _StubError("UNAVAILABLE", code=503)
    return "ok"

  assert backend.with_retry(flaky, attempts=3, base=2.0) == "ok"
  assert len(attempts) == 3
  assert sleeps == [2.0, 4.0]


def test_with_retry_exhausts_attempts_on_transient_error(
  backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
  sleeps: list[float] = []
  monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(float(sec)))
  attempts: list[int] = []

  def always_fails() -> None:
    attempts.append(1)
    raise _StubError("RESOURCE_EXHAUSTED", code=429)

  with pytest.raises(_StubError):
    backend.with_retry(always_fails, attempts=3, base=2.0)
  assert len(attempts) == 3
  assert sleeps == [2.0, 4.0]


def test_with_retry_does_not_retry_fatal_error(
  backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
  sleeps: list[float] = []
  monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(float(sec)))
  attempts: list[int] = []

  def fatal() -> None:
    attempts.append(1)
    raise _StubError("INVALID_ARGUMENT", code=400)

  with pytest.raises(_StubError):
    backend.with_retry(fatal, attempts=3, base=2.0)
  assert len(attempts) == 1
  assert sleeps == []


def test_as_bytes_decodes_valid_payloads_and_rejects_non_base64(
  backend: Any,
) -> None:
  assert backend.as_bytes(b"raw-bytes") == b"raw-bytes"
  encoded = base64.b64encode(b"hello-media").decode("ascii")
  assert backend.as_bytes(encoded) == b"hello-media"
  with pytest.raises(backend.MediaError, match="base64"):
    backend.as_bytes("not base64!")
  with pytest.raises(backend.MediaError, match="unsupported"):
    backend.as_bytes(12345)


def test_legacy_generate_images_adapter_is_removed(
  backend: Any, tmp_path: pathlib.Path
) -> None:
  request = backend.ImageRequest(
    api="generate_images",
    model="imagen-4.0-generate-001",
    prompt="test",
    aspect_ratio="16:9",
    out_dir=tmp_path,
    shot_index=1,
  )
  with pytest.raises(backend.MediaError, match="no image adapter"):
    backend.generate_image(None, request)


def test_make_client_is_cached_per_location_and_uses_enterprise(
  backend: Any, fake_sdk: fake_genai.Recorder
) -> None:
  backend.reset_clients()
  client_a = backend.make_client("proj", "us-central1")
  client_b = backend.make_client("proj", "us-central1")
  client_c = backend.make_client("proj", "global")
  assert client_a is client_b
  assert client_a is not client_c
  assert len(fake_sdk.clients) == 2
  for recorded in fake_sdk.clients:
    assert recorded.get("enterprise") is True
    assert "vertexai" not in recorded
  assert {recorded["location"] for recorded in fake_sdk.clients} == {
    "us-central1",
    "global",
  }


def test_lyria_endpoint_hosts(backend: Any) -> None:
  assert backend.lyria_endpoint("p", "global", "lyria-002") == (
    "https://aiplatform.googleapis.com/v1/projects/p/locations/global"
    "/publishers/google/models/lyria-002:predict"
  )
  assert backend.lyria_endpoint("p", "us-central1", "lyria-002") == (
    "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/"
    "us-central1/publishers/google/models/lyria-002:predict"
  )


def test_poll_timeout_uses_monotonic_clock(
  backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
  now = {"t": 100.0}
  monkeypatch.setattr(time, "monotonic", lambda: now["t"])

  def fake_sleep(seconds: float) -> None:
    now["t"] += seconds

  monkeypatch.setattr(time, "sleep", fake_sleep)

  class _Ops:
    polls = 0

    def get(self, op: Any) -> Any:
      _Ops.polls += 1
      return op

  class _Client:
    operations = _Ops()

  op = type("Op", (), {"done": False, "name": "operations/x"})()
  with pytest.raises(backend.PollTimeoutError):
    backend.poll_operation(
      _Client(), op, poll_interval=10.0, poll_timeout=30.0, shot_index=1
    )
  assert 2 <= _Ops.polls <= 4


def test_poll_operation_and_with_retry_wake_on_cancel_event(
  backend: Any,
) -> None:
  cancel = threading.Event()
  timer = threading.Timer(0.05, cancel.set)
  timer.start()
  try:

    class _Ops:
      def get(self, op: Any) -> Any:
        return op

    class _Client:
      operations = _Ops()

    op = type("Op", (), {"done": False, "name": "operations/cancel"})()
    with pytest.raises(KeyboardInterrupt):
      backend.poll_operation(
        _Client(),
        op,
        poll_interval=30.0,
        poll_timeout=60.0,
        shot_index=1,
        cancel_event=cancel,
      )
  finally:
    timer.cancel()

  cancel_retry = threading.Event()
  retry_timer = threading.Timer(0.05, cancel_retry.set)
  retry_timer.start()
  try:
    with pytest.raises(KeyboardInterrupt):
      backend.with_retry(
        lambda: (_ for _ in ()).throw(_StubError("UNAVAILABLE", code=503)),
        attempts=3,
        base=30.0,
        cancel_event=cancel_retry,
      )
  finally:
    retry_timer.cancel()


# ---------------------------------------------------------------------------
# model_registry.json
# ---------------------------------------------------------------------------
@pytest.fixture
def registry() -> dict[str, Any]:
  """Loads the shipped ``model_registry.json``."""
  return test_helpers.load_registry()


def test_registry_defaults_are_valid_and_unique(
  registry: dict[str, Any],
) -> None:
  defaults_by_kind: dict[str, list[dict[str, Any]]] = {}
  for entry in registry["models"]:
    if entry.get("default"):
      defaults_by_kind.setdefault(entry["kind"], []).append(entry)
  assert set(defaults_by_kind) == {"image", "video", "tts", "music"}
  for kind, entries in defaults_by_kind.items():
    assert len(entries) == 1, kind
    entry = entries[0]
    assert entry["status"] in {"active", "preview"}
    assert entry.get("api")
    assert entry.get("last_verified")


def test_registry_entries_have_valid_schema_and_iso_dates(
  registry: dict[str, Any],
) -> None:
  for entry in registry["models"]:
    assert entry["status"] in {
      "active",
      "preview",
      "retired",
      "successor",
    }, entry["id"]
    if entry["status"] in {"active", "preview"} or entry.get("default"):
      assert entry.get("api"), entry["id"]
      assert entry.get("last_verified"), f"{entry['id']} lacks last_verified"
      dt.date.fromisoformat(entry["last_verified"])
    if entry["status"] == "retired":
      assert entry.get("replacement"), entry["id"]

  music_default = next(
    entry
    for entry in registry["models"]
    if entry["kind"] == "music" and entry.get("default")
  )
  assert music_default["api"] == "predict_rest"
  assert "global" in music_default["locations"]
