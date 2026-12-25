"""AutoRecap Studio - Streamlit Community Cloud edition.

Server-side pipeline: upload -> transcribe -> (edit text) -> scenes -> CLIP
index -> match -> render -> download. Kept small for a ~1 GB free tier.
"""
import gc
import os
import shutil
import tempfile

import pandas as pd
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

# model -> (label shown in the picker, one line about speed and accuracy)
MODELS = {
    "base": "base - الافتراضي: أسرع "
            "وأخف على الذاكرة، "
            "دقة أقل شوية "
            "(تصلّحها من خانة "
            "التعديل)",
    "small": "small - دقة أعلى، أبطأ، "
             "ومحتاج ذاكرة أكتر",
    "medium": "medium - أعلى دقة، الأبطأ، "
              "ومحتاج ذاكرة أكتر",
}

with st.sidebar:
    st.header("Settings")
    max_shot = st.slider("Max shot length (s)", 1.5, 2.5, 2.5, 0.1)
    min_shot = st.slider("Min shot length (s)", 1.0, 2.5, 2.0, 0.1)
    whisper_model = st.selectbox(
        "\u0645\u0648\u062f\u064a\u0644 \u0627\u0644\u062a\u0641\u0631\u064a\u063a",
        list(MODELS.keys()), index=0,
        format_func=lambda k: MODELS[k])
    st.caption("\u0627\u0644\u0623\u062f\u0642 \u0623\u0628\u0637\u0623: medium \u062b\u0645 small "
               "\u062b\u0645 base. \u0627\u0644\u0645\u0648\u062f\u064a\u0644\u0627\u062a "
               "\u0627\u0644\u0623\u0643\u0628\u0631 \u0628\u062a\u0627\u062e\u062f "
               "\u0630\u0627\u0643\u0631\u0629 \u0623\u0643\u062a\u0631 "
               "\u0648\u0645\u0645\u0643\u0646 \u062a\u0628\u0637\u0651\u0623 "
               "\u0627\u0644\u062a\u0637\u0628\u064a\u0642.")
    if whisper_model != "base":
        st.warning("\u0627\u0644\u0645\u0648\u062f\u064a\u0644 \u062f\u0647 \u0645\u062d\u062a\u0627\u062c "
                   "\u0630\u0627\u0643\u0631\u0629 \u0623\u0643\u062a\u0631 \u0648\u0645\u0645\u0643\u0646 "
                   "\u064a\u0641\u0634\u0644 \u0639\u0644\u0649 \u0627\u0644\u0641\u0631\u064a "
                   "\u062a\u064a\u0631.")
    out_h = st.selectbox("Export height", [1080, 720], index=0)
    captions_on = st.checkbox(
        "\u062d\u0631\u0642 \u0627\u0644\u0643\u0627\u0628\u0634\u0646 (\u0627\u062e\u062a\u064a\u0627\u0631\u064a)",
        value=True,
        help="\u0645\u0631\u062d\u0644\u0629 \u0645\u0646\u0641\u0635\u0644\u0629 \u0628\u0639\u062f "
             "\u0627\u0644\u0645\u0648\u0646\u062a\u0627\u062c: \u062a\u062d\u0631\u0642 "
             "\u0627\u0644\u0646\u0635 \u0639\u0644\u0649 \u0627\u0644\u0641\u064a\u062f\u064a\u0648.")
    st.caption("Uploaded files are deleted from the server after export.")

film = st.file_uploader("Film file", type=["mp4", "mkv", "mov", "avi", "webm"])
narr = st.file_uploader("Narration audio", type=["wav", "mp3", "m4a", "aac", "ogg"])


def build_rules():
    r = EditRules()
    r.max_shot = float(max_shot)
    r.min_shot = float(min_shot)
    r.target_shot = (r.min_shot + r.max_shot) / 2.0
    r.whisper_model = whisper_model
    r.captions = bool(captions_on)
    if out_h == 720:
        r.out_w, r.out_h = 1280, 720
    return r


