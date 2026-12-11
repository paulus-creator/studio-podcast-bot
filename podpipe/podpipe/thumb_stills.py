"""Stage `thumb_stills`: candidate 4K stills of the guest + quick text-on-still YouTube thumbnail drafts (stills
are also the face references for the generated 6-direction thumbnails, see the post-production skill).
episode.yaml `thumb_stills:`
  subject: guest                     # whose close-up camera (camplan.cam_subjects)
  session: conversation
  topics: [{key: goldrichtig, at: P188 | [mix_a, mix_b], headline: [["DU BIST", white], ["GOLDRICHTIG", accent]]}, ...]
  pick: [key | {still: key, headline: [...], side: left}]   # optional manual choice (else best 6 by score, own headline)
  font: optional (default fonts.display from show.yaml = bundled Anton); accent: optional (default brand.accent); pop: {contrast: 1.1, color: 1.08, brightness: 0.96}
Per topic window the guest camera is sampled at 5 fps (read-only), every frame scored with YuNet face landmarks:
sharpness (Laplacian variance of the face), low motion, eyes open (eye-patch contrast vs window median; blinks rejected),
expression (mouth contrast + mouth width), frontal pose. Best frame per topic -> 4K PNG still (ungraded, straight from the
camera file). Thumbnails: 1920x1080 PNG + 1280x720 JPG, square face crop on one side with a soft fade, Anton headline
white/accent with underline, only a mild pop (contrast/colour/brightness as configured)."""
from __future__ import annotations
import json, os, re, subprocess, unicodedata
import numpy as np
from .common import Config, run_stage, log, load_result, load_font, font_path, hex_rgb, SHOW_DEFAULTS, atomic_download, ffprobe

YUNET_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
from .offsets import off_at

FPS_S = 5
SW, SH = 960, 540


def _frames(path, t0, dur, w=SW, h=SH, fps=FPS_S):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}", "-i", path, "-map", "0:v:0", "-vf", f"fps={fps},scale={w}:{h}",
                        "-pix_fmt", "bgr24", "-f", "rawvideo", "-"], capture_output=True)
    a = np.frombuffer(r.stdout, np.uint8)
    n = len(a) // (w * h * 3)
    return a[: n * w * h * 3].reshape(n, h, w, 3)


def _yunet(cfg):
    import cv2
    p = os.path.join(cfg.cache_dir, "yunet.onnx")
    try:      # on demand (no dependency on the captions stage); .tmp + rename, so a broken download is never reused
        atomic_download(YUNET_URL, p, timeout=120, min_bytes=100_000)
    except Exception as e:
        raise SystemExit(f"could not download the YuNet face model ({e}); check the internet connection and run again")
    return cv2.FaceDetectorYN.create(p, "", (SW, SH), 0.7)


