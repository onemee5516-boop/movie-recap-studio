#!/usr/bin/env python3
"""Headless AutoRecap export for the GitHub Actions runner.

Reads the job spec from the workflow_dispatch inputs, downloads the media
(Drive / Dropbox / any direct link, following Drive's confirm page), runs the
normal pipeline and leaves out/recap_*.mp4 + out/stats.json behind.
"""
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from autorecap import pipeline, subtitles  # noqa: E402
from autorecap.config import EditRules  # noqa: E402

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")


# ---------------------------------------------------------------- spec
def read_spec():
    raw = os.environ.get("INPUTS_JSON") or ""
    data = {}
    if raw.strip() and raw.strip() != "null":
        try:
            data = json.loads(raw)
        except Exception:
            data = {}
    if not data:
        p = os.environ.get("GITHUB_EVENT_PATH")
        if p and os.path.exists(p):
            try:
                ev = json.load(open(p, encoding="utf-8"))
                data = (ev.get("inputs") or (ev.get("client_payload") or {}))
            except Exception:
                data = {}
    out = {}
    for k, v in (data or {}).items():
        out[k] = v if isinstance(v, str) else ("" if v is None else str(v))
    return out


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------- link -> file
def _drive_id(u):
    for pat in (r"drive\.google\.com/(?:file/d/|open\?id=|uc\?id=|uc\?export=download&id=)([A-Za-z0-9_-]{10,})",
                r"drive\.usercontent\.google\.com/download\?(?:[^ ]*?&)?id=([A-Za-z0-9_-]{10,})"):
        m = re.search(pat, u or "")
        if m:
            return m.group(1)
    return ""


def _candidates(url):
    u = (url or "").strip()
    out = []
    did = _drive_id(u)
    if did:
        out.append("https://drive.usercontent.google.com/download?id=%s&export=download&confirm=t" % did)
        out.append("https://drive.google.com/uc?export=download&id=%s&confirm=t" % did)
        out.append("https://drive.google.com/uc?export=download&id=%s" % did)
    elif "dropbox.com" in u:
        if "dl=0" in u:
            out.append(u.replace("dl=0", "dl=1"))
        elif "dl=1" not in u:
            out.append(u + ("&" if "?" in u else "?") + "dl=1")
    out.append(u)
    seen = []
    for c in out:
        if c and c not in seen:
            seen.append(c)
    return seen


def _looks_html(head, ctype):
    h = (head or b"")[:2048].lstrip().lower()
    return ("text/html" in (ctype or "") or h.startswith(b"<!doctype")
            or h.startswith(b"<html") or b"<html" in h[:400])


