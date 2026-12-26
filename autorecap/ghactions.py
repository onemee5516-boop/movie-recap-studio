"""GitHub Actions export client.

The montage runs on a GitHub Actions runner instead of this Streamlit box:
dispatch the workflow with the film/narration links + the text, watch the run,
then pull the finished MP4 out of the run's artifact.
"""
import io
import json
import os
import time
import urllib.error
import urllib.request
import zipfile

DEFAULT_REPO = "onemee5516-boop/recap-studio"
DEFAULT_WORKFLOW = "recap-export.yml"
DEFAULT_BRANCH = "main"
ARTIFACT_NAME = "recap-video"


def _secret(name, default=""):
    val = ""
    try:
        import streamlit as st
        val = st.secrets.get(name, "") or ""
    except Exception:
        val = ""
    if not val:
        val = os.environ.get(name, "") or ""
    return str(val).strip() or default


def token():
    return _secret("GITHUB_TOKEN")


def repo():
    return _secret("GITHUB_REPO", DEFAULT_REPO)


def workflow():
    return _secret("GITHUB_WORKFLOW", DEFAULT_WORKFLOW)


def branch():
    return _secret("GITHUB_BRANCH", DEFAULT_BRANCH)


def available():
    return bool(token())


class GhError(RuntimeError):
    pass


def _req(path, method="GET", body=None, raw=False, timeout=90):
    tok = token()
    if not tok:
        raise GhError("مفيش GITHUB_TOKEN في إعدادات التطبيق.")
    url = "https://api.github.com" + path
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + tok)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "AutoRecap-Studio")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise GhError("GitHub رفض الطلب (%s) %s" % (e.code, detail))
    except Exception as e:
        raise GhError("مش قادر أوصل GitHub (%s)" % e)
    if raw:
        return payload
    try:
        return json.loads(payload or b"{}")
    except Exception:
        return {}


# ------------------------------------------------------------------ runs
def _short(run):
    return {
        "id": run.get("id"),
        "status": run.get("status") or "",
        "conclusion": run.get("conclusion") or "",
        "created_at": run.get("created_at") or "",
        "updated_at": run.get("updated_at") or "",
        "html_url": run.get("html_url") or "",
        "run_number": run.get("run_number"),
        "display_title": run.get("display_title") or "",
    }


def dispatch(film_url, narration_url="", subs_text="", script_text="",
             rules_json="", wait_seconds=45):
    """Start a run and return it once GitHub has registered it."""
    inputs = {
        "film_url": (film_url or "").strip(),
        "narration_url": (narration_url or "").strip(),
        "subs_text": (subs_text or "").strip(),
        "script_text": (script_text or "").strip(),
        "rules_json": (rules_json or "").strip(),
    }
    if not inputs["film_url"]:
        raise GhError("لينك الفيلم مطلوب.")
    started = time.time()
    _req("/repos/%s/actions/workflows/%s/dispatches" % (repo(), workflow()),
         method="POST", body={"ref": branch(), "inputs": inputs})
    deadline = started + max(10, wait_seconds)
    while time.time() < deadline:
        time.sleep(3)
        runs = _req("/repos/%s/actions/workflows/%s/runs?event=workflow_dispatch&per_page=10"
                    % (repo(), workflow())).get("workflow_runs") or []
        for r in runs:
            created = r.get("created_at") or ""
            try:
                ts = time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            except Exception:
                ts = 0
            if ts >= started - 30:
                return _short(r)
    raise GhError("الـworkflow اتفعّل بس مش لاقي الـrun — افتح تاب Actions وشوفه.")


def run_info(run_id):
    return _short(_req("/repos/%s/actions/runs/%s" % (repo(), run_id)))


def recent_runs(limit=5):
    runs = _req("/repos/%s/actions/workflows/%s/runs?per_page=%d"
                % (repo(), workflow(), max(1, min(20, limit)))).get("workflow_runs") or []
    return [_short(r) for r in runs]


def elapsed_seconds(run):
    """How long the run took (or has been running)."""
    try:
        a = time.mktime(time.strptime(run["created_at"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        b = run.get("updated_at") or ""
        if run.get("status") in ("queued", "in_progress", "waiting", "requested", "pending") or not b:
            return max(0, time.time() - a)
        return max(0, time.mktime(time.strptime(b[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone - a)
    except Exception:
        return 0


# ------------------------------------------------------------- artifacts
def _artifact(run_id):
    data = _req("/repos/%s/actions/runs/%s/artifacts" % (repo(), run_id))
    for a in data.get("artifacts") or []:
        if a.get("name") == ARTIFACT_NAME and not a.get("expired"):
            return a
    return None


def download(run_id, dest_dir):
    """Pull the recap artifact, unzip it and return (mp4_path, stats, size_mb)."""
    art = _artifact(run_id)
    if not art:
        raise GhError("الـrun خلص بس مفيش artifact اسمه %s." % ARTIFACT_NAME)
    blob = _req("/repos/%s/actions/artifacts/%s/zip" % (repo(), art["id"]), raw=True,
                timeout=900)
    os.makedirs(dest_dir, exist_ok=True)
    stats = {}
    mp4 = ""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        z.extractall(dest_dir)
        for name in z.namelist():
            full = os.path.join(dest_dir, name)
            if name.lower().endswith("stats.json"):
                try:
                    stats = json.load(open(full, encoding="utf-8"))
                except Exception:
                    stats = {}
            elif name.lower().endswith(".mp4") and not mp4:
                mp4 = full
    if not mp4 or not os.path.exists(mp4):
        raise GhError("الـartifact نزل بس مفيش MP4 جواه.")
    return mp4, stats, os.path.getsize(mp4) / 1e6
