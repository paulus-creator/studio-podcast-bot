"""Stage `intro`: trailer (cold open) + logo + lower third + music for the episode head, from the trailer stage's picks.
- Pieces = the chosen trailer variant (episode.yaml intro.variant) minus `intro.drop` (e.g. a mis-spoken name sentence).
- Edges per piece from the voice energy (10 ms frames) around the ASR words: head = speech onset - head_air_s (but never
  before the previous speech + min_gap_s), tail = speech offset + tail_s (never into the next speech).
- Frame-exact sync: the piece's video source frame is chosen first, the audio start is derived from that frame through
  the offset table, so picture and sound of each piece start at the same MixPre instant (no rounding drift).
- Video of a piece = the camera that shows the speaker (cameras.subjects mapping; use it when YoloBox labels are swapped).
- Trailer audio is rendered from the stems (mix + per-person tracks, selected audio version) with equal-power crossfades
  of `xfade_f` frames centred on every cut, fade-in at the start, fade-out at the end -> one WAV per track.
- Music: plateau end of the track lands exactly on the logo cut (bar-aligned repeat/removal + start trim), flat gain.
- Lower third: 4K RGBA PNG + 5 s ProRes 4444 with alpha fades (show fonts: serif line 1 + light sans line 2).
- Logo: intro.logo.src (episode) or intro.logo_src (show.yaml, relative to Default Project Assets). Its real length is
  probed (no fixed 63 frames); a still image becomes a 2.5 s clip. No logo -> a branded 2.5 s title card (show name,
  bundled OFL display font, brand.accent) is generated; `intro.logo.mode: omit` cuts straight into the body (no gap).
- Music: intro.music.bpm optional (estimated from the track when missing); a track shorter than the trailer simply
  starts later (plateau end still on the logo cut) instead of failing.
Writes intro.json (timeline layout in frames) used by `captions` and `build_timeline` (timeline.intro: true)."""
from __future__ import annotations
import json, os, re, shutil, subprocess
import numpy as np
import soundfile as sf
from .common import (Config, run_stage, log, load_result, tc, load_font, font_path, frames_to_samples, ffprobe, hex_rgb,
                     fps_rational)
from .offsets import off_at
from .build_timeline import stem_map

SR = 48000


