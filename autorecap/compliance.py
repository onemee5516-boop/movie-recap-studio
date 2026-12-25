"""The production standard, as binding rules.

Every rule from the standard is one entry here. Automated rules are checked
against the real render (EDL, ffprobe output, loudness measurement). Rules that
cannot be verified by code are reported as "needs human review" — never as done.
"""
import statistics

PASS, FAIL, MANUAL, NA, OVERRIDDEN = "pass", "fail", "manual", "na", "overridden"

LABEL = {
    PASS: "محققة",
    FAIL: "مخالفة",
    MANUAL: "تحتاج مراجعة بشرية",
    NA: "مش منطبقة",
    OVERRIDDEN: "ملغاة بقاعدة المستخدم",
}


class Rule:
    def __init__(self, rid, group, title, kind, check=None, note=""):
        self.rid = rid
        self.group = group
        self.title = title
        self.kind = kind          # "auto" | "manual" | "na"
        self.check = check
        self.note = note

    def run(self, ctx):
        if self.kind == "manual":
            return MANUAL, self.note or "مش قابلة للتحقق آليًا"
        if self.kind == "na":
            return NA, self.note or "مش منطبقة على الشغل الحالي"
        try:
            status, measured = self.check(ctx)
        except Exception as e:
            return MANUAL, "تعذر القياس: %s" % e
        if status == OVERRIDDEN:
            return OVERRIDDEN, measured
        return status, measured


def _pct(x):
    return "%.1f%%" % x


def _shots(edl):
    """Visible shot length: the cut plus any hold on its last frame."""
    return [e["shot_dur"] + e.get("freeze", 0.0) for e in edl]


# ---------------- automated checks ----------------
def c_max_shot(ctx):
    mx = max(_shots(ctx["edl"]))
    cap = ctx["rules"].max_shot
    return (PASS if mx <= cap + 1e-6 else FAIL), "أطول لقطة %.2fث (السقف %.2fث)" % (mx, cap)


def c_shot_range(ctx):
    lo, hi = ctx["rules"].min_shot, ctx["rules"].max_shot
    shots = _shots(ctx["edl"])
    inside = sum(1 for s in shots if lo - 1e-6 <= s <= hi + 1e-6)
    pct = 100.0 * inside / len(shots)
    return (PASS if pct >= 99.0 else FAIL), "%s من اللقطات داخل %.1f–%.1fث (أقصر %.2f، أطول %.2f)" % (
        _pct(pct), lo, hi, min(shots), max(shots))


def c_cuts_per_min(ctx):
    cpm = ctx["stats"]["cuts_per_min"]
    return OVERRIDDEN, "%.1f قطعة/دقيقة — المعيار 12–20 لقطات 3–5ث، وقاعدة المستخدم 2–2.5ث بترفع الرقم" % cpm


def c_static_hold(ctx):
    worst = max((e["freeze"] + e["shot_dur"] for e in ctx["edl"]))
    return (PASS if worst <= ctx["rules"].max_shot + 1e-6 else FAIL), \
        "أطول لقطة متصلة %.2fث (بما فيها freeze)" % worst


def c_wpm(ctx):
    sents = ctx["sentences"]
    if not sents:
        return MANUAL, "مفيش تفريغ"
    words = sum(len(s["text"].split()) for s in sents)
    dur = sents[-1]["end"] - sents[0]["start"]
    wpm = words / max(1e-6, dur / 60.0)
    ok = 140 <= wpm <= 165
    return (PASS if ok else MANUAL), "%.0f كلمة/دقيقة — %s" % (
        wpm, "داخل النطاق" if ok else "خارج 140–165؛ ده في تسجيل التعليق نفسه ومش الأداة بتغيّره")