def _feat(img, prev, det):
    import cv2
    det.setInputSize((img.shape[1], img.shape[0]))
    _, f = det.detect(img)
    if f is None or not len(f):
        return None
    f = f[np.argmax(f[:, 2] * f[:, 3])]
    x, y, w, h = [int(v) for v in f[:4]]
    lm = f[4:14].reshape(5, 2)                 # r-eye, l-eye, nose, r-mouth, l-mouth
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    x0, y0, x1, y1 = max(0, x), max(0, y), min(g.shape[1], x + w), min(g.shape[0], y + h)
    face = g[y0:y1, x0:x1]
    if face.size < 400:
        return None
    sharp = float(cv2.Laplacian(face, cv2.CV_32F).var())
    mot = float(np.abs(face - prev[y0:y1, x0:x1]).mean()) if prev is not None else 0.0
    ed = float(np.hypot(*(lm[1] - lm[0])))
    r = max(3, int(0.22 * ed))
    def patch(c):
        cx, cy = int(c[0]), int(c[1]); return g[max(0, cy - r // 2):cy + r // 2 + 1, max(0, cx - r):cx + r + 1]
    eye = float(np.mean([patch(lm[0]).std(), patch(lm[1]).std()])) / (face.std() + 1e-6)
    mc = (lm[3] + lm[4]) / 2; mw = float(np.hypot(*(lm[4] - lm[3]))) / (ed + 1e-6)
    mp = g[int(mc[1] - 0.25 * ed):int(mc[1] + 0.35 * ed), int(lm[3][0]):int(lm[4][0]) + 1]
    mouth = float(mp.std() / (face.std() + 1e-6)) if mp.size else 0.0
    frontal = -abs(float(lm[2][0] - (lm[0][0] + lm[1][0]) / 2)) / (ed + 1e-6)
    return {"box": [x, y, w, h], "conf": float(f[14]), "sharp": sharp, "motion": mot, "eye": eye, "mouth": mouth, "mw": mw, "frontal": frontal, "ed": ed}


def _z(v):
    v = np.asarray(v, float); s = v.std()
    return (v - v.mean()) / (s + 1e-9)


def _slug(s):
    s = s.replace("Ä", "AE").replace("Ö", "OE").replace("Ü", "UE").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]+", "_", s.upper()).strip("_")


def compose(still, box4k, lines, out_png, out_jpg, font, accent, pop, side="right", fs=420, W=1920, H=1080):
    from PIL import Image, ImageDraw, ImageFont, ImageEnhance
    im = Image.open(still).convert("RGB")
    x, y, w, h = box4k
    k = im.height / 2160.0                         # crop limits scale with the source resolution (4K, 1080p, ...)
    S = int(min(np.clip(h * 2.5, 900 * k, 1500 * k), im.height, im.width)); cx = x + w / 2
    cy = y + h * 0.62
    x0 = int(np.clip(cx - S / 2, 0, im.width - S)); y0 = int(np.clip(cy - S * 0.5, 0, im.height - S))
    ph = im.crop((x0, y0, x0 + S, y0 + S)).resize((H, H), Image.LANCZOS)
    ph = ImageEnhance.Contrast(ph).enhance(pop.get("contrast", 1.1))
    ph = ImageEnhance.Color(ph).enhance(pop.get("color", 1.08))
    ph = ImageEnhance.Brightness(ph).enhance(pop.get("brightness", 0.96))
    bg = Image.new("RGB", (W, H), (6, 6, 8))
    a = np.ones((H, H), np.float32); fade = 320; gr = np.linspace(0, 1, fade)
    if side == "right":
        a[:, :fade] = gr[None, :]; px = W - H + 60
    else:
        a[:, -fade:] = gr[::-1][None, :]; px = -60
    bg.paste(ph, (px, 0), Image.fromarray((a * 255).astype("uint8")))
    d = ImageDraw.Draw(bg); tw = 960; tx = 50 if side == "right" else W - tw - 50
    WHITE = (255, 255, 255); cols = {"white": WHITE, "accent": tuple(accent)}
    L = [(t, cols.get(c, WHITE)) for t, c in lines]
    fonts = []
    for t, c in L:
        s = fs
        while True:
            f = ImageFont.truetype(font, s)
            if d.textlength(t, font=f) <= tw:
                break
            s -= 4
        fonts.append(f)
    # equalise: white lines never larger than needed vs accent line (accent line can be the biggest)
    hs = [f.getbbox(t)[3] - f.getbbox(t)[1] for f, (t, c) in zip(fonts, L)]
    gap = 34; total = sum(hs) + gap * (len(L) - 1); yy = (H - total) // 2
    for f, (t, c), hh in zip(fonts, L, hs):
        bb = f.getbbox(t)
        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0)); ImageDraw.Draw(sh).text((tx + 6, yy - bb[1] + 6), t, font=f, fill=(0, 0, 0, 170))
        bg.paste(sh, (0, 0), sh); d = ImageDraw.Draw(bg)
        d.text((tx, yy - bb[1]), t, font=f, fill=c)
        if c == tuple(accent) and len(L) > 1:
            d.rectangle([tx, yy + hh + 8, tx + int(d.textlength(t, font=f)), yy + hh + 16], fill=c)
        yy += hh + gap
    bg.save(out_png)
    bg.resize((1280, 720), Image.LANCZOS).save(out_jpg, quality=92, optimize=True, subsampling=0)
    return out_png