def _env_db(x, hop):
    n = len(x) // hop
    return 10 * np.log10((x[: n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1) + 1e-12)


def _read(path, t0, t1):
    x, sr = sf.read(path, start=int(round(t0 * SR)), stop=int(round(t1 * SR)), dtype="float32", always_2d=True)
    return x.mean(1)


def refine_edges(mix_path, stem_a, stem_b, first_s, last_e, ip, prev_word_e=None, next_word_s=None, air=None):
    """Times in stem seconds. ASR word times are only a hint (they often swallow the pause into a word), the voice energy
    decides: the piece starts after the pause that follows the previous word's sound, and ends where the pause before the
    next word's sound begins. Returns head, tail, onset, offset, prev_end, next_on (stem s) + method flags."""
    pre, post = 1.5, 1.5
    x = _read(mix_path, stem_a - pre, stem_b + post)
    hop = int(0.01 * SR)
    e = _env_db(x, hop)
    t = lambda i: stem_a - pre + i * 0.01
    idx = lambda s_: max(0, min(len(e) - 1, int(round((s_ - (stem_a - pre)) / 0.01))))
    core = e[idx(stem_a):idx(stem_b)]
    thr = float(np.percentile(core, 95)) - float(ip.get("edge_db", 26))
    q = e < thr
    tol = float(ip.get("asr_tol_s", 1.0))
    how = []
    on = None
    if prev_word_e is not None and first_s - prev_word_e < 1.0:
        i = idx(prev_word_e)
        while i < len(e) - 1 and not q[i]:          # leave the previous word's sound
            i += 1
        j = i
        while j < len(e) - 1 and q[j]:              # cross the pause
            j += 1
        if j - i >= 3 and t(j) <= first_s + tol:
            on = j; how.append("on:after-prev-word")
    if on is None:
        for i in range(min(len(e) - 3, idx(first_s + 0.10)), max(2, idx(first_s - 0.45)), -1):
            if q[i - 3:i].all():
                on = i; break
        on = on if on is not None else idx(first_s - 0.05)
        how.append("on:asr")
    # a short blip (< blip_s: breath, click, lip noise) followed by a pause is not the first word: skip it
    blip = float(ip.get("blip_s", 0.15))
    for _ in range(3):
        k = on
        while k < len(e) - 1 and not q[k]:
            k += 1
        r = k
        while r < len(e) - 1 and q[r]:
            r += 1
        if (k - on) * 0.01 < blip and (r - k) >= 15 and t(r) <= first_s + tol:
            how.append(f"skip-blip:{(k - on) * 10}ms")
            on = r
        else:
            break
    pe = next((i for i in range(on - 2, max(0, on - 100), -1) if not q[i]), None)
    prev_end = t(pe + 1) if pe is not None else t(on) - 1.0
    off = None
    if next_word_s is not None and next_word_s - last_e < 1.0:
        i = idx(next_word_s)
        while i > 0 and not q[i]:                   # back out of the next word's sound
            i -= 1
        j = i
        while j > 0 and q[j]:                       # cross the pause backwards
            j -= 1
        if i - j >= 5 and t(j + 1) >= last_e - tol:
            off = j + 1; how.append("off:before-next-word")
    if off is None:
        for i in range(max(0, idx(last_e - 0.10)), min(len(e) - 5, idx(last_e + 0.45))):
            if q[i:i + 5].all():
                off = i; break
        off = off if off is not None else idx(last_e + 0.05)
        how.append("off:asr")
    nn = next((i for i in range(off + 1, min(len(e), off + 100)) if not q[i]), None)
    next_on = t(nn) if nn is not None else t(off) + 1.0
    onset, offset = t(on), t(off)
    ha, ta = air if air else (float(ip.get("head_air_s", 0.18)), float(ip.get("tail_s", 0.20)))
    gap = float(ip.get("min_gap_s", 0.06))
    head = max(onset - ha, prev_end + gap)
    tail = max(min(offset + ta, next_on - gap), offset + 0.04)
    # sanity: a pause >= 0.25 s right after the head means a stray word was caught at the start
    k0, k1 = idx(onset), idx(min(offset, onset + 0.8))
    run = 0; stray = False
    for i in range(k0, k1):
        run = run + 1 if q[i] else 0
        if run >= 25:
            stray = True; break
    return dict(head=head, tail=tail, onset=onset, offset=offset, prev_end=prev_end, next_on=next_on, thr_db=thr, how=how, stray_head=stray)


def cam_for(cfg, role):
    subj = cfg.get("cameras", "subjects", default={}) or {}
    for k, v in subj.items():
        if v.get("shows") == role:
            return k
    return role


def _words_in(segs, a, b, who=None):
    out = []
    for s in segs:
        if s["end"] < a - 1 or s["start"] > b + 1:
            continue
        if who and s.get("spk") and s["spk"] != who:
            continue
        for w in s.get("words", []):
            if a - 0.05 <= w["s"] and w["e"] <= b + 0.08:
                out.append({"w": w["w"].strip(), "s": w["s"], "e": w["e"], "p": w.get("p", 1.0)})
    out.sort(key=lambda w: w["s"])
    dd = []
    for w in out:
        if not dd or abs(w["s"] - dd[-1]["s"]) > 1e-3:
            dd.append(w)
    return dd


def estimate_bpm(m: np.ndarray, sr: int, lo=60, hi=180) -> float | None:
    """Tempo from the autocorrelation of an onset envelope (good enough for bar-aligned loop seams)."""
    hop = int(sr * 0.01)
    n = len(m) // hop
    if n < 400:
        return None
    e = np.sqrt((m[: n * hop].reshape(n, hop) ** 2).mean(1))
    flux = np.maximum(0, np.diff(np.log(e + 1e-6)))
    flux = flux - flux.mean()
    ac = np.correlate(flux, flux, "full")[len(flux) - 1:]
    lags = np.arange(len(ac))
    ok = (lags >= 6000 / hi) & (lags <= 6000 / lo)
    if not ok.any() or ac[ok].max() <= 0:
        return None
    lag = lags[ok][int(np.argmax(ac[ok]))]
    return round(6000.0 / lag, 1)


def music_cut(src, out, need_E_s, ip_m):
    """Place the track's plateau end E at need_E_s (seconds from the music clip start). Returns info.
    Missing bpm -> estimated; a track too short to extend -> start_delay_s > 0 (music enters later), never a crash."""
    x, sr = sf.read(src, dtype="float64", always_2d=True)
    m = x.mean(1)
    win = int(0.25 * sr)
    env = np.sqrt(np.convolve(m ** 2, np.ones(win) / win, "same"))
    db = 20 * np.log10(env + 1e-9)
    ref = np.percentile(db[: int(0.8 * len(db))], 90)
    drop = float(ip_m.get("plateau_drop_db", 9))
    tail_zone = int(0.5 * len(db))
    below = np.where(db[tail_zone:] < ref - drop)[0]
    E = (below[0] + tail_zone) / sr if len(below) else len(m) / sr
    notes = []
    bpm = ip_m.get("bpm")
    try:
        bpm = float(bpm) if bpm not in (None, "") else None
    except (TypeError, ValueError):
        bpm = None
    if not bpm or bpm <= 0:
        bpm = estimate_bpm(m, sr)
        notes.append(f"bpm not set -> estimated {bpm} BPM" if bpm else "bpm not set and not detectable -> no bar-aligned seam")
    bar = 4 * 60 / bpm if bpm else None
    delta = E - need_E_s                       # >0: track too long before E -> trim start; <0: need more music
    y, seam, delay = x, None, 0.0
    lo_s = float(ip_m.get("seam_from_s", 6.0))
    if bar and (delta < 0 or delta > float(ip_m.get("max_start_trim_s", 4.0))):
        mult = int(ip_m.get("bar_multiple", 2))
        nb = int(np.ceil(-delta / (bar * mult))) * mult if delta < 0 else -int(np.floor((delta - 0.5) / (bar * mult))) * mult
        if abs(nb) * bar > E - lo_s - 4.0 or nb == 0:      # not enough material before E for that seam
            bar = None
            notes.append("track too short for a bar-aligned seam")
    if bar and (delta < 0 or delta > float(ip_m.get("max_start_trim_s", 4.0))):
        mult = int(ip_m.get("bar_multiple", 2))
        nb = int(np.ceil(-delta / (bar * mult))) * mult if delta < 0 else -int(np.floor((delta - 0.5) / (bar * mult))) * mult
        L = abs(nb) * bar
        best = None
        W = int(0.25 * sr)
        lo, hi = lo_s, E - L - 4.0
        for a in np.arange(lo, hi, 0.005):
            A, B = int(a * sr), int((a + L) * sr)
            def nc(u, v):
                u = u - u.mean(); v = v - v.mean(); return float(np.dot(u, v) / (np.linalg.norm(u) * np.linalg.norm(v) + 1e-12))
            s = nc(m[A - W:A], m[B - W:B]) + nc(m[A:A + W], m[B:B + W])
            if best is None or s > best[0]:
                best = (s, a)
        a = best[1]; A, B = int(a * sr), int((a + L) * sr); n = int(0.12 * sr)
        tt = np.linspace(0, np.pi / 2, n)[:, None]
        if nb > 0:   # repeat: play to B, jump back to A (adds L)
            y = np.vstack([x[:B], x[B:B + n] * np.cos(tt) + x[A:A + n] * np.sin(tt), x[A + n:]])
            E2 = E + (B - A) / sr
        else:        # remove: play to A, jump to B (removes L)
            y = np.vstack([x[:A], x[A:A + n] * np.cos(tt) + x[B:B + n] * np.sin(tt), x[B + n:]])
            E2 = E - (B - A) / sr
        seam = {"at_s": round(float(a), 3), "bars": nb, "score": round(float(best[0]), 3)}
        delta = E2 - need_E_s
    if delta < 0:              # still short: enter later so the plateau end stays on the logo cut
        delay = -delta
        notes.append(f"music shorter than the trailer: enters {delay:.2f} s after the trailer start")
    trim = max(0.0, delta)
    y = y[int(round(trim * sr)):]
    f = int(float(ip_m.get("fade_in_s", 0.15)) * sr)
    y[:f] *= (np.linspace(0, 1, f) ** 2)[:, None]
    sf.write(out, y, sr, subtype="PCM_24")
    return {"src": src, "out": out, "sr": sr, "bpm": bpm, "plateau_end_src_s": round(E, 3), "seam": seam,
            "start_trim_s": round(trim, 3), "start_delay_s": round(delay, 3), "notes": notes, "len_s": round(len(y) / sr, 3), "plateau_end_in_clip_s": round(need_E_s, 3),
            "peak_dbfs": round(20 * np.log10(np.abs(y).max() + 1e-12), 2)}


def _probe_frames(path, fps) -> int:
    j = ffprobe(path)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), None)
    dur = float(j["format"].get("duration") or (v or {}).get("duration") or 0)
    if v and v.get("nb_frames") and str(v["nb_frames"]).isdigit() and int(v["nb_frames"]) > 1:
        return int(v["nb_frames"])
    return int(round(dur * float(fps)))