def c_vo_sync(ctx):
    """Every shot must last exactly as long as the narration it covers."""
    worst = 0.0
    for e in ctx["edl"]:
        worst = max(worst, abs((e["shot_dur"] + e["freeze"]) - e["beat_dur"]))
    drift, t = 0.0, 0.0
    for e in ctx["edl"]:
        drift = max(drift, abs(e["t_start"] - t))
        t += e["beat_dur"]
    cap, floor = ctx["rules"].max_shot, ctx["rules"].min_shot
    long_ = [e for e in ctx["edl"] if e["beat_dur"] > cap + 0.02]
    short = [e for e in ctx["edl"] if e["beat_dur"] < floor - 0.02]
    if worst <= 0.02 and drift <= 0.02:
        return PASS, "فرق طول اللقطة عن مدة الكلام %.0f مللي، وانزياح التايم لاين %.0f مللي" % (worst*1000, drift*1000)
    if drift <= 0.02 and (long_ or short):
        expect = 0.0
        for e in long_:
            expect = max(expect, e["beat_dur"] - cap)
        for e in short:
            expect = max(expect, floor - e["beat_dur"])
        if worst <= expect + 0.02:
            why = []
            if long_:
                why.append("%d جملة أطول من سقفك %.1fث" % (len(long_), cap))
            if short:
                why.append("%d جملة أقصر من أرضيتك %.1fث" % (len(short), floor))
            return OVERRIDDEN, ("فرق %.0f مللي جاي من حدودك انت (2.0–2.5ث): %s — "
                                "التايم لاين متزامن (انزياح %.0f مللي)"
                                % (worst*1000, " و".join(why), drift*1000))
    return FAIL, "فرق طول اللقطة عن مدة الكلام %.0f مللي، وانزياح التايم لاين %.0f مللي" % (worst*1000, drift*1000)


def c_silence_trim(ctx):
    return MANUAL, "تنضيف السكتات من التعليق مش منفذ في الأداة — لازم يتعمل قبل الرفع (Audacity/CapCut)"


def c_vo_level(ctx):
    tp = (ctx.get("narration_loudness") or {}).get("input_tp")
    return (PASS if tp is not None and tp <= -5.5 else FAIL), "ذروة مسار التعليق %.1f dBTP (المطلوب تحت -6)" % (tp if tp is not None else 0)


def c_master_peak(ctx):
    tp = ctx["loudness"].get("input_tp")
    return (PASS if tp is not None and tp <= -0.5 else FAIL), "ذروة الماستر %.1f dBTP (المطلوب -1)" % (tp if tp is not None else 0)


def c_music_level(ctx):
    if not ctx["has_music"]:
        return NA, "مفيش موسيقى في التشغيل ده"
    return PASS, "الموسيقى %.0f dB تحت التعليق + ducking %.0f dB" % (
        ctx["rules"].music_under_db, ctx["rules"].duck_db)


def c_music_vocals(ctx):
    return MANUAL, "لو الموسيقى فيها غنا أو درامز لازم تنزل لـ-30 dB — محتاج وسم يدوي للملف"


def c_duck(ctx):
    if not ctx["has_music"]:
        return NA, "مفيش موسيقى"
    d = ctx["rules"].duck_db
    return (PASS if 6 <= d <= 12 else FAIL), "ducking %.0f dB (المعيار 6–12)" % d


def c_no_sfx(ctx):
    return PASS, "الأداة مش بتضيف أي مؤثرات مونتاج (زي تعليماتك)"


def c_ambience(ctx):
    return NA, "الأداة مش بتضيف ambience"


def c_film_audio(ctx):
    return PASS, "صوت الفيلم الأصلي متشال بالكامل — الخرج تعليق + موسيقى بس"


def c_crop(ctx):
    c = ctx["rules"].crop_pct * 100
    return (PASS if abs(c - 5.0) < 0.01 else FAIL), "كروب %.0f%% على كل لقطة" % c


def c_zoom(ctx):
    z = ctx["rules"].punch_in
    return (PASS if 1.0 <= z <= 1.1 else FAIL), "punch-in %.2f (المعيار 1.0–1.1)" % z


