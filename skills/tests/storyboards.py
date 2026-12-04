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
"""Synthetic ``storyboard.json`` builders for assembler and generator tests.

``render_variants(media_dir)`` returns named assembler cases pointing at lavfi
fixtures; ``generator_storyboard(...)`` builds a valid generator input whose
default voiceover length scales automatically with spot duration.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import skill_common

STAGES = ["Attract", "Brand", "Connect", "Proof", "Direct", "Direct"]
PALETTE = {
  "backgroundHex": "#0F172A",
  "primaryAccentHex": "#38BDF8",
  "secondaryAccentHex": "#F59E0B",
  "textLightHex": "#F8FAFC",
}
MOTION = (
  "[VISUAL ANCHOR LOCK] Frosted cloudberries on dark slate remain sharp and "
  "fixed. [CAMERA TRAJECTORY] Slow Dolly Push-In toward the central cluster. "
  "[LIGHTING & MICRO-PHYSICS] Warm dawn light sweeps gently across the frost."
)
VISUAL = (
  "Cinematic macro photography of frosted Arctic cloudberries on dark slate "
  "(#0F172A) with ice-blue (#38BDF8) rim light, shallow depth of field. Clean "
  "commercial cinema frame with no overlaid UI text, buttons, subtitles, or "
  "watermarks."
)
# 58 words, ASCII only.
VOICEOVER_58 = (
  "Cold mornings leave skin feeling tired and tight. Meet NordicGlow Radiant "
  "Renewal Serum, made with wild Arctic cloudberries and pure hyaluronic "
  "acid. One drop delivers deep, lasting hydration and restores a luminous, "
  "balanced glow in twenty-four hours. Dermatologically tested, fragrance "
  "free, and gentle enough for every morning. Reveal your natural radiance "
  "today with NordicGlow."
)
MUSIC_PROMPT = (
  "Modern Scandinavian electronic ambient pop commercial soundtrack, warm "
  "synth arpeggios, crisp minimal percussion, uplifting build, 112 BPM, "
  "instrumental."
)


def word_count(text: str) -> int:
  """Counts whitespace-delimited words in ``text``."""
  return len([word for word in text.split() if word.strip()])


def words(count: int) -> str:
  """Returns an ASCII sentence containing exactly ``count`` words."""
  base_words = VOICEOVER_58.split()
  out: list[str] = []
  while len(out) < count:
    out.extend(base_words)
  return " ".join(out[:count])


def shot(
  index: int,
  clip: pathlib.Path | str | None,
  overlay: bool = True,
  dur: float = 6.0,
) -> dict[str, Any]:
  """Builds one synthetic storyboard shot dict."""
  entry: dict[str, Any] = {
    "shotIndex": index,
    "abcdStage": STAGES[min(index, len(STAGES)) - 1],
    "durationSeconds": dur,
    "visualPrompt": f"Synthetic test frame {index}. {VISUAL}",
    "motionPrompt": MOTION,
    "voiceoverSegment": f"Segment {index}.",
    "typoOverlay": (
      {"headline": f"Headline {index}", "subtext": f"Subtext line {index}"}
      if overlay
      else {}
    ),
  }
  if clip is not None:
    entry["clipFile"] = str(clip)
  return entry


def base(
  media: pathlib.Path,
  num_shots: int = 5,
  aspect: str = "16:9",
  square: bool = False,
  clips: list[pathlib.Path | str] | None = None,
  vo: bool = True,
  music: bool = True,
  dur: float = 6.0,
  overlays: bool = True,
  vo_file: str = "voiceover.wav",
) -> dict[str, Any]:
  """Builds an assembler-ready storyboard pointing at synthetic lavfi media."""
  media = pathlib.Path(media)
  clip_list: list[pathlib.Path | str] = clips or [
    media / f"shot_{(index - 1) % 5 + 1}.mp4"
    for index in range(1, num_shots + 1)
  ]
  storyboard: dict[str, Any] = {
    "brandName": "NordicGlow",
    "campaignTitle": "Synthetic Benchmark Spot",
    "language": "en-US",
    "aspectRatio": aspect,
    "exportSquareCrop": square,
    "totalDurationSeconds": dur * num_shots,
    "brandPalette": dict(PALETTE),
    "endcardSpec": {
      "enabled": True,
      "durationSec": 3.0,
      "headline": "Synthetic Endcard Headline",
      "subheadline": "Benchmark subheadline",
      "ctaText": "Learn More",
      "ctaUrl": "nordicglow.example",
    },
    "audioSpec": {
      "voiceoverScript": VOICEOVER_58,
      "musicPrompt": MUSIC_PROMPT,
      "musicDuckVolume": 0.28,
      "targetLufs": -14.0,
      "fadeOutSeconds": 1.5,
    },
    "shots": [
      shot(index, clip_list[index - 1], overlay=overlays, dur=dur)
      for index in range(1, num_shots + 1)
    ],
  }
  if vo:
    storyboard["audioSpec"]["voiceoverFile"] = str(media / vo_file)
  if music:
    storyboard["audioSpec"]["musicFile"] = str(media / "music.wav")
  return storyboard


def render_variants(media: pathlib.Path) -> dict[str, Any]:
  """Returns all named assembler test cases (storyboard dict or raw text)."""
  media = pathlib.Path(media)
  variants: dict[str, Any] = {}
  variants["sb_5x6_16x9"] = base(media, 5)
  variants["sb_5x6_9x16_square"] = base(media, 5, aspect="9:16", square=True)
  variants["sb_3x6_16x9"] = base(media, 3)
  variants["sb_1x1"] = base(media, 5, aspect="1:1")
  variants["sb_bad_aspect"] = base(media, 5, aspect="4:3")
  variants["sb_one_shot"] = base(media, 1)
  variants["sb_seven_shots"] = base(media, 7)
  variants["sb_zero_duration"] = base(media, 3, dur=0)
  bad_hex = base(media, 3)
  bad_hex["brandPalette"]["primaryAccentHex"] = "notahex"
  variants["sb_bad_hex"] = bad_hex
  null_head = base(media, 3)
  null_head["shots"][1]["typoOverlay"] = {"headline": None, "subtext": None}
  variants["sb_null_headline"] = null_head

  short = base(media, 3)
  short["shots"][1]["clipFile"] = str(media / "short_2s.mp4")
  variants["sb_short_2s"] = short
  short_no = base(media, 3, overlays=False)
  short_no["shots"][1]["clipFile"] = str(media / "short_2s.mp4")
  variants["sb_short_2s_no_overlay"] = short_no
  short1 = base(media, 3)
  short1["shots"][1]["clipFile"] = str(media / "short_1s.mp4")
  variants["sb_short_1s"] = short1
  short1_no = base(media, 3, overlays=False)
  short1_no["shots"][1]["clipFile"] = str(media / "short_1s.mp4")
  variants["sb_short_1s_no_overlay"] = short1_no

  long8 = base(media, 3)
  long8["shots"][1]["clipFile"] = str(media / "long_8s.mp4")
  variants["sb_long_8s"] = long8
  variants["sb_4s_shots"] = base(
    media, 5, clips=[media / "clip_4s.mp4"] * 5, dur=4
  )
  vfr = base(media, 3)
  vfr["shots"][0]["clipFile"] = str(media / "vfr_30fps.mp4")
  variants["sb_vfr_30fps"] = vfr
  p1080 = base(media, 3)
  p1080["shots"][0]["clipFile"] = str(media / "clip_1080p.mp4")
  variants["sb_1080p_silent_audio"] = p1080
  variants["sb_flat_gray"] = base(media, 3, clips=[media / "flat_gray.mp4"] * 3)

  missing = base(media, 5)
  missing["shots"][3]["clipFile"] = str(media / "does_not_exist.mp4")
  variants["sb_missing_clip"] = missing
  variants["sb_embedded_audio"] = base(
    media, 3, clips=[media / "shot_with_audio.mp4"] * 3, vo=False, music=False
  )
  variants["sb_no_audio"] = base(media, 3, vo=False, music=False)
  variants["sb_vo_only"] = base(media, 3, music=False)
  variants["sb_music_only"] = base(media, 3, vo=False)
  variants["sb_noise_vo"] = base(media, 3, vo_file="voiceover_noise.wav")
  uri = base(media, 5)
  for shot_entry in uri["shots"]:
    shot_entry["clipFile"] = (
      "file://" + shot_entry["clipFile"] + "?encoding=base64"
    )
  variants["sb_uri_clips"] = uri
  variants["malformed"] = "{ this is not json"
  return variants


def write_variants(
  media: pathlib.Path, out_dir: pathlib.Path
) -> dict[str, pathlib.Path]:
  """Writes all render storyboard variants to ``out_dir`` as JSON files."""
  out_dir = pathlib.Path(out_dir)
  out_dir.mkdir(parents=True, exist_ok=True)
  paths: dict[str, pathlib.Path] = {}
  for name, storyboard in render_variants(media).items():
    path = out_dir / f"{name}.json"
    content = (
      storyboard
      if isinstance(storyboard, str)
      else json.dumps(storyboard, indent=2) + "\n"
    )
    path.write_text(content, encoding="utf-8")
    paths[name] = path
  return paths


def generator_storyboard(
  num_shots: int = 5,
  aspect: str = "16:9",
  durations: list[int] | None = None,
  voiceover_words: int | None = None,
  music_prompt: str = MUSIC_PROMPT,
  language: str = "en-US",
  square: bool = False,
) -> dict[str, Any]:
  """Builds a valid generator input storyboard with duration-scaled copy."""
  shot_durations = durations or [6] * num_shots
  total_seconds = sum(shot_durations)
  if voiceover_words is None:
    min_words, max_words = skill_common.voiceover_word_bounds(total_seconds)
    voiceover_words = (min_words + max_words) // 2
  return {
    "brandName": "NordicGlow",
    "campaignTitle": "Radiant Renewal Launch",
    "language": language,
    "aspectRatio": aspect,
    "exportSquareCrop": square,
    "totalDurationSeconds": total_seconds,
    "brandPalette": dict(PALETTE),
    "endcardSpec": {
      "enabled": True,
      "durationSec": 3.0,
      "headline": "Reveal Your Natural Radiance",
      "subheadline": "NordicGlow Radiant Renewal Serum",
      "ctaText": "Discover More",
      "ctaUrl": "nordicglow.example",
    },
    "audioSpec": {
      "voiceoverScript": words(voiceover_words),
      "musicPrompt": music_prompt,
      "musicDuckVolume": 0.28,
      "targetLufs": -14.0,
      "fadeOutSeconds": 1.5,
    },
    "shots": [
      {
        "shotIndex": index,
        "abcdStage": STAGES[min(index, len(STAGES)) - 1],
        "durationSeconds": shot_durations[index - 1],
        "visualPrompt": f"Scene {index}. {VISUAL}",
        "motionPrompt": f"mp{index} {MOTION}",
        "voiceoverSegment": f"Segment {index}.",
        "typoOverlay": {
          "headline": f"Headline {index}",
          "subtext": f"Subtext {index}",
        },
      }
      for index in range(1, num_shots + 1)
    ],
  }


def write_json(path: pathlib.Path, data: Any) -> pathlib.Path:
  """Serialises ``data`` as indented JSON into ``path``."""
  path = pathlib.Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
  return path
