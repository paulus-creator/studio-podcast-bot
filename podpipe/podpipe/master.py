"""Stage `master`: final deliverable from a finished Resolve timeline (no grading, no upload).
1. Resolve render (H.264 video, uncompressed PCM audio, audio as mixed = "unlimited") into a new timestamped _OUTPUT folder.
2. Loudness outside Resolve: flat gain to a target LUFS-I + 4x-oversampled true-peak limiter, AAC-LC; iterated until
   LUFS-I is within tol and true peak <= ceiling (measured on the decoded AAC).
3. Remux: video stream copied bit-exact (only bt709 VUI tags set if missing), new audio.
4. Verify: ffprobe specs, LUFS/LRA/dBTP, A/V sync vs the Resolve render at 3 points (audio cross-correlation + identical
   decoded video frames), duration = timeline length.
5. The Resolve render moves to <out>/_intermediate_resolve_render/ (never deleted).
6. QC frames (caption end, logo cut, lower third, body) + sheet.
Config `master:` in episode.yaml (all optional): timeline, kbps, profile, width, height, fps, target_lufs, tp_ceiling_db,
aac_kbps, lufs_tol, out_suffix, sync_points, body_frames, require_resolve_settings.
Defaults: H.264 High, 26 Mbps (YouTube/Spotify 4K sweet spot 25-28), resolution and frame rate of the episode
(probed by init: show.yaml video.*). A rejected render format/setting aborts (never a silent default render).
Disk preflight: ~2x the expected master size must be free before rendering."""
from __future__ import annotations
import glob, json, os, re, shutil, subprocess, sys, time
import numpy as np
from fractions import Fraction
from .common import (Config, run_stage, log, load_result, ffprobe, tc, write_json, load_font, SHOW_DEFAULTS, parse_fps,
                     require_free_space, check_mounted)
from .build_timeline import names

SR = 48000


def _sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(" ".join(cmd[:6]) + " ...\n" + r.stderr[-1500:])
    return r


def loudness(path, ss=None, to=None):
    cmd = ["ffmpeg", "-hide_banner", "-nostats"] + (["-ss", str(ss)] if ss is not None else []) + (["-to", str(to)] if to is not None else []) + \
          ["-i", path, "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-"]
    e = subprocess.run(cmd, capture_output=True, text=True).stderr
    e = e[e.rfind("Summary:"):]
    g = lambda k: float(re.search(k + r":\s+(-?[\d.]+|-inf)", e).group(1).replace("-inf", "-200"))
    return {"I": g("I"), "LRA": g("LRA"), "TP": g("Peak")}


def _pcm(path, ss, dur, sr=16000):
    b = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(sr),
                        "-f", "f32le", "-"], capture_output=True).stdout
    return np.frombuffer(b, np.float32).astype(np.float64)


def xcorr_lag(a, b, sr, maxlag_s=0.25):
    n = min(len(a), len(b)); a, b = a[:n] - a[:n].mean(), b[:n] - b[:n].mean()
    N = 1 << int(np.ceil(np.log2(2 * n)))
    c = np.fft.irfft(np.fft.rfft(a, N) * np.conj(np.fft.rfft(b, N)), N)
    m = int(maxlag_s * sr); c = np.concatenate([c[-m:], c[:m + 1]])
    k = int(np.argmax(c))
    # parabolic refinement
    if 0 < k < len(c) - 1:
        y0, y1, y2 = c[k - 1], c[k], c[k + 1]; d = 0.5 * (y0 - y2) / (y0 - 2 * y1 + y2 + 1e-30)
    else:
        d = 0.0
    corr = float(c[k] / (np.sqrt((a * a).sum() * (b * b).sum()) + 1e-30))
    return (k - m + d) / sr, corr


