"""SRT / WebVTT -> timed sentences (UTF-8, Arabic safe)."""
import re

_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _secs(m):
    h = int(m.group(1) or 0)
    return h * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4).ljust(3, "0")) / 1000.0


def _blocks(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", text):
        lines = [l for l in block.split("\n") if l.strip() != ""]
        if not lines:
            continue
        idx = 0
        if "-->" not in lines[0] and len(lines) > 1 and "-->" in lines[1]:
            idx = 1
        if idx >= len(lines) or "-->" not in lines[idx]:
            continue
        left, _, right = lines[idx].partition("-->")
        a, b = _TIME.search(left), _TIME.search(right)
        if not a or not b:
            continue
        body = " ".join(l.strip() for l in lines[idx + 1:]).strip()
        body = re.sub(r"<[^>]+>", "", body)          # strip vtt tags
        if body:
            yield _secs(a), _secs(b), body


def parse(raw):
    """Accept bytes or str; return [{start, end, text, words: []}]."""
    if isinstance(raw, (bytes, bytearray)):
        for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
            try:
                raw = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raw = raw.decode("utf-8", "replace")
    out = []
    for a, b, body in _blocks(raw or ""):
        if b <= a:
            b = a + 0.5
        out.append({"start": round(a, 2), "end": round(b, 2), "text": body, "words": []})
    out.sort(key=lambda x: x["start"])
    return out


def looks_like_subs(name, head):
    n = (name or "").lower()
    if n.endswith((".srt", ".vtt")):
        return True
    try:
        return b"-->" in head
    except Exception:
        return False