def cleanup():
    for d in st.session_state.get("tmp_dirs", []):
        shutil.rmtree(d, ignore_errors=True)
    for p in st.session_state.get("tmp_files", []):
        try:
            os.remove(p)
        except OSError:
            pass
    st.session_state["tmp_dirs"] = []
    st.session_state["tmp_files"] = []
    st.session_state["sents"] = None
    st.session_state["paths"] = None
    gc.collect()


if "sents" not in st.session_state:
    st.session_state["sents"] = None
if "paths" not in st.session_state:
    st.session_state["paths"] = None
if "tmp_dirs" not in st.session_state:
    st.session_state["tmp_dirs"] = []
if "tmp_files" not in st.session_state:
    st.session_state["tmp_files"] = []

if st.session_state["sents"] is None:
    if st.button("\u0661. \u062a\u0641\u0631\u064a\u063a \u0627\u0644\u0646\u0635",
                 type="primary", disabled=not (film and narr)):
        work = tempfile.mkdtemp(prefix="arc_work_")
        outdir = tempfile.mkdtemp(prefix="arc_out_")
        fpath = save(film, os.path.splitext(film.name)[1] or ".mp4")
        npath = save(narr, os.path.splitext(narr.name)[1] or ".wav")
        st.session_state["tmp_dirs"] = [work, outdir]
        st.session_state["tmp_files"] = [fpath, npath]
        st.session_state["paths"] = {"work": work, "outdir": outdir,
                                     "film": fpath, "narr": npath}
        bar = st.progress(0.0, text="preparing...")
        status = st.empty()

        def emit(e):
            t = e["type"]
            if t == "stage":
                bar.progress(min(1.0, e["pct"]), text=e.get("detail") or e["key"])
            elif t == "log":
                status.info(e["msg"])
            elif t == "error":
                st.error("[%s] %s" % (e["stage"], e["message"]))

        job = Job("cloud", fpath, npath, None, work, outdir, rules=build_rules(),
                  emit=emit, cache_root=os.path.join(work, "cache"))
        try:
            job._probe()
            job._transcribe()
        except Exception as ex:
            job.error = str(ex)
        if job.sentences:
            st.session_state["sents"] = job.sentences
            st.rerun()
        else:
            st.error(job.error or "the transcription did not finish")

