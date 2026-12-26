"""AutoRecap Studio - Streamlit Community Cloud edition.

The montage runs in a background thread with its state on disk, so closing the
browser tab does not stop it: reopening the page reads the state and shows the
live progress, with stop / resume buttons. Projects are kept on disk too.
"""
import gc
import os
import re
import shutil
import tempfile
import time

import pandas as pd
import streamlit as st

from autorecap import runner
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
    "small": "small - دقة أعلى، أبطأ، ومحتاج ذاكرة أكثر",
    "medium": "medium - أعلى دقة، الأبطأ، ومحتاج ذاكرة أكثر",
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
        st.warning("الموديل ده محتاج ذاكرة أكثر وممكن يفشل على الفري تير.")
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


def fetch_url(url, dest, label, bar=None):
    """Download a URL server-side; returns (path, seconds, megabytes)."""
    import time as _t
    import urllib.request
    import http.cookiejar
    u = direct_url(url)
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", "Mozilla/5.0 (compatible; AutoRecap/1.0)")]
    t0 = _t.time()

    def _open(target):
        return op.open(target, timeout=120)

    r = _open(u)
    head = r.read(2048)
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "text/html" in ctype:
        body = head + r.read()
        m = re.search(rb"confirm=([0-9A-Za-z_-]+)", body) or \
            re.search(rb'name="confirm"\s+value="([^"]+)"', body)
        if m:
            tok = m.group(1).decode()
            sep = "&" if "?" in u else "?"
            r = _open(u + sep + "confirm=" + tok)
            head = r.read(2048)
        else:
            raise RuntimeError("اللينك رجّع صفحة ويب مش ملف - لازم يكون لينك تحميل مباشر")
    total = int(r.headers.get("Content-Length") or 0)
    got = len(head)
    with open(dest, "wb") as f:
        f.write(head)
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if bar is not None and total:
                bar.progress(min(1.0, got / total),
                             text="%s · %.0f / %.0f ميجا" % (label, got / 1e6, total / 1e6))
    r.close()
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
    narr_url = st.text_input("لينك ملف الصوت (اختياري - لو فاضي هستخدم صوت الفيلم)")
    subs_url = st.text_input("لينك ملف SRT/VTT (اختياري)")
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
    ready = bool(film_url.strip())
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
        bar = st.progress(0.0, text="سحب الملفات من اللينك...")
        fpath, fsec, fmb = fetch_url(film_url, os.path.join(work, "input_film"),
                                     "الفيلم", bar=bar)
        film_name = os.path.basename(fpath)
        if narr_url.strip():
            npath, nsec, nmb = fetch_url(narr_url, os.path.join(work, "input_narr"),
                                         "الصوت", bar=bar)
            st.caption("الفيلم %.1f ميجا في %.1f ثانية · الصوت %.1f ميجا في %.1f ثانية"
                       % (fmb, fsec, nmb, nsec))
        else:
            npath = fpath
            st.caption("الفيلم %.1f ميجا في %.1f ثانية (هستخدم صوته كتعليق)" % (fmb, fsec))
        if subs_url.strip():
            spath, _s, _m = fetch_url(subs_url, os.path.join(work, "input_subs"), "التوقيت", bar=bar)
            raw = open(spath, "rb").read()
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
                 film_name=film_name, narr_name=(film_name if link_mode else narr.name),
                 script_text=script_text.strip() if script_text else "",
                 subs_text=subs_text.strip() if subs_text else "")
    runner.start(job_id, "transcribe")
    st.session_state["current"] = job_id
    gc.collect()
    st.rerun()