def frame_md5(path, t):
    r = _sh(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", path, "-map", "0:v:0", "-frames:v", "1", "-f", "md5", "-"])
    return r.stdout.strip()


def _expected_duration(cfg) -> float:
    """Seconds of the finished episode (Auphonic mix length, else the conversation MixPre file), fallback 2 h."""
    import soundfile as sf
    ip = cfg.get("intro", default={}) or {}
    af = (ip.get("audio_files") or {}).get(ip.get("audio_version", "v1")) or {}
    cands = [cfg.p(af["mix"])] if af.get("mix") else []
    s = (cfg.sessions or {}).get("conversation") or {}
    if s.get("mixpre"):
        cands.append(cfg.p(s["mixpre"]))
    for c in cands:
        try:
            return float(sf.info(c).duration) + 90
        except Exception:
            try:
                return float(ffprobe(c)["format"]["duration"]) + 90
            except Exception:
                pass
    return 7200.0


def _run(cfg: Config, mp: dict, force: bool):
    fps = cfg.fps
    project, tl_default, *_ = names(cfg)
    tl_name = mp.get("timeline", tl_default)
    prev = load_result(cfg, "master") or {}
    work = mp.get("work_dir") or cfg.outp("master"); os.makedirs(work, exist_ok=True)
    partial = os.path.join(work, "render_done.json")
    if not prev and os.path.exists(partial):
        prev = json.load(open(partial, encoding="utf8"))
    out_dir = prev.get("out_dir") if prev.get("timeline") == tl_name and os.path.isdir(prev.get("out_dir", "")) else None
    if not out_dir:
        out_dir = os.path.join(mp.get("out_root") or os.path.join(cfg.root, "_OUTPUT"), time.strftime("%Y-%m-%d %H.%Mh") + " " + mp.get("out_suffix", "MASTER"))
    os.makedirs(out_dir, exist_ok=True)
    inter = os.path.join(out_dir, mp.get("intermediate_dir", "_intermediate_resolve_render"))
    raw_name = f"{tl_name}_ResolveRender_audio-unlimited"
    raw = os.path.join(out_dir, raw_name + ".mov")
    raw_moved = os.path.join(inter, raw_name + ".mov")
    final = os.path.join(out_dir, mp.get("out_name", f"{tl_name}.mp4"))
    W, H = int(mp.get("width", cfg.resolution[0])), int(mp.get("height", cfg.resolution[1]))
    kb = int(mp.get("kbps", 26000))
    out_fps = parse_fps(mp.get("fps", cfg.fps_frac))
    check_mounted(out_dir)
    if not (prev.get("render") and os.path.exists(raw)):
        est_s = _expected_duration(cfg)
        need = est_s * ((kb + 48000 * 24 * 2 / 1000) * 1000 / 8) * 2 / 1e9 + 2
        require_free_space(out_dir, need, f"the master render (~{est_s / 60:.0f} min at {kb / 1000:.0f} Mbps)")
    # ---- 1. render (resume-safe)
    if os.path.exists(raw_moved) and not os.path.exists(raw):
        raw = raw_moved
    rr = prev.get("render") if os.path.exists(raw) else None
    if not rr:
        job = {"project": project, "timeline": tl_name, "target_dir": out_dir, "name": raw_name, "format": "mov", "codec": "H264", "poll_s": 30, "mark": mp.get("mark"),
               "settings": {"ExportVideo": True, "ExportAudio": True, "FormatWidth": W, "FormatHeight": H, "FrameRate": float(out_fps) if out_fps.denominator != 1 else int(out_fps),
                            "VideoQuality": kb, "EncodingProfile": mp.get("profile", "High"), "AudioCodec": "lpcm", "AudioBitDepth": 24,
                            "AudioSampleRate": SR}}
        jp, rp = os.path.join(work, "render_job.json"), os.path.join(work, "render_result.json")
        json.dump(job, open(jp, "w"), indent=1)
        py = (cfg.get("timeline", default={}) or {}).get("python") or sys.executable
        log(f"[master] Resolve render {tl_name} -> {raw}")
        pr = subprocess.run([py, os.path.join(os.path.dirname(__file__), "resolve_render.py"), jp, rp], capture_output=True, text=True, env=cfg.resolve_env())
        open(os.path.join(work, "render.log"), "w").write(pr.stdout + "\n" + pr.stderr)
        if pr.returncode != 0 or not os.path.exists(rp):
            raise SystemExit("render failed:\n" + (pr.stdout + pr.stderr)[-1500:])
        rr = json.load(open(rp))
        if not (rr.get("format_ok") and rr.get("settings_ok")) and mp.get("require_resolve_settings", True):
            raise SystemExit(f"Resolve rejected render format/settings (format_ok={rr.get('format_ok')}, settings_ok={rr.get('settings_ok')}); "
                             "nothing delivered. Check Resolve Studio version and master.* settings.")
        if rr["status"].get("JobStatus") != "Complete":
            raise SystemExit(f"render not complete: {rr['status']}")
        write_json(partial, {"render": rr, "out_dir": out_dir, "timeline": tl_name})
        if mp.get("mark"):
            rr["tl_frames"] = mp["mark"][1] - mp["mark"][0] + 1
    raw_probe = ffprobe(raw)
    # ---- 2. loudness
    target, ceil_db, tol = float(mp.get("target_lufs", cfg.get("audio", "target_lufs", default=-12.2))), float(mp.get("tp_ceiling_db", cfg.get("audio", "max_true_peak", default=-1.0))), float(mp.get("lufs_tol", 0.1))
    src = loudness(raw)
    log(f"[master] Resolve render audio: {src}")
    gain, lim = target - src["I"], ceil_db - 0.5
    if prev.get("loudness_tries") and prev.get("loudness_resolve_render") == src:    # same render: start from the converged values
        gain, lim = prev["loudness_tries"][-1]["gain_db"], prev["loudness_tries"][-1]["limit_db"]
    enc = mp.get("aac_encoder") or ("aac_at" if "aac_at" in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout else "aac")
    aopt = ["-c:a", "aac_at", "-aac_at_mode", "cbr"] if enc == "aac_at" else ["-c:a", "aac", "-profile:a", "aac_low"]
    wav, aac = os.path.join(work, "master_audio_limited.wav"), os.path.join(work, "master_audio.m4a")
    tries = []
    for it in range(6):
        af = f"volume={gain:.3f}dB,aresample={4 * SR},alimiter=limit={10 ** (lim / 20):.5f}:attack=1:release=50:level=0:asc=1:latency=1,aresample={SR}"
        _sh(["ffmpeg", "-v", "error", "-y", "-i", raw, "-map", "0:a:0", "-af", af, "-c:a", "pcm_s24le", wav])
        _sh(["ffmpeg", "-v", "error", "-y", "-i", wav] + aopt + ["-b:a", f"{int(mp.get('aac_kbps', 320))}k", "-ar", str(SR), "-ac", "2", aac])
        m = loudness(aac); tries.append({"gain_db": round(gain, 3), "limit_db": round(lim, 2), **m})
        log(f"[master] try {it + 1}: gain {gain:+.2f} dB, limiter {lim:.2f} dB -> {m}")
        ok_i, ok_tp = abs(m["I"] - target) <= tol, m["TP"] <= ceil_db
        if ok_i and ok_tp:
            break
        if not ok_tp:
            lim -= (m["TP"] - ceil_db) + 0.1
        if not ok_i:
            gain += target - m["I"]
    else:
        raise SystemExit(f"loudness did not converge: {tries}")
    # ---- 3. remux (video copied)
    vs = next(s for s in raw_probe["streams"] if s["codec_type"] == "video")
    bsf = []
    if vs.get("color_primaries") != "bt709" or vs.get("color_transfer") != "bt709" or vs.get("color_space") != "bt709":
        bsf = ["-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1"]
    tmp = final + ".part.mp4"
    _sh(["ffmpeg", "-v", "error", "-y", "-i", raw, "-i", aac, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy"] + bsf +
        ["-movflags", "+faststart", "-metadata", f"title={tl_name}", tmp])
    os.replace(tmp, final)
    # ---- 4. verify
    pf = ffprobe(final)
    v = next(s for s in pf["streams"] if s["codec_type"] == "video"); a = next(s for s in pf["streams"] if s["codec_type"] == "audio")
    dur, tl_f = float(pf["format"]["duration"]), int(rr.get("tl_frames") or 0)
    nb = int(v.get("nb_frames") or 0)
    spec = {"codec": v["codec_name"], "profile": v.get("profile"), "level": v.get("level"), "w": v["width"], "h": v["height"], "fps": v["r_frame_rate"],
            "pix_fmt": v.get("pix_fmt"), "color": [v.get("color_primaries"), v.get("color_transfer"), v.get("color_space")],
            "v_kbps": round(int(v.get("bit_rate", 0)) / 1000), "frames": nb, "tl_frames": tl_f, "duration_s": round(dur, 3),
            "a_codec": a["codec_name"], "a_profile": a.get("profile"), "a_sr": int(a["sample_rate"]), "a_ch": a["channels"],
            "a_kbps": round(int(a.get("bit_rate", 0)) / 1000), "size_gb": round(os.path.getsize(final) / 1e9, 2)}
    fin = loudness(final)
    sync = []
    pts = [float(x) for x in mp.get("sync_points", [0.1, 0.5, 0.9])]
    for frac in pts:
        t = round(dur * frac, 2); w = 20.0
        lag, corr = xcorr_lag(_pcm(final, t, w), _pcm(raw, t, w), 16000)
        same = frame_md5(final, t) == frame_md5(raw, t)
        sync.append({"t": t, "tc": tc(t, True, fps), "audio_lag_ms": round(lag * 1000, 2), "corr": round(corr, 4), "video_frame_identical": same})
    lags = [s["audio_lag_ms"] for s in sync]
    probs = []
    if abs(fin["I"] - target) > tol: probs.append(f"LUFS-I {fin['I']} != {target}")
    if fin["TP"] > ceil_db: probs.append(f"true peak {fin['TP']} > {ceil_db}")
    if max(abs(x) for x in lags) > 1.0 or max(lags) - min(lags) > 1.0: probs.append(f"audio lag/drift {lags} ms")
    if not all(s["video_frame_identical"] for s in sync): probs.append("video frames differ from Resolve render")
    try:
        fps_match = abs(float(Fraction(spec["fps"])) - float(out_fps)) < 0.01
    except (ValueError, ZeroDivisionError):
        fps_match = False
    if (spec["w"], spec["h"]) != (W, H) or not fps_match: probs.append(f"spec {spec} (expected {W}x{H} @ {float(out_fps):.3f})")
    if tl_f and nb and nb != tl_f: probs.append(f"frames {nb} != timeline {tl_f}")
    if tl_f and abs(dur - tl_f / fps) > 0.05: probs.append(f"duration {dur} != {tl_f / fps}")
    # ---- 5. move the unlimited render out of the way (only after verification)
    if not probs and raw != raw_moved:
        os.makedirs(inter, exist_ok=True); shutil.move(raw, raw_moved); raw = raw_moved
    # ---- 6. QC frames
    qdir = os.path.join(work, "qc"); os.makedirs(qdir, exist_ok=True)
    I = load_result(cfg, "intro") or {}; C = load_result(cfg, "captions") or {}
    marks = []
    lcf = (C.get("qc") or {}).get("last_caption_frame", C.get("last_caption_frame"))
    if lcf is not None:
        lc = int(lcf); marks += [(lc, "last caption frame"), (lc + 1, "caption gone")]
    if I.get("trailer_f"):
        marks += [(I["trailer_f"] - 1, "last trailer frame"), (I["trailer_f"], "logo cut"), (I["body_tl_in_f"], "body start")]
    lt = I.get("lower_third") or {}
    if lt.get("tl_in_f") is not None:
        marks.append((lt["tl_in_f"] + lt.get("dur_f", 125) // 2, "lower third"))
    b0 = I.get("body_tl_in_f", 0); nf = nb or int(dur * fps)
    for fr in mp.get("body_frames", [0.25, 0.5, 0.75]):
        marks.append((int(b0 + (nf - b0) * fr), f"body {int(fr * 100)}% (ungraded)"))
    frames = []
    for f, lab in marks:
        p = os.path.join(qdir, f"f{f:06d}.png")
        _sh(["ffmpeg", "-v", "error", "-y", "-ss", f"{f / fps + 0.001:.4f}", "-i", final, "-frames:v", "1", p])
        if os.path.exists(p):
            frames.append({"frame": f, "tc": tc(f / fps, True, fps), "label": lab, "jpg": p})
        else:
            probs.append(f"QC frame {f} not extracted")
    sheet = os.path.join(qdir, "master_qc_sheet.jpg")
    if frames:
        _sheet(frames, sheet)
    res = {"timeline": tl_name, "out_dir": out_dir, "master": final, "resolve_render": raw, "render": rr, "spec": spec,
           "loudness_resolve_render": src, "loudness_final": fin, "loudness_tries": tries, "sync": sync, "qc_frames": frames,
           "qc_sheet": sheet, "problems": probs, "aac_encoder": enc, "video_quality_setting_kbps": kb}
    L = [f"# master {tl_name}", f"- {final}",
         f"- {spec['codec']} {spec['profile']} L{spec['level']} {spec['w']}x{spec['h']} {spec['fps']} {spec['pix_fmt']} {'/'.join(map(str, spec['color']))}, "
         f"{spec['v_kbps']} kb/s (Resolve VideoQuality {kb} kb/s); {spec['a_codec']} {spec['a_profile']} {spec['a_sr']} Hz {spec['a_ch']} ch {spec['a_kbps']} kb/s ({enc}); {spec['size_gb']} GB",
         f"- duration {tc(dur, True, fps)} ({spec['frames']} f, timeline {tl_f} f)",
         f"- loudness Resolve render: {src['I']} LUFS-I, LRA {src['LRA']}, TP {src['TP']} dBTP -> final {fin['I']} LUFS-I, LRA {fin['LRA']} LU, TP {fin['TP']} dBTP "
         f"(gain {tries[-1]['gain_db']:+.2f} dB, limiter {tries[-1]['limit_db']} dB, {len(tries)} pass(es))",
         "- sync vs Resolve render: " + "; ".join(f"{s['tc']} audio {s['audio_lag_ms']:+.2f} ms (r {s['corr']}), video frame {'identical' if s['video_frame_identical'] else 'DIFFERENT'}" for s in sync),
         f"- Resolve render (unlimited audio): {raw}", f"- QC sheet: {sheet}",
         "FLAGS: " + ("; ".join(probs) if probs else "none")]
    return res, L


def _sheet(frames, out, tw=960, th=540, cols=3):
    from PIL import Image, ImageDraw, ImageFont
    rows = (len(frames) + cols - 1) // cols
    S = Image.new("RGB", (cols * tw, rows * (th + 36)), (16, 16, 16)); d = ImageDraw.Draw(S)
    try:
        fnt = load_font(SHOW_DEFAULTS["fonts"]["sans"], 22, 500)
    except Exception:
        fnt = ImageFont.load_default()
    for i, f in enumerate(frames):
        im = Image.open(f["jpg"]).convert("RGB").resize((tw, th), Image.LANCZOS)
        x, y = (i % cols) * tw, (i // cols) * (th + 36)
        S.paste(im, (x, y + 36)); d.text((x + 8, y + 6), f"{f['tc']}  f{f['frame']}  {f['label']}", fill=(235, 235, 235), font=fnt)
    S.save(out, quality=85)


def run(cfg: Config, force=False):
    mp = cfg.get("master", default={}) or {}
    tl = load_result(cfg, "build_timeline") or {}
    ins = [p for p in [tl.get("readback_file")] if p]
    run_stage(cfg, "master", lambda: _run(cfg, mp, force), mp, ins, force)
