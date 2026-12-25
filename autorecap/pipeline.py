import sys
"""Job orchestration: resumable, chunked, progress-emitting.

Nothing loads the whole film into memory. Every stage writes its own cache file
so a crash or a stop resumes from the last finished chunk.
"""
import hashlib
import json
import math
import os
import time

from . import compliance as cp
from . import media, match as mt, render as rd
from . import scenes as sc
from . import transcribe as tr
from .config import EditRules
from .embed import ClipEmbedder, keyframe_times, scene_embeddings

STAGES = [
    ("probe", "فحص الملفات"),
    ("transcribe", "تفريغ التعليق"),
    ("scenes", "كشف المشاهد"),
    ("embed", "تمثيل المشاهد CLIP"),
    ("match", "مطابقة الجمل باللقطات"),
    ("shots", "رندر اللقطات"),
    ("export", "التصدير النهائي"),
]


def _hash(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update(str(p).encode())
    return h.hexdigest()[:16]


def film_key(path):
    st = os.stat(path)
    return _hash(st.st_size, int(st.st_mtime))


class Job:
    def __init__(self, job_id, film, narration, music, workdir, outdir, rules=None,
                 emit=None, cache_root=None, sentences=None):
        self.id = job_id
        self.film = film
        self.narration = narration
        self.music = music
        self.workdir = workdir
        self.outdir = outdir
        self.rules = rules or EditRules()
        self.emit = emit or (lambda e: None)
        self.cache_root = cache_root or os.path.abspath(os.path.join(workdir, "..", "..", "cache"))
        os.makedirs(workdir, exist_ok=True)
        os.makedirs(outdir, exist_ok=True)
        self.stage = "probe"
        self.pct = 0.0
        self.error = None
        self.stats = {}
        self.final_path = None
        self.should_cancel = lambda: False
        self.sentences = []
        self.sentences_override = sentences
        self.scenes = []
        self.edl = []
        self.beats = []

    # ---------- helpers ----------
    def log(self, msg):
        self.emit({"type": "log", "msg": msg, "t": time.time()})

    def progress(self, key, pct, detail=""):
        self.stage = key
        self.pct = max(0.0, min(1.0, pct))
        self.emit({"type": "stage", "key": key, "pct": self.pct, "detail": detail})

    def cache_path(self, name):
        d = os.path.join(self.cache_root, film_key(self.film))
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, name)

    def load_json(self, name):
        p = self.cache_path(name)
        if os.path.exists(p):
            try:
                return json.load(open(p, encoding="utf-8"))
            except Exception:
                return None
        return None

    def save_json(self, name, data):
        p = self.cache_path(name)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)

    # ---------- stages ----------
    def run(self, stop_after=None):
        try:
            self._probe()
            if self.sentences_override:
                self.sentences = [dict(x) for x in self.sentences_override]
                self.emit({"type": "sentences", "items": [
                    {"i": i, "start": x["start"], "end": x["end"], "text": x["text"]}
                    for i, x in enumerate(self.sentences)]})
                self.progress("transcribe", 1.0, "%d sentence (edited)" % len(self.sentences))
                self.log("used edited text: %d sentences" % len(self.sentences))
            else:
                self._transcribe()
            if stop_after == "transcribe":
                self.emit({"type": "sentences_ready", "count": len(self.sentences)})
                return True
            self._scenes()
            self._embed()
            self._match()
            self._shots()
            self._export()
            self.emit({"type": "done", "stats": self.stats,
                       "url": "/api/download/%s" % self.id})
            return True
        except Exception as e:  # surface, never hang
            import traceback
            tb = traceback.format_exc()
            self.error = str(e)
            self.emit({"type": "error", "stage": self.stage, "message": str(e),
                       "trace": tb[-2500:]})
            return False

    def _probe(self):
        self.progress("probe", 0.0, "قراءة بيانات الملفات")
        if not os.path.exists(self.film):
            raise RuntimeError("ملف الفيلم مش موجود على الجهاز: %s" % self.film)
        if not os.path.exists(self.narration):
            raise RuntimeError("ملف صوت التعليق مش موجود: %s" % self.narration)
        try:
            film = media.probe(self.film)
        except Exception as e:
            raise RuntimeError("مش قادر أقرأ ملف الفيلم — ممكن يكون تالف أو مش فيديو. (%s)" % e)
        if film.get("audio_only"):
            raise RuntimeError("الملف اللي رفعته صوت بس مش فيديو — ارفع الفيلم في خانة الفيلم.")
        if film["duration"] <= 1:
            raise RuntimeError("مدة الفيلم %.1f ثانية — الملف فاضي أو مش سليم." % film["duration"])
        try:
            narr = media.probe(self.narration)
        except Exception as e:
            raise RuntimeError("مش قادر أقرأ ملف التعليق — ممكن يكون تالف. (%s)" % e)
        self.film_info, self.narr_info = film, narr
        self.log("الفيلم: %.1f دقيقة، %dx%d @%.2ffps" % (
            film["duration"] / 60.0, film["width"], film["height"], film["fps"]))
        self.log("التعليق: %.1f دقيقة، %s" % (narr["duration"] / 60.0,
                                              "صوت موجود" if narr["has_audio"] else "مفيش صوت!"))
        if not narr["has_audio"]:
            raise RuntimeError("ملف التعليق مفيهوش مسار صوتي. ارفع WAV/MP3 فيه كلام.")
        self.emit({"type": "media", "film": film, "narration": narr})
        self.progress("probe", 1.0)

    def _transcribe(self):
        ck = "transcript_%s.json" % _hash(os.path.getsize(self.narration),
                                          int(os.path.getmtime(self.narration)),
                                          self.rules.whisper_model)
        data = self.load_json(ck)
        if data:
            self.log("التفريغ موجود في الكاش — تخطي")
        else:
            self.log("تفريغ التعليق بـfaster-whisper (%s)" % self.rules.whisper_model)
            dur = max(1.0, self.narr_info["duration"])

            def prog(t):
                self.progress("transcribe", min(1.0, t / dur), "%.0f / %.0f ثانية" % (t, dur))
            r = tr.transcribe(self.narration, model_size=self.rules.whisper_model,
                              compute_type=self.rules.whisper_compute_type,
                              language=self.rules.whisper_language, progress=prog)
            segs = tr.group_sentences(r["segments"])
            data = {"segments": segs, "language": r["language"], "duration": dur}
            self.save_json(ck, data)
        self.sentences = data["segments"]
        self.emit({"type": "sentences", "items": [
            {"i": i, "start": s["start"], "end": s["end"], "text": s["text"]}
            for i, s in enumerate(self.sentences)], "language": data.get("language")})
        import gc
        gc.collect()
        self.progress("transcribe", 1.0, "%d جملة" % len(self.sentences))
        self.log("التفريغ: %d جملة، لغة %s" % (len(self.sentences), data.get("language")))

    def _scenes(self):
        dur = self.film_info["duration"]
        chunk_s = float(getattr(self.rules, "scene_chunk_seconds", 600.0))
        n_chunks = max(1, int(math.ceil(dur / chunk_s)))
        fps = self.film_info["fps"]
        all_scenes = []
        t_start = time.time()
        for ci in range(n_chunks):
            name = "scenes_%02d.json" % ci
            data = self.load_json(name)
            a = ci * chunk_s
            b = min(dur, a + chunk_s)
            if data is None:
                chunk_scenes = sc.detect_scenes(self.film, threshold=self.rules.scene_threshold,
                                                downscale=self.rules.scene_downscale,
                                                min_scene_len=self.rules.min_scene_len,
                                                max_seconds=None, fps=fps,
                                                start=a, end=b)
                data = {"chunk": ci, "start": a, "end": b, "scenes": chunk_scenes}
                self.save_json(name, data)
            else:
                self.log("المشاهد: القطعة %d موجودة في الكاش" % ci)
            all_scenes.extend(data["scenes"])
            pct = (ci + 1) / n_chunks
            self.progress("scenes", pct, "قطعة %d/%d — %.0f من %.0f ثانية، %d مشهد" % (
                ci + 1, n_chunks, b, dur, len(all_scenes)))
            self.emit({"type": "scenes_progress", "count": len(all_scenes),
                       "seconds_done": b, "seconds_total": dur,
                       "thumbs": self._scene_thumbs(data["scenes"], limit=6)})
        # renumber + drop slivers
        scenes = []
        for s in all_scenes:
            if s["end"] - s["start"] <= 0.25:
                continue
            scenes.append({"id": len(scenes), "start": s["start"], "end": s["end"],
                           "dur": s["end"] - s["start"]})
        self.scenes = scenes
        self.save_json("scenes_all.json", scenes)
        self.log("المشاهد: %d مشهد في %.1f ثانية" % (len(scenes), time.time() - t_start))
        self.emit({"type": "scenes", "count": len(scenes),
                   "median_dur": sorted(s["dur"] for s in scenes)[len(scenes) // 2] if scenes else 0,
                   "thumbs": self._scene_thumbs(scenes, limit=24)})
        self.progress("scenes", 1.0, "%d مشهد" % len(scenes))

    def _scene_thumbs(self, scenes, limit=6):
        """Small thumbnails for the live scene strip."""
        out = []
        if not scenes:
            return out
        step = max(1, len(scenes) // limit)
        d = os.path.join(self.workdir, "thumbs")
        os.makedirs(d, exist_ok=True)
        for s in scenes[::step][:limit]:
            p = os.path.join(d, "scene_%06.1f.jpg" % s["start"])
            if not os.path.exists(p):
                try:
                    media.extract_frame(self.film, (s["start"] + s["end"]) / 2.0, p, width=240)
                except Exception:
                    continue
            out.append({"t": round(s["start"], 2), "url": self._url(p)})
        return out

    def _url(self, path):
        rel = os.path.relpath(path, self.workdir)
        return "/media/%s/%s" % (self.id, rel.replace(os.sep, "/"))

    def _embed(self):
        """One decode pass -> frame grid -> CLIP embeddings (resumable)."""
        from .visualindex import build_index
        cache_dir = self.cache_path("")
        t0 = time.time()
        self.log("بناء الفهرس البصري: فريم كل %.2f ثانية + CLIP" % (
            max(0.5, self.film_info["duration"] / 3000.0)))

        def prog(done, total):
            self.progress("embed", min(1.0, done / max(1, total)),
                          "%d / %d إطار" % (done, total))

        idx = build_index(self.film, self.scenes, ClipEmbedder(), cache_dir,
                          self.film_info["duration"], max_frames=3000, width=320,
                          on_progress=prog)
        self.scene_emb = idx["scene_emb"]
        self.kf_emb = idx["frame_emb"]
        self.kf_owner = idx["frame_owner"]
        kf = {}
        for t, sid in zip(idx["frame_times"], idx["frame_owner"]):
            if sid >= 0:
                kf.setdefault(int(sid), []).append(float(t))
        self.kf = kf
        self.log("الفهرس البصري: %d إطار لـ%d مشهد في %.1f ثانية" % (
            len(idx["frame_times"]), len(self.scenes), time.time() - t0))
        self.progress("embed", 1.0, "%d إطار" % len(idx["frame_times"]))

    def _match(self):
        self.progress("match", 0.1, "مطابقة بالمعنى")
        emb = ClipEmbedder()
        edl, beats = mt.build_edl(self.sentences, self.scenes, self.scene_emb,
                                  emb.embed_texts, self.rules, kf_times=self.kf,
                                  kf_emb=self.kf_emb, kf_owner=self.kf_owner)
        self.edl, self.beats = edl, beats
        stats = mt.edl_stats(edl, self.sentences)
        self.stats.update(stats)
        self.save_json("edl.json", {"edl": edl, "stats": stats,
                                    "rules": self.rules.to_dict()})
        items = []
        for e in edl:
            items.append({"i": e["i"], "t": e["t_start"], "dur": e["beat_dur"],
                          "shot": e["shot_dur"], "freeze": e["freeze"],
                          "scene": e["scene"], "score": e["score"],
                          "runner": e["runner_up"], "text": e["text"]})
        self.emit({"type": "matches", "items": items, "stats": stats})
        self.log("المطابقة: %d لقطة، متوسط %d قطعة/دقيقة، أقصى لقطة %.2fث" % (
            stats["shots"], stats["cuts_per_min"], stats["max_shot_s"]))
        self.progress("match", 1.0, "%d لقطة" % len(edl))
        self._preflight()

    def _preflight(self):
        """Block the render if the edit itself breaks a hard rule."""
        ctx = {"rules": self.rules, "edl": self.edl, "stats": self.stats,
               "sentences": self.sentences, "loudness": {}, "has_music": False,
               "out_info": {"width": self.rules.out_w, "height": self.rules.out_h,
                            "fps": self.rules.fps},
               "caption_stats": {"max_chars": 0}}
        hard = []
        for rule in cp.RULES:
            if rule.rid not in ("shot.max", "shot.range", "shot.static", "img.freeze_share"):
                continue
            status, measured = rule.run(ctx)
            if status == cp.FAIL:
                hard.append("%s — %s" % (rule.title, measured))
        if hard:
            raise RuntimeError("الملف مرفوض: المونتاج بيخالف المعيار:\n- " + "\n- ".join(hard))
        self.log("فحص ما قبل الرندر: قواعد اللقطات الصارمة سليمة")

    def _shots(self):
        total = len(self.edl)
        if self.should_cancel():
            raise RuntimeError("cancelled")
        t0 = time.time()
        d = os.path.join(self.workdir, "thumbs")
        os.makedirs(d, exist_ok=True)
        counter = {"n": 0}

        def on_shot(e, path):
            counter["n"] += 1
            if self.should_cancel():
                raise RuntimeError("cancelled")
            thumb = os.path.join(d, "shot_%05d.jpg" % e["i"])
            if not os.path.exists(thumb):
                try:
                    media.extract_frame(path, min(0.4, max(0.0, e["shot_dur"] / 2)), thumb, width=220)
                except Exception:
                    thumb = None
            pct = counter["n"] / max(1, total)
            el = time.time() - t0
            eta = (el / counter["n"]) * (total - counter["n"]) if counter["n"] else 0
            self.progress("shots", pct, "لقطة %d/%d — باقي ~%.0f ثانية" % (
                counter["n"], total, eta))
            self.emit({"type": "shot", "i": e["i"], "t": e["t_start"],
                       "dur": e["beat_dur"], "shot": e["shot_dur"], "freeze": e["freeze"],
                       "text": e["text"], "score": e["score"],
                       "thumb": self._url(thumb) if thumb else None})
            # live preview every ~4 s of timeline
            if counter["n"] % 4 == 0 or counter["n"] == total:
                try:
                    parts = sorted(os.path.join(self.workdir, "parts", f)
                                   for f in os.listdir(os.path.join(self.workdir, "parts")))
                    prev = os.path.join(self.workdir, "preview.mp4")
                    rd.build_preview(parts, prev, self.workdir,
                                     audio_path=self.narration if counter["n"] == total else None)
                    self.emit({"type": "preview",
                               "url": "/media/%s/preview.mp4?v=%d" % (self.id, counter["n"]),
                               "shots": counter["n"]})
                except Exception as ex:
                    self.log("معاينة مؤقتة: %s" % ex)

        parts = rd.render_shots(self.edl, self.film, self.rules, self.workdir, on_shot=on_shot)
        self.parts = parts
        self.log("اللقطات: %d في %.1f ثانية" % (len(parts), time.time() - t0))
        self.progress("shots", 1.0, "%d لقطة" % len(parts))

    def _export(self):
        self.progress("export", 0.05, "تركيب الصوت والكابشن")
        import gc
        self.scene_emb = None
        self.kf_emb = None
        self.kf_owner = None
        gc.collect()
        out = os.path.join(self.outdir, "recap_%s.mp4" % self.id)
        t0 = time.time()
        total = sum(e["beat_dur"] for e in self.edl)

        def prog(frac):
            self.progress("export", max(0.05, frac), "ترميز %.0f%%" % (frac * 100))

        import subprocess
        args_path = os.path.join(self.workdir, "export_args.json")
        base_rules = self.rules.to_dict()
        base_rules["captions"] = False
        json.dump({"parts": self.parts, "narration": self.narration, "music": self.music,
                   "rules": base_rules, "workdir": self.workdir, "out": out,
                   "beats": self.sentences}, open(args_path, "w", encoding="utf-8"),
                  ensure_ascii=False)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ); env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run([sys.executable, "-m", "autorecap.render_worker", args_path],
                              capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError("export failed: " + (proc.stderr or "")[-500:])
        self.loud_parts = {}
        for line in (proc.stdout or "").splitlines():
            if line.startswith("RESULT "):
                self.loud_parts = json.loads(line[7:]).get("loud", {})
        if self.rules.captions:
            out = self._caption_stage(out) or out
        self.final_path = out
        info = media.probe(out)
        loud = media.measure_loudness(out)
        self.narration_loud = getattr(self, "loud_parts", {}).get("premix", {})
        self.stats.update({
            "out_duration": round(info["duration"], 2),
            "out_size_mb": round(os.path.getsize(out) / 1e6, 1),
            "out_w": info["width"], "out_h": info["height"], "out_fps": round(info["fps"], 2),
            "lufs": loud.get("input_i"), "true_peak": loud.get("input_tp"),
            "export_s": round(time.time() - t0, 1),
        })
        self.save_json("final_stats.json", self.stats)
        self._compliance(loud, info)
        self.emit({"type": "final", "url": "/api/download/%s" % self.id,
                   "stats": self.stats, "size_mb": self.stats["out_size_mb"]})
        self.log("التصدير: %.1f ميجا، %.0f LUFS، ذروة %.1f dBTP" % (
            self.stats["out_size_mb"], self.stats["lufs"] or 0, self.stats["true_peak"] or 0))
        self.progress("export", 1.0, "جاهز")

    def _compliance(self, loud, info):
        """Score every rule of the production standard against the real render."""
        max_chars = 0
        ass = os.path.join(self.workdir, "captions.ass")
        if os.path.exists(ass):
            for line in open(ass, encoding="utf-8"):
                if line.startswith("Dialogue:"):
                    txt = line.split(",,", 2)[-1].strip()
                    max_chars = max(max_chars, len(txt))
        ctx = {"rules": self.rules, "edl": self.edl, "stats": self.stats,
               "sentences": self.sentences, "loudness": loud,
               "narration_loudness": getattr(self, "narration_loud", {}),
               "has_music": bool(self.music and os.path.exists(self.music)),
               "out_info": info, "caption_stats": {"max_chars": max_chars}}
        rep = cp.evaluate(ctx)
        self.stats["compliance"] = rep["counts"]
        out_dir = os.path.dirname(self.final_path)
        try:
            with open(os.path.join(out_dir, "compliance_%s.md" % self.id), "w",
                      encoding="utf-8") as f:
                f.write(cp.to_markdown(rep, self.stats))
            self.save_json("compliance.json", rep)
        except Exception as e:
            self.log("تعذر حفظ تقرير الامتثال: %s" % e)
        fails = cp.hard_failures(rep)
        self.emit({"type": "compliance", "report": rep, "counts": rep["counts"],
                   "blocked": bool(fails)})
        c = rep["counts"]
        self.log("تقرير الامتثال: %d محققة، %d مخالفة، %d مراجعة بشرية، %d مش منطبقة، %d ملغاة" % (
            c.get("pass", 0), c.get("fail", 0), c.get("manual", 0),
            c.get("na", 0), c.get("overridden", 0)))
        if fails:
            self.emit({"type": "error", "stage": "compliance",
                       "message": "الملف مش مطابق للمعيار: " + "; ".join(
                           "%s (%s)" % (r["title"], r["measured"]) for r in fails[:4]),
                       "trace": ""})

    def _caption_stage(self, base_out):
        """Captions are a separate post-process, run in its own process."""
        import subprocess
        from .captions import pick_font
        from .render import fonts_dir, arabic_font_dir
        self.progress("export", 0.7, "caption stage - chunked")
        self.emit({"type": "log", "msg": "captions: font=%s fontsdir=%s ar_dir=%s" % (
            pick_font(self.sentences, self.rules), fonts_dir(), arabic_font_dir() or "none")})
        args_path = os.path.join(self.workdir, "captions_args.json")
        cap_video = os.path.join(self.workdir, "captioned_video.mp4")
        final = os.path.join(self.outdir, "recap_%s_captions.mp4" % self.id)
        json.dump({"mode": "captions", "parts": self.parts,
                   "durations": [e["beat_dur"] for e in self.edl],
                   "beats": self.sentences, "rules": self.rules.to_dict(),
                   "workdir": self.workdir, "cap_video": cap_video,
                   "out": base_out, "final": final, "chunk_seconds": 150.0},
                  open(args_path, "w", encoding="utf-8"), ensure_ascii=False)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run([sys.executable, "-m", "autorecap.render_worker", args_path],
                              capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            err = " | ".join((proc.stderr or "").strip().splitlines()[-8:])[-900:]
            self.emit({"type": "log", "msg": "caption burn failed - base video kept: " + err})
            self.stats["captions_failed"] = True
            self.emit({"type": "error", "stage": "captions",
                       "message": "حرق الكابشن فشل، الفيديو اتصدّر من غير كابشن", "trace": err})
            return base_out
        if not os.path.exists(final) or os.path.getsize(final) < 100000:
            err = "caption worker produced no usable file: " + (proc.stdout or "")[-400:]
            self.emit({"type": "log", "msg": err})
            self.stats["captions_failed"] = True
            self.emit({"type": "error", "stage": "captions",
                       "message": "حرق الكابشن مطلعش ملف صالح", "trace": err})
            return base_out
        self.final_path = final
        return final
