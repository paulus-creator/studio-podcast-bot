"""Stage `build_timeline`: EDL (camplan.json) -> DaVinci Resolve project/timeline via the Resolve scripting API
(podpipe/resolve_worker.py, run as a subprocess so it can use any python that Resolve's fusionscript supports).
V1 = camera clips placed directly per EDL (video only; no nested timelines; NO colour grading, only clip-colour labels by
who is on screen), audio A1/A2 (per-person Auphonic tracks, disabled as backup) + A3 MASTER (Auphonic mix, enabled),
body starts at timeline 0. Then verification (item count/frames/source in vs EDL, no gaps/overlaps, track layout) and a
small QC set: 1080p previews of 30 s around checkpoints built with ffmpeg *from the read-back timeline*, plus a
A/V sync measurement (camera's own audio vs timeline master, GCC-PHAT) before and after the sync steps.
Config: episode.yaml `timeline:` (see examples/001_episode.yaml). Existing timeline of the same name is never replaced:
bump `timeline.version` for a new one."""
from __future__ import annotations
import json, math, os, re, subprocess, sys, time, unicodedata
import numpy as np
from .common import Config, run_stage, log, tc, load_result, fps_label

DEFAULT_BINS = ["01_VIDEO/YOLOBOX", "02_AUDIO", "04_TIMELINES", "INTRO", "SEQUENZEN", "MUSIC"]


def _slug(name):
    n = unicodedata.normalize("NFC", name).upper().replace("Ä", "AE").replace("Ö", "OE").replace("Ü", "UE").replace("ß", "SS")
    n = unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode()      # René -> RENE, Çelik -> CELIK
    return re.sub(r"[^A-Z0-9]+", "_", n).strip("_")


def names(cfg):
    t = cfg.get("timeline", default={}) or {}
    base = os.path.basename(cfg.root.rstrip("/"))
    project = t.get("project") or base
    ts = next(iter(cfg.sessions.values())).get("yolobox_timestamp", "")
    date = str(t.get("date") or cfg.sessions["conversation"].get("yolobox_timestamp", "")[:8] or time.strftime("%Y%m%d"))
    ver = int(t.get("version", 1))
    num = base.split(" ")[0]
    slug = t.get("slug") or _slug(base)
    return project, f"{date}-{slug}-{t.get('label', 'Edit')}-VA{ver:02d}", date, slug, ver


def stem_map(cfg, session, mix_s):
    """MixPre time of a session -> stem (episode audio) time via audio.json parts."""
    parts = load_result(cfg, "audio")["parts"]
    p = next(x for x in parts if x["kind"] == "src" and x["session"] == session)
    return p["ep_from"] + (mix_s - p["from"])


