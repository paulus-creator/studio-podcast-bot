"""Stage `offsets`: per-camera offset tables (video = mix + offset) from sync.json, camera subjects, assumed
tables for cameras that cannot be audio-synced (YoloBox records all ISO files from one clock), optional visual
verification (motion cross-correlation of a medium cam against its subject's region in the wide shot)."""
from __future__ import annotations
import os, subprocess
import numpy as np
from .common import Config, run_stage, log, tc, load_result, _fsig

FFMPEG = "ffmpeg"


def build_tables(sync_sess: dict, dur: float):
    """sync session -> {cam: [{'from','to','off0','t0','slope_s_per_s','src':...}], steps}"""
    out = {}
    for cam, src in sync_sess["sources"].items():
        segs = src.get("segments") or []
        if not segs:
            continue
        steps = src.get("steps") or []
        rows = []
        for i, sg in enumerate(segs):
            a = 0.0 if i == 0 else rows[-1]["to"]
            if i < len(segs) - 1:
                st = steps[i]["refined"]["step_time_s"] if i < len(steps) and steps[i].get("refined") else (sg["t_end"] + segs[i + 1]["t_start"]) / 2
                b = float(st)
            else:
                b = dur
            rows.append({"from": a, "to": b, "t0": sg["t_start"], "off0": sg["offset_at_start_s"],
                         "slope_s_per_s": sg["slope_ms_per_hour"] / 3600 / 1000, "resid_ms": sg["resid_std_ms"],
                         "median_off": sg["median_offset_s"]})
        out[cam] = rows
    return out


def off_at(rows, t):
    for r in rows:
        if r["from"] <= t < r["to"]:
            return r["off0"] + r["slope_s_per_s"] * (t - r["t0"])
    r = rows[-1] if t >= rows[-1]["to"] else rows[0]
    return r["off0"] + r["slope_s_per_s"] * (t - r["t0"])


def steps_of(rows):
    return [{"t": r["from"], "delta_ms": round((off_at([r], r["from"]) - off_at([p], r["from"])) * 1000, 1)}
            for p, r in zip(rows[:-1], rows[1:])]