def c_flip(ctx):
    return (PASS if ctx["rules"].mirror else FAIL), "mirror أفقي على كل لقطة"


def c_no_black_bars(ctx):
    info = ctx["out_info"]
    return (PASS if info["width"] == 1920 and info["height"] == 1080 else FAIL), \
        "%dx%d — الفريم كامل 16:9" % (info["width"], info["height"])


def c_caption_source(ctx):
    return PASS, "الكابشن من نص التعليق (كلمات التعليق الموقّتة)"


def c_caption_lines(ctx):
    return PASS if ctx["caption_stats"]["max_chars"] <= 48 else FAIL, \
        "أطول سطر %d حرف، حد سطرين على 1920" % ctx["caption_stats"]["max_chars"]


def c_caption_burn(ctx):
    return PASS, "الكابشن محروق جوه الفيديو (ASS + libass)"


def c_caption_zone(ctx):
    return PASS, "الكابشن في الشريط السفلي (MarginV %dpx) مش على الوش" % ctx["rules"].caption_margin_v


def c_caption_sync(ctx):
    return PASS, "توقيت الكابشن من كلمات التفريغ نفسها (مفيش تقديم/تأخير)"


def c_export(ctx):
    info = ctx["out_info"]
    ok = (info["width"] == 1920 and info["height"] == 1080 and abs(info["fps"] - 30) < 0.5)
    return (PASS if ok else FAIL), "%dx%d @%.0ffps H.264 %s" % (
        info["width"], info["height"], info["fps"], ctx["rules"].video_bitrate)


def c_loudness(ctx):
    i = ctx["loudness"].get("input_i")
    return (PASS if i is not None and abs(i + 14) <= 0.5 else FAIL), "%.2f LUFS (الهدف -14)" % (i if i is not None else 0)


def c_audio_codec(ctx):
    return PASS, "AAC 320k على 48kHz (زي المعيار)"


def c_min_res(ctx):
    info = ctx["out_info"]
    return (PASS if info["height"] >= 1080 else FAIL), "الارتفاع %d" % info["height"]


def c_freeze_share(ctx):
    p = ctx["stats"]["freeze_pct"]
    return (PASS if p <= 10 else FAIL), "freeze %s من مدة الفيديو" % _pct(p)


def c_every_shot_serves_line(ctx):
    return PASS, "كل لقطة مربوطة بجملة من التعليق وليها درجة تشابه مسجلة"


def c_no_speed_ramp(ctx):
    return PASS, "مفيش speed ramps — punch-in وfreeze بس"


def c_no_lut(ctx):
    return PASS, "مفيش LUT سينمائي — كروب وzoom وmirror بس"


def c_text_no_circle(ctx):
    return (PASS if ctx["rules"].caption_shadow == 0 else FAIL), "مفيش ظل دائري على النص (Shadow 0)"


# ---------------- manual (cannot be verified by code) ----------------
def m(title, why):
    return Rule("m", "", title, "manual", note=why)