def make_plan(cfg):
    T = cfg.get("timeline", default={}) or {}
    fps = cfg.fps
    cp = load_result(cfg, "camplan")
    edl, t_in = cp["edl"], cp["body_in_mix_s"]
    project, tl_name, date, slug, ver = names(cfg)
    total = sum(e["dur_f"] for e in edl)
    media, seen = [], set()
    for e in edl:
        pth = cfg.p(e["file"])
        if pth not in seen:
            seen.add(pth); media.append({"path": pth, "bin": T.get("video_bin", "01_VIDEO/YOLOBOX")})
    stem_in = stem_map(cfg, "conversation", t_in)
    src_f = int(round(stem_in * fps))
    asp = {a["role"]: a for a in (T.get("audio") or [])}
    ip = cfg.get("intro", default={}) or {}
    if not asp:      # default: the Auphonic files listed under intro.audio_files (v1)
        af = (ip.get("audio_files") or {}).get(T.get("audio_version") or ip.get("audio_version", "v1")) or {}
        asp = {r: {"role": r, "file": af[k]} for r, k in (("guest", "guest"), ("host", "host"), ("master", "mix")) if af.get(k)}
    I = load_result(cfg, "intro") if T.get("intro") else None
    if I:   # audio version of the episode follows the intro stage's choice (v1 / v2_deess)
        av = T.get("audio_version", I["audio_version"])
        files = ip["audio_files"][av]
        asp = {r: dict(asp.get(r, {}), file=files[k]) for r, k in (("guest", "guest"), ("host", "host"), ("master", "mix"))}
    names_ = {"guest": cfg.get("people", "guest", "name", default="Guest"), "host": cfg.get("people", "host", "name", default="Host")}
    tracks = []
    for role, label, enabled, sub in (("guest", f"A1 {names_['guest']} (guest, Auphonic track)", False, "mono"),
                                      ("host", f"A2 {names_['host']} (host, Auphonic track)", False, "mono"),
                                      ("master", "A3 MASTER_AUPHONIC", True, "mono")):
        a = asp.get(role)
        if not a:
            raise SystemExit(f"no Auphonic file for '{role}': set intro.audio_files.v1 (mix/guest/host) or timeline.audio")
        pth = cfg.p(a["file"])
        media.append({"path": pth, "bin": T.get("audio_bin", "02_AUDIO")})
        tracks.append({"role": role, "name": a.get("name", label), "sub": a.get("sub", sub), "enabled": a.get("enabled", enabled),
                       "items": [{"path": pth, "src_in_f": src_f, "tl_in_f": 0, "dur_f": total}]})
    markers = []
    for e in edl:
        if "step" in e["reason"]:
            markers.append({"frame": e["tl_in_f"], "color": "Red", "name": "SYNC STEP " + tc(e["mix_in_s"]),
                            "note": f"YoloBox video offset step ({e['reason']}); cut hides the jump", "dur": e["dur_f"]})
    vitems = [{"id": e["id"], "tl_in_f": e["tl_in_f"], "dur_f": e["dur_f"], "path": cfg.p(e["file"]),
               "src_in_f": e["src_in_f"], "subject": e["subject"], "cam": e["cam"], "reason": e["reason"]} for e in edl]
    overlays, vnames, ntracks = [], ["Video 1"], 1
    if I:
        vitems, tracks, markers, overlays, vnames, total = with_intro(cfg, I, ip, T, vitems, tracks, markers, media, total, av)
        ntracks = len(vnames)
    res = [int(x) for x in T.get("resolution", cfg.resolution)]
    return {"project": project, "timeline": tl_name, "fps": fps, "fps_label": cfg.fps_label, "fps_rational": cfg.fps_rational,
            "resolution": res, "monitor_format": T.get("monitor_format") or monitor_format(res, cfg.fps_label),
            "bins": T.get("bins", DEFAULT_BINS), "timeline_bin": T.get("timeline_bin", "04_TIMELINES"),
            "video_tracks": ntracks, "video_track_name": vnames[0], "video_track_names": vnames, "media": media,
            "video_items": vitems, "overlay_items": overlays, "intro": bool(I),
            "audio_tracks": tracks, "markers": markers, "clip_colors": T.get("clip_colors", {"guest": "Blue", "host": "Orange", "wide": "Green"}),
            "launch": bool(T.get("launch", True)), "total_f": total, "stem_in_s": stem_in, "stem_in_f": src_f,
            "audio_start_residual_ms": round((src_f / fps - stem_in) * 1000, 1)}


def monitor_format(res, label):
    """Resolve video monitor format name, e.g. 'UHD 2160p 29.97', 'HD 1080p 25'."""
    w, h = res
    kind = "UHD 2160p" if h >= 2160 else ("HD 1080p" if h >= 1080 else "HD 720p")
    return f"{kind} {label}"