def title_card(out_mov, text, accent, font, fps, size=(3840, 2160), seconds=2.5, still=None):
    """Branded logo replacement: show name centred (display font), accent line, 0.3 s fades; or a still image as clip."""
    from PIL import Image, ImageDraw
    W, H = size
    png = os.path.splitext(out_mov)[0] + ".png"
    if still:
        img = Image.open(still).convert("RGB")
        img.thumbnail((W, H)); bg = Image.new("RGB", (W, H), (8, 8, 10)); bg.paste(img, ((W - img.width) // 2, (H - img.height) // 2))
    else:
        bg = Image.new("RGB", (W, H), (8, 8, 10)); d = ImageDraw.Draw(bg)
        font = font or os.path.join(os.path.dirname(__file__), "capkit", "fonts", "Anton-Regular.ttf")
        t = str(text or "").upper().strip() or "PODCAST"
        s = int(H * 0.16)
        while s > 20:
            f = load_font(font, s)
            if d.textlength(t, font=f) <= W * 0.8:
                break
            s -= 4
        bb = d.textbbox((0, 0), t, font=f)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        x, y = (W - tw) // 2 - bb[0], (H - th) // 2 - bb[1] - int(H * 0.02)
        d.text((x, y), t, font=f, fill=(255, 255, 255))
        ly = y + bb[3] + int(H * 0.035)
        d.rectangle([(W - tw) // 2, ly, (W + tw) // 2, ly + max(4, int(H * 0.008))], fill=tuple(accent))
    os.makedirs(os.path.dirname(out_mov), exist_ok=True)
    bg.save(png)
    n = int(round(seconds * float(fps)))
    fr = fps_rational(fps)
    d_ = n / float(fps)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-framerate", fr, "-i", png, "-frames:v", str(n),
                    "-vf", f"format=yuv422p10le,fade=t=in:st=0:d=0.3,fade=t=out:st={max(0.0, d_ - 0.3):.3f}:d=0.3",
                    "-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0", "-timecode", "00:00:00:00", out_mov],
                   check=True)
    return out_mov, n


def lower_third(out_png, out_mov, l1, l2, frames, lt, fps=25, serif=None, sans=None, size=(3840, 2160)):
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    W, H = 3840, 2160
    f1 = load_font(lt.get("serif") or serif, 92)
    f2 = load_font(lt.get("sans") or sans, 52, int(lt.get("sans_weight", 300)))
    x0, base_y = 230, 1790
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    scrim = Image.new("L", (W, H), 0); d = ImageDraw.Draw(scrim)
    sx1, sy0, sy1 = 1700, 1580, 2160
    for x in range(0, sx1):
        d.line([(x, sy0), (x, sy1)], fill=int(120 * (1 - x / sx1) ** 1.6))
    scrim = scrim.filter(ImageFilter.GaussianBlur(120))
    dark = Image.new("RGBA", (W, H), (0, 0, 0, 255)); dark.putalpha(scrim)
    img = Image.alpha_composite(img, dark)
    txt = Image.new("RGBA", (W, H), (0, 0, 0, 0)); td = ImageDraw.Draw(txt)
    y1, y2 = base_y - 92, base_y + 24
    td.text((x0, y1), l1, font=f1, fill=(255, 255, 255, 255))
    td.text((x0 + 4, y2), l2, font=f2, fill=(255, 255, 255, 215))
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0)); sd = ImageDraw.Draw(sh)
    sd.text((x0 + 3, y1 + 4), l1, font=f1, fill=(0, 0, 0, 150)); sd.text((x0 + 7, y2 + 4), l2, font=f2, fill=(0, 0, 0, 150))
    sh = sh.filter(ImageFilter.GaussianBlur(8))
    img = Image.alpha_composite(Image.alpha_composite(img, sh), txt)
    if tuple(size) != (W, H):
        img = img.resize(tuple(size), Image.LANCZOS)
    img.save(out_png)
    dur = frames / float(fps)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-framerate", fps_rational(fps), "-i", out_png, "-frames:v", str(frames),
                    "-vf", f"format=rgba,fade=t=in:st=0:d=0.4:alpha=1,fade=t=out:st={dur - 0.4:.2f}:d=0.4:alpha=1",
                    "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", "-vendor", "apl0", "-timecode", "00:00:00:00", out_mov], check=True)


