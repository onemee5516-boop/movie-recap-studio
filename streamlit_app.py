"""AutoRecap Studio - Streamlit Community Cloud edition.

The montage runs in a background thread with its state on disk, so closing the
browser tab does not stop it: reopening the page reads the state and shows the
live progress, with stop / resume buttons.
"""
import gc
import os
import shutil
import tempfile
import time

import pandas as pd
import streamlit as st

from autorecap import runner
from autorecap.config import EditRules

st.set_page_config(page_title="AutoRecap Studio", layout="wide")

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
    "queued": "في الانتظار",
    "running": "شغال دلوقتي",
    "stopping": "بيوقف...",
    "stopped": "متوقف",
    "ready": "النص جاهز للتعديل",
    "done": "خلص",
    "error": "حصل خطأ",
}

MODELS = {
    "base": "base - الافتراضي: أسرع وأخف على الذاكرة، دقة أقل شوية "
            "(تصلّحها من خانة التعديل)",
    "small": "small - دقة أعلى، أبطأ، ومحتاج ذاكرة أكثر",
    "medium": "medium - أعلى دقة، الأبطأ، ومحتاج ذاكرة أكثر",
}


def save(upload, suffix):
    d = tempfile.mkdtemp(prefix="arc_")
    path = os.path.join(d, "input" + suffix)
    with open(path, "wb") as f:
        shutil.copyfileobj(upload, f)
    return path


def human(sec):
    sec = int(max(0, sec))
    return "%d:%02d" % (sec // 60, sec % 60)


st.title("AutoRecap Studio")
st.caption("Movie-recap auto editor: narration + film -> meaning-matched shots + finished MP4")

job = runner.latest_job()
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
        st.progress(min(1.0, pct), text="%s · %.0f%% · %s" % (
            phase == "transcribe" and "التفريغ" or stage, pct * 100, human(elapsed)))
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

    # ---------------- actions ----------------
    a1, a2, a3, a4 = st.columns([1, 1, 1, 1])
    if status in ("running", "stopping"):
        if a1.button("إيقاف", type="primary", disabled=status == "stopping"):
            runner.request_cancel(job["id"])
            st.rerun()
    if status in ("stopped", "error") or (status == "running" and job.get("stale")):
        if a1.button("استكمال المونتاج", type="primary"):
            runner.start(job["id"], "montage")
            st.rerun()
    if status == "done":
        fp = job.get("final_path")
        if fp and os.path.exists(fp):
            with open(fp, "rb") as f:
                a1.download_button("تنزيل الفيديو", f, file_name="recap.mp4",
                                   mime="video/mp4")
    if a4.button("مسح وابدأ من جديد"):
        runner.request_cancel(job["id"])
        runner.clear_job(job["id"])
        st.rerun()

    if status == "done" and job.get("stats"):
        with st.expander("أرقام الرن"):
            st.json(job["stats"])

    # ---------------- text editor (ready or stopped) ----------------
    if status in ("ready", "stopped"):
        items = runner.load_sentences(job["id"]) or []
        if items:
            st.subheader("تعديل النص")
            st.caption("صلّح أي كلمة غلط - التوقيتات بتفضل زي ما هي، والكابشن بيتولّد "
                       "من النص المعدّل.")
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

# ---------------- new job form ----------------
with st.sidebar:
    st.header("Settings")
    max_shot = st.slider("Max shot length (s)", 1.5, 2.5, 2.5, 0.1)
    min_shot = st.slider("Min shot length (s)", 1.0, 2.5, 2.0, 0.1)
    whisper_model = st.selectbox("موديل التفريغ", list(MODELS.keys()), index=0,
                                 format_func=lambda k: MODELS[k])
    st.caption("الأدق أبطأ: medium ثم small ثم base. الموديلات الأكبر بتاخد ذاكرة "
               "أكثر وممكن تبطّأ التطبيق.")
    if whisper_model != "base":
        st.warning("الموديل ده محتاج ذاكرة أكثر وممكن يفشل على الفري تير.")
    out_h = st.selectbox("Export height", [1080, 720], index=0)
    captions_on = st.checkbox("حرق الكابشن (اختياري)", value=True,
                              help="مرحلة منفصلة بعد المونتاج: تحرق النص على الفيديو.")
    st.caption("Uploaded files are deleted from the server after export.")

film = st.file_uploader("Film file", type=["mp4", "mkv", "mov", "avi", "webm"])
narr = st.file_uploader("Narration audio", type=["wav", "mp3", "m4a", "aac", "ogg"])

if st.button("١. تفريغ النص", type="primary", disabled=not (film and narr)):
    rules = EditRules()
    rules.max_shot = float(max_shot)
    rules.min_shot = float(min_shot)
    rules.target_shot = (rules.min_shot + rules.max_shot) / 2.0
    rules.whisper_model = whisper_model
    rules.captions = bool(captions_on)
    if out_h == 720:
        rules.out_w, rules.out_h = 1280, 720

    job_id = "job_%d" % int(time.time())
    work = tempfile.mkdtemp(prefix="arc_work_")
    outdir = tempfile.mkdtemp(prefix="arc_out_")
    fpath = save(film, os.path.splitext(film.name)[1] or ".mp4")
    npath = save(narr, os.path.splitext(narr.name)[1] or ".wav")
    runner.write(job_id, film=fpath, narr=npath, workdir=work, outdir=outdir,
                 rules=rules.to_dict(), status="queued", phase="transcribe",
                 film_name=film.name, narr_name=narr.name)
    runner.start(job_id, "transcribe")
    gc.collect()
    st.rerun()
