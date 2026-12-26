"""Background job runner.

Job state lives on disk (not in the Streamlit session), and the work runs in a
plain Python thread, so closing the browser tab does not stop the montage:
reopening the page reads the state file and picks up the live progress.
"""
import json
import os
import tempfile
import threading
import time
import traceback

from .config import EditRules
from .pipeline import Job

ROOT = os.environ.get("AUTORECAP_STATE_ROOT") or os.path.join(
    tempfile.gettempdir(), "autorecap_jobs")

_workers = {}
_lock = threading.Lock()


# ---------- state on disk ----------
def _dir(job_id):
    d = os.path.join(ROOT, job_id)
    os.makedirs(d, exist_ok=True)
    return d


def state_path(job_id):
    return os.path.join(_dir(job_id), "state.json")


def read(job_id):
    p = state_path(job_id)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write(job_id, **kw):
    st = read(job_id) or {"id": job_id, "created": time.time()}
    st.update(kw)
    st["updated"] = time.time()
    p = state_path(job_id)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, p)
    return st


def list_projects():
    out = []
    if not os.path.isdir(ROOT):
        return out
    for name in os.listdir(ROOT):
        st = read(name)
        if st:
            out.append(st)
    out.sort(key=lambda x: x.get("created", 0), reverse=True)
    return out


def latest_job():
    if not os.path.isdir(ROOT):
        return None
    best = None
    for name in os.listdir(ROOT):
        st = read(name)
        if not st:
            continue
        if best is None or st.get("created", 0) > best.get("created", 0):
            best = st
    return best


def clear_job(job_id):
    import shutil
    shutil.rmtree(os.path.join(ROOT, job_id), ignore_errors=True)


# ---------- cancel ----------
def cancel_flag(job_id):
    return os.path.join(_dir(job_id), "cancel")


def request_cancel(job_id):
    open(cancel_flag(job_id), "w").close()
    write(job_id, cancel_requested=True)


def clear_cancel(job_id):
    try:
        os.remove(cancel_flag(job_id))
    except OSError:
        pass
    write(job_id, cancel_requested=False)


def is_cancelled(job_id):
    return os.path.exists(cancel_flag(job_id))


# ---------- sentences ----------
def sentences_path(job_id):
    return os.path.join(_dir(job_id), "sentences.json")


def save_sentences(job_id, sents):
    with open(sentences_path(job_id), "w", encoding="utf-8") as f:
        json.dump(sents, f, ensure_ascii=False)


def load_sentences(job_id):
    p = sentences_path(job_id)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def full_path(job_id):
    return os.path.join(_dir(job_id), "sentences_full.json")


def save_full(job_id, sents):
    with open(full_path(job_id), "w", encoding="utf-8") as f:
        json.dump(sents, f, ensure_ascii=False)


def load_full(job_id):
    p = full_path(job_id)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ---------- pipeline events -> disk ----------
def _emit_writer(job_id):
    def emit(e):
        t = e.get("type")
        try:
            if t == "stage":
                write(job_id, stage=e.get("key") or "",
                      pct=round(float(e.get("pct") or 0.0), 3),
                      detail=(e.get("detail") or "")[:200])
            elif t == "log":
                write(job_id, last_log=(e.get("msg") or "")[:300])
            elif t == "sentences":
                items = e.get("items") or []
                save_sentences(job_id, items)
                write(job_id, sentences_count=len(items))
            elif t == "scenes":
                write(job_id, scenes=e.get("count"))
            elif t == "matches":
                write(job_id, shots_total=len(e.get("items") or []))
            elif t == "shot":
                write(job_id, shots_done=int(e.get("i", 0)) + 1)
            elif t == "preview":
                write(job_id, preview_url=e.get("url"))
            elif t == "compliance":
                write(job_id, compliance=e.get("counts"))
            elif t == "final":
                write(job_id, stats=e.get("stats") or {})
            elif t == "error":
                write(job_id, error=("%s: %s" % (e.get("stage"), e.get("message")))[:600])
        except Exception:
            pass
    return emit