def _run(cfg: Config, ip: dict):
    fps = cfg.fps
    tr = load_result(cfg, "trailer")
    offs = load_result(cfg, "offsets")["sessions"]
    picks = {p["id"]: p for p in tr["picks"]}
    picks.update({h["id"]: dict(h, who="host", session="intro") for h in tr["host_pieces"] if h["id"] not in picks})
    variant = ip["variant"]
    order = [x for x in cfg.get("trailer", "variants", variant) if x not in (ip.get("drop") or [])]
    av = ip.get("audio_version", "v1")
    AF = {k: cfg.p(v) for k, v in ip["audio_files"][av].items()}
    TS = {s: json.load(open(cfg.outp(f"transcript_{s}.json"), encoding="utf8"))["segments"] for s in ("conversation", "intro")
          if os.path.exists(cfg.outp(f"transcript_{s}.json"))}
    missing = [pid for pid in order if pid not in picks]
    if missing:
        raise SystemExit(f"intro variant {variant}: unknown piece id(s) {missing} (see trailer_candidates.md / trailer.picks)")
    no_sess = sorted({picks[pid].get("session", "conversation") for pid in order} - set(TS))
    if no_sess:
        raise SystemExit(f"intro variant {variant} uses session(s) {no_sess} without a transcript (no host-intro take?): "
                         "build the variant from conversation bites only")
    # resolve the variant into spans; consecutive spans of the same take whose gap is short are merged (no cut needed)
    spans = []
    for pid in order:
        pk = picks[pid]; sess = pk.get("session", "conversation"); who = pk.get("who", "guest")
        ws = _words_in(TS[sess], pk["a"], pk["b"], who if sess == "conversation" else None)
        if spans and spans[-1]["sess"] == sess and spans[-1]["who"] == who and 0 <= ws[0]["s"] - spans[-1]["ws"][-1]["e"] < float(ip.get("merge_gap_s", 0.30)):
            spans[-1]["ids"].append(pid); spans[-1]["ws"] += [w for w in ws if w["s"] > spans[-1]["ws"][-1]["s"]]
            spans[-1]["text"] += " " + pk.get("text", ""); spans[-1]["b"] = pk["b"]
            continue
        spans.append({"ids": [pid], "sess": sess, "who": who, "ws": ws, "a": pk["a"], "b": pk["b"], "text": pk.get("text", "")})
    pieces, F = [], 0
    joint = (float(ip.get("joint_head_air_s", 0.10)), float(ip.get("joint_tail_s", 0.12)))
    for k, sp in enumerate(spans):
        sess, who, ws = sp["sess"], sp["who"], sp["ws"]
        pid = "+".join(sp["ids"])
        allw = _words_in(TS[sess], sp["a"] - 3, sp["b"] + 3, None)
        prev_w = [w for w in allw if w["e"] <= ws[0]["s"] + 1e-3]
        next_w = [w for w in allw if w["s"] >= ws[-1]["e"] - 1e-3]
        sess_off = stem_map(cfg, sess, 0.0)       # stem = mix + sess_off
        # same take continues right before/after (pause trim inside one speaker's run) -> tighter air on that side
        prv = spans[k - 1] if k else None; nxt = spans[k + 1] if k + 1 < len(spans) else None
        same_prev = bool(prv and prv["sess"] == sess and prv["who"] == who and 0 <= sp["a"] - prv["b"] < 3.0)
        same_next = bool(nxt and nxt["sess"] == sess and nxt["who"] == who and 0 <= nxt["a"] - sp["b"] < 3.0)
        air = (joint[0] if same_prev else float(ip.get("head_air_s", 0.18)), joint[1] if same_next else float(ip.get("tail_s", 0.20)))
        ed = refine_edges(AF["mix"], stem_map(cfg, sess, sp["a"]), stem_map(cfg, sess, sp["b"]), stem_map(cfg, sess, ws[0]["s"]), stem_map(cfg, sess, ws[-1]["e"]), ip,
                          prev_word_e=stem_map(cfg, sess, prev_w[-1]["e"]) if prev_w else None,
                          next_word_s=stem_map(cfg, sess, next_w[0]["s"]) if next_w else None, air=air)
        head_mix, tail_mix = ed["head"] - sess_off, ed["tail"] - sess_off
        camk = cam_for(cfg, who)
        rows = offs[sess]["tables"][f"cam_{camk}"]
        o = off_at(rows, head_mix)
        src_f = int(round((head_mix + o) * fps))
        head_exact = src_f / fps - o                    # mix time of that video frame
        dur_f = int(round((tail_mix - head_exact) * fps))
        video = cfg.p(cfg.sessions[sess]["videos"][camk])
        pieces.append({"id": pid, "who": who, "session": sess, "cam": camk, "video": video, "src_in_f": src_f, "dur_f": dur_f,
                       "tl_in_f": F, "mix_in_s": round(head_exact, 4), "mix_out_s": round(head_exact + dur_f / fps, 4),
                       "stem_in_s": round(head_exact + sess_off, 4), "off_s": round(o, 4), "air": air,
                       "edges": {kk: (round(v - sess_off, 3) if isinstance(v, float) else v) for kk, v in ed.items() if kk != "thr_db"},
                       "text": sp["text"], "words": [dict(w, t=round(F / fps + (w["s"] - head_exact), 3), te=round(F / fps + (w["e"] - head_exact), 3)) for w in ws]})
        F += dur_f
    T = F
    stray = [p["id"] for p in pieces if p["edges"].get("stray_head")]
    # trailer audio: one WAV per track, crossfades centred on cuts
    xf = frames_to_samples(int(ip.get("xfade_f", 2)), SR, cfg.fps_frac)
    half = xf // 2
    total = frames_to_samples(T, SR, cfg.fps_frac)
    one_f = frames_to_samples(1, SR, cfg.fps_frac)
    outs_all = {}
    adir = cfg.p(ip.get("audio_out_dir", "PROJECT/_pipeline/audio"))
    for av_, AF_ in ip["audio_files"].items():
      outs = outs_all.setdefault(av_, {})
      for key, path in AF_.items():
          path = cfg.p(path)
          y = np.zeros(total + SR, np.float64)
          for k, p in enumerate(pieces):
              a0 = frames_to_samples(p["tl_in_f"], SR, cfg.fps_frac)
              n = frames_to_samples(p["tl_in_f"] + p["dur_f"], SR, cfg.fps_frac) - a0
              pre = half if k > 0 else 0; post = half if k < len(pieces) - 1 else 0
              seg = _read(path, p["stem_in_s"] - pre / SR, p["stem_in_s"] + (n + post) / SR).astype(np.float64)
              seg = seg[: pre + n + post]
              g = np.ones(len(seg))
              if pre:
                  g[:2 * pre] = np.sin(np.linspace(0, np.pi / 2, 2 * pre))
              else:
                  g[:one_f] = np.linspace(0, 1, len(g[:one_f]))
              if post:
                  g[-2 * post:] *= np.cos(np.linspace(0, np.pi / 2, 2 * post))
              else:
                  L3 = min(len(g), 3 * one_f); g[-L3:] *= np.cos(np.linspace(0, np.pi / 2, L3))
              y[a0 - pre: a0 - pre + len(seg)] += seg * g
          y = y[:total]
          op = os.path.join(adir, f"{ip.get('prefix', 'TRAILER')}_{variant}_{key}_{av_}.wav")
          os.makedirs(adir, exist_ok=True)
          sf.write(op, y.astype(np.float32), SR, subtype="PCM_24")
          outs[key] = op
    # logo
    lg = ip.get("logo") or {}
    logo_dst = cfg.p(lg.get("dst", "INTRO/LOGO.mov"))
    logo_src = cfg.show_asset(lg.get("src") or ip.get("logo_src"))
    logo_flag, logo_kind = None, "file"
    mode = str(lg.get("mode") or ip.get("logo_mode") or "auto")
    is_still = bool(logo_src) and logo_src.lower().endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"))
    if mode == "omit":
        logo_dst, logo_f, logo_kind = None, 0, "omitted"
    elif logo_src and not is_still:
        if not os.path.exists(logo_dst):
            os.makedirs(os.path.dirname(logo_dst), exist_ok=True); shutil.copy2(logo_src, logo_dst)
        logo_f = int(lg["frames"]) if lg.get("frames") else _probe_frames(logo_dst, cfg.fps)
        if logo_f <= 0:
            raise SystemExit(f"logo file {logo_dst} has no readable length")
    else:
        logo_kind = "still" if is_still else "title_card"
        logo_dst = cfg.p(lg.get("title_card_dst", "INTRO/LOGO_TITLE_CARD.mov"))
        _, logo_f = title_card(logo_dst, cfg.get("show", "name", default=""), hex_rgb(cfg.get("brand", "accent", default="#E0457B")),
                               font_path(cfg, "display"), cfg.fps_frac, tuple(cfg.resolution), float(lg.get("seconds", 2.5)),
                               still=logo_src if is_still else None)
        if not is_still:
            logo_flag = f"no logo file (intro.logo_src in show.yaml): generated a {logo_f}-frame title card {os.path.basename(logo_dst)}"
    body_f = T + logo_f
    # music
    mu = ip["music"]
    start_f = int(mu.get("start_f", 5))
    mout = cfg.p(mu["out"])
    if not mu.get("file") or not os.path.exists(cfg.p(mu["file"])):
        raise SystemExit("intro.music.file missing: choose the intro music (MUSIC/…; free fallback: podpipe.sh music search)")
    os.makedirs(os.path.dirname(mout), exist_ok=True)
    minfo = music_cut(cfg.p(mu["file"]), mout, (T - start_f) / fps, mu)
    start_f += int(round(minfo.get("start_delay_s", 0.0) * fps))
    mlen_f = int(np.floor(minfo["len_s"] * fps))
    # lower third
    lt = ip["lower_third"]
    camp = load_result(cfg, "camplan")["edl"]
    tl0 = 0
    first_guest = None
    for e in camp:
        if e.get("subject") == "guest" and first_guest is None:
            first_guest = tl0
        tl0 += e["dur_f"]
    lt_at = body_f + (first_guest if lt.get("at", "body_first_guest") == "body_first_guest" else int(lt.get("at_body_f", 0)))
    lt_png, lt_mov = cfg.p(lt["png"]), cfg.p(lt["mov"])
    os.makedirs(os.path.dirname(lt_png), exist_ok=True)
    lower_third(lt_png, lt_mov, lt["line1"], lt.get("line2") or "", int(lt.get("frames", int(round(5 * fps)))), lt, cfg.fps_frac,
                font_path(cfg, "serif"), font_path(cfg, "sans"), tuple(cfg.resolution))
    res = {"variant": variant, "dropped": ip.get("drop") or [], "audio_version": av, "pieces": pieces, "trailer_f": T,
           "logo": {"file": logo_dst, "tl_in_f": T, "dur_f": logo_f, "kind": logo_kind}, "body_tl_in_f": body_f,
           "trailer_audio": outs_all[av], "trailer_audio_all": outs_all, "music": dict(minfo, tl_in_f=start_f, dur_f=mlen_f, gain_db=float(mu.get("gain_db", -21))),
           "lower_third": {"file": lt_mov, "png": lt_png, "tl_in_f": lt_at, "dur_f": int(lt.get("frames", 125)),
                           "transform": lt.get("transform", {}), "body_first_guest_f": first_guest}}
    L = [f"# intro: trailer {variant} ({len(pieces)} pieces, dropped {res['dropped'] or 'none'}), {T} f = {T / fps:.2f} s; logo ({logo_kind}) {T}-{T + logo_f}; body from {body_f}",
         f"- audio {av} (used) + " + ", ".join(v for v in outs_all if v != av) + " (swap): " + ", ".join(os.path.basename(v) for v in outs_all[av].values()),
         f"- music: {os.path.basename(minfo['src'])} plateau end {minfo['plateau_end_src_s']} s -> logo cut; seam {minfo['seam']}; start trim {minfo['start_trim_s']} s{'; ' + '; '.join(minfo['notes']) if minfo.get('notes') else ''}; clip {start_f}..{start_f + mlen_f} f at {mu.get('gain_db', -21)} dB",
         f"- lower third {os.path.basename(lt_mov)} at {lt_at} ({tc(lt_at / fps, True, fps)}), {lt.get('frames', 125)} f"]
    for p in pieces:
        L.append(f"- {p['id']:4s} {p['who']:5s} tl {tc(p['tl_in_f'] / fps, True, fps)} +{p['dur_f']:3d} f | mix {tc(p['mix_in_s'], True, fps)}-{tc(p['mix_out_s'], True, fps)} | {p['text'][:60]}")
    L.append("FLAGS: " + ("none" if not (stray or logo_flag) else ""))
    if logo_flag:
        L.append(f"  ! {logo_flag}")
    L += [f"  ! {x}: pause >= 0.25 s right after the head (stray word at the start?) - check" for x in stray]
    return res, L