def with_intro(cfg, I, ip, T, vitems, tracks, markers, media, body_total, av):
    """VA02+: trailer pieces + logo before the body (body shifted by intro.body_tl_in_f), V2 lower third, V3 captions,
    trailer audio on A1-A3, A4 music, and disabled swap tracks with the other audio version (one click to swap back)."""
    fps = cfg.fps
    B = I["body_tl_in_f"]
    seen = {m["path"] for m in media}
    def add(path, b):
        if path not in seen:
            seen.add(path); media.append({"path": path, "bin": b})
    pre = []
    for k, p in enumerate(I["pieces"]):
        add(p["video"], "01_VIDEO/YOLOBOX")
        pre.append({"id": f"T{k + 1}:{p['id']}", "tl_in_f": p["tl_in_f"], "dur_f": p["dur_f"], "path": p["video"], "src_in_f": p["src_in_f"],
                    "subject": p["who"], "cam": p["cam"], "reason": "trailer"})
    lg = I["logo"]
    if lg.get("file") and lg.get("dur_f"):     # logo / generated title card; mode omit -> body follows the trailer directly
        add(lg["file"], "INTRO")
        pre.append({"id": "LOGO", "tl_in_f": lg["tl_in_f"], "dur_f": lg["dur_f"], "path": lg["file"], "src_in_f": 0, "subject": "logo", "cam": "logo", "reason": "logo"})
    body = [dict(v, tl_in_f=v["tl_in_f"] + B) for v in vitems]
    markers = [dict(m, frame=m["frame"] + B) for m in markers]
    lt = I["lower_third"]; add(lt["file"], "INTRO")
    ov = [{"id": "LT", "track": 2, "tl_in_f": lt["tl_in_f"], "dur_f": lt["dur_f"], "path": lt["file"], "src_in_f": 0, "props": lt.get("transform") or {}}]
    C = load_result(cfg, "captions")
    vnames = ["Video 1", "V2 LOWER THIRD"]
    if C:
        add(C["file"], "INTRO")
        ov.append({"id": "CAP", "track": 3, "tl_in_f": 0, "dur_f": I["trailer_f"], "path": C["file"], "src_in_f": 0})
        cp = cfg.get("captions", default={}) or {}
        vnames.append(f"V3 CAPTIONS {cp.get('color_name', '')} (Trailer only)".replace("  ", " "))
    ta_all = I.get("trailer_audio_all") or {I["audio_version"]: I["trailer_audio"]}
    key = {"guest": "guest", "host": "host", "master": "mix"}
    for t in tracks:
        ta = ta_all[av][key[t["role"]]]; add(ta, "INTRO")
        body_it = dict(t["items"][0], tl_in_f=t["items"][0]["tl_in_f"] + B)
        t["items"] = [{"path": ta, "src_in_f": 0, "tl_in_f": 0, "dur_f": I["trailer_f"]}, body_it]
        t["name"] = t["name"] + (" [de-essed]" if "deess" in av else "")
    mu = I["music"]; add(mu["out"], "MUSIC")
    tracks.append({"role": "music", "name": "A4 MUSIC", "sub": "stereo", "enabled": True,
                   "items": [{"path": mu["out"], "src_in_f": 0, "tl_in_f": mu["tl_in_f"], "dur_f": mu["dur_f"], "props": {"AudioVolume": mu["gain_db"]}}]})
    other = [v for v in ta_all if v != av]
    if other and T.get("swap_tracks", True):
        ov_ = other[0]
        mf = cfg.p((cfg.get("intro", "audio_files", ov_) or {})["mix"])
        add(mf, "02_AUDIO")
        body_m = next(t for t in tracks if t["role"] == "master")["items"][1]
        tracks.append({"role": "master_swap", "name": f"A5 MASTER {ov_} (swap: enable A5, disable A3)", "sub": "mono", "enabled": False,
                       "items": [{"path": ta_all[ov_]["mix"], "src_in_f": 0, "tl_in_f": 0, "dur_f": I["trailer_f"]},
                                 dict(body_m, path=mf)]})
        add(ta_all[ov_]["mix"], "INTRO")
    mus = os.path.basename(mu["src"]).rsplit(".", 1)[0]
    markers += [{"frame": 0, "color": "Green", "name": "A4 MUSIC", "note": f"{mus}: plateau end exactly on the logo cut; flat {mu['gain_db']:.0f} dB, no ducking; {mu['start_trim_s']} s start trim, seam {mu['seam']}", "dur": 1},
                {"frame": lg["tl_in_f"], "color": "Purple", "name": "LOGO HIT", "note": f"logo cut at frame {lg['tl_in_f']}; captions clear before it; music plateau ends here", "dur": 1},
                {"frame": lt["tl_in_f"], "color": "Cyan", "name": "LOWER THIRD", "note": "lower third on V2, 5 s, starts on the first cut to the guest in the episode body", "dur": 1},
                {"frame": 2, "color": "Yellow", "name": "TRAILER " + I["variant"], "note": ("dropped: " + ", ".join(I["dropped"]) + " (to restore: clear intro.drop and rebuild)") if I["dropped"] else "", "dur": 1},
                {"frame": 4, "color": "Blue", "name": "AUDIO " + av, "note": "A1-A3 = " + av + (f"; A5 = {other[0]} master (disabled) for a one-click swap" if other else ""), "dur": 1}]
    return pre + body, tracks, markers, ov, vnames, B + body_total


