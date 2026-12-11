"""Stage `deess`: gentle split-band de-esser on the VOICE audio only (never music).
Why split-band: only the sibilant band (default 4.8-10 kHz) is turned down, and only while a sibilant is present, so the
overall brightness stays. The signal is split with a zero-phase linear-phase FIR into band + rest (rest = x - band, perfect
reconstruction); a 5 ms detector compares band level with full-band level ("band share"). Per speaker the threshold is
calibrated so the sibilant peaks (top `peak_pct` % of band-share frames while that speaker talks) get `target_gr_db` of
reduction on median, never more than `max_gr_db`. Speaker per frame comes from the two voice stems (A1 guest / A2 host).
The Auphonic mix is not a linear sum of its track outputs (leveller/limiter; residual -15..-22 dB), so the v2 master is
de-essed directly with the per-speaker detector; the stems get the same treatment for the timeline's A1/A2.
Writes <name>_v2_deess.flac next to v1 (v1 untouched) + deess.json with per-speaker measurements."""
from __future__ import annotations
import os
import numpy as np
import soundfile as sf
from scipy.signal import firwin, oaconvolve
from .common import Config, run_stage, log, load_result, speaker_split, tc

HOP_S = 0.005


def split(x, sr, lo, hi, taps=1023, chunk_s=60):
    h = firwin(taps, [lo, hi], pass_zero=False, fs=sr).astype(np.float32)
    n, pad, C = len(x), taps, int(chunk_s * sr)
    band = np.empty_like(x)
    for a in range(0, n, C):
        b = min(n, a + C)
        s0, s1 = max(0, a - pad), min(n, b + pad)
        y = oaconvolve(x[s0:s1], h, mode="same")
        band[a:b] = y[a - s0: a - s0 + (b - a)]
    return band, x - band


