"""Stage `sync`: offset + drift between the MixPre mix bus and each YoloBox camera/program audio.

Convention: video_time = mixpre_time + offset  (source_frame = (mix_t + off) * fps).
Method: band-passed (200-3500 Hz) log-envelope at 1 kHz, global coarse
cross-correlation (100 Hz), then windowed normalised cross-correlation, change-point detection for steps
(YoloBox recordings can show e.g. a ~0.12 s step mid-session), piecewise linear fit for drift, fine refinement of the step position."""
from __future__ import annotations
import numpy as np
from numpy.fft import rfft, irfft
from scipy.signal import butter, sosfilt, sosfilt_zi
from scipy.ndimage import uniform_filter1d, median_filter
from .common import Config, ensure_cache, load_f32, run_stage, log, tc, CACHE_SR, load_result

R = 1000  # envelope rate (Hz)


def band_env(x: np.ndarray) -> np.ndarray:
    D = CACHE_SR // R
    sos = butter(4, [200, 3500], btype="band", fs=CACHE_SR, output="sos")
    zi = sosfilt_zi(sos) * 0.0
    ch = CACHE_SR * 30
    out = []
    for i in range(0, len(x), ch):
        seg = x[i:i + ch].astype(np.float64)
        n = len(seg) // D * D
        y, zi = sosfilt(sos, seg, zi=zi)
        out.append(np.sqrt((y[:n].reshape(-1, D) ** 2).mean(1)))
    e = np.log(np.concatenate(out) + 1e-7)
    return (e - uniform_filter1d(e, 500, mode="nearest")).astype(np.float64)


