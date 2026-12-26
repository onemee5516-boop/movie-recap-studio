"""AutoRecap Studio - Streamlit Community Cloud edition.

The montage runs in a background thread with its state on disk, so closing the
browser tab does not stop it: reopening the page reads the state and shows the
live progress, with stop / resume buttons. Projects are kept on disk too.
"""
import gc
import json
import os
import re
import shutil
import tempfile
import time

import pandas as pd
import streamlit as st

from autorecap import ghactions, runner
from autorecap.config import EditRules

st.set_page_config(page_title="AutoRecap Studio", layout="wide")

# ---- access gate: the app stays locked unless APP_PASSWORD matches ----
try:
    _pw_expected = str(st.secrets.get("APP_PASSWORD", "") or "")
except Exception:
    _pw_expected = ""
if not _pw_expected:
    st.error("التطبيق مقفول. لازم يتحدد APP_PASSWORD في إعدادات التطبيق.")
    st.stop()
if not st.session_state.get("_auth_ok"):
    st.title("AutoRecap Studio")
    st.caption("التطبيق خاص - اكتب كلمة السر للدخول.")
    _pw_try = st.text_input("كلمة السر", type="password")
    if st.button("دخول", type="primary"):
        if _pw_try.strip() == _pw_expected.strip():
            st.session_state["_auth_ok"] = True
            st.rerun()
        else:
            st.error("كلمة السر غلط.")
    st.stop()

STAGE_AR = {
    "probe": "قراءة الملفات",
    "transcribe": "التفريغ",
    "scenes": "كشف المشاهد",
    "embed": "فهم الصور",
    "match": "المطابقة",
    "shots": "رندر اللقطات",
    "export": "التصدير",
}
STATUS_AR = {
    "queued": "بيبدأ",
    "running": "شغال دلوقتي",
    "stopping": "بيوقف...",
    "stopped": "متوقف",
    "ready": "النص جاهز للتعديل",
    "done": "خلص",
    "error": "حصل خطأ",
}
MODELS = {
    "base": "base - أسرع وأخف على الذاكرة، دقة أقل",
    "small": "small - دقة أعلى (أبطأ ~2.5 مرة، وممكن يقع في المشاريع الطويلة)",
}
LANGS = {"ar": "عربي", "en": "إنجليزي", "": "تلقائي"}


def save(upload, suffix):
    d = tempfile.mkdtemp(prefix="arc_")
    path = os.path.join(d, "input" + suffix)
    with open(path, "wb") as f:
        shutil.copyfileobj(upload, f)
    return path