def missing_inputs(cfg) -> str | None:
    """None when the intro can be built, else the next step in plain words."""
    ip = cfg.get("intro", default={}) or {}
    if not ip.get("variant"):
        return "choose the trailer variant: fill trailer.variants (ids from trailer_candidates.md) and set intro.variant"
    if ip["variant"] not in (cfg.get("trailer", "variants", default={}) or {}):
        return f"intro.variant {ip['variant']!r} is not defined under trailer.variants"
    af = (ip.get("audio_files") or {}).get(ip.get("audio_version", "v1")) or {}
    if not all(af.get(k) for k in ("mix", "guest", "host")):
        return "run Auphonic first, then set intro.audio_files.v1 {mix, guest, host} to the downloaded files"
    gone = [v for v in af.values() if not os.path.exists(cfg.p(v))]
    if gone:
        return f"Auphonic files not found: {gone}"
    if not (ip.get("music") or {}).get("file"):
        return "choose the intro music and set intro.music.file"
    return None


def run(cfg: Config, force=False):
    if not cfg.ep("intro"):
        raise SystemExit("episode.yaml needs an `intro:` section")
    why = missing_inputs(cfg)
    if why:
        raise SystemExit("intro not ready: " + why)
    ip = cfg.get("intro")
    ins = [cfg.outp("trailer.json"), cfg.outp("offsets.json"), cfg.outp("audio.json"), cfg.outp("camplan.json")] + [cfg.p(v) for v in ip["audio_files"][ip.get("audio_version", "v1")].values()]
    run_stage(cfg, "intro", lambda: _run(cfg, ip), ip, ins, force)