def ncc_window(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Normalised cross-correlation of template a against every lag 0..len(b)-len(a) of b."""
    n, N = len(a), len(b)
    a0 = a - a.mean()
    size = 1 << int(np.ceil(np.log2(N + n)))
    num = irfft(rfft(b, size) * np.conj(rfft(a0, size)), size)[: N - n + 1]
    cs, cs2 = np.concatenate([[0], np.cumsum(b)]), np.concatenate([[0], np.cumsum(b * b)])
    s, s2 = cs[n:] - cs[:-n], cs2[n:] - cs2[:-n]
    den = np.sqrt((a0 ** 2).sum() * np.maximum(s2 - s * s / n, 1e-12))
    return num / den


def coarse_offset(m: np.ndarray, v: np.ndarray, max_lag_s: float) -> tuple[float, float]:
    """Global offset (video = mix + off) from 100 Hz envelopes; returns (offset_s, z-score)."""
    f = R // 100
    m1 = m[: len(m) // f * f].reshape(-1, f).mean(1)
    v1 = v[: len(v) // f * f].reshape(-1, f).mean(1)
    m1, v1 = m1 - m1.mean(), v1 - v1.mean()
    size = 1 << int(np.ceil(np.log2(len(m1) + len(v1))))
    c = irfft(rfft(v1, size) * np.conj(rfft(m1, size)), size)
    L = int(max_lag_s * 100)
    lags = np.arange(-L, L + 1)
    cc = c[lags % size]
    k = int(np.argmax(cc))
    z = (cc[k] - cc.mean()) / (cc.std() + 1e-12)
    return float(lags[k] / 100.0), float(z)


def window_offsets(m, v, t_start, t_end, win, step, pred0, min_ncc, wide=0.8):
    """Per-window offsets. Search +-wide s around a running prediction; retry failed windows with +-6 s."""
    rows, recent = [], []
    t = t_start
    while t + win <= t_end:
        a = m[int(t * R): int((t + win) * R)]
        res = None
        for w in (wide, 6.0):
            pred = float(np.median(recent[-5:])) if recent else pred0
            s0 = int(round((t + pred - w) * R))
            n_b = int(round((win + 2 * w) * R))
            if s0 < 0 or s0 + n_b > len(v):
                break
            c = ncc_window(a, v[s0: s0 + n_b])
            k = int(np.argmax(c))
            if 0 < k < len(c) - 1:  # parabolic sub-sample refinement
                y0, y1, y2 = c[k - 1], c[k], c[k + 1]
                d = 0.5 * (y0 - y2) / (y0 - 2 * y1 + y2 + 1e-12)
            else:
                d = 0.0
            off = (s0 + k + d) / R - t
            res = (off, float(c[k]))
            if c[k] >= min_ncc:
                break
        if res is not None:
            ok = res[1] >= min_ncc
            rows.append((t + win / 2, res[0], res[1], ok))   # time = window centre
            if ok:
                recent.append(res[0])
        t += step
    return rows


def segments_from(rows, step_thr_s, m_w=6, min_w=8):
    """Change-point detection on offsets (median of m_w windows left vs right) + per-segment linear fit."""
    ok = [(t, o) for t, o, c, k in rows if k]
    if len(ok) < 4:
        return [], []
    T = np.array([x[0] for x in ok]); O = np.array([x[1] for x in ok])
    cuts = []
    m_w = min(m_w, max(3, len(O) // 4))
    min_w = min(min_w, 2 * m_w)
    if len(O) >= 2 * m_w:
        score = np.zeros(len(O))
        for j in range(m_w, len(O) - m_w + 1):
            score[j] = abs(np.median(O[j: j + m_w]) - np.median(O[j - m_w: j]))
        j = m_w
        while j < len(O) - m_w + 1:
            if score[j] > step_thr_s:
                g = j
                while g + 1 < len(O) - m_w + 1 and score[g + 1] > step_thr_s:
                    g += 1
                jj = j + int(np.argmax(score[j: g + 1]))
                # exact change point: minimise SSE of two flat pieces around the coarse position
                L = 2 * m_w
                best = None
                for k in range(max(1, jj - m_w), min(len(O) - 1, jj + m_w) + 1):
                    l, r_ = O[max(0, k - L): k], O[k: k + L]
                    sse = ((l - np.median(l)) ** 2).sum() + ((r_ - np.median(r_)) ** 2).sum()
                    if best is None or sse < best[0]:
                        best = (sse, k)
                jj = best[1]
                if not cuts or jj - cuts[-1] >= min_w:
                    cuts.append(jj)
                j = g + 1
            else:
                j += 1
    bounds = [0] + cuts + [len(O)]
    segs = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        t, o = T[a:b], O[a:b]
        keep = np.ones(len(o), bool)
        for _ in range(2):
            if keep.sum() >= 3:
                p = np.polyfit(t[keep], o[keep], 1)
                r = o - np.polyval(p, t)
                mad = np.median(np.abs(r[keep] - np.median(r[keep]))) * 1.4826 + 1e-4
                keep = np.abs(r) < 4 * mad
        p = np.polyfit(t[keep], o[keep], 1) if keep.sum() >= 3 else [0.0, float(np.median(o))]
        r = o[keep] - np.polyval(p, t[keep])
        segs.append({"t_start": float(t[0]), "t_end": float(t[-1]), "n_windows": int(len(o)), "n_used": int(keep.sum()),
                     "median_offset_s": float(np.median(o[keep])), "offset_at_start_s": float(np.polyval(p, t[0])),
                     "offset_at_end_s": float(np.polyval(p, t[-1])), "slope_ms_per_hour": float(p[0] * 3600 * 1000),
                     "resid_std_ms": float(r.std() * 1000), "resid_max_ms": float(np.abs(r).max() * 1000)})
    cut_times = [(float(T[c - 1]), float(T[c])) for c in cuts]
    return segs, cut_times


def _corr_at(m, v, t0, dur, off):
    """Pearson correlation of mix-envelope [t0,t0+dur] with video-envelope at the given offset (single lag)."""
    i0, i1 = int(t0 * R), int((t0 + dur) * R)
    j0 = int(round((t0 + off) * R))
    if i0 < 0 or j0 < 0 or i1 > len(m) or j0 + (i1 - i0) > len(v):
        return 0.0
    a, b = m[i0:i1], v[j0: j0 + (i1 - i0)]
    a, b = a - a.mean(), b - b.mean()
    d = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / d) if d > 0 else 0.0


def refine_step(m, v, t_lo, t_hi, off_before, off_after, min_ncc, half=4.0, grid=0.5):
    """Locate a step: for each candidate time tau, correlate the `half` s BEFORE tau at the old offset and the `half` s
    AFTER tau at the new offset; the step is where the weaker of the two is maximal (both windows clean).
    Resolution is limited by speech activity (a step inside a pause is invisible and harmless)."""
    taus = np.arange(max(half, t_lo - 40), t_hi + 40, grid)
    sb = np.array([_corr_at(m, v, t - half, half, off_before) for t in taus])
    sa = np.array([_corr_at(m, v, t, half, off_after) for t in taus])
    sc = np.minimum(sb, sa)
    k = int(np.argmax(sc))
    if sc[k] < min_ncc * 0.6:
        return None
    good = taus[sc >= sc[k] * 0.9]
    return {"step_time_s": float(taus[k]), "plausible_from_s": float(good.min()), "plausible_to_s": float(good.max()),
            "confidence": float(sc[k]), "last_before_s": float(good.min()), "first_after_s": float(good.max())}


def global_fit(rows):
    ok = [(t, o) for t, o, c, k in rows if k]
    if len(ok) < 3:
        return {}
    t = np.array([x[0] for x in ok]); o = np.array([x[1] for x in ok])
    p = np.polyfit(t, o, 1)
    return {"slope_ms_per_hour": float(p[0] * 3.6e6), "offset_at_0_s": float(p[1]),
            "max_dev_from_median_ms": float(np.abs(o - np.median(o)).max() * 1000)}


def run(cfg: Config, force=False):
    sp = cfg.get("sync", default={})
    ins = []
    for s in cfg.sessions.values():
        if not s.get("mixpre"):
            continue
        ins += [cfg.p(s["mixpre"])] + [cfg.p(v) for v in (s.get("videos") or {}).values()]
        if s.get("program_audio"):
            ins.append(cfg.p(s["program_audio"]))
    run_stage(cfg, "sync", lambda: _sync(cfg, sp), {"sync": sp, "channels": cfg.people_fp}, ins, force)


def _sync(cfg: Config, sp: dict):
    res = {"convention": "video_time = mixpre_time + offset", "sessions": {}}
    flags, L = [], [f"# sync {cfg.raw['episode']} (video = mix + offset; 1 frame = {1000 / cfg.fps:.0f} ms)"]
    for nm, s in cfg.sessions.items():
        if not s.get("mixpre"):
            flags.append(f"{nm}: no MixPre WAV assigned -> not synced (assign sessions.{nm}.mixpre)")
            continue
        cache = ensure_cache(cfg, nm)
        m = band_env(load_f32(cache["mix"]))
        dur_m = len(m) / R
        win = float(sp.get("win_s", 60)) if dur_m > 600 else 20.0
        step = float(sp.get("step_s", 60)) if dur_m > 600 else 10.0
        r_s = {"mix_duration_s": dur_m, "window_s": win, "step_s": step, "sources": {}}
        for src in [k for k in cache if k.startswith("cam_") or k == "program"]:
            v = band_env(load_f32(cache[src]))
            co, z = coarse_offset(m, v, abs(len(v) - len(m)) / R + 120)
            rows = window_offsets(m, v, 5.0, dur_m - 5.0, win, step, co, float(sp.get("min_ncc", 0.35)))
            okn = sum(1 for r in rows if r[3])
            segs, cuts = segments_from(rows, float(sp.get("step_threshold_ms", 20)) / 1000)
            steps = []
            for (ta, tb), a, b in zip(cuts, segs[:-1], segs[1:]):
                fr = refine_step(m, v, ta, tb, a["median_offset_s"], b["median_offset_s"], float(sp.get("min_ncc", 0.35)))
                steps.append({"between_windows_s": [ta, tb], "delta_ms": (b["median_offset_s"] - a["median_offset_s"]) * 1000, "refined": fr})
            gf = global_fit(rows)
            lvl = float(10 * np.log10((load_f32(cache[src])[::7].astype(np.float64) ** 2).mean() + 1e-20))
            info = {"source_rms_dbfs": lvl, "coarse_offset_s": co, "coarse_z": z, "windows": len(rows), "windows_ok": okn,
                    "segments": segs, "steps": steps, "global_fit": gf,
                    "windows_table": [[round(t, 1), round(o, 4), round(c, 3), bool(k)] for t, o, c, k in rows]}
            r_s["sources"][src] = info
            log(f"sync {nm}/{src}: coarse {co:.3f}s z={z:.1f}; ok {okn}/{len(rows)}; segments {len(segs)}")
        res["sessions"][nm] = r_s
        # session summary
        L.append(f"## {nm}  (mix {tc(dur_m)}, windows {win:.0f}s/{step:.0f}s)")
        meds = {}
        for src, info in r_s["sources"].items():
            segs = info["segments"]
            if not segs:
                why = "audio ~silent" if info["source_rms_dbfs"] < -70 else "audio does not correlate with MixPre (unrelated/noise input)"
                flags.append(f"{nm}/{src}: cannot be audio-synced ({why}; rms {info['source_rms_dbfs']:.0f} dBFS)")
                L.append(f"- {src}: NO OFFSET ({why}; rms {info['source_rms_dbfs']:.0f} dBFS; coarse z={info['coarse_z']:.1f})")
                continue
            meds[src] = segs[0]["median_offset_s"]
            part = "; ".join(f"[{tc(g['t_start'])}-{tc(g['t_end'])}] {g['median_offset_s']:+.3f}s "
                             f"slope {g['slope_ms_per_hour']:+.1f}ms/h res {g['resid_std_ms']:.0f}ms" for g in segs)
            L.append(f"- {src}: ok {info['windows_ok']}/{info['windows']} | {part}")
            for st in info["steps"]:
                rf = st["refined"]
                where = f"{tc(rf['step_time_s'])}.{int(rf['step_time_s'] % 1 * 10)} (plausible {tc(rf['plausible_from_s'])}-{tc(rf['plausible_to_s'])}, conf {rf['confidence']:.2f})" if rf else \
                    f"between {tc(st['between_windows_s'][0])} and {tc(st['between_windows_s'][1])}"
                L.append(f"  STEP {st['delta_ms']:+.0f} ms at {where}")
                flags.append(f"{nm}/{src}: offset step {st['delta_ms']:+.0f} ms at {where}")
            worst = max(g["resid_max_ms"] for g in segs)
            if worst > 1000 / cfg.fps:
                flags.append(f"{nm}/{src}: residual up to {worst:.0f} ms > 1 frame")
            for g in segs:
                if abs(g["slope_ms_per_hour"]) > 20 and g["t_end"] - g["t_start"] >= 600:
                    flags.append(f"{nm}/{src}: drift {g['slope_ms_per_hour']:+.0f} ms/h in [{tc(g['t_start'])}-{tc(g['t_end'])}]")
        if len(meds) > 1 and max(meds.values()) - min(meds.values()) > 0.012:
            flags.append(f"{nm}: sources disagree by {(max(meds.values()) - min(meds.values())) * 1000:.0f} ms: "
                         + ", ".join(f"{k} {v:+.3f}" for k, v in meds.items()))
    res["flags"] = flags
    # recommended offsets table per usable source (per camera: cameras step/drift independently of each other)
    rec = {}
    for nm, r_s in res["sessions"].items():
        rec[nm] = {}
        for src, info in r_s["sources"].items():
            if not info["segments"]:
                continue
            rec[nm][src] = [{"from_mix_s": 0.0 if i == 0 else round(g["t_start"] - 0, 1), "to_mix_s": round(g["t_end"], 1),
                             "offset_s": round(g["median_offset_s"], 3), "offset_frames": round(g["median_offset_s"] * cfg.fps, 2),
                             "slope_ms_per_hour": round(g["slope_ms_per_hour"], 1)} for i, g in enumerate(info["segments"])]
    res["recommended"] = rec
    for nm, d in rec.items():
        for src, v in d.items():
            L.append(f"offsets {nm}/{src}: " + ", ".join(f"{x['offset_s']:+.3f}s ({x['offset_frames']:+.1f}f)" for x in v))
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L
