"""Stage `captions`: KINETIK trailer captions as a 4K ProRes 4444 alpha clip for V3, trailer only.
Inputs: intro.json (pieces = shots, trailer audio), episode.yaml `captions:`.
1. Word timing: the trailer's own audio is re-transcribed per piece (faster-whisper, word timestamps) so the pop-ins
   follow what is actually heard after the cuts; the display spelling comes from the transcript text
   (ß -> ss when show.swiss_orthography is true).
2. Head zones: YuNet face detection on every 5th frame of each piece's camera source; per shot a robust box
   (p5/p95), widened for hair (`hair` per role), height to chin + 0.55 h. Text sits on the free side of the head.
3. Phrases: 1-4 words, never across a cut, weak words (articles, prepositions) moved to the next phrase, one emphasis
   group per phrase (longest content word; override via `captions.phrases`), long emphasis words hyphenated.
4. Render with capkit/render.py; its QC (head overlaps, last caption frame) is checked:
   0 head overlaps and the last caption frame >= 2 frames before the logo cut, else FLAG."""
from __future__ import annotations
import json, os, re, subprocess, sys, urllib.request
import numpy as np
from .common import Config, run_stage, log, load_result, to_ss, font_path, frames_to_samples, atomic_download, hex_str

YUNET_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
STOP = set("""ich du er sie es wir ihr uns mir dir mich dich sich der die das den dem des ein eine einen einem einer und oder aber auch
so sehr weil was wie wo da dann ist sind war hat haben kann können darf werden wird nicht kein keine in im an am auf für mit zu zum zur
von vom bei nach über unter immer mehr jetzt einfach wirklich ganz ja nein heute diese dieser dieses unsere unser ihre ihrer ihren
genug""".split())
WEAK = set("der die das den dem des ein eine einen einem einer in im an am auf für mit zu zum zur von vom bei nach über unter und oder ihr ihrer ihre unsere".split())
STOP |= set("""i you he she it we they me him her us them my your his its our their the a an and or but also so very because what
how where when then is are was were be been has have had can could may might will would shall should do does did not no in on at for
with to of from by about into over under always more now just really quite yes yeah today this that these those there here
like well okay oh enough""".split())
WEAK |= set("the a an in on at for with to of from by into and or but my your his her our their its this that".split())
JOINTS = ["beratung", "druck", "arbeit", "keit", "zeit", "massage", "nisse", "girl"]


def _norm(w):
    return "".join(ch for ch in w.lower() if ch.isalpha())


def hyph(word, overrides):
    core = word.strip(",.?!;:")
    if core in overrides:
        return word.replace(core, overrides[core])
    if len(core) <= 11:
        return word
    if "-" in core:
        return word.replace("-", "-|", 1)
    lw = core.lower()
    for j in JOINTS:
        k = lw.rfind(j)
        if k > 3 and len(core) - k >= 4:
            return word.replace(core, core[:k] + "|" + core[k:])
    m = len(core) // 2
    return word.replace(core, core[:m] + "|" + core[m:])


