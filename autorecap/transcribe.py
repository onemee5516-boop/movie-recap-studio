"""Narration -> timed sentences (faster-whisper, MIT licence)."""
import re


def _load(model_size, compute_type):
    from faster_whisper import WhisperModel
    return WhisperModel(model_size, device="cpu", compute_type=compute_type)


def transcribe(audio_path, model_size="small", compute_type="int8",
               language="", progress=None, beam_size=None):
    import gc
    # beam 5 is the accurate default; "small" runs on a 1 GB free tier only
    # with beam 1 (measured: 1160 MB at beam 5, 860 MB at beam 1).
    if beam_size is None:
        beam_size = 1 if str(model_size).lower() == "small" else 5
    model = _load(model_size, compute_type)
    out = []
    lang = dur = None
    try:
        segments, info = model.transcribe(
            audio_path, vad_filter=True, word_timestamps=True,
            language=(language or None), beam_size=beam_size,
            condition_on_previous_text=True, temperature=0.0,
            no_speech_threshold=0.6, compression_ratio_threshold=2.4)
        lang = getattr(info, "language", None)
        dur = getattr(info, "duration", None)
        for s in segments:
            words = [{"start": float(w.start), "end": float(w.end), "word": (w.word or "").strip()}
                     for w in (s.words or [])]
            txt = (s.text or "").strip()
            if not txt:
                continue
            out.append({"start": float(s.start), "end": float(s.end),
                        "text": txt, "words": words})
            if progress:
                progress(float(s.end))
    finally:
        # release the whisper model's memory before CLIP loads
        try:
            del model
        except Exception:
            pass
        gc.collect()
    return {"segments": out, "language": lang, "duration": dur}


_SPLIT = re.compile(r"(?<=[.!?…؟])\s+")


def group_sentences(segments, min_dur=1.0, max_dur=14.0):
    """Whisper segments -> one sentence per entry, with real durations to edit to."""
    parts = []
    for s in segments:
        pieces = [p for p in _SPLIT.split(s["text"]) if p.strip()]
        if len(pieces) <= 1:
            parts.append(dict(s))
            continue
        total = sum(len(p) for p in pieces) or 1
        cur = s["start"]
        dur = max(0.1, s["end"] - s["start"])
        words = list(s["words"])
        for p in pieces:
            d = dur * (len(p) / total)
            parts.append({"start": cur, "end": cur + d, "text": p.strip(),
                          "words": [w for w in words
                                    if cur <= (w["start"] + w["end"]) / 2.0 < cur + d]})
            cur += d
    merged = []
    for s in parts:
        if merged and (s["end"] - s["start"]) < min_dur:
            prev = merged[-1]
            prev["text"] = (prev["text"] + " " + s["text"]).strip()
            prev["end"] = s["end"]
            prev["words"] = prev["words"] + s["words"]
        elif merged and (merged[-1]["end"] - merged[-1]["start"]) < min_dur:
            prev = merged[-1]
            prev["text"] = (prev["text"] + " " + s["text"]).strip()
            prev["end"] = s["end"]
            prev["words"] = prev["words"] + s["words"]
        else:
            merged.append(dict(s))
    final = []
    for s in merged:
        if (s["end"] - s["start"]) <= max_dur or not s["words"]:
            final.append(s)
            continue
        chunk, start = [], s["start"]
        for w in s["words"]:
            chunk.append(w)
            if w["end"] - start >= max_dur:
                final.append({"start": start, "end": w["end"],
                              "text": " ".join(x["word"] for x in chunk), "words": chunk})
                chunk, start = [], w["end"]
        if chunk:
            final.append({"start": start, "end": chunk[-1]["end"],
                          "text": " ".join(x["word"] for x in chunk), "words": chunk})
    return [s for s in final if s["text"].strip()]