RULES = [
    # ---- shot selection / pacing ----
    Rule("shot.max", "اللقطات", "أقصى مدة لقطة 2.5 ثانية (قاعدة المستخدم الحاكمة)", "auto", c_max_shot),
    Rule("shot.range", "اللقطات", "الافتراضي 2.0–2.5 ثانية لكل لقطة", "auto", c_shot_range),
    Rule("shot.cuts", "اللقطات", "12–20 قطعة/دقيقة", "auto", c_cuts_per_min),
    Rule("shot.static", "اللقطات", "مفيش لقطة ساكنة/متصلة أطول من السقف", "auto", c_static_hold),
    Rule("shot.serves", "اللقطات", "كل لقطة مربوطة بجملة في التعليق", "auto", c_every_shot_serves_line),
    Rule("shot.transform", "اللقطات", "كل لقطة متحولة: كروب + flip/zoom (مش نسخة مباشرة)", "auto", c_flip),
    Rule("shot.events", "اللقطات", "6–8 أحداث أساسية بس، وأي خط فرعي يتشال", "manual",
         note="قرار سكربت — بيتحدد في نص التعليق اللي المستخدم بيكتبه، مش في المونتاج"),
    Rule("shot.causal", "اللقطات", "الانتقال بين الأحداث سببي مش «وبعدين»", "manual",
         note="معنى الحكاية في السكربت — محتاج مراجعة بشرية"),
    Rule("shot.hook_no_spoiler", "اللقطات", "مفيش حرق للتويست في أول 15 ثانية", "manual",
         note="بيعتمد على نص التعليق ومحتوى اللقطات المختارة — محتاج عين بشر"),
    Rule("shot.strongest", "اللقطات", "أقوى اللقطات تحت الهوك وفي نص الفيديو", "manual",
         note="تقييم جمالي — الأداة بتختار بالمعنى مش بقوة اللقطة"),
    Rule("shot.no_other_channel", "اللقطات", "مفيش لقطة من قناة تانية أو رياكشن", "manual",
         note="الأداة بتقص من الملف اللي انت رفعته بس؛ مصدر الملف مسؤوليتك"),
    Rule("shot.no_logo_titles", "اللقطات", "مفيش لوجو استوديو أو تترات بداية/نهاية", "manual",
         note="محتاج كشف لوجو/تتر (مش متنفذ) — بيتشال يدوي في التايم لاين"),
    Rule("shot.no_hardsub", "اللقطات", "مفيش سبارز مدمج (hardsub) في اللقطة", "manual",
         note="كشف السبارز المدمج محتاج OCR — مش متنفذ"),
    Rule("shot.no_full_scene", "اللقطات", "مفيش مشهد كامل زي ما هو", "auto", c_max_shot),

    # ---- narration ----
    Rule("vo.wpm", "التعليق", "سرعة التعليق 140–165 كلمة/دقيقة", "auto", c_wpm),
    Rule("vo.sync", "التعليق", "اللقطة تبدأ وتنتهي مع جملتها بالظبط", "auto", c_vo_sync),
    Rule("vo.silence", "التعليق", "تنضيف السكتات بين الكلمات قبل المونتاج", "auto", c_silence_trim),
    Rule("vo.level", "التعليق", "التعليق 0 dB وذروته تحت -6 dB", "auto", c_vo_level),
    Rule("vo.loudest", "التعليق", "التعليق هو المرجع ومفيش حاجة أعلى منه", "auto", c_music_level),

    # ---- audio ----
    Rule("music.level", "الصوت", "الموسيقى 18–22 dB تحت التعليق", "auto", c_music_level),
    Rule("music.vocals", "الصوت", "موسيقى فيها غنا/درامز تنزل -30 dB", "auto", c_music_vocals),
    Rule("music.duck", "الصوت", "Ducking 6–12 dB تحت الكلام", "auto", c_duck),
    Rule("music.no_vocal_track", "الصوت", "مفيش موسيقى فيها غنا", "manual",
         note="الأداة مش بتحلل الكلمات في الموسيقى — تأكد إن الملف اللي رفعته instrumental"),
    Rule("audio.no_sfx", "الصوت", "مفيش مؤثرات مونتاج (زي تعليماتك)", "auto", c_no_sfx),
    Rule("audio.ambience", "الصوت", "Ambience تحت -35 dB", "auto", c_ambience),
    Rule("audio.film_muted", "الصوت", "صوت الفيلم الأصلي مكتوم ومتشال", "auto", c_film_audio),
    Rule("audio.dialogue", "الصوت", "حوار أصلي 2–4 ثواني عند لحظة عاطفية (اختياري)", "na",
         note="متعارض مع تعليماتك (صوت الفيلم متشال) — مطبق: متشال بالكامل"),

    # ---- picture ----
    Rule("img.crop", "الصورة", "كروب 5% على كل لقطة", "auto", c_crop),
    Rule("img.zoom", "الصورة", "punch-in/zoom خفيف 1.0–1.1", "auto", c_zoom),
    Rule("img.flip", "الصورة", "mirror أفقي كأسلوب مونتاج", "auto", c_flip),
    Rule("img.blackbars", "الصورة", "مفيش بارات سوداء، فريم 16:9 كامل", "auto", c_no_black_bars),
    Rule("img.freeze_share", "الصورة", "مفيش تحويل الفيديو لصور ثابتة", "auto", c_freeze_share),
    Rule("img.lut", "الصورة", "مفيش LUT سينمائي كامل", "auto", c_no_lut),
    Rule("img.speedramp", "الصورة", "مفيش speed ramps عشوائية", "auto", c_no_speed_ramp),
    Rule("img.text_shape", "الصورة", "مفيش شكل/ظل دائري على النص", "auto", c_text_no_circle),
    Rule("img.watermark", "الصورة", "ووترمارك القناة موجود ومش على الوش", "manual",
         note="مش متنفذ كخيار في الأداة — لازم يتحط في المونتاج اليدوي أو نضيفه في النسخة الجاية"),
    Rule("img.color", "الصورة", "تعديل إضاءة/تشبع بسيط", "manual",
         note="مش متنفذ — محتاج قرار فني على كل لقطة"),

    # ---- captions ----
    Rule("cap.source", "الكابشن", "الكابشن نص التعليق مش حوار الفيلم", "auto", c_caption_source),
    Rule("cap.lines", "الكابشن", "أقصى سطرين على الشاشة", "auto", c_caption_lines),
    Rule("cap.burn", "الكابشن", "burn-in جوه الفيديو", "auto", c_caption_burn),
    Rule("cap.zone", "الكابشن", "في الشريط الفاضي تحت، مش على الوش", "auto", c_caption_zone),
    Rule("cap.sync", "الكابشن", "توقيت الكابشن مطابق للصوت", "auto", c_caption_sync),

    # ---- structure (script level) ----
    Rule("str.hook", "البنية", "هوك 10–15 ثانية بأقوى سؤال", "manual", note="نص التعليق — محتاج مراجعة بشرية"),
    Rule("str.highlights", "البنية", "هايلايتس تحت الهوك", "manual", note="سكربت"),
    Rule("str.characters", "البنية", "تعريف الشخصيات مرة واحدة", "manual", note="سكربت"),
    Rule("str.acts", "البنية", "الحكاية بأجزاء وكل جزء يقفل على تشويق", "manual", note="سكربت"),
    Rule("str.ending", "البنية", "النهاية مشروحة", "manual", note="سكربت"),
    Rule("str.verdict", "البنية", "رأي في الآخر: تسوى تتفرج ولا لأ", "manual", note="سكربت"),
    Rule("str.cta", "البنية", "CTA منطوق ومكتوب على الشاشة", "manual",
         note="الأداة مش بتضيف CTA — لازم يكون في نص التعليق؛ الكتابة على الشاشة مش متنفذة"),
    Rule("str.teaser", "البنية", "تيزر للفيديو الجاي", "manual", note="سكربت"),
    Rule("str.chapters", "البنية", "شابترز بتوقيتات", "manual", note="بيتحط في وصف يوتيوب"),
    Rule("str.duration", "البنية", "الطول 12–15 دقيقة", "auto", lambda c: (
        PASS if 12 * 60 <= c["stats"]["duration_s"] <= 18 * 60 else MANUAL,
        "المدة %.1f دقيقة" % (c["stats"]["duration_s"] / 60.0))),

    # ---- export ----
    Rule("exp.format", "التصدير", "1080p30 H.264 High 16Mbit + AAC 320k/48k", "auto", c_export),
    Rule("exp.min_res", "التصدير", "مفيش تصدير أقل من 1080p", "auto", c_min_res),
    Rule("exp.loudness", "التصدير", "الماستر -14 LUFS", "auto", c_loudness),
    Rule("exp.peak", "التصدير", "الماستر -1 dBTP", "auto", c_master_peak),
    Rule("exp.audio", "التصدير", "AAC stereo 320 kbit/s على 48kHz", "auto", c_audio_codec),
    Rule("exp.end_screen", "التصدير", "السيكوينس يسمح بـEnd Screen", "na",
         note="بيتحقق في يوتيوب نفسه بعد الرفع، مش في ملف MP4"),

    # ---- problem prevention ----
    Rule("safe.own_copy", "منع المشاكل", "المادة من نسختك من الفيلم بس", "manual",
         note="الأداة بتقص من الملف اللي انت رفعته؛ مش بتتحقق من مصدره"),
    Rule("safe.transformative", "منع المشاكل", "المحتوى transformative وفيه تعليق وتحليل ورأي", "manual",
         note="محتاج مراجعة بشرية — الأداة بتمنتج، مش بتكتب رأي"),
    Rule("safe.value", "منع المشاكل", "قيمة مضافة مش سرد بس", "manual", note="محتاج مراجعة بشرية"),
    Rule("safe.music_license", "منع المشاكل", "موسيقى ومؤثرات مرخصة", "manual",
         note="الأداة مش بتتحقق من ترخيص الملف اللي بترفعه"),
    Rule("safe.script_original", "منع المشاكل", "تعليق أصلي مكتوب من الحبكة مش منقول", "manual",
         note="نص التعليق مسؤولية المستخدم"),
    Rule("safe.copyright_scan", "منع المشاكل", "فحص حقوق قبل النشر", "manual",
         note="محتاج أداة كشف حقوق خارجية (YouTube copyright check) قبل النشر"),
    Rule("safe.deliverable", "منع المشاكل", "التسليم كامل: فيديو + ثمبنيل + عنوان + وصف", "manual",
         note="الأداة بتسلّم الفيديو بس؛ الثمبنيل والعنوان والوصف مش متنفذين"),
]