def sheet(files, out, labels=None, cw=960, ch=540, cols=2):
    from PIL import Image, ImageDraw, ImageFont
    rows = (len(files) + cols - 1) // cols
    S = Image.new("RGB", (cw * cols + 10 * (cols + 1), (ch + 30) * rows + 30), (30, 30, 30)); dd = ImageDraw.Draw(S)
    try:
        fnt = load_font(SHOW_DEFAULTS["fonts"]["sans"], 26, 500)
    except Exception:
        fnt = ImageFont.load_default()
    for i, f in enumerate(files):
        im = Image.open(f).convert("RGB").resize((cw, ch), Image.LANCZOS)
        x = 10 + (i % cols) * (cw + 10); y = 10 + (i // cols) * (ch + 30)
        S.paste(im, (x, y))
        lab = labels[i] if labels else f"#{i + 1:02d}"
        dd.rectangle([x, y, x + 12 + int(dd.textlength(lab, font=fnt)), y + 36], fill=(255, 220, 0)); dd.text((x + 6, y + 4), lab, font=fnt, fill=(0, 0, 0))
    S.save(out, quality=90)


def _run(cfg: Config, tp: dict):
    fps = cfg.fps
    sess = tp.get("session", "conversation")
    cp = load_result(cfg, "camplan"); subj = tp.get("subject", "guest")
    camk = next((k for k, v in cp["cam_subjects"].items() if v == subj), None)
    if camk is None:
        raise SystemExit(f"thumb_stills.subject {subj!r}: no camera shows that person (camplan cam_subjects {cp['cam_subjects']}); "
                         "set thumb_stills.subject to one of those values")
    video = cfg.p(cfg.sessions[sess]["videos"][camk])
    src_w = int(next(s for s in ffprobe(video)["streams"] if s["codec_type"] == "video")["width"])
    rows = load_result(cfg, "offsets")["sessions"][sess]["tables"][f"cam_{camk}"]
    P = {p["id"]: p for p in json.load(open(cfg.outp(tp.get("paragraph_index", "paragraph_index_conversation.json")), encoding="utf8"))}
    det = _yunet(cfg)
    allf = []
    for ti, t in enumerate(tp["topics"]):
        if isinstance(t["at"], str):
            p = P[int(t["at"][1:])]; a, b = p["start"], min(p["end"], p["start"] + float(tp.get("max_window_s", 45)))
        else:
            a, b = map(float, t["at"])
        o = off_at(rows, a)
        fr = _frames(video, a + o, b - a)
        import cv2
        prev = None
        for i, img in enumerate(fr):
            g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
            ft = _feat(img, prev, det); prev = g
            if ft and ft["conf"] > 0.8:
                ft.update(topic=ti, mix=a + i / FPS_S, src_t=a + o + i / FPS_S)
                allf.append(ft)
        log(f"[thumb_stills] {t['key']}: {len(fr)} frames sampled")
    if not allf:
        raise SystemExit("no faces found")
    zs = {k: _z([f[k] for f in allf]) for k in ("sharp", "motion", "mouth", "mw", "frontal")}
    for i, f in enumerate(allf):
        f["score"] = float(zs["sharp"][i] - 0.7 * zs["motion"][i] + 0.6 * zs["mouth"][i] + 0.4 * zs["mw"][i] + 0.5 * zs["frontal"][i])
    out_dir = cfg.p(tp.get("stills_dir", "THUMBNAIL/FROM PROJECT")); os.makedirs(out_dir, exist_ok=True)
    num = os.path.basename(cfg.root).split(" ")[0]; gname = _slug(cfg.name(subj)).title().replace("_", "")
    cands = []
    for ti, t in enumerate(tp["topics"]):
        F = [f for f in allf if f["topic"] == ti]
        if not F:
            continue
        med = float(np.median([f["eye"] for f in F]))
        ok = [f for f in F if f["eye"] >= 0.85 * med and f["motion"] <= np.percentile([g["motion"] for g in F], 70)] or F
        best = max(ok, key=lambda f: f["score"])
        # exact 4K frame (the source frame nearest to the sampled time)
        sf = int(round(best["src_t"] * fps)); st = sf / fps
        png = os.path.join(out_dir, f"{num}_STILL_{ti + 1:02d}_{gname}_{t['key']}_src{sf}.png")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{st:.4f}", "-i", video, "-map", "0:v:0", "-frames:v", "1", png], check=True)
        k4 = src_w / SW
        cands.append({"key": t["key"], "topic": ti, "still": png, "src_frame": sf, "src_t": round(st, 3), "mix_s": round(best["mix"], 2),
                      "score": round(best["score"], 2), "box4k": [int(v * k4) for v in best["box"]], "eye_rel": round(best["eye"] / med, 2),
                      "headline": t["headline"], "side": t.get("side", "right")})
    pick = tp.get("pick") or [c["key"] for c in sorted(cands, key=lambda c: -c["score"])[:int(tp.get("n", 6))]]
    sel = []
    for k in pick:     # "key" (still + its own headline) or {still: key, headline: [...], side: ...}
        kk = k if isinstance(k, str) else k["still"]
        c = dict(next(c for c in cands if c["key"] == kk))
        if isinstance(k, dict):
            c.update({x: k[x] for x in ("headline", "side") if x in k})
        sel.append(c)
    yt = cfg.p(tp.get("out_dir", "THUMBNAIL/YOUTUBE")); hi = os.path.join(yt, "HIRES_1920x1080_PNG")
    os.makedirs(hi, exist_ok=True)
    font = cfg.p(tp["font"]) if tp.get("font") else font_path(cfg, "display")
    accent = tp.get("accent") or list(hex_rgb(cfg.get("brand", "accent", default="#E0457B"))); pop = tp.get("pop", {"contrast": 1.1, "color": 1.08, "brightness": 0.96})
    thumbs = []
    for i, c in enumerate(sel, 1):
        name = f"{num}_YT_THUMB_{i:02d}_" + _slug(" ".join(t for t, _ in c["headline"]))
        compose(c["still"], c["box4k"], c["headline"], os.path.join(hi, name + ".png"), os.path.join(yt, name + ".jpg"), font, accent, pop, c["side"],
                int(tp.get("font_size", 420)))
        thumbs.append({"name": name, "key": c["key"], "src_frame": c["src_frame"], "png": os.path.join(hi, name + ".png"), "jpg": os.path.join(yt, name + ".jpg"),
                       "headline": " / ".join(t for t, _ in c["headline"]), "still": c["still"]})
    cs = os.path.join(yt, f"{num}_thumbnail_contact_sheet.jpg")
    sheet([t["png"] for t in thumbs], cs)
    css = os.path.join(out_dir, f"{num}_STILLS_candidates_sheet.jpg")
    sheet([c["still"] for c in cands], css, [f"{c['topic'] + 1:02d} {c['key']} s{c['score']:+.1f}" for c in cands], 640, 360, 4)
    res = {"video": video, "candidates": cands, "thumbs": thumbs, "contact_sheet": cs, "stills_sheet": css}
    L = [f"# thumb_stills: {len(cands)} candidate 4K stills (ungraded) from {os.path.basename(video)} -> {out_dir}",
         *[f"- {c['topic'] + 1:02d} {c['key']}: src frame {c['src_frame']} (mix {c['mix_s']} s), score {c['score']:+.2f}, eyes {c['eye_rel']}" for c in cands],
         f"- thumbnails ({len(thumbs)}): " + "; ".join(t["headline"] for t in thumbs), f"- contact sheet {cs}", "FLAGS: none"]
    return res, L


def run(cfg: Config, force=False):
    tp = cfg.get("thumb_stills", default=None)
    if not tp:
        raise SystemExit("episode.yaml needs a `thumb_stills:` section")
    run_stage(cfg, "thumb_stills", lambda: _run(cfg, tp), tp, [cfg.outp("camplan.json"), cfg.outp("offsets.json")], force)
