"""Every editing rule in one place. Change numbers here, not in the code."""
from dataclasses import dataclass, asdict, fields


@dataclass
class EditRules:
    # ---- shot selection ----
    min_shot: float = 2.0          # seconds, shortest cut (default range 2.0-2.5)
    max_shot: float = 2.5          # HARD CAP: no shot may be longer than this
    target_shot: float = 2.25      # beats aim for this length inside the range
    max_shots_per_sentence: int = 6
    novelty_penalty: float = 0.45  # how hard to avoid re-using a scene
    chronology_weight: float = 0.0 # 0 = pure meaning, >0 = prefers film order
    min_scene_len: float = 0.9     # scenes shorter than this are merged away
    # how a narration segment is covered:
    #   "beats"       -> segment split into <=max_shot beats, each beat gets its
    #                    own semantically matched shot, leftover filled with a
    #                    freeze frame (default)
    #   "single_shot" -> one shot per segment, freeze-extended to the segment end
    fill_mode: str = "beats"
    freeze_fill: bool = True       # extend a short shot with its last frame
    # ---- analysis ----
    scene_threshold: float = 27.0
    scene_downscale: int = 3
    keyframes_per_scene: int = 3
    whisper_model: str = "small"
    whisper_compute_type: str = "int8"
    whisper_language: str = ""     # "" = auto detect
    max_source_minutes: float = 0.0  # 0 = analyse the whole film
    translate_to_english: bool = True  # non-English narration (CLIP text is English)
    # ---- visuals ----
    out_w: int = 1920
    out_h: int = 1080
    fps: int = 30
    crop_pct: float = 0.05         # 5% crop on every side
    mirror: bool = True            # hflip every shot
    punch_in: float = 1.07         # slow zoom-in across the shot (1.0 = off)
    # ---- audio ----
    narration_lufs: float = -16.0
    narration_peak_db: float = -6.0
    music_under_db: float = -20.0  # music level under the narration (18-22)
    duck_db: float = 9.0           # sidechain ducking depth (6-12)
    program_lufs: float = -14.0    # YouTube target
    program_peak_db: float = -1.0  # export true peak per the standard (-1 dBTP)
    audio_sr: int = 48000
    audio_bitrate: str = "320k"
    # ---- captions ----
    captions: bool = True
    caption_font: str = "DejaVu Sans"
    caption_font_ar: str = "Noto Sans Arabic"
    caption_size: int = 52
    caption_margin_v: int = 96
    caption_max_chars: int = 42
    caption_max_seconds: float = 2.6
    caption_shadow: int = 0        # standard: no shadow / no circular shape on text
    caption_max_lines: int = 2
    # ---- export ----
    video_bitrate: str = "16M"
    preset: str = "veryfast"

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in names})
