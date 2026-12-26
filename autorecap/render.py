"""EDL -> MP4: shot extraction, the visual rules, captions, audio, export."""
import os

from . import media
from .captions import build_ass


def shot_vf(rules, shot_dur):
    """The visual treatment every shot gets."""
    parts = []
    if rules.crop_pct > 0:
        keep = max(0.5, 1.0 - rules.crop_pct)
        parts.append("crop=trunc(iw*%.4f/2)*2:trunc(ih*%.4f/2)*2" % (keep, keep))
    parts.append("scale=%d:%d:force_original_aspect_ratio=increase" % (rules.out_w, rules.out_h))
    parts.append("crop=%d:%d" % (rules.out_w, rules.out_h))
    if rules.mirror:
        parts.append("hflip")
    if rules.punch_in and rules.punch_in > 1.001:
        frames = max(1, int(round(shot_dur * rules.fps)))
        k = rules.punch_in - 1.0
        parts.append(
            "zoompan=z='min(1+%.4f*on/%d,%.4f)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            ":d=1:s=%dx%d:fps=%d" % (k, frames, rules.punch_in, rules.out_w, rules.out_h, rules.fps))
    else:
        parts.append("fps=%d" % rules.fps)
    parts.append("setsar=1")
    parts.append("format=yuv420p")
    return ",".join(parts)


def render_shots(edl, film_path, rules, workdir, on_shot=None):
    """One small mp4 per shot, already cropped/mirrored/punch-in/freeze-filled."""
    parts_dir = os.path.join(workdir, "parts")
    os.makedirs(parts_dir, exist_ok=True)
    paths = []
    for e in edl:
        out = os.path.join(parts_dir, "shot_%05d.mp4" % e["i"])
        vf = shot_vf(rules, e["shot_dur"])
        if e["freeze"] and e["freeze"] > 0.001:
            vf += ",tpad=stop_mode=clone:stop_duration=%.3f" % e["freeze"]
        if not (os.path.exists(out) and os.path.getsize(out) > 1000):
            media.extract_clip(film_path, e["src_in"], e["shot_dur"], out, vf, rules.fps)
        paths.append(out)
        if on_shot:
            on_shot(e, out)
    return paths


def build_preview(parts, out_path, workdir, audio_path=None):
    """Grow-able preview the browser can play while rendering continues."""
    tmp = os.path.join(workdir, "preview_src.mp4")
    media.concat(parts, tmp, workdir)
    if audio_path:
        media.run([media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                   "-i", tmp, "-i", os.path.abspath(audio_path),
                   "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                   "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                   "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                   "-shortest", out_path])
    else:
        media.run([media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                   "-i", tmp, "-c", "copy",
                   "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                   out_path])
    return out_path


def build_audio_mix(narration_path, music_path, rules, workdir):
    """Narration + optional music with ducking -> a WAV at the narration levels."""
    premix = os.path.join(workdir, "premix.wav")
    have_music = bool(music_path and os.path.exists(music_path))
    narr = ("[0:a]aresample=%d,loudnorm=I=%.1f:TP=%.1f:LRA=11[narr]"
            % (rules.audio_sr, rules.narration_lufs, rules.narration_peak_db))
    if have_music:
        graph = (narr + ";[narr]asplit=2[n1][nsc];"
                 "[1:a]aresample=%d,volume=%.1fdB[mus];"
                 "[mus][nsc]sidechaincompress=threshold=0.02:ratio=8:attack=8:release=350:makeup=1[duck];"
                 "[n1][duck]amix=inputs=2:duration=first:normalize=0[mix]"
                 % (rules.audio_sr, rules.music_under_db))
        cmd = [media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", os.path.abspath(narration_path),
               "-stream_loop", "-1", "-i", os.path.abspath(music_path),
               "-filter_complex", graph, "-map", "[mix]",
               "-c:a", "pcm_s16le", "-ar", str(rules.audio_sr), premix]
    else:
        graph = narr + ";[narr]anull[mix]"
        cmd = [media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", os.path.abspath(narration_path),
               "-filter_complex", graph, "-map", "[mix]",
               "-c:a", "pcm_s16le", "-ar", str(rules.audio_sr), premix]
    media.run(cmd)
    return premix


def normalise_audio(premix, rules, workdir, tries=3):
    """Two-pass loudness: measure, apply gain + peak limiter, re-measure."""
    cur = premix
    for k in range(tries):
        m = media.measure_loudness(cur)
        lufs = m.get("input_i")
        if lufs is None or lufs < -60:
            return cur, m
        gain = rules.program_lufs - lufs
        if abs(gain) < 0.3 and (m.get("input_tp") or 0) <= rules.program_peak_db + 0.3:
            return cur, m
        out = os.path.join(workdir, "premix_norm%d.wav" % k)
        media.run([media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", cur,
                   "-af", "volume=%.2fdB,alimiter=limit=%.4f:level=disabled"
                          % (gain, 10 ** (rules.program_peak_db / 20.0)),
                   "-c:a", "pcm_s16le", "-ar", str(rules.audio_sr), out])
        cur = out
    return cur, media.measure_loudness(cur)


AR_FONT_DIRS = ("/usr/share/fonts/truetype/noto", "/usr/share/fonts/noto",
                "/usr/share/fonts/truetype/noto-extra",
                "/usr/share/fonts/truetype/noto-arabic", "/usr/share/fonts/opentype/noto",
                "/usr/share/fonts/truetype/kacst", "/usr/share/fonts/truetype/amiri",
                "/Library/Fonts")


def arabic_font_dir():
    """Directory that actually holds a font with Arabic glyphs, or ''."""
    for d in AR_FONT_DIRS + ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts"):
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            if any(f.lower().endswith((".ttf", ".otf")) and "arabic" in f.lower()
                   or "kacst" in f.lower() or "amiri" in f.lower() for f in files):
                return root
    return ""


def fonts_dir():
    """One font directory for libass: prefer one that carries Arabic glyphs."""
    env = os.environ.get("AUTORECAP_FONTS")
    if env and os.path.isdir(env):
        return env
    ar = arabic_font_dir()
    if ar:
        return ar
    for d in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype",
              "/usr/share/fonts", "C:/Windows/Fonts", "/System/Library/Fonts"):
        if os.path.isdir(d):
            return d
    return ""


def build_final(parts, narration_path, music_path, rules, workdir, out_path, beats=None,
                on_progress=None, total_duration=None):
    """Concat shots, burn captions, mix + master the audio, export 1080p30."""
    concat_mp4 = os.path.join(workdir, "concat.mp4")
    media.concat(parts, concat_mp4, workdir)
    premix = build_audio_mix(narration_path, music_path, rules, workdir)
    mastered, measured = normalise_audio(premix, rules, workdir)
    vf = []
    if rules.captions and beats:
        # burn captions in this same pass: one ass for the whole timeline,
        # formatted by the same code the chunked caption stage used.
        from .caption_chunks import write_chunk_ass
        _total = total_duration or max([float(b.get("end") or 0.0) for b in beats] or [0.0])
        write_chunk_ass(beats, rules, os.path.join(workdir, "captions.ass"),
                        0.0, max(1.0, _total))
        fd = fonts_dir()
        vf.append("ass=captions.ass" + (":fontsdir=%s" % fd if fd else ""))
    vf.append("fps=%d" % rules.fps)
    vf.append("format=yuv420p")
    cmd = [media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-i", "concat.mp4", "-i", os.path.abspath(mastered),
           "-filter_complex", "[0:v]%s[vout]" % ",".join(vf),
           "-map", "[vout]", "-map", "1:a:0",
           "-c:v", "libx264", "-preset", rules.preset, "-b:v", rules.video_bitrate,
           "-maxrate", "20M", "-bufsize", "32M", "-r", str(rules.fps),
           "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
           "-c:a", "aac", "-b:a", rules.audio_bitrate, "-ar", str(rules.audio_sr),
           "-movflags", "+faststart", "-shortest", os.path.abspath(out_path)]
    if on_progress and total_duration:
        media.run_progress(cmd, total_duration, on_progress, cwd=workdir)
    else:
        media.run(cmd, cwd=workdir)
    return out_path, {"premix": media.measure_loudness(premix), "mastered": measured}


def burn_captions_chunked(parts, durations, beats, rules, workdir, out_path,
                          chunk_seconds=150.0, on_progress=None):
    """Burn captions over the finished edit in slices (one libass pass each)."""
    from .caption_chunks import write_chunk_ass
    groups, cur, acc, t = [], [], 0.0, 0.0
    for p, d in zip(parts, durations):
        cur.append((p, t, d))
        acc += d
        t += d
        if acc >= chunk_seconds:
            groups.append(cur)
            cur, acc = [], 0.0
    if cur:
        groups.append(cur)
    outs = []
    fd = fonts_dir()
    for gi, g in enumerate(groups):
        start = g[0][1]
        dur = sum(d for _, _, d in g)
        src = os.path.join(workdir, "cap_src_%03d.mp4" % gi)
        media.concat([p for p, _, _ in g], src, workdir)
        ass = os.path.join(workdir, "cap_%03d.ass" % gi)
        write_chunk_ass(beats, rules, ass, start, dur)
        dst = os.path.join(workdir, "cap_out_%03d.mp4" % gi)
        vf = "ass=%s%s,format=yuv420p" % (ass, (":fontsdir=%s" % fd) if fd else "")
        media.run([media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                   "-i", src, "-vf", vf, "-an",
                   "-c:v", "libx264", "-preset", rules.preset, "-threads", "1",
                   "-b:v", rules.video_bitrate, "-r", str(rules.fps),
                   "-pix_fmt", "yuv420p", dst])
        outs.append(dst)
        if on_progress:
            on_progress((gi + 1) / len(groups))
    media.concat(outs, out_path, workdir)
    return out_path


def mux_audio(video_path, audio_source, out_path):
    """Picture from one file, mastered audio from another."""
    media.run([media.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", os.path.abspath(video_path), "-i", os.path.abspath(audio_source),
               "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
               "-movflags", "+faststart", "-shortest", os.path.abspath(out_path)])
    return out_path