def _gray_frames(path, start, dur, w=192, h=108):
    cmd = [FFMPEG, "-v", "error", "-hwaccel", "videotoolbox", "-ss", f"{max(0, start):.3f}", "-t", f"{dur:.3f}", "-i", path,
           "-vf", f"scale={w}:{h},format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:   # retry without hwaccel
        cmd.pop(3); cmd.pop(3)
        r = subprocess.run(cmd, capture_output=True)
    a = np.frombuffer(r.stdout, np.uint8)
    return a[: len(a) // (w * h) * w * h].reshape(-1, h, w).astype(np.float32)


def _motion(fr, x0=0.0, x1=1.0):
    w = fr.shape[2]
    f = fr[:, :, int(x0 * w):int(x1 * w)]
    m = np.abs(np.diff(f, axis=0)).mean((1, 2))
    k = 25
    m = m - np.convolve(m, np.ones(k) / k, mode="same")
    return (m - m.mean()) / (m.std() + 1e-9)


def _lag(a, b, maxlag=12):
    """lag L (frames) maximising corr(a[n], b[n+L]); L>0: b's events come later."""
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    best = None
    for L in range(-maxlag, maxlag + 1):
        x = a[max(0, -L):n - max(0, L)]
        y = b[max(0, L):n - max(0, -L)]
        c = float(np.corrcoef(x, y)[0, 1])
        if best is None or c > best[1]:
            best = (L, c)
    cs = []
    for L in range(-maxlag, maxlag + 1):
        x = a[max(0, -L):n - max(0, L)]; y = b[max(0, L):n - max(0, -L)]
        cs.append(float(np.corrcoef(x, y)[0, 1]))
    second = sorted(c for L, c in zip(range(-maxlag, maxlag + 1), cs) if abs(L - best[0]) > 2)[-1]
    return best[0], best[1], second


def verify_visual(cfg, sess_name, s, tables, cams_cfg, points, win_s):
    vids = s["videos"]
    regions = cfg.get("cameras", "wide_regions", default={}) or {}
    res = []
    if "wide" not in vids or "cam_wide" not in tables:
        log(f"visual check {sess_name}: no wide camera -> skipped")
        return res
    for T in points:
        ref = tables.get("cam_wide") or next(iter(tables.values()))
        v = T + off_at(ref, T)
        fr_w = _gray_frames(cfg.p(vids["wide"]), v - win_s / 2, win_s)
        for cam in ("guest", "host"):
            subj = (cams_cfg.get(cam) or {}).get("shows")
            if subj not in regions or cam not in vids:
                continue
            v_c = T + off_at(tables[f"cam_{cam}"], T)
            fr_c = _gray_frames(cfg.p(vids[cam]), v_c - win_s / 2, win_s)   # each cam at its own table time: correct table -> lag 0
            # compare at the SAME nominal mix time: shift wide by the table difference
            d_tab = (off_at(tables[f"cam_{cam}"], T) - off_at(ref, T)) * cfg.fps
            mc, mw = _motion(fr_c), _motion(fr_w, *regions[subj])
            L, c, c2 = _lag(mc, mw)
            res.append({"t_mix": T, "cam": cam, "shows": subj, "lag_frames": L, "corr": round(c, 3), "next_best": round(c2, 3),
                        "table_diff_frames_vs_wide": round(d_tab, 2), "frames": int(min(len(mc), len(mw)))})
            log(f"visual {sess_name} {cam} @ {tc(T)}: lag {L:+d} f (corr {c:.2f}, next {c2:.2f})")
    return res


def _run(cfg: Config, op: dict):
    sync = load_result(cfg, "sync")
    cams_cfg = cfg.get("cameras", "subjects", default={}) or {}
    res, L, flags = {"convention": "video_s = mix_s + offset(mix_s); src_frame = round(video_s * fps)", "sessions": {}}, [], []
    L.append(f"# offsets {cfg.raw['episode']} (video = mix + offset; {cfg.fps_label} fps; 1 frame = {1000 / cfg.fps:.1f} ms)")
    L.append("cameras: " + ", ".join(f"{k}-file shows {v.get('shows')}" for k, v in cams_cfg.items()))
    for nm, s in cfg.sessions.items():
        ss = (sync or {}).get("sessions", {}).get(nm)
        if not ss:
            continue
        dur = ss["mix_duration_s"]
        tables = build_tables(ss, dur)
        assumed = {}
        for cam in (s.get("videos") or {}):
            key = f"cam_{cam}"
            if key not in tables:
                src = (op.get("assume_from") or {}).get(cam) or ("wide" if "cam_wide" in tables else
                                                                  next((k[4:] for k in tables if k.startswith("cam_")), "program"))
                tk = f"cam_{src}" if f"cam_{src}" in tables else ("program" if src == "program" and "program" in tables else None)
                if tk:
                    tables[key] = [dict(r) for r in tables[tk]]
                    assumed[key] = tk
                    flags.append(f"{nm}/{key}: no audio sync, table ASSUMED = {src} (YoloBox single clock)")
                else:
                    flags.append(f"{nm}/{key}: no offset table at all (no camera of this take could be synced)")
        vt = ((op.get("video_table") or {}).get(nm) or {})
        audio_only = {}
        for cam, src in vt.items():
            if f"cam_{cam}" in tables and f"cam_{src}" in tables and f"cam_{cam}" not in assumed:
                audio_only[f"cam_{cam}"] = tables[f"cam_{cam}"]
                tables[f"cam_{cam}"] = [dict(r) for r in tables[f"cam_{src}"]]
                assumed[f"cam_{cam}"] = f"cam_{src}"
                flags.append(f"{nm}/cam_{cam}: video uses the {src} table (own audio table kept as audio_table; reason in yaml)")
        sess = {"tables": tables, "assumed": assumed, "audio_tables": audio_only, "steps": {k: steps_of(v) for k, v in tables.items()}}
        L.append(f"## {nm}")
        for k, rows in tables.items():
            parts = [f"[{tc(r['from'])}-{tc(r['to'])}] {off_at([r], r['from']):+.3f}s ({off_at([r], r['from']) * cfg.fps:.1f}f)" for r in rows]
            L.append(f"- {k}{' (assumed=' + assumed[k] + ')' if k in assumed else ''}: " + "; ".join(parts))
            for st in sess["steps"][k]:
                L.append(f"    step {st['delta_ms']:+.0f} ms ({st['delta_ms'] / (1000 / cfg.fps):+.1f} f) at {tc(st['t'])} (mix {st['t']:.1f}s): shots split here")
        pts = (op.get("visual_points") or {}).get(nm) or []
        if op.get("verify_visual", True) and pts:
            vv = verify_visual(cfg, nm, s, tables, cams_cfg, pts, float(op.get("visual_win_s", 60)))
            sess["visual_check"] = vv
            for cam in ("guest", "host"):
                rr = [x for x in vv if x["cam"] == cam]
                if not rr:
                    continue
                L.append(f"- visual check cam_{cam} vs wide region ({rr[0]['shows']}): " +
                         ", ".join(f"{tc(x['t_mix'])} {x['lag_frames']:+d}f (r {x['corr']:.2f}/{x['next_best']:.2f})" for x in rr))
                for x in rr:
                    exp = 0
                    if x["corr"] - x["next_best"] < 0.05 or x["corr"] < 0.2:
                        flags.append(f"{nm}/cam_{cam} visual @ {tc(x['t_mix'])}: inconclusive (r {x['corr']:.2f} vs {x['next_best']:.2f})")
                    elif abs(x["lag_frames"] - exp) >= 1:
                        flags.append(f"{nm}/cam_{cam} visual @ {tc(x['t_mix'])}: lag {x['lag_frames']:+d} f vs table {exp:+d} f -> CHECK")
        res["sessions"][nm] = sess
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L


def run(cfg: Config, force=False):
    op = cfg.get("offsets", default={}) or {}
    ins = [cfg.outp("sync.json")]
    run_stage(cfg, "offsets", lambda: _run(cfg, op), {"o": op, "cams": cfg.get("cameras")}, ins, force)
