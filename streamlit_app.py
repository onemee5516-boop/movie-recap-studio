"""AutoRecap Studio - Streamlit Community Cloud edition.

Server-side pipeline: upload -> transcribe -> scenes -> CLIP index -> match ->
render -> download. Kept small for a ~1 GB free tier.
"""
import gc
import os
import shutil
import tempfile

import streamlit as st

from autorecap.config import EditRules
from autorecap.pipeline import Job

st.set_page_config(page_title="AutoRecap Studio", layout="wide")


def save(upload, suffix):
    d = tempfile.mkdtemp(prefix="arc_")
    path = os.path.join(d, "input" + suffix)
    with open(path, "wb") as f:
        shutil.copyfileobj(upload, f)
    return path

st.title("AutoRecap Studio")
st.caption("Movie-recap auto editor: narration + film -> meaning-matched shots + finished MP4")

with st.sidebar:
    st.header("Settings")
    max_shot = st.slider("Max shot length (s)", 1.5, 2.5, 2.5, 0.1)
    min_shot = st.slider("Min shot length (s)", 1.0, 2.5, 2.0, 0.1)
    whisper_model = st.selectbox("Transcription model", ["base", "small"], index=0)
    out_h = st.selectbox("Export height", [1080, 720], index=0)
    captions_on = st.checkbox("حرق الكابشن (اختياري)", value=True,
                             help="مرحلة منفصلة بعد المونتاج: تحرق النص على الفيديو. أطفئها لو مش عايز كابشن.")
    st.caption("Uploaded files are deleted from the server after export.")

film = st.file_uploader("Film file", type=["mp4", "mkv", "mov", "avi", "webm"])
narr = st.file_uploader("Narration audio", type=["wav", "mp3", "m4a", "aac", "ogg"])

rules = EditRules()
rules.max_shot = float(max_shot)
rules.min_shot = float(min_shot)
rules.target_shot = (rules.min_shot + rules.max_shot) / 2.0
rules.whisper_model = whisper_model
rules.captions = bool(captions_on)
if out_h == 720:
    rules.out_w, rules.out_h = 1280, 720

if st.button("Start editing", type="primary", disabled=not (film and narr)):
    work = tempfile.mkdtemp(prefix="arc_work_")
    outdir = tempfile.mkdtemp(prefix="arc_out_")
    fpath = save(film, os.path.splitext(film.name)[1] or ".mp4")
    npath = save(narr, os.path.splitext(narr.name)[1] or ".wav")

    bar = st.progress(0.0, text="preparing...")
    status = st.empty()
    c1, c2, c3 = st.columns(3)
    sent_box, scene_box, match_box = c1.empty(), c2.empty(), c3.empty()

    def emit(e):
        t = e["type"]
        if t == "stage":
            STAGE_AR = {"probe": "قراءة الملف", "transcribe": "التفريغ",
                        "scenes": "المشاهد", "embed": "فهم الصور",
                        "match": "المطابقة", "shots": "اللقطات", "export": "التصدير"}
            _name = STAGE_AR.get(e["key"], e["key"])
            _d = e.get("detail", "")
            bar.progress(min(1.0, e["pct"]), text=(_name + (" · " + _d if _d else "")))
        elif t == "log":
            status.info(e["msg"])
        elif t == "sentences":
            sent_box.metric("sentences", len(e["items"]))
            sent_box.dataframe(e["items"], height=220, use_container_width=True)
        elif t == "scenes":
            scene_box.metric("scenes", e["count"])
        elif t == "matches":
            match_box.metric("shots", len(e["items"]))
            match_box.dataframe([{"text": m["text"][:60], "shot_s": m["shot"],
                                  "clip": m["score"]} for m in e["items"]],
                                height=220, use_container_width=True)
        elif t == "error":
            st.error("[%s] %s" % (e["stage"], e["message"]))
        elif t == "compliance":
            c = e["counts"]
            st.markdown("**Compliance:** %d pass / %d fail / %d needs review"
                        % (c.get("pass", 0), c.get("fail", 0), c.get("manual", 0)))
            with st.expander("Full compliance report"):
                st.dataframe([{"rule": r["title"], "status": r["label"],
                               "measured": r["measured"]} for r in e["report"]["rules"]],
                             height=380, use_container_width=True)

    job = Job("cloud", fpath, npath, None, work, outdir, rules=rules, emit=emit,
              cache_root=os.path.join(work, "cache"))
    ok = job.run()
    if ok and job.final_path and os.path.exists(job.final_path):
        st.success("Done - %.1f MB" % (os.path.getsize(job.final_path) / 1e6))
        with open(job.final_path, "rb") as f:
            st.video(f.read())
        with open(job.final_path, "rb") as f:
            st.download_button("Download the video", f, file_name="recap.mp4",
                               mime="video/mp4")
        st.json(job.stats)
    else:
        st.error(job.error or "the run did not finish")

    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(outdir, ignore_errors=True)
    for p in (fpath, npath):
        try:
            os.remove(p)
        except OSError:
            pass
    gc.collect()
