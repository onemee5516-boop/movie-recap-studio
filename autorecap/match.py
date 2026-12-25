"""Semantic shot matching: narration beat -> best film scene (CLIP cosine).

Rules enforced here (from the editing research + the user's spec):
  * no shot may be longer than rules.max_shot (2.5 s)
  * a shot shorter than the narration it covers is freeze-extended with its
    own last frame until the two durations are equal
  * matching is by meaning (CLIP text<->image), not by film order
"""
import math

import numpy as np

from .textprep import keywords, prompt_ensemble


def beat_count(dur, rules):
    """How many shots a narration segment should be cut into.

    Aims for shot lengths inside [min_shot, max_shot] (default 2.0-2.5 s),
    closest to target_shot, and never above max_shot.
    """
    if dur <= rules.max_shot:
        return 1
    best = None
    for n in range(1, int(math.ceil(dur / max(0.1, rules.min_shot))) + 2):
        length = dur / n
        if length > rules.max_shot + 1e-9:
            continue
        in_range = length >= rules.min_shot - 1e-9
        score = (0 if in_range else 1, abs(length - rules.target_shot))
        if best is None or score < best[0]:
            best = (score, n)
    return best[1] if best else 1


def make_beats(sentences, rules):
    """Split narration into edit beats no longer than one shot."""
    beats = []
    if rules.fill_mode == "single_shot":
        for si, s in enumerate(sentences):
            dur = max(0.2, s["end"] - s["start"])
            beats.append({"seg": si, "start": s["start"], "end": s["end"], "dur": dur,
                          "text": s["text"], "words": s["words"]})
        return beats
    for si, s in enumerate(sentences):
        dur = max(0.2, s["end"] - s["start"])
        n = beat_count(dur, rules)
        step = dur / n
        for k in range(n):
            bs = s["start"] + k * step
            be = bs + step
            words = [w for w in s["words"]
                     if bs - 1e-6 <= (w["start"] + w["end"]) / 2.0 < be + 1e-6]
            txt = " ".join(w["word"] for w in words).strip() or s["text"]
            beats.append({"seg": si, "start": bs, "end": be, "dur": be - bs,
                          "text": txt, "words": words})
    return beats


