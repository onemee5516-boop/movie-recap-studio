"""User-supplied script -> timed sentences.

The user can paste their own narration text. We still run the transcriber to get
word timings, then map the user's words onto those timings, so the captions say
exactly what the user wrote while the timing comes from the audio.
"""
import difflib
import re

_DIAC = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]")
_SENT = re.compile(r"(?<=[.!?…؟])\s+|\n+")

_NORM = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ى": "ي", "ئ": "ي", "ؤ": "و", "ة": "ه",
    "ـ": "",
})


def norm_word(w):
    w = _DIAC.sub("", w or "")
    w = w.translate(_NORM)
    w = re.sub(r"[^\w\u0600-\u06ff]+", "", w)
    return w.lower()


def split_sentences(text):
    out = []
    for part in _SENT.split(text or ""):
        p = " ".join(part.split()).strip()
        if p:
            out.append(p)
    return out


def _asr_words(sentences):
    """Flat list of (word, start, end) from the transcriber's sentences."""
    words = []
    for s in sentences or []:
        a0, b0 = float(s.get("start", 0.0)), float(s.get("end", 0.0))
        ws = s.get("words") or []
        if ws:
            for w in ws:
                t = norm_word(w.get("word"))
                if t:
                    words.append((t, float(w.get("start", a0)), float(w.get("end", b0))))
        else:
            toks = [norm_word(x) for x in (s.get("text") or "").split()]
            toks = [x for x in toks if x]
            if not toks:
                continue
            step = max(0.05, (b0 - a0) / len(toks))
            for i, t in enumerate(toks):
                words.append((t, a0 + i * step, a0 + (i + 1) * step))
    words.sort(key=lambda x: x[1])
    return words


def align(script_text, asr_sentences, duration):
    """Timed sentences built from the user's script.

    Words that match the transcriber's output keep the real times; the rest are
    spread inside the gap between their matched neighbours.
    """
    sents = split_sentences(script_text)
    if not sents:
        return []
    words = _asr_words(asr_sentences)
    script_tokens, sent_of_token = [], []
    for si, s in enumerate(sents):
        for tok in s.split():
            t = norm_word(tok)
            if t:
                script_tokens.append(t)
                sent_of_token.append(si)

    times = [[None, None] for _ in sents]
    if words and script_tokens:
        a = [w[0] for w in words]
        sm = difflib.SequenceMatcher(a=script_tokens, b=a, autojunk=False)
        for block in sm.get_matching_blocks():
            for k in range(block.size):
                si = sent_of_token[block.a + k]
                ws = words[block.b + k]
                if times[si][0] is None or ws[1] < times[si][0]:
                    times[si][0] = ws[1]
                if times[si][1] is None or ws[2] > times[si][1]:
                    times[si][1] = ws[2]

    total = float(duration or 0.0)
    if not total:
        total = words[-1][2] if words else max(1.0, 1.6 * len(sents))

    # fill unmatched runs inside the surrounding gap, proportional to length
    i = 0
    while i < len(times):
        if times[i][0] is not None:
            i += 1
            continue
        j = i
        while j < len(times) and times[j][0] is None:
            j += 1
        prev_end = times[i - 1][1] if i > 0 and times[i - 1][1] is not None else 0.0
        next_start = times[j][0] if j < len(times) and times[j][0] is not None else total
        gap = max(0.4, next_start - prev_end)
        lens = [max(1, len(sents[k])) for k in range(i, j)]
        ssum = float(sum(lens))
        cur = prev_end
        for k in range(i, j):
            share = gap * (lens[k - i] / ssum)
            times[k][0] = cur
            times[k][1] = cur + share
            cur += share
        i = j

    out, prev = [], 0.0
    for i, s in enumerate(sents):
        a, b = times[i]
        a = max(0.0, a if a is not None else prev)
        b = b if b is not None else a + 1.5
        a = max(a, prev)
        if b - a < 0.4:
            b = a + 0.4
        if b > total:
            b = total
        if b <= a:
            a = max(0.0, b - 0.3)
        out.append({"start": round(a, 2), "end": round(b, 2), "text": s, "words": []})
        prev = b
    return out