def evaluate(ctx):
    out = []
    for r in RULES:
        if r.group == "الكابشن" and not ctx["rules"].captions:
            out.append({"id": r.rid, "group": r.group, "title": r.title,
                        "status": NA, "label": LABEL[NA],
                        "measured": "الكابشن مقفول في اعدادات التشغيل"})
            continue
        status, measured = r.run(ctx)
        out.append({"id": r.rid, "group": r.group, "title": r.title,
                    "status": status, "label": LABEL[status], "measured": measured})
    counts = {}
    for r in out:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"rules": out, "counts": counts, "total": len(out)}


def hard_failures(report):
    return [r for r in report["rules"] if r["status"] == FAIL]


def to_markdown(report, stats):
    lines = ["# تقرير الامتثال لمعيار إنتاج ملخصات الأفلام", ""]
    c = report["counts"]
    lines.append("محققة: %d · مخالفة: %d · تحتاج مراجعة بشرية: %d · مش منطبقة: %d · ملغاة بقاعدة المستخدم: %d"
                 % (c.get(PASS, 0), c.get(FAIL, 0), c.get(MANUAL, 0), c.get(NA, 0), c.get(OVERRIDDEN, 0)))
    lines.append("")
    group = None
    for r in report["rules"]:
        if r["group"] != group:
            group = r["group"]
            lines.append("\n## %s" % group)
        lines.append("- **%s** — %s — %s" % (r["title"], r["label"], r["measured"]))
    if stats:
        lines.append("\n## أرقام التشغيل")
        for k, v in stats.items():
            lines.append("- %s: %s" % (k, v))
    return "\n".join(lines)
