"""Caption burning as a separate, chunked post-process.

The main export never touches libass. If captions are on, this module burns
them over the finished video in slices, so each libass pass stays small.
"""
import os

from .captions import _chunks, _ts, _shape_rtl, has_arabic, pick_font


def write_chunk_ass(beats, rules, out_path, offset, duration):
    W, H = rules.out_w, rules.out_h
    font = pick_font(beats, rules)      # Arabic needs a real Arabic font
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\n"
            "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,%s,%d,&H00FFFFFF,&H000000FF,&H00101010,&H80000000,0,0,0,0,100,100,"
            "0.4,0,1,3,%d,2,72,72,%d,1\n\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n") % (
        W, H, font, rules.caption_size, rules.caption_shadow,
        rules.caption_margin_v)
    lines = []
    for b in beats:
        rows = _chunks(b.get("words") or [], b["text"], rules.caption_max_chars,
                       rules.caption_max_seconds)
        if not rows:
            txt = (b["text"] or "").strip()
            if txt:
                rows = [{"start": b["start"], "end": b["end"], "text": txt}]
        for ln in rows:
            s, e = ln["start"] - offset, ln["end"] - offset
            if e <= 0 or s >= duration:
                continue
            s, e = max(0.0, s), min(duration, e)
            txt = ln["text"].replace("\n", " ").replace("{", "(").replace("}", ")")
            if has_arabic(txt):
                txt = _shape_rtl(txt)       # libass lays Arabic out LTR: shape + order it here
            if txt:
                lines.append("Dialogue: 0,%s,%s,Default,,0,0,0,,%s" % (_ts(s), _ts(e), txt))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(head + "\n".join(lines) + "\n")
    return len(lines)