def _run(job_id, phase):
    st = read(job_id) or {}
    try:
        rules = EditRules.from_dict(st.get("rules") or {})
        workdir, outdir = st["workdir"], st["outdir"]
        job = Job(job_id, st["film"], st["narr"], None, workdir, outdir, rules=rules,
                  emit=_emit_writer(job_id),
                  cache_root=os.path.join(workdir, "cache"))
        job.should_cancel = lambda: is_cancelled(job_id)

        if phase == "transcribe":
            write(job_id, status="running", phase="transcribe", started_at=time.time(),
                  pct=0.0, stage="probe", error="")
            job._probe()
            subs_sents = []
            subs_raw = st.get("subs_text") or ""
            if subs_raw:
                from .subtitles import parse as _parse_subs
                subs_sents = _parse_subs(subs_raw)
                write(job_id, used_script=True, pct=0.6, stage="transcribe",
                      detail="\u0642\u0631\u0627\u0621\u0629 \u0645\u0644\u0641 \u0627\u0644\u062a\u0648\u0642\u064a\u062a")
            else:
                job._transcribe()
            if is_cancelled(job_id):
                write(job_id, status="stopped")
                return
            sents = [{"start": s["start"], "end": s["end"], "text": s["text"],
                      "words": s.get("words") or []} for s in job.sentences]
            script = (st.get("script_text") or "").strip()
            if subs_sents:
                sents = subs_sents
                write(job_id, used_script=True, subs_used=True)
            elif script:
                from .script_align import align
                dur = float(getattr(job, "narr_info", {}).get("duration") or 0.0)
                aligned = align(script, job.sentences, dur)
                if aligned:
                    sents = aligned
                    write(job_id, used_script=True)
            save_sentences(job_id, [{"i": i, "start": s["start"], "end": s["end"],
                                     "text": s["text"]} for i, s in enumerate(sents)])
            save_full(job_id, sents)
            write(job_id, status="ready", phase="transcribe", pct=1.0,
                  sentences_count=len(sents), stage="transcribe")
            return

        # montage
        sents = st.get("sentences") or load_full(job_id) or load_sentences(job_id) or []
        if not sents:
            write(job_id, status="error", error="مفيش نص تفريغ محفوظ — ابدأ بالتفريغ")
            return
        job.sentences = sents
        job._transcribe = lambda: None
        write(job_id, status="running", phase="montage", started_at=time.time(),
              pct=0.0, stage="scenes", error="", shots_done=0)
        ok = job.run()
        if is_cancelled(job_id):
            write(job_id, status="stopped", pct=float(job.pct or 0.0))
        elif ok and job.final_path and os.path.exists(job.final_path):
            write(job_id, status="done", pct=1.0, final_path=job.final_path,
                  size_mb=round(os.path.getsize(job.final_path) / 1e6, 1),
                  stats=job.stats, stage="export")
        else:
            write(job_id, status="error", error=(job.error or "the run did not finish")[:600])
    except Exception as e:
        write(job_id, status="error",
              error=(str(e) + " | " + traceback.format_exc()[-300:])[:800])


def start(job_id, phase):
    """Start (or restart) the worker thread for this job."""
    with _lock:
        th = _workers.get(job_id)
        if th is not None and th.is_alive():
            return False
        clear_cancel(job_id)
        th = threading.Thread(target=_run, args=(job_id, phase), daemon=True)
        _workers[job_id] = th
        th.start()
        return True


def is_alive(job_id):
    th = _workers.get(job_id)
    return bool(th and th.is_alive())


def is_stale(job):
    """A job that says running but has not written state for a while is dead."""
    if not job or job.get("status") not in ("running", "stopping"):
        return False
    return (time.time() - float(job.get("updated") or 0)) > 45 and not is_alive(job.get("id"))