def _text_vectors(beats, sentences, embed_texts):
    """Blend of (sentence context, beat keywords), each prompt-ensembled."""
    def emb_ens(strings):
        if not strings:
            return np.zeros((0, 512), np.float32)
        acc = None
        for prompt in range(3):
            batch = [prompt_ensemble(t)[prompt] for t in strings]
            v = embed_texts(batch)
            acc = v if acc is None else acc + v
        acc = acc / 3.0
        n = np.linalg.norm(acc, axis=1, keepdims=True)
        n[n == 0] = 1.0
        return acc / n

    sent_texts = [sentences[b["seg"]]["text"] for b in beats]
    kw_texts = [keywords(b["text"]) or b["text"] for b in beats]
    S = emb_ens(sent_texts)
    K = emb_ens(kw_texts)
    T = 0.7 * S + 0.3 * K
    n = np.linalg.norm(T, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return T / n


def build_edl(sentences, scenes, scene_emb, embed_texts, rules, kf_times=None,
              kf_emb=None, kf_owner=None):
    usable = [s for s in scenes if s["dur"] >= 0.6]
    if not usable:
        raise RuntimeError("no usable scenes found in the film")
    idx = {s["id"]: i for i, s in enumerate(scenes)}
    rows = [idx[s["id"]] for s in usable]
    E = scene_emb[rows]
    beats = make_beats(sentences, rules)
    T = _text_vectors(beats, sentences, embed_texts)
    if kf_emb is not None and kf_owner is not None:
        raw = T @ kf_emb.T                                     # (beats, keyframes)
        sim = np.zeros((len(beats), len(usable)), np.float32)
        pos = {sid: k for k, sid in enumerate(rows)}
        for col, sid in enumerate(kf_owner):
            k = pos.get(int(sid))
            if k is None:
                continue
            sim[:, k] = np.maximum(sim[:, k], raw[:, col])
    else:
        sim = T @ E.T                      # (beats, usable scenes)

    used = {}
    prev_scene = None
    edl = []
    t = 0.0
    for i, b in enumerate(beats):
        score = sim[i].copy()
        # novelty: penalise scenes already used, harder each time
        for sid, n in used.items():
            j = idx[sid]
            if j in rows:
                score[rows.index(j)] -= rules.novelty_penalty * n
        # never the same scene twice in a row
        if prev_scene is not None and prev_scene in rows:
            score[rows.index(prev_scene)] -= 1.0
        # prefer scenes that can hold the whole beat without freezing
        for k, sc in enumerate(usable):
            if sc["dur"] + 1e-6 >= b["dur"]:
                score[k] += 0.02
        # optional pull toward film order (off by default: match by meaning)
        if rules.chronology_weight > 0:
            span = max(1.0, scenes[-1]["end"])
            for k, sc in enumerate(usable):
                score[k] -= rules.chronology_weight * abs(sc["start"] / span - i / max(1, len(beats) - 1))
        best = int(np.argmax(score))
        sc = usable[best]
        runner = float(np.max(np.delete(score, best))) if len(score) > 1 else float(score[best])

        shot_dur = min(b["dur"], rules.max_shot, sc["dur"])
        if shot_dur < rules.min_shot and sc["dur"] >= rules.min_shot:
            shot_dur = min(rules.min_shot, rules.max_shot, sc["dur"])
        shot_dur = max(0.25, shot_dur)
        # The floor is the user's hard rule: a short scene is held on its last
        # frame until the shot reaches min_shot, never shown shorter.
        freeze = max(0.0, b["dur"] - shot_dur) if rules.freeze_fill else 0.0
        if rules.freeze_fill and shot_dur + freeze < rules.min_shot:
            freeze = rules.min_shot - shot_dur
        kfs = (kf_times or {}).get(sc["id"]) or []
        center = kfs[len(kfs) // 2] if kfs else (sc["start"] + sc["end"]) / 2.0
        src_in = min(max(sc["start"], center - shot_dur / 2.0), max(sc["start"], sc["end"] - shot_dur))
        used[sc["id"]] = used.get(sc["id"], 0) + 1
        prev_scene = sc["id"]
        edl.append({
            "i": i, "seg": b["seg"], "text": b["text"], "words": b["words"],
            "t_start": round(t, 3), "t_end": round(t + b["dur"], 3),
            "beat_start": round(b["start"], 3), "beat_end": round(b["end"], 3),
            "beat_dur": round(b["dur"], 3),
            "scene": sc["id"], "scene_start": round(sc["start"], 3), "scene_end": round(sc["end"], 3),
            "src_in": round(src_in, 3), "shot_dur": round(shot_dur, 3),
            "freeze": round(freeze, 3),
            "score": round(float(sim[i][best]), 4), "runner_up": round(runner, 4),
            "clip_gap": round(float(sim[i][best] - runner), 4),
        })
        t += b["dur"]
    return edl, beats


def edl_stats(edl, sentences):
    total = sum(e["beat_dur"] for e in edl)
    shots = len(edl)
    freeze = sum(e["freeze"] for e in edl)
    words = sum(len(s["text"].split()) for s in sentences)
    dur_min = max(1e-6, total / 60.0)
    return {
        "duration_s": round(total, 2),
        "shots": shots,
        "cuts_per_min": round(shots / dur_min, 1),
        "avg_shot_s": round(sum(e["shot_dur"] for e in edl) / max(1, shots), 2),
        "min_shot_s": round(min((e["shot_dur"] + e["freeze"] for e in edl), default=0), 2),
        "in_range_pct": round(100.0 * sum(1 for e in edl if 2.0 - 1e-6 <= (e["shot_dur"] + e["freeze"]) <= 2.5 + 1e-6)
                              / max(1, shots), 1),
        "over_cap": sum(1 for e in edl if e["shot_dur"] > 2.5 + 1e-6),
        "max_shot_s": round(max((e["shot_dur"] for e in edl), default=0), 2),
        "freeze_total_s": round(freeze, 2),
        "freeze_pct": round(100.0 * freeze / max(1e-6, total), 1),
        "words": words,
        "wpm": round(words / dur_min, 1),
        "unique_scenes": len({e["scene"] for e in edl}),
        "mean_clip_score": round(float(np.mean([e["score"] for e in edl])), 4),
    }