def frames_db(x, hop):
    n = len(x) // hop
    return 10 * np.log10((x[: n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1) + 1e-12)


def band_db(x, sr, lo, hi, hop):
    h = firwin(1023, [lo, hi], pass_zero=False, fs=sr).astype(np.float32)
    return frames_db(oaconvolve(x, h, mode="same"), hop)


def gr_curve(share, thr, slope, max_gr):
    return np.clip((share - thr) * slope, 0, max_gr)


def calibrate(share, mask, peak_pct, target, slope, max_gr):
    s = share[mask]
    if len(s) < 200:
        return None, {}
    pk = s >= np.percentile(s, 100 - peak_pct)
    lo, hi = float(np.percentile(s, 50)), float(s.max())
    for _ in range(40):
        thr = (lo + hi) / 2
        med = float(np.median(gr_curve(s[pk], thr, slope, max_gr)))
        lo, hi = (thr, hi) if med > target else (lo, thr)
    return thr, {"peak_frames": int(pk.sum()), "share_p50": round(float(np.percentile(s, 50)), 1),
                 "share_peak_min": round(float(s[pk].min()), 1)}


def smooth(gr, attack_f=1, release_s=0.035):
    # look-ahead/attack: running max over attack_f frames ahead and behind; release: one-pole decay
    g = gr.copy()
    for k in range(1, attack_f + 1):
        g[:-k] = np.maximum(g[:-k], gr[k:])
    a = np.exp(-HOP_S / release_s)
    out = np.empty_like(g); prev = 0.0
    for i, v in enumerate(g):            # 1M frames/90 min: fine in pure python? use vectorised fallback below
        prev = v if v > prev else prev * a
        out[i] = prev
    return out


def _smooth_fast(gr, attack_f=1, release_s=0.035):
    try:
        from scipy.signal import lfilter
    except Exception:
        return smooth(gr, attack_f, release_s)
    g = gr.copy()
    for k in range(1, attack_f + 1):
        g[:-k] = np.maximum(g[:-k], gr[k:])
    # peak-hold with exponential release, iterated (exact for the envelope of max(g, decayed past))
    a = np.exp(-HOP_S / release_s)
    out = g.copy()
    for _ in range(6):
        dec = lfilter([0, a], [1], out)          # a * out[n-1]
        out = np.maximum(g, dec)
    return out


def _run(cfg: Config, dp: dict):
    sr = 48000
    hop = int(HOP_S * sr)
    lo, hi = dp.get("band_hz", [4800, 10000])
    mlo, mhi = dp.get("measure_hz", [5000, 9000])
    slope = float(dp.get("slope_db_per_db", 1.0))   # dB of reduction per dB the band share is above threshold
    target, max_gr, peak_pct = float(dp.get("target_gr_db", 4.0)), float(dp.get("max_gr_db", 6.0)), float(dp.get("peak_pct", 3.0))
    files = {k: cfg.p(v) for k, v in dp["files"].items()}          # mix / guest / host (v1)
    outs = {k: v.replace("_v1.flac", "_v2_deess.flac") for k, v in files.items()}
    X = {k: sf.read(v, dtype="float32")[0] for k, v in files.items()}
    X = {k: (v.mean(1) if v.ndim > 1 else v) for k, v in X.items()}
    n = min(len(v) for v in X.values())
    lg, lh = frames_db(X["guest"][:n], hop), frames_db(X["host"][:n], hop)
    tau, *_ = speaker_split(lg, lh)
    res, L = {"tau_db": tau, "band_hz": [lo, hi], "measure_hz": [mlo, mhi], "files": {}, "speakers": {}}, []
    L.append(f"# deess: split-band {lo}-{hi} Hz, slope {slope} dB/dB, target {target} dB on the top {peak_pct}% sibilant frames, max {max_gr} dB")
    for key in ("mix", "guest", "host"):
        x = X[key][:n]
        band, rest = split(x, sr, lo, hi)
        lx, lb = frames_db(x, hop), frames_db(band, hop)
        share = lb - lx
        act = lx > max(float(np.percentile(lx, 10)) + 14, float(np.percentile(lx, 90)) - 24)
        who = np.where(lg - lh > tau, "guest", "host")[: len(share)]
        gr = np.zeros_like(share)
        cal = {}
        for spk in ("guest", "host"):
            if key != "mix" and spk != key:
                continue
            m = act & (who == spk) if key == "mix" else act
            thr, info = calibrate(share, m, peak_pct, target, slope, max_gr)
            if thr is None:
                continue
            g = gr_curve(share, thr, slope, max_gr)
            sel = (who == spk) if key == "mix" else np.ones_like(act)
            gr = np.where(sel, np.maximum(gr, g), gr)
            cal[spk] = dict(info, thr_share_db=round(thr, 2))
        gs = _smooth_fast(gr, release_s=float(dp.get('release_s', 0.025)))
        gain = 10 ** (-np.repeat(gs, hop) / 20).astype(np.float32)
        gain = np.concatenate([gain, np.ones(n - len(gain), np.float32)])
        y = rest + band * gain
        sf.write(outs[key], y, sr, subtype="PCM_24")
        # measurement on the measure band (5-9 kHz) per speaker: sibilant peaks and all speech
        mb0, mb1 = band_db(x, sr, mlo, mhi, hop), band_db(y, sr, mlo, mhi, hop)
        ly = frames_db(y, hop)
        meas = {}
        for spk in ("guest", "host"):
            m = act & (who == spk) if key == "mix" else (act if spk == key else None)
            if m is None or m.sum() < 200:
                continue
            pk = m & (share >= np.percentile(share[m], 100 - peak_pct))
            e0 = lambda v, mm: 10 * np.log10(np.mean(10 ** (v[mm] / 10)) + 1e-12)
            meas[spk] = {"sib_peaks_5_9k_db_v1": round(e0(mb0, pk), 2), "sib_peaks_5_9k_db_v2": round(e0(mb1, pk), 2),
                         "sib_peak_reduction_db": round(e0(mb0, pk) - e0(mb1, pk), 2),
                         "gr_on_peaks_median_db": round(float(np.median(gs[pk])), 2), "gr_on_peaks_p95_db": round(float(np.percentile(gs[pk], 95)), 2),
                         "speech_5_9k_change_db": round(e0(mb1, m) - e0(mb0, m), 2),
                         "nonsib_5_9k_median_change_db": round(float(np.median((mb1 - mb0)[m & (gs < 0.1)])), 2),
                         "speech_fullband_change_db": round(e0(ly, m) - e0(lx, m), 2),
                         "share_of_speech_time_reduced_gt1db": round(float((gs[m] > 1).mean()), 4)}
        pk_v1, pk_v2 = float(np.abs(x).max()), float(np.abs(y).max())
        res["files"][key] = {"in": files[key], "out": outs[key], "cal": cal, "meas": meas,
                             "peak_dbfs": [round(20 * np.log10(pk_v1), 2), round(20 * np.log10(pk_v2), 2)]}
        if key == "mix":
            res["gr_mix_frames"] = None
            np.save(cfg.outp("deess_gr_mix.npy"), gs.astype(np.float16))
            np.save(cfg.outp("deess_share_mix.npy"), np.stack([share, lx]).astype(np.float16))
            np.save(cfg.outp("deess_who.npy"), (who == "guest"))
        for spk, mm in meas.items():
            L.append(f"- {key}/{spk}: sibilant peaks 5-9 kHz {mm['sib_peaks_5_9k_db_v1']:.1f} -> {mm['sib_peaks_5_9k_db_v2']:.1f} dB "
                     f"(-{mm['sib_peak_reduction_db']:.1f} dB; GR median {mm['gr_on_peaks_median_db']:.1f}, p95 {mm['gr_on_peaks_p95_db']:.1f}); "
                     f"brightness outside sibilants {mm['nonsib_5_9k_median_change_db']:+.2f} dB, all speech 5-9 kHz energy {mm['speech_5_9k_change_db']:+.2f} dB, full band {mm['speech_fullband_change_db']:+.2f} dB; "
                     f"{100 * mm['share_of_speech_time_reduced_gt1db']:.1f}% of speech time touched >1 dB")
        log("deess", key, "->", outs[key])
    L.append("- outputs: " + ", ".join(os.path.basename(v) for v in outs.values()) + " (v1 kept)")
    L.append("FLAGS: none")
    return res, L


def run(cfg: Config, force=False):
    dp = cfg.get("deess", default=None)
    if not dp:
        raise SystemExit("episode.yaml needs a `deess:` section (files: mix/guest/host v1 flacs)")
    ins = [cfg.p(v) for v in dp["files"].values()]
    run_stage(cfg, "deess", lambda: _run(cfg, dp), dp, ins, force)