def _media_ext(head):
    h = head or b""
    if h[4:8] == b"ftyp":
        return ".mp4"
    if h[:4] == b"\x1aE\xdf\xa3":
        return ".mkv"
    if h[:4] == b"RIFF":
        return ".avi" if h[8:12] == b"AVI " else ".wav"
    if h[:4] == b"OggS":
        return ".ogg"
    if h[:4] == b"fLaC":
        return ".flac"
    if h[:3] == b"ID3" or h[:1] == b"\xff":
        return ".mp3"
    if h[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return ".mpg"
    if h[:1] == b"\x47":
        return ".ts"
    return ""


def _html_form(body):
    m = re.search(rb"<form[^>]*>", body, re.I)
    if not m:
        return None
    tag = m.group(0)
    act = re.search(rb'action="([^"]*)"', tag, re.I)
    if not act:
        return None
    action = html.unescape(act.group(1).decode("utf-8", "replace"))
    meth = re.search(rb'method="([^"]*)"', tag, re.I)
    method = (meth.group(1).decode("utf-8", "replace").lower() if meth else "get")
    end = body.find(b"</form>", m.end())
    chunk = body[m.end():end if end > 0 else len(body)]
    fields = []
    for im in re.finditer(rb"<input[^>]*>", chunk, re.I):
        it = im.group(0)
        nm = re.search(rb'name="([^"]*)"', it, re.I)
        if not nm:
            continue
        vl = re.search(rb'value="([^"]*)"', it, re.I)
        fields.append((html.unescape(nm.group(1).decode("utf-8", "replace")),
                       html.unescape(vl.group(1).decode("utf-8", "replace")) if vl else ""))
    if not fields:
        return None
    return action, method, fields


NO_ACCESS = ("اللينك رجّع صفحة مش ملف - خلي مشاركة درايف «Anyone with the link».")


def fetch(url, dest, label):
    """Download a link to dest; returns (path, seconds, megabytes)."""
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", UA), ("Accept", "*/*")]
    t0 = time.time()

    def get(target):
        return op.open(target, timeout=300)

    def post(target, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(target, data=data, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        return op.open(req, timeout=300)

    def open_media(target):
        r = get(target)
        head = r.read(4096)
        ctype = (r.headers.get("Content-Type") or "").lower()
        if not _looks_html(head, ctype):
            return r, head
        body = head + r.read()
        form = _html_form(body)
        if form:
            action, method, fields = form
            try:
                r.close()
            except Exception:
                pass
            if not action.startswith("http"):
                action = urllib.parse.urljoin(target, action)
            if method == "post":
                r = post(action, fields)
            else:
                sep = "&" if "?" in action else "?"
                r = get(action + sep + urllib.parse.urlencode(fields))
            head = r.read(4096)
            ctype = (r.headers.get("Content-Type") or "").lower()
            if not _looks_html(head, ctype):
                return r, head
            body = head + r.read()
        try:
            r.close()
        except Exception:
            pass
        low = body[:8000].lower()
        if (b"you need access" in low or b"request access" in low
                or b"servicelogin" in low or b"sign in to continue" in low):
            raise RuntimeError(NO_ACCESS)
        raise RuntimeError("اللينك رجّع صفحة ويب مش ملف (%s)." % label)

    r = None
    head = b""
    last = None
    for cand in _candidates(url):
        try:
            r, head = open_media(cand)
            break
        except RuntimeError as e:
            last = e
            r = None
        except Exception as e:
            last = RuntimeError("مش قادر أوصل للينك %s (%s)" % (label, e))
            r = None
    if r is None:
        raise last or RuntimeError("مش قادر أسحب %s." % label)

    ext = _media_ext(head)
    if not ext:
        try:
            r.close()
        except Exception:
            pass
        raise RuntimeError("اللي رجع من اللينك مش فيديو/صوت (%s)." % label)
    if not dest.lower().endswith(ext):
        dest = dest + ext

    total = int(r.headers.get("Content-Length") or 0)
    got = 0
    with open(dest, "wb") as f:
        f.write(head)
        got = len(head)
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total and got // (25 << 20) != (got - len(chunk)) // (25 << 20):
                log("  %s: %.0f / %.0f MB" % (label, got / 1e6, total / 1e6))
    try:
        r.close()
    except Exception:
        pass
    if got < 50000:
        os.remove(dest)
        raise RuntimeError("الملف اللي نزل صغير جدًا (%d بايت) - يمكن اللينك مش ملف." % got)
    return dest, time.time() - t0, got / 1e6


# ---------------------------------------------------------------- main
def main():
    t_all = time.time()
    spec = read_spec()
    film_url = (spec.get("film_url") or "").strip()
    if not film_url:
        log("ERROR: film_url مطلوب")
        return 2

    os.makedirs("out", exist_ok=True)
    os.makedirs("in", exist_ok=True)

    log("== تحميل الفيلم")
    film, dl_s, dl_mb = fetch(film_url, os.path.join("in", "film"), "الفيلم")
    log("   الفيلم: %s (%.1f MB في %.1f ثانية)" % (film, dl_mb, dl_s))

    narr_url = (spec.get("narration_url") or "").strip()
    if not narr_url or narr_url == film_url:
        narr = film
        log("== مفيش صوت تعليق منفصل - هستخدم صوت الفيلم")
    else:
        log("== تحميل صوت التعليق")
        narr, _ns, _nm = fetch(narr_url, os.path.join("in", "narr"), "التعليق")
        log("   التعليق: %s (%.1f MB)" % (narr, _nm))

    rules_raw = (spec.get("rules_json") or "").strip()
    rules = EditRules()
    if rules_raw:
        try:
            rules = EditRules.from_dict(json.loads(rules_raw))
        except Exception as e:
            log("   تحذير: rules_json مش مقروء (%s) - هستخدم الافتراضي" % e)

    subs_raw = (spec.get("subs_text") or "").strip()
    script = (spec.get("script_text") or "").strip()
    sentences = subtitles.parse(subs_raw) if subs_raw else []
    if sentences:
        log("== النص والتوقيت من SRT/VTT: %d جملة" % len(sentences))

    def emit(e):
        t = e.get("type")
        if t == "stage":
            log("   [%s] %.0f%% %s" % (e.get("key"), float(e.get("pct") or 0) * 100,
                                      (e.get("detail") or "")[:120]))
        elif t == "log":
            log("   · %s" % (e.get("msg") or "")[:200])
        elif t == "scenes":
            log("   مشاهد: %s" % e.get("count"))
        elif t == "matches":
            log("   لقطات: %s" % len(e.get("items") or []))

    job = pipeline.Job("action", film, narr, None, "work", "out", rules=rules,
                       emit=emit, sentences=sentences or None)

    if not sentences and script:
        log("== سكربت بدون توقيت: تفريغ الصوت ثم مطابقة السكربت")
        job._probe()
        job._transcribe()
        from autorecap.script_align import align
        aligned = align(script, job.sentences, float(job.narr_info.get("duration") or 0.0))
        if aligned:
            job.sentences_override = aligned
            log("   السكربت اتظبط على %d جملة" % len(aligned))

    ok = job.run()
    total_s = time.time() - t_all

    out_file = job.final_path if (ok and job.final_path and os.path.exists(job.final_path)) else ""
    stats = dict(job.stats or {})
    payload = {
        "ok": bool(ok and out_file),
        "error": job.error or "",
        "seconds_total": round(total_s, 1),
        "download_seconds": round(dl_s, 1),
        "film_seconds": round(float(getattr(job, "film_info", {}).get("duration") or 0.0), 1),
        "narration_seconds": round(float(getattr(job, "narr_info", {}).get("duration") or 0.0), 1),
        "sentences": len(job.sentences or []),
        "shots": stats.get("shots"),
        "max_shot_s": stats.get("max_shot_s"),
        "avg_shot_s": stats.get("avg_shot_s"),
        "cuts_per_min": stats.get("cuts_per_min"),
        "duration_s": stats.get("duration_s"),
        "out_size_mb": round(os.path.getsize(out_file) / 1e6, 1) if out_file else 0,
        "out_name": os.path.basename(out_file) if out_file else "",
        "stats": stats,
        "rules": rules.to_dict(),
    }
    with open(os.path.join("out", "stats.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log("RESULT " + json.dumps({k: payload[k] for k in (
        "ok", "seconds_total", "shots", "max_shot_s", "duration_s", "out_size_mb")},
        ensure_ascii=False))
    if not payload["ok"]:
        log("ERROR " + (job.error or "the run did not finish"))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