def verify(plan, rb):
    fps, bad = plan["fps"], []
    ok = {}
    v = rb["tracks"]["video"]["1"]["items"]
    vi = sorted(plan["video_items"], key=lambda x: x["tl_in_f"])
    ok["items"] = (len(v), len(vi))
    if len(v) != len(vi):
        bad.append(f"V1 item count {len(v)} != EDL {len(vi)}")
    m = 0
    for a, b in zip(v, vi):
        if (a["start"], a["dur"], a["src_in"]) != (b["tl_in_f"], b["dur_f"], b["src_in_f"]) or abs(a["src_t"] * fps - b["src_in_f"]) > 0.01 or os.path.realpath(a["file"] or "") != os.path.realpath(b["path"]):
            m += 1
            if m <= 5:
                bad.append(f"EDL #{b['id']}: timeline start/dur/src {a['start']}/{a['dur']}/{a['src_in']} vs EDL {b['tl_in_f']}/{b['dur_f']}/{b['src_in_f']}")
    ok["mismatches"] = m
    gaps = sum(1 for x, y in zip(v[:-1], v[1:]) if y["start"] != x["end"])
    ok["gaps_overlaps"] = gaps
    if gaps:
        bad.append(f"{gaps} gaps/overlaps on V1")
    if v and (v[0]["start"] != 0 or v[-1]["end"] != plan["total_f"]):
        bad.append(f"V1 spans {v[0]['start']}..{v[-1]['end']} != 0..{plan['total_f']}")
    ok["v1_range"] = (v[0]["start"], v[-1]["end"]) if v else None
    ok["video_tracks"] = len(rb["tracks"]["video"])
    for i, t in enumerate(plan["audio_tracks"], 1):
        a = rb["tracks"]["audio"].get(str(i))
        if not a:
            bad.append(f"audio track {i} missing"); continue
        it = a["items"]
        exp = sorted(t["items"], key=lambda x: x["tl_in_f"])
        good = len(it) == len(exp) and all(x["start"] == y["tl_in_f"] and x["dur"] == y["dur_f"] and x["src_in"] == y["src_in_f"]
                                           and os.path.realpath(x["file"] or "") == os.path.realpath(y["path"]) for x, y in zip(it, exp))
        for x, y in zip(it, exp):
            for k, v in (y.get("props") or {}).items():
                if abs(float(x.get("props", {}).get(k, 1e9)) - float(v)) > 0.05:
                    good = False; bad.append(f"A{i} {k} {x.get('props', {}).get(k)} != {v}")
        ok[f"A{i}"] = {"name": a["name"], "sub": a["sub"], "enabled": a["enabled"], "ok": good}
        if not good:
            bad.append(f"A{i} items differ from plan: {[(x['start'], x['dur'], x['src_in']) for x in it]}")
        if a["sub"] != t["sub"]:
            bad.append(f"A{i} sub-type {a['sub']} != {t['sub']}")
        if a["enabled"] != t["enabled"]:
            bad.append(f"A{i} enabled {a['enabled']} != {t['enabled']}")
    for ov in plan.get("overlay_items", []):
        tr = rb["tracks"]["video"].get(str(ov["track"]), {"items": []})["items"]
        hit = [x for x in tr if x["start"] == ov["tl_in_f"] and x["dur"] == ov["dur_f"] and os.path.realpath(x["file"] or "") == os.path.realpath(ov["path"])]
        okk = bool(hit) and all(abs(float(hit[0]["props"].get(k, 1e9)) - float(v)) < 0.01 for k, v in (ov.get("props") or {}).items())
        ok[f"V{ov['track']}"] = {"name": rb["tracks"]["video"].get(str(ov["track"]), {}).get("name"), "ok": okk, "props": hit[0]["props"] if hit else None}
        if not okk:
            bad.append(f"V{ov['track']} overlay {os.path.basename(ov['path'])} not as planned: {tr}")
    if len(rb["tracks"]["audio"]) != len(plan["audio_tracks"]):
        bad.append(f"audio track count {len(rb['tracks']['audio'])} != {len(plan['audio_tracks'])}")
    try:
        fps_ok = abs(float(str(rb["fps"]).split()[0]) - float(plan["fps"])) < 0.01
    except (TypeError, ValueError):
        fps_ok = False
    if not fps_ok or [int(x) for x in rb["res"]] != [int(x) for x in plan["resolution"]]:
        bad.append(f"timeline settings fps {rb['fps']} res {rb['res']} (planned {plan.get('fps_label', plan['fps'])} {plan['resolution']})")
    ok["start_tc"] = rb["start_tc"]
    return ok, bad