def asr_words(audio, pieces, fps, cp, cfg):
    import soundfile as sf
    from scipy.signal import resample_poly
    from faster_whisper import WhisperModel
    x, sr = sf.read(audio, dtype="float32")
    model = WhisperModel(cp.get("asr_model", cfg.get("transcribe", "model", default="large-v3-turbo")), device="auto",
                         compute_type=cp.get("asr_compute", "int8"))
    prompt = ", ".join(cfg.get("glossary", "names", default=[]) or [])
    out = {}
    for p in pieces:
        a = frames_to_samples(p["tl_in_f"], sr, fps); b = frames_to_samples(p["tl_in_f"] + p["dur_f"], sr, fps)
        y = x[a:b] if x.ndim == 1 else x[a:b].mean(1)
        if sr != 16000:
            g = np.gcd(16000, sr)
            y = resample_poly(y, 16000 // g, sr // g)
        y = y.astype("float32")
        pad = np.zeros(8000, "float32")
        segs, _ = model.transcribe(np.concatenate([pad, y, pad]), language=cfg.language, beam_size=5,
                                   word_timestamps=True, condition_on_previous_text=False, initial_prompt=prompt or None)
        t0 = p["tl_in_f"] / fps - 0.5
        ws = [{"w": w.word.strip(), "s": round(t0 + w.start, 3), "e": round(t0 + w.end, 3)} for s in segs for w in s.words]
        # display spelling from the piece text when the token count matches; else ASR words
        txt = re.sub(r"\s+-", "-", p["text"]).split()
        if len(txt) == len(ws):
            for w, d in zip(ws, txt):
                w["w"] = d
        for w in ws:
            if cfg.swiss:
                w["w"] = to_ss(w["w"])
            w["s"] = max(w["s"], p["tl_in_f"] / fps); w["e"] = min(w["e"], (p["tl_in_f"] + p["dur_f"]) / fps)
        out[p["id"]] = ws
    return out


def faces(pieces, model_path, every=5):
    import cv2
    det = cv2.FaceDetectorYN.create(model_path, "", (960, 540), 0.7, 0.3, 5000)
    res = {}
    for k, p in enumerate(pieces):
        cap = cv2.VideoCapture(p["video"])
        cap.set(cv2.CAP_PROP_POS_FRAMES, p["src_in_f"])
        boxes = []
        for i in range(p["dur_f"]):
            ok = cap.grab()
            if not ok:
                break
            if i % every:
                continue
            ok, fr = cap.retrieve()
            if not ok:
                continue
            sm = cv2.resize(fr, (960, 540))
            _, f = det.detect(sm)
            if f is not None and len(f):
                b = max(f, key=lambda r: r[2] * r[3])
                boxes.append([b[0] * 2, b[1] * 2, (b[0] + b[2]) * 2, (b[1] + b[3]) * 2])
        cap.release()
        B = np.array(boxes)
        res[k] = {"n": len(boxes), "box": [float(np.percentile(B[:, 0], 5)), float(np.percentile(B[:, 1], 5)),
                                           float(np.percentile(B[:, 2], 95)), float(np.percentile(B[:, 3], 95))] if len(B) else None}
    return res


def phrases(words_by_piece, pieces, cp, fps, out_end):
    maxw, maxc = int(cp.get("max_words", 4)), int(cp.get("max_chars", 24))
    hy = cp.get("hyphenate", {}) or {}
    over = cp.get("phrases", {}) or {}
    cuts = [p["tl_in_f"] / fps for p in pieces] + [(pieces[-1]["tl_in_f"] + pieces[-1]["dur_f"]) / fps]
    PH = []
    for sh, p in enumerate(pieces):
        ws = [w for w in words_by_piece[p["id"]] if _norm(w["w"]) not in ("äh", "ähm", "hm", "mhm", "uh", "um", "uhm", "erm", "er", "mm")]
        groups = []
        if p["id"] in over:      # manual: list of display strings with *emph*, consumed in word order
            pos = 0
            for disp in over[p["id"]]:     # consume ASR words until their letters cover the display letters
                need = len(_norm(disp.replace("*", "").replace("|", "").replace(" ", "")))
                got, g = 0, []
                while pos < len(ws) and got < need - 1:
                    g.append(ws[pos]); got += len(_norm(ws[pos]["w"])); pos += 1
                groups.append((g, disp))
            if pos < len(ws):
                log(f"captions: {p['id']}: {len(ws) - pos} ASR words not covered by the phrase override")
        else:
            cur = []
            for i, w in enumerate(ws):
                cur.append(w)
                txt = " ".join(x["w"] for x in cur)
                end_punct = w["w"][-1:] in ",.?!;:"
                nxt = ws[i + 1] if i + 1 < len(ws) else None
                if nxt is None or end_punct or len(cur) >= maxw or len(txt) + 1 + len(nxt["w"]) > maxc:
                    while nxt is not None and len(cur) > 1 and _norm(cur[-1]["w"]) in WEAK and not end_punct:
                        cur.pop()
                    groups.append((cur, None))
                    done = sum(len(g[0]) for g in groups)
                    cur = []
                    if done < i + 1:     # popped weak words start the next phrase
                        cur = ws[done:i + 1]
            if cur:
                groups.append((cur, None))
        for g, disp in groups:
            if not g:
                continue
            if disp is None:
                cand = [(len(_norm(w["w"])), j) for j, w in enumerate(g) if _norm(w["w"]) not in STOP and len(_norm(w["w"])) >= 5]
                em = max(cand)[1] if cand else None
                toks = []
                for j, w in enumerate(g):
                    t = hyph(w["w"], hy) if j == em else w["w"]
                    toks.append([t.replace("|", "") if j != em else t, j == em, w["s"]])
            else:
                toks, inemph = [], False
                starts, acc = [], 0
                for w in g:
                    starts.append((acc, w["s"])); acc += len(_norm(w["w"]))
                lp = 0
                for tok in disp.split(" "):
                    st, en = tok.startswith("*"), tok.endswith("*")
                    if st:
                        inemph = True
                    tt = max((t_ for a_, t_ in starts if a_ <= lp), default=g[0]["s"])
                    toks.append([tok.strip("*"), inemph, tt]); lp += len(_norm(tok.replace("|", "")))
                    if en:
                        inemph = False
            s = max(g[0]["s"] - 0.06, cuts[sh]); e = g[-1]["e"]
            PH.append({"i": len(PH), "s": round(s, 3), "e": round(e, 3), "sh": sh, "toks": toks})
    for k, p in enumerate(PH):
        nxt = PH[k + 1] if k + 1 < len(PH) else None
        shot_end = cuts[p["sh"] + 1]
        p["end"] = nxt["s"] if (nxt and nxt["sh"] == p["sh"]) else min(shot_end, out_end)
        if p["end"] - p["e"] > 1.2:
            p["end"] = p["e"] + 1.2
        p["end"] = round(min(p["end"], out_end), 3)
    if PH:
        PH[-1]["end"] = round(out_end, 3)
    return PH, cuts


def _run(cfg: Config, cp: dict):
    fps = cfg.fps
    R = load_result(cfg, "intro")
    pieces = R["pieces"]
    T = R["trailer_f"]
    logo = T / fps
    out_end = logo - int(cp.get("clear_before_logo_f", 2)) / fps
    W = asr_words(R["trailer_audio"]["mix"], pieces, fps, cp, cfg)
    mp = cfg.outp("cache/yunet.onnx")
    atomic_download(YUNET_URL, mp, timeout=120, min_bytes=100_000)
    FD = faces(pieces, mp)
    hair = cp.get("hair", {"guest": 0.55, "host": 0.45})
    sides = cp.get("side", {}) or {}
    spk, side, fb, hr = [], [], {}, []
    for k, p in enumerate(pieces):
        b = FD[k]["box"] or [760, 160, 1160, 560]
        fb[k] = b
        spk.append(p["who"]); hr.append(float(hair.get(p["who"], 0.5)))
        sd = sides.get(p["who"], "auto")
        if sd == "auto":
            sd = "right" if (1920 - b[2]) > b[0] else "left"
        side.append(sd)
    PH, cuts = phrases(W, pieces, cp, fps, out_end)
    spec = {"fps": fps, "fps_rational": cfg.fps_rational, "size": list(cfg.resolution), "cuts": cuts, "logo": logo, "out_end": out_end, "spk": spk, "side": side, "hair": hr,
            "faces": fb, "phrases": PH}
    spath = cfg.outp("captions_spec.json")
    json.dump(spec, open(spath, "w", encoding="utf8"), ensure_ascii=False, indent=1)
    acc = str(cp.get("color") or cfg.get("brand", "caption_color", default=None) or cfg.get("brand", "accent", default="#E0457B"))
    acc = hex_str(acc)
    out = cfg.p(cp.get("out", "INTRO/CAPTIONS_KINETIK_4K_alpha.mov")).replace("{T}", f"{T / fps:.2f}")
    qcp = cfg.outp("captions_qc.json")
    env = dict(os.environ, CAPSPEC=spath, CAPACCENT=acc, CAPSCALE=str(cp.get("scale") or max(1, round(cfg.resolution[1] / 1080))), CAPQC=qcp,
               CAPFONT_SERIF=font_path(cfg, "serif"), CAPFONT_SANS=font_path(cfg, "sans"),
               CAPFONT_DISPLAY=font_path(cfg, "display"))
    kit = os.path.join(os.path.dirname(__file__), "capkit")
    r = subprocess.run([sys.executable, os.path.join(kit, "render.py"), cp.get("concept", "A"), "alpha", "0", f"{T / fps:.3f}", out],
                       cwd=kit, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("caption render failed: " + r.stderr[-2000:])
    qc = json.load(open(qcp))
    gap_f = T - 1 - qc["last_caption_frame"]
    bad = []
    heads = [i for i in qc["issues"] if i[1] == "HEAD"]
    if heads:
        bad.append(f"{len(heads)} caption frames overlap a head (first {heads[0]})")
    if gap_f < int(cp.get("clear_before_logo_f", 2)):
        bad.append(f"captions end only {gap_f} f before the logo cut")
    res = {"file": out, "spec": spath, "qc": qc, "faces": FD, "side": side, "words": W, "clear_before_logo_f": gap_f, "problems": bad}
    L = [f"# captions: {cp.get('style', 'KINETIK')} {cp.get('color_name', '')} #{acc}, {len(PH)} phrases over {len(pieces)} shots, 4K ProRes 4444 alpha",
         f"- file {os.path.basename(out)} ({T} f)",
         f"- head overlaps {len(heads)}; other QC notes {len(qc['issues']) - len(heads)}; last caption frame {qc['last_caption_frame']} -> clear {gap_f} f before the logo cut"]
    for k, p in enumerate(pieces):
        L.append(f"- shot {k} {p['id']} {p['who']}: face {[int(v) for v in fb[k]]} ({FD[k]['n']} detections), text {side[k]}")
    L.append("- phrases: " + " / ".join(" ".join(("*" + t + "*") if e else t for t, e, _ in ph["toks"]) for ph in PH))
    L.append("FLAGS: " + ("none" if not bad else ""))
    L += [f"  ! {x}" for x in bad]
    return res, L


def run(cfg: Config, force=False):
    cp = cfg.get("captions", default={})
    if cp is False or (isinstance(cp, dict) and cp.get("enabled") is False):
        raise SystemExit("captions disabled in episode.yaml (captions.enabled: false)")
    cp = cp or {}
    run_stage(cfg, "captions", lambda: _run(cfg, cp), cp, [cfg.outp("intro.json")], force)