def human(sec):
    sec = int(max(0, sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def looks_like_subs(text):
    """True when pasted text carries SRT/VTT timing lines."""
    for line in (text or "").splitlines():
        if "-->" in line and ":" in line:
            return True
    return False


def open_project(job_id):
    st.session_state["current"] = job_id
    st.rerun()


st.title("AutoRecap Studio")
st.caption("Movie-recap auto editor: narration + film -> meaning-matched shots + finished MP4")

if "current" not in st.session_state:
    latest = runner.latest_job()
    st.session_state["current"] = latest["id"] if latest else None

# ---------------- sidebar: settings + projects ----------------
with st.sidebar:
    st.header("Settings")
    max_shot = st.slider("Max shot length (s)", 1.5, 2.5, 2.5, 0.1)
    min_shot = st.slider("Min shot length (s)", 1.0, 2.5, 2.0, 0.1)
    lang = st.selectbox("لغة التعليق", list(LANGS.keys()),
                        format_func=lambda k: LANGS[k], index=0)
    whisper_model = st.selectbox("موديل التفريغ", list(MODELS.keys()), index=0,
                                 format_func=lambda k: MODELS[k])
    st.caption("لو الكلام مش مفهوم كفاية: جرّب small، أو الصح إنك تلصق السكربت "
               "وتخلي التطبيق يظبط التوقيت منه.")
    if whisper_model != "base":
        st.warning("«دقة أعلى» بياخد وقت أطول ~2.5 مرة (حوالي 10 ثواني لكل دقيقة "
                   "صوت) وذاكرة أكتر، وممكن التطبيق يقع في المشاريع الطويلة جدًا. "
                   "لو حصل، رجّع base أو ارفع ملف SRT بالتوقيت.")
    out_h = st.selectbox("Export height", [1080, 720], index=0)
    captions_on = st.checkbox("حرق الكابشن (اختياري)", value=True,
                              help="مرحلة منفصلة بعد المونتاج: تحرق النص على الفيديو.")

    st.divider()
    st.subheader("المشاريع")
    st.caption("المشاريع محفوظة على سيرفر التطبيق. لو التطبيق نام أو اتعمل له "
               "إعادة تشغيل، الملفات اللي على السيرفر بتتمسح - نزّل الفيديو اللي "
               "يعجبك على جهازك.")
    projects = runner.list_projects()
    if not projects:
        st.caption("لسه مفيش مشاريع.")
    for p in projects[:20]:
        stt = STATUS_AR.get(p.get("status", ""), p.get("status", ""))
        name = p.get("film_name") or p.get("id")
        c1, c2 = st.columns([3, 1])
        label = "%s\n%s · %s" % (name[:26], stt,
                                 time.strftime("%m-%d %H:%M",
                                               time.localtime(p.get("created", 0))))
        if c1.button(label, key="open_%s" % p["id"]):
            open_project(p["id"])
        if c2.button("حذف", key="del_%s" % p["id"]):
            runner.request_cancel(p["id"])
            runner.clear_job(p["id"])
            if st.session_state.get("current") == p["id"]:
                st.session_state["current"] = None
            st.rerun()

job_id = st.session_state.get("current")
job = runner.read(job_id) if job_id else None
if job and runner.is_stale(job):
    runner.write(job["id"], status="stopped", stale=True,
                 last_log="الجلسة اللي كانت شغالة اتقفلت - تقدر تستكمل من آخر مرحلة")
    job = runner.read(job["id"])

# ---------------- status card ----------------
if job:
    status = job.get("status", "")
    phase = job.get("phase", "")
    pct = float(job.get("pct") or 0.0)
    started = float(job.get("started_at") or job.get("created") or 0)
    elapsed = time.time() - started if status in ("running", "stopping", "queued") else \
        float(job.get("elapsed") or 0)

    st.subheader("الحالة: " + STATUS_AR.get(status, status))
    if status in ("running", "stopping", "queued"):
        stage = STAGE_AR.get(job.get("stage", ""), job.get("stage", ""))
        label = "التفريغ" if phase == "transcribe" else stage
        st.progress(min(1.0, pct), text="%s · %.0f%% · %s" % (label, pct * 100,
                                                             human(elapsed)))
        bits = []
        if job.get("scenes"):
            bits.append("%d مشهد" % job["scenes"])
        if job.get("shots_total"):
            bits.append("%d/%d لقطة" % (job.get("shots_done") or 0, job["shots_total"]))
        if job.get("last_log"):
            bits.append(str(job["last_log"])[:120])
        if bits:
            st.caption(" · ".join(bits))
    elif status == "ready":
        st.info("التفريغ خلص (%d جملة) - عدّل النص تحت وبعدها اضغط ابدأ المونتاج."
                % (job.get("sentences_count") or 0))
    elif status == "stopped":
        st.warning("المونتاج متوقف. المراحل اللي خلصت محفوظة، والاستكمال بيكمّل من عندها.")
    elif status == "done":
        st.success("خلص - %s ميجا" % job.get("size_mb", "?"))
    elif status == "error":
        st.error(job.get("error") or "حصل خطأ")

    a1, a2, a3, a4 = st.columns([1, 1, 1, 1])
    if status in ("running", "stopping"):
        if a1.button("إيقاف", type="primary", disabled=status == "stopping"):
            runner.request_cancel(job["id"])
            st.rerun()
    if status in ("stopped", "error"):
        if a1.button("استكمال المونتاج", type="primary"):
            runner.start(job["id"], "montage")
            st.rerun()
    if status == "done":
        fp = job.get("final_path")
        if fp and os.path.exists(fp):
            with open(fp, "rb") as f:
                a1.download_button("تنزيل الفيديو", f, file_name="recap.mp4",
                                   mime="video/mp4")
    if a4.button("مشروع جديد"):
        st.session_state["current"] = None
        st.rerun()

    if status == "done" and job.get("stats"):
        with st.expander("أرقام الرن"):
            st.json(job["stats"])

    if status in ("ready", "stopped"):
        items = runner.load_sentences(job["id"]) or []
        if items:
            st.subheader("تعديل النص")
            st.caption("صلّح أي كلمة غلط - التوقيتات بتفضل زي ما هي، والكابشن بيتولّد "
                       "من النص المعدّل.")
            if job.get("subs_used"):
                st.caption("النص والتوقيت جايين من ملف التوقيت - زي ما هو.")
            elif job.get("used_script"):
                st.caption("النص جاي من السكربت اللي لصقته، والتوقيت من الصوت.")
            table = pd.DataFrame([{"#": i + 1, "start": round(float(s["start"]), 2),
                                   "end": round(float(s["end"]), 2), "text": s["text"]}
                                  for i, s in enumerate(items)])
            edited = st.data_editor(table, hide_index=True, use_container_width=True,
                                    disabled=["#", "start", "end"],
                                    num_rows="fixed", key="edit_%s" % job["id"])
            if st.button("احفظ التعديل وابدأ المونتاج", type="primary"):
                full = runner.load_full(job["id"]) or []
                out = []
                for i, s in enumerate(items):
                    row = dict(full[i]) if i < len(full) else {
                        "start": s["start"], "end": s["end"], "words": []}
                    new_text = str(edited.loc[i, "text"]).strip()
                    if new_text and new_text != s["text"]:
                        row["text"] = new_text
                        row["words"] = []
                    else:
                        row["text"] = s["text"]
                    out.append(row)
                runner.write(job["id"], sentences=out)
                runner.save_sentences(job["id"], [
                    {"i": i, "start": r["start"], "end": r["end"], "text": r["text"]}
                    for i, r in enumerate(out)])
                runner.start(job["id"], "montage")
                st.rerun()

    if status in ("running", "stopping", "queued"):
        time.sleep(2)
        st.rerun()
    st.stop()


# ---- pull a file from a link (Google Drive / Dropbox / any direct URL) ----
def direct_url(url):
    """Turn a share link into a direct download link where we can."""
    u = (url or "").strip()
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?id=|uc\?export=download&id=)([A-Za-z0-9_-]{10,})", u)
    if m:
        return "https://drive.google.com/uc?export=download&id=" + m.group(1)
    if "dropbox.com" in u:
        if "dl=0" in u:
            return u.replace("dl=0", "dl=1")
        if "dl=1" not in u:
            return u + ("&" if "?" in u else "?") + "dl=1"
    return u


def _drive_id(u):
    for pat in (r"drive\.google\.com/(?:file/d/|open\?id=|uc\?id=|uc\?export=download&id=)([A-Za-z0-9_-]{10,})",
                r"drive\.usercontent\.google\.com/download\?(?:[^ ]*?&)?id=([A-Za-z0-9_-]{10,})"):
        m = re.search(pat, u or "")
        if m:
            return m.group(1)
    return ""


def direct_candidates(url):
    """Every URL worth trying for one share link, best first."""
    u = (url or "").strip()
    out = []
    did = _drive_id(u)
    if did:
        out.append("https://drive.usercontent.google.com/download?id=%s&export=download&confirm=t" % did)
        out.append("https://drive.google.com/uc?export=download&id=%s&confirm=t" % did)
        out.append("https://drive.google.com/uc?export=download&id=%s" % did)
    elif "dropbox.com" in u:
        out.append(direct_url(u))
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
    """Drive's confirm / virus-scan page: pull its form action and fields."""
    import html as _html
    m = re.search(rb"<form[^>]*>", body, re.I)
    if not m:
        return None
    tag = m.group(0)
    act = re.search(rb'action="([^"]*)"', tag, re.I)
    if not act:
        return None
    action = _html.unescape(act.group(1).decode("utf-8", "replace"))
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
        fields.append((_html.unescape(nm.group(1).decode("utf-8", "replace")),
                       _html.unescape(vl.group(1).decode("utf-8", "replace")) if vl else ""))
    if not fields:
        return None
    return action, method, fields


NO_ACCESS_MSG = ("درايف رجّع صفحة مش ملف — خلي المشاركة «Anyone with the link» "
                 "وجرب تاني.")


def fetch_url(url, dest, label, bar=None):
    """Download a URL server-side; returns (path, seconds, megabytes).

    Follows Drive's confirm / virus-scan page, refuses anything that is not
    real media, and never leaves a half-written file behind.
    """
    import time as _t
    import urllib.parse
    import urllib.request
    import http.cookiejar

    def _drop(path):
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    if bar is not None:
        bar.progress(0.0, text="سحب %s من اللينك..." % label)
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent",
                      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
                     ("Accept", "*/*")]
    t0 = _t.time()

    def _get(target):
        return op.open(target, timeout=180)

    def _post(target, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(target, data=data, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        return op.open(req, timeout=180)

    def _no_access(body):
        low = body[:8000].lower()
        return (b"you need access" in low or b"request access" in low
                or b"accounts.google.com/serviceLogin" in low
                or b"serviceLogin" in low or b"sign in to continue" in low
                or b"quota" in low and b"exceeded" in low)

    def _open_media(target):
        """GET target and, when Drive answers with a page, follow its form."""
        r = _get(target)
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
                r = _post(action, fields)
            else:
                sep = "&" if "?" in action else "?"
                r = _get(action + sep + urllib.parse.urlencode(fields))
            head = r.read(4096)
            ctype = (r.headers.get("Content-Type") or "").lower()
            if not _looks_html(head, ctype):
                return r, head
            body = head + r.read()
        try:
            r.close()
        except Exception:
            pass
        if _no_access(body):
            raise RuntimeError(NO_ACCESS_MSG)
        raise RuntimeError("اللينك رجّع صفحة ويب مش ملف %s — لازم لينك تحميل مباشر." % label)

    r = None
    head = b""
    last = None
    for cand in direct_candidates(url):
        try:
            r, head = _open_media(cand)
            break
        except RuntimeError as e:
            last = e
            r = None
        except Exception as e:
            last = RuntimeError("مش قادر أوصل للينك %s (%s)" % (label, e))
            r = None
    if r is None:
        raise last or RuntimeError("مش قادر أسحب %s من اللينك." % label)

    ext = _media_ext(head)
    if not ext:
        try:
            r.close()
        except Exception:
            pass
        if _looks_html(head, r.headers.get("Content-Type") or ""):
            raise RuntimeError(NO_ACCESS_MSG)
        raise RuntimeError("اللي رجع من اللينك مش ملف فيديو/صوت %s." % label)
    if ext and not dest.lower().endswith(ext):
        dest = dest + ext

    total = int(r.headers.get("Content-Length") or 0)
    got = 0
    try:
        with open(dest, "wb") as f:
            f.write(head)
            got = len(head)
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if bar is not None and total:
                    bar.progress(min(1.0, got / float(total)),
                                 text="%s · %.0f / %.0f ميجا" % (label, got / 1e6, total / 1e6))
    except Exception as e:
        _drop(dest)
        raise RuntimeError("التحميل اتقطع في النص (%s) — جرب تاني." % e)
    finally:
        try:
            r.close()
        except Exception:
            pass

    if got < 50000:
        _drop(dest)
        raise RuntimeError("الملف اللي نزل صغير جدًا (%d بايت) — يمكن اللينك مش ملف مباشر." % got)

    secs = _t.time() - t0
    mb = got / 1e6
    if bar is not None:
        bar.progress(1.0, text="%s · %.1f ميجا في %.1f ثانية" % (label, mb, secs))
    return dest, secs, mb


# ---------------- new project ----------------
st.subheader("مشروع جديد")
mode = st.radio("النص", ["أرفع ملف صوتي (التوقيت من الصوت)",
                         "ألصق السكربت وأنا أظبط التوقيت",
                         "أرفع ملف SRT/VTT بالتوقيت"],
                horizontal=True, index=0)
script_text = ""
subs_text = ""
if mode.startswith("أرفع ملف SRT"):
    subs_up = st.file_uploader(
        "ملف التوقيت (SRT أو VTT)",
        help="ارفع ملف SRT أو VTT بترميز UTF-8.")
    if subs_up is not None and not subs_up.name.lower().endswith((".srt", ".vtt")):
        st.error("الملف لازم يكون SRT أو VTT.")
        subs_up = None
    if subs_up is not None:
        raw = subs_up.getvalue()
        for enc in ("utf-8-sig", "utf-8", "cp1256"):
            try:
                subs_text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            subs_text = raw.decode("utf-8", "replace")
        st.caption("اتقرأ %d حرف - التوقيت والنص هييجوا من الملف ده." % len(subs_text))
if mode.startswith("ألصق"):
    script_text = st.text_area("السكربت", height=220,
                               placeholder="الصق نص التعليق هنا - كل جملة في سطر. "
                                           "ولو معاك SRT/VTT بتوقيتاته، الصقه زي ما هو "
                                           "وهيستخدم توقيتاته على طول.")
    if looks_like_subs(script_text):
        subs_text = script_text.strip()
        script_text = ""
        st.caption("النص فيه توقيتات SRT/VTT - هستخدمها زي ما هي، ومش هظبط توقيت "
                   "من الصوت.")
    else:
        st.caption("لازم ترفع ملف التعليق الصوتي كمان - التوقيت بيجي منه، والكلام "
                   "من السكربت بتاعك.")

film_src = st.radio("الفيلم", ["أرفع الفيلم من الجهاز", "لينك درايف / لينك مباشر"],
                    horizontal=True, index=0)
link_mode = film_src.startswith("لينك")
film = None
narr = None
film_url = ""
narr_url = ""
subs_url = ""
if link_mode:
    st.caption("حط لينك الفيلم من Google Drive (Share → Anyone with the link) أو أي لينك "
               "تحميل مباشر. التطبيق هو اللي بيسحب الملف، مش تليفونك.")
    film_url = st.text_input("لينك الفيلم", placeholder="https://drive.google.com/file/d/...")
    narr_url = st.text_input(
        "لينك صوت التعليق (اختياري)",
        placeholder="https://drive.google.com/file/d/...",
        help="لو سبتها فاضية، التصدير على GitHub هيستخدم صوت الفيلم نفسه. "
             "التصدير على سيرفر التطبيق لسه محتاج ترفع ملف التعليق.")
else:
    film = st.file_uploader("Film file", type=["mp4", "mkv", "mov", "avi", "webm"])
narr = st.file_uploader("Narration audio", type=["wav", "mp3", "m4a", "aac", "ogg"])
if film or narr:
    st.caption("الرفع بيتم على سيرفر Streamlit مباشرة - الملفات الكبيرة بتاخد وقت "
               "على حسب سرعة النت.")

# على الموبايل: افتح معرض الفيديو بدل متصفح الملفات
import streamlit.components.v1 as components
components.html("""
<script>
const doc = window.parent.document;
const fix = () => {
  doc.querySelectorAll('input[type=file]').forEach((el) => {
    const box = el.closest('[data-testid="stFileUploader"]') || el.parentElement;
    const label = box ? (box.innerText || '') : '';
    let acc = null;
    if (label.indexOf('SRT') >= 0) acc = '.srt,.vtt,text/plain';
    else if (label.indexOf('Film') >= 0) acc = 'video/*';
    else if (label.indexOf('Narration') >= 0) acc = 'audio/*';
    if (acc) el.setAttribute('accept', acc);
  });
};
fix(); setTimeout(fix, 600); setTimeout(fix, 1800); setTimeout(fix, 3500);
</script>
""", height=0)

if link_mode:
    ready = bool(film_url.strip() and narr)
else:
    ready = bool(film and narr and
                 (not mode.startswith("ألصق") or script_text.strip() or subs_text.strip()) and
                 (not mode.startswith("أرفع ملف SRT") or subs_text.strip()))
if st.button("١. ابدأ التفريغ", type="primary", disabled=not ready):
    rules = EditRules()
    rules.max_shot = float(max_shot)
    rules.min_shot = float(min_shot)
    rules.target_shot = (rules.min_shot + rules.max_shot) / 2.0
    rules.whisper_model = whisper_model
    rules.whisper_language = lang
    rules.captions = bool(captions_on)
    if out_h == 720:
        rules.out_w, rules.out_h = 1280, 720

    job_id = "job_%d" % int(time.time())
    work = tempfile.mkdtemp(prefix="arc_work_")
    outdir = tempfile.mkdtemp(prefix="arc_out_")
    if link_mode:
        bar = st.progress(0.0, text="سحب الملف من اللينك...")
        try:
            fpath, fsec, fmb = fetch_url(film_url, os.path.join(work, "input_film"),
                                         "الفيلم", bar=bar)
            npath = save(narr, os.path.splitext(narr.name)[1] or ".wav")
        except Exception as e:
            # never leave a half-made project behind
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(outdir, ignore_errors=True)
            bar.empty()
            st.error(str(e))
            st.stop()
        film_name = os.path.basename(fpath)
        st.caption("الفيلم %.1f ميجا في %.1f ثانية" % (fmb, fsec))
        if subs_url.strip():
            try:
                spath, _s, _m = fetch_url(subs_url, os.path.join(work, "input_subs"), "التوقيت", bar=bar)
                raw = open(spath, "rb").read()
            except Exception as e:
                shutil.rmtree(work, ignore_errors=True)
                shutil.rmtree(outdir, ignore_errors=True)
                bar.empty()
                st.error(str(e))
                st.stop()
            for enc in ("utf-8-sig", "utf-8", "cp1256"):
                try:
                    subs_text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                subs_text = raw.decode("utf-8", "replace")
    else:
        fpath = save(film, os.path.splitext(film.name)[1] or ".mp4")
        npath = save(narr, os.path.splitext(narr.name)[1] or ".wav")
        film_name = film.name
    runner.write(job_id, film=fpath, narr=npath, workdir=work, outdir=outdir,
                 rules=rules.to_dict(), status="queued", phase="transcribe",
                 film_name=film_name, narr_name=narr.name,
                 script_text=script_text.strip() if script_text else "",
                 subs_text=subs_text.strip() if subs_text else "")
    runner.start(job_id, "transcribe")
    st.session_state["current"] = job_id
    gc.collect()
    st.rerun()


# ---------------- GitHub Actions export ----------------
if link_mode:
    st.divider()
    st.subheader("تصدير على GitHub Actions")
    st.caption("الرندر بيحصل على رنر GitHub مجانًا بدل سيرفر التطبيق: مش بيتأثر "
               "بالتقطيع (throttle)، والتطبيق بيسحب الفيديو الجاهز في الآخر.")
    if not ghactions.available():
        st.info("محتاج GITHUB_TOKEN في Secrets بتاع التطبيق الأول "
                "(Actions: Read and write على ريبو المشروع).")
    else:
        gh_rules = EditRules()
        gh_rules.max_shot = float(max_shot)
        gh_rules.min_shot = float(min_shot)
        gh_rules.target_shot = (gh_rules.min_shot + gh_rules.max_shot) / 2.0
        gh_rules.whisper_model = whisper_model
        gh_rules.whisper_language = lang
        gh_rules.captions = bool(captions_on)
        if out_h == 720:
            gh_rules.out_w, gh_rules.out_h = 1280, 720
        can_go = bool(film_url.strip())
        if not can_go:
            st.caption("حط لينك الفيلم الأول.")
        if st.button("ابدأ التصدير على GitHub", type="primary", disabled=not can_go,
                     key="gh_start"):
            try:
                with st.spinner("ببعت الشغل على GitHub..."):
                    run = ghactions.dispatch(film_url, narr_url, subs_text,
                                             script_text,
                                             json.dumps(gh_rules.to_dict()))
                st.session_state["gh_run"] = run
                st.session_state.pop("gh_result", None)
                st.rerun()
            except Exception as e:
                st.error(str(e))

        run = st.session_state.get("gh_run")
        if run:
            try:
                info = ghactions.run_info(run["id"])
            except Exception as e:
                st.warning(str(e))
                info = dict(run)
            el = ghactions.elapsed_seconds(info)
            status = info.get("status") or ""
            concl = info.get("conclusion") or ""
            st.markdown("الـrun: [#%s](%s)" % (info.get("run_number") or info.get("id"),
                                               info.get("html_url") or ""))
            if status in ("queued", "requested", "waiting", "pending", "in_progress"):
                txt = "مستني رنر..." if status != "in_progress" else "شغال على GitHub..."
                st.progress(0.55 if status == "in_progress" else 0.15,
                            text="%s · %s" % (txt, human(el)))
                time.sleep(10)
                st.rerun()
            elif status == "completed" and concl == "success":
                st.success("الـrun خلص في %s" % human(el))
                res = st.session_state.get("gh_result")
                if not res:
                    try:
                        with st.spinner("بسحب الفيديو الجاهز من GitHub..."):
                            mp4, stats, size_mb = ghactions.download(
                                info["id"], tempfile.mkdtemp(prefix="arc_gh_"))
                        res = {"mp4": mp4, "stats": stats, "size_mb": size_mb}
                        st.session_state["gh_result"] = res
                    except Exception as e:
                        st.error(str(e))
                if res:
                    st.caption("%.1f ميجا" % res["size_mb"])
                    with open(res["mp4"], "rb") as fh:
                        st.download_button("تنزيل الفيديو", fh, file_name="recap.mp4",
                                           mime="video/mp4", key="gh_dl")
                    try:
                        st.video(res["mp4"])
                    except Exception:
                        pass
                    stats = res.get("stats") or {}
                    if stats:
                        cc = st.columns(4)
                        cc[0].metric("لقطات", stats.get("shots", "?"))
                        cc[1].metric("أقصى لقطة", "%ss" % stats.get("max_shot_s", "?"))
                        cc[2].metric("مدة الفيديو", human(stats.get("duration_s") or 0))
                        cc[3].metric("وقت الرندر", human(stats.get("seconds_total") or 0))
                        with st.expander("كل الأرقام"):
                            st.json(stats)
            else:
                st.error("الـrun وقف: %s" % (concl or status))
                if st.button("جرّب تاني", key="gh_again"):
                    st.session_state.pop("gh_run", None)
                    st.session_state.pop("gh_result", None)
                    st.rerun()