# ----------------------------------------------------------------------------- QC


def _ff(args, **kw):
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + args, check=True, **kw)


def _items_at(v, f0, f1):
    return [x for x in v if x["end"] > f0 and x["start"] < f1]


def preview(rb, plan, f0, n, out, label):
    """1080p H.264 preview of timeline frames [f0, f0+n) rebuilt from the Resolve read-back (not from the EDL)."""
    fps = plan["fps"]
    v = rb["tracks"]["video"]["1"]["items"]
    segs = _items_at(v, f0, f0 + n)
    ins, fl = [], []
    for k, s in enumerate(segs):
        a = max(f0, s["start"]); b = min(f0 + n, s["end"])
        src = s["src_in"] + (a - s["start"])
        ins += ["-ss", f"{src / fps:.5f}", "-i", s["file"]]
        fl.append(f"[{k}:v]trim=end_frame={b - a},setpts=PTS-STARTPTS,fps={plan.get('fps_rational', fps)},scale=1920:1080:flags=bicubic,setsar=1[v{k}]")
    fl.append("".join(f"[v{k}]" for k in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=0[vo]")
    ai = rb["tracks"]["audio"]["3"]["items"][0]
    a_src = ai["src_in"] + (f0 - ai["start"])
    ins += ["-ss", f"{a_src / fps:.5f}", "-t", f"{n / fps:.3f}", "-i", ai["file"]]
    _ff(ins + ["-filter_complex", ";".join(fl), "-map", "[vo]", "-map", f"{len(segs)}:a", "-c:v", "libx264", "-crf", "24", "-preset", "veryfast",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "1", "-movflags", "+faststart", "-shortest", out])
    return len(segs)


def _cam_audio(path, src_f, n, fps, sr=16000):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{src_f / fps:.5f}", "-i", path, "-t", f"{n / fps:.3f}", "-vn", "-ac", "1",
           "-ar", str(sr), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(cmd, capture_output=True, check=True).stdout, np.float32)


def _mix_audio(path, a_src_f, f0, n, fps, sr=16000):
    import soundfile as sf
    from scipy.signal import resample_poly
    info = sf.info(path)
    x, _ = sf.read(path, start=int(round((a_src_f + f0) / fps * info.samplerate)), frames=int(round(n / fps * info.samplerate)), dtype="float32")
    return resample_poly(x, sr, info.samplerate).astype(np.float32)


def _gcc(cam, mix, sr=16000, max_ms=250):
    n = min(len(cam), len(mix))
    cam, mix = cam[:n], mix[:n]
    N = 1 << int(np.ceil(np.log2(2 * n)))
    A, B = np.fft.rfft(mix, N), np.fft.rfft(cam, N)
    R = A * np.conj(B)
    R /= np.abs(R) + 1e-9
    r = np.fft.irfft(R, N)
    m = int(max_ms / 1000 * sr)
    c = np.concatenate([r[-m:], r[:m + 1]])      # lag -m..m ; mix[n+k] ~ cam[n]: k > 0 = timeline audio LATER than the picture's own audio
    i = int(np.argmax(c))
    d = 0.0
    if 0 < i < len(c) - 1:
        d = 0.5 * (c[i - 1] - c[i + 1]) / (c[i - 1] - 2 * c[i] + c[i + 1] + 1e-12)
    return (i - m + d) / sr * 1000, float(c[i] / (np.median(np.abs(c)) + 1e-12))


def avsync(rb, plan, w0, w1, min_f=100):
    """Picture-vs-sound sync of the placed timeline: for every shot in the window cross-correlate the camera's own embedded audio
    (in sync with its picture by construction) with the timeline master audio at the same timeline frames (GCC-PHAT).
    Reported lag (ms): + = master audio later than the picture."""
    fps = plan["fps"]
    mt = plan["audio_tracks"][-1]["items"][0]
    out = []
    for s in rb["tracks"]["video"]["1"]["items"]:
        if s["end"] <= w0 or s["start"] >= w1 or s["end"] - s["start"] < min_f:
            continue
        n = s["end"] - s["start"]
        cam = _cam_audio(s["file"], s["src_in"], n, fps)
        mix = _mix_audio(mt["path"], mt["src_in_f"], s["start"], n, fps)
        lag, q = _gcc(cam, mix)
        out.append((s["start"], round(lag, 1), round(q, 1)))
    if not out:
        return None
    good = [x for x in out if x[2] >= 15]     # host-medium's own audio is noise (peak ratio ~5): only sharp peaks count
    L = np.array([x[1] for x in (good or out)])
    return {"shots": len(out), "used": len(good), "lag_ms_median": round(float(np.median(L)), 1), "lag_f_median": round(float(np.median(L)) * fps / 1000, 2),
            "lag_ms_min": float(L.min()), "lag_ms_max": float(L.max()), "per_shot": out}


def _run(cfg: Config, force=False):
    plan = make_plan(cfg)
    work = os.path.join(cfg.out, "timeline")
    os.makedirs(work, exist_ok=True)
    pj, rj = os.path.join(work, "plan.json"), os.path.join(work, "readback.json")
    json.dump(plan, open(pj, "w", encoding="utf8"), ensure_ascii=False)
    py = (cfg.get("timeline", default={}) or {}).get("python") or sys.executable
    worker = os.path.join(os.path.dirname(__file__), "resolve_worker.py")
    if os.path.exists(rj):
        os.replace(rj, rj + ".prev")      # never read a stale read-back
    log("[build_timeline] Resolve worker ...")
    pr = subprocess.run([py, worker, pj, rj], capture_output=True, text=True, env=cfg.resolve_env())
    open(os.path.join(work, "worker.log"), "w", encoding="utf8").write(pr.stdout + "\n" + pr.stderr)
    if pr.returncode != 0 or not os.path.exists(rj):
        raise SystemExit("resolve worker failed:\n" + (pr.stdout + pr.stderr)[-1500:])
    rb = json.load(open(rj, encoding="utf8"))
    ok, bad = verify(plan, rb)
    fps = plan["fps"]
    qc = {}
    T = cfg.get("timeline", default={}) or {}
    qcfg = T.get("qc", {}) or {}
    t_in = load_result(cfg, "camplan")["body_in_mix_s"]
    if plan.get("intro") and not bad:
        B = load_result(cfg, "intro")["body_tl_in_f"]
        mt = next(t for t in plan["audio_tracks"] if t["role"] == "master")
        qc["lipsync"] = {}
        for lab, (a, b) in (qcfg.get("lipsync") or {}).items():
            r = avsync(rb, dict(plan, audio_tracks=[dict(mt, items=[dict(mt["items"][1], src_in_f=mt["items"][1]["src_in_f"] - B)])]), B + int(round((float(a) - t_in) * fps)), B + int(round((float(b) - t_in) * fps)))
            qc["lipsync"][lab] = {"mix": [a, b], **(r or {"shots": 0})}
    elif qcfg.get("previews") and not bad:
        stamp = time.strftime("%Y-%m-%d %H.%M") + "h"
        import glob
        suffix = f"{plan['timeline'].split('-')[-1]}_BODY_QC"
        old = sorted(glob.glob(os.path.join(cfg.root, "_OUTPUT", f"* {suffix}")))
        odir = old[-1] if old else os.path.join(cfg.root, "_OUTPUT", f"{stamp} {suffix}")     # re-runs overwrite their own QC set
        os.makedirs(odir, exist_ok=True)
        qc["dir"] = odir; qc["previews"] = []
        for lab, c_mix in qcfg["previews"].items():
            f0 = int(round((float(c_mix) - 15 - t_in) * fps))
            out = os.path.join(odir, f"{plan['timeline']}-QC_{lab}_1080p.mp4")
            ns = preview(rb, plan, f0, int(round(30 * fps)), out, lab)
            qc["previews"].append({"label": lab, "file": out, "mix_from": round(t_in + f0 / fps, 2), "mix_to": round(t_in + f0 / fps + 30, 2),
                                   "tl_from": tc(f0 / fps, True, fps), "segments": ns, "mb": round(os.path.getsize(out) / 1e6, 1)})
        qc["lipsync"] = {}
        for lab, (a, b) in (qcfg.get("lipsync") or {}).items():
            r = avsync(rb, plan, int(round((float(a) - t_in) * fps)), int(round((float(b) - t_in) * fps)))
            qc["lipsync"][lab] = {"mix": [a, b], **(r or {"shots": 0})}
    L = [f"# build_timeline {plan['project']} / {plan['timeline']}: {'built now' if rb['built_now'] else 'existing timeline, read back only'}",
         f"- Resolve project saved; {rb['res'][0]}x{rb['res'][1]} @ {rb['fps']} fps, start TC {rb['start_tc']}, colour science {rb['color_science']} (no grading applied)",
         f"- V1 items {ok['items'][0]} (EDL {ok['items'][1]}); frame/source mismatches {ok['mismatches']}; gaps/overlaps {ok['gaps_overlaps']}; span {ok['v1_range']} of {plan['total_f']} f",
         "- audio: " + "; ".join(f"A{i} {ok[f'A{i}']['name']} [{ok[f'A{i}']['sub']}, {'on' if ok[f'A{i}']['enabled'] else 'off'}] {'OK' if ok[f'A{i}']['ok'] else 'DIFF'}" for i in range(1, len(plan['audio_tracks']) + 1) if f'A{i}' in ok),
         f"- audio start: stem {plan['stem_in_s']:.3f} s = frame {plan['stem_in_f']} (rounding {plan['audio_start_residual_ms']} ms)"]
    if qc.get("previews"):
        L.append("- QC previews in " + qc["dir"] + ": " + ", ".join(f"{p['label']} {p['mb']} MB" for p in qc["previews"]))
        L += [f"- A/V sync {k} (mix {tc(v['mix'][0])}-{tc(v['mix'][1])}): master audio {v['lag_ms_median']:+.0f} ms ({v['lag_f_median']:+.2f} f) median, range {v['lag_ms_min']:+.0f}..{v['lag_ms_max']:+.0f} ms, {v['used']}/{v['shots']} shots" if v.get("shots") else f"- A/V sync {k}: no usable shots" for k, v in qc["lipsync"].items()]
    L.append("FLAGS: " + ("none" if not bad else ""))
    L += [f"  ! {x}" for x in bad]
    res = {"plan_file": pj, "readback_file": rj, "verify": ok, "problems": bad, "qc": qc, "project": plan["project"], "timeline": plan["timeline"]}
    return res, L


def run(cfg: Config, force=False):
    T = cfg.get("timeline", default={}) or {}
    ins = [cfg.outp("camplan.json"), cfg.outp("audio.json")]
    run_stage(cfg, "build_timeline", lambda: _run(cfg, force), {"t": T, "body": cfg.get("body")}, ins, force)