if st.session_state["sents"]:
    st.subheader("\u062a\u0639\u062f\u064a\u0644 \u0627\u0644\u0646\u0635 \u0642\u0628\u0644 "
                 "\u0627\u0644\u0645\u0648\u0646\u062a\u0627\u062c")
    st.caption("\u0635\u0644\u0651\u062d \u0623\u064a \u0643\u0644\u0645\u0629 \u063a\u0644\u0637 "
               "\u0641\u064a \u0639\u0645\u0648\u062f \u0627\u0644\u0646\u0635\u060c \u0627\u0644"
               "\u062a\u0648\u0642\u064a\u062a\u0627\u062a \u0628\u062a\u0641\u0636\u0644 \u0632\u064a "
               "\u0645\u0627 \u0647\u064a\u060c \u0648\u0627\u0644\u0643\u0627\u0628\u0634\u0646 "
               "\u0628\u064a\u062a\u0648\u0644\u0651\u062f \u0645\u0646 \u0627\u0644\u0646\u0635 "
               "\u0627\u0644\u0645\u0639\u062f\u0651\u0644.")
    src = st.session_state["sents"]
    table = pd.DataFrame([{"#": i + 1,
                           "start": round(float(s["start"]), 2),
                           "end": round(float(s["end"]), 2),
                           "text": s["text"]} for i, s in enumerate(src)])
    edited = st.data_editor(table, hide_index=True, use_container_width=True,
                            disabled=["#", "start", "end"],
                            num_rows="fixed", key="edit_sentences")
    changed = int((edited["text"].fillna("").astype(str) !=
                   table["text"].fillna("").astype(str)).sum())
    if changed:
        st.info("%d \u0633\u0637\u0631 \u0627\u062a\u0639\u062f\u0651\u0644 - \u0627\u0644"
                "\u0643\u0627\u0628\u0634\u0646 \u0647\u064a\u062a\u0648\u0644\u0651\u062f \u0645\u0646 "
                "\u0627\u0644\u0646\u0635 \u0627\u0644\u0645\u0639\u062f\u0651\u0644" % changed)

    col_a, col_b = st.columns([1, 1])
    go = col_a.button("\u0662. \u0627\u0628\u062f\u0623 \u0627\u0644\u0645\u0648\u0646\u062a\u0627\u062c",
                      type="primary")
    if col_b.button("\u0625\u0644\u063a\u0627\u0621 \u0648\u0627\u0628\u062f\u0623 \u0645\u0646 "
                    "\u062c\u062f\u064a\u062f"):
        cleanup()
        st.rerun()

    if go:
        paths = st.session_state["paths"]
        sents = []
        for i, s in enumerate(src):
            row = dict(s)
            new_text = str(edited.loc[i, "text"]).strip()
            if new_text and new_text != s["text"]:
                row["text"] = new_text
                row["words"] = []          # word timings no longer match the edit
            sents.append(row)

        bar = st.progress(0.0, text="preparing...")
        status = st.empty()
        c1, c2, c3 = st.columns(3)
        sent_box, scene_box, match_box = c1.empty(), c2.empty(), c3.empty()

        def emit(e):
            t = e["type"]
            if t == "stage":
                STAGE_AR = {"probe": "\u0642\u0631\u0627\u0621\u0629 \u0627\u0644\u0645\u0644\u0641",
                            "transcribe": "\u0627\u0644\u062a\u0641\u0631\u064a\u063a",
                            "scenes": "\u0627\u0644\u0645\u0634\u0627\u0647\u062f",
                            "embed": "\u0641\u0647\u0645 \u0627\u0644\u0635\u0648\u0631",
                            "match": "\u0627\u0644\u0645\u0637\u0627\u0628\u0642\u0629",
                            "shots": "\u0627\u0644\u0644\u0642\u0637\u0627\u062a",
                            "export": "\u0627\u0644\u062a\u0635\u062f\u064a\u0631"}
                name = STAGE_AR.get(e["key"], e["key"])
                d = e.get("detail", "")
                bar.progress(min(1.0, e["pct"]), text=(name + (" \u00b7 " + d if d else "")))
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

        job = Job("cloud", paths["film"], paths["narr"], None, paths["work"],
                  paths["outdir"], rules=build_rules(), emit=emit,
                  cache_root=os.path.join(paths["work"], "cache"))
        job.sentences = sents           # edited text replaces the transcript
        job._transcribe = lambda: None  # never re-transcribe over the edit
        ok = job.run()
        if ok and job.final_path and os.path.exists(job.final_path):
            st.success("Done - %.1f MB" % (os.path.getsize(job.final_path) / 1e6))
            with open(job.final_path, "rb") as f:
                st.video(f.read())
            with open(job.final_path, "rb") as f:
                st.download_button("Download the video", f, file_name="recap.mp4",
                                   mime="video/mp4")
            st.json(job.stats)
            st.caption("\u0627\u0644\u0641\u064a\u062f\u064a\u0648 \u062c\u0627\u0647\u0632 - "
                       "\u0644\u0648 \u0639\u0627\u064a\u0632 \u062a\u0639\u062f\u0651\u0644 \u062a\u0627\u0646\u064a "
                       "\u0627\u0636\u063a\u0637 \u0625\u0644\u063a\u0627\u0621 \u0648\u0627\u0628\u062f\u0623 "
                       "\u0645\u0646 \u062c\u062f\u064a\u062f.")
            if st.button("\u0645\u0633\u062d \u0648\u0627\u0628\u062f\u0623 \u0645\u0646 \u062c\u062f\u064a\u062f"):
                cleanup()
                st.rerun()
        else:
            st.error(job.error or "the run did not finish")
