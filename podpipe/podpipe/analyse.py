"""Stage `analyse`: levels, noise floor, cross-bleed, speaking shares, long pauses, level drift per block and
phrase-level loudness outliers (gated speech only; without a gate most flagged 'jumps' are false positives, so the gate
and the 3.5 dB / 1.2 s thresholds matter). Everything runs on the 16 kHz cache + exact peaks from the WAVs."""
from __future__ import annotations
import json, os
import numpy as np
from scipy.ndimage import binary_closing, label
from scipy.signal import welch
from .common import Config, speaker_split, ensure_cache, load_f32, frame_db, run_stage, log, tc, CACHE_SR, load_result

PROB = {"guest": 1, "host": 2}


def exact_peaks(path: str, nch: int | None = None):
    """Exact sample peak + RMS (dBFS) per WAV file channel; the channel count is read from the file (1..N)."""
    import soundfile as sf
    info = sf.info(path)
    nch = int(info.channels)
    pk = np.zeros(nch); ss = np.zeros(nch); n = 0
    for blk in sf.blocks(path, blocksize=int(info.samplerate) * 30, dtype="float32", always_2d=True):
        pk = np.maximum(pk, np.abs(blk).max(0)); ss += (blk.astype(np.float64) ** 2).sum(0); n += len(blk)
    return 20 * np.log10(pk + 1e-12), 10 * np.log10(ss / max(n, 1) + 1e-20)


def hum_peaks(x: np.ndarray, quiet_mask: np.ndarray, hop: int):
    idx = np.flatnonzero(quiet_mask)[:1200]          # up to 120 s of quiet frames
    if len(idx) < 50:
        return []
    seg = np.concatenate([x[i * hop:(i + 1) * hop] for i in idx]).astype(np.float64)
    f, p = welch(seg, fs=CACHE_SR, nperseg=16384)
    db = 10 * np.log10(p + 1e-30)
    out = []
    for lo, hi in ((30, 400),):
        m = (f >= lo) & (f <= hi)
        ff, dd = f[m], db[m]
        from scipy.ndimage import median_filter
        base = median_filter(dd, size=81)
        prom = dd - base
        for k in np.argsort(-prom)[:3]:
            if prom[k] > 8:
                out.append({"hz": round(float(ff[k]), 1), "prominence_db": round(float(prom[k]), 1)})
    return out


def blocks_stat(lv, active, block_s, fs=10):
    n = int(block_s * fs)
    rows = []
    for i in range(0, len(lv) - n // 2, n):
        seg, act = lv[i:i + n], active[i:i + n]
        rows.append({"t": i / fs, "speech_med_db": float(np.median(seg[act])) if act.sum() > 30 else None,
                     "floor_p10_db": float(np.percentile(seg, 10)), "partial": bool(len(seg) < 0.8 * n)})
    return rows


def run(cfg: Config, force=False):
    ap = cfg.get("analyse", default={})
    ins = [cfg.p(s["mixpre"]) for s in cfg.sessions.values() if s.get("mixpre")]
    tr = cfg.outp("transcribe.json")
    if os.path.exists(tr):
        ins.append(tr)
    run_stage(cfg, "analyse", lambda: _run(cfg, ap), {"a": ap, "people": cfg.people_fp}, ins, force)


def _f(x):
    return 'n/a' if x is None else f'{x:.1f}'


def _session(cfg, nm, s, ap, transcript):
    fs = round(1 / float(ap.get("frame_s", 0.1)))
    hop = CACHE_SR // fs
    cache = ensure_cache(cfg, nm)
    X = {k: load_f32(cache[k]) for k in ("mix", "guest", "host")}
    LV = {k: frame_db(v, hop) for k, v in X.items()}
    n = min(len(v) for v in LV.values())
    LV = {k: v[:n] for k, v in LV.items()}
    r = {"duration_s": n / fs}
    peaks, rms = exact_peaks(cfg.p(s["mixpre"]))
    names = {"mix": (0, 1), "guest": (cfg.chan("guest") - 1,), "host": (cfg.chan("host") - 1,)}
    nch = len(peaks)
    gi, hi = cfg.chan("guest") - 1, cfg.chan("host") - 1
    if not (0 <= gi < nch and 0 <= hi < nch):
        raise SystemExit(f"{s['mixpre']}: {nch} channels, but guest/host are mapped to WAV file channels {gi + 1}/{hi + 1}")
    mL, mR = 0, (1 if nch >= 2 else 0)
    r["wav"] = {"channels": nch, "peak_dbfs": {"guest": float(peaks[gi]), "host": float(peaks[hi]),
                               "mixL": float(peaks[mL]), "mixR": float(peaks[mR])},
                "rms_dbfs_overall": {"guest": float(rms[gi]), "host": float(rms[hi]),
                                     "mixL": float(rms[mL]), "mixR": float(rms[mR])},
                "per_channel_peak_dbfs": [round(float(x), 2) for x in peaks],
                "per_channel_rms_dbfs": [round(float(x), 2) for x in rms]}
    only = s.get("only")
    # speech gate thresholds: max(p10+14, p90-24)
    p10 = {k: float(np.percentile(LV[k], 10)) for k in LV}
    p90 = {k: float(np.percentile(LV[k], 90)) for k in LV}
    thr = {k: max(p10[k] + 14, p90[k] - 24) for k in LV}
    rel = {k: LV[k] - p90[k] for k in ("guest", "host")}
    actG, actH = LV["guest"] > thr["guest"], LV["host"] > thr["host"]
    tau, c_host, c_guest, _ = speaker_split(LV["guest"], LV["host"]) if not only else (0.0, -10.0, 10.0, 0)
    dd = LV["guest"] - LV["host"]
    cls = np.zeros(n, int)
    if only:
        cls[LV[only] > thr[only]] = PROB[only]
    else:
        either = actG | actH
        cls[either & (dd > tau)] = 1
        cls[either & (dd <= tau)] = 2
        cls[actG & actH & (np.abs(dd - tau) < 4)] = 3     # both active and no clear winner
    r["speaker_split"] = {"tau_db": tau, "host_cluster_db": c_host, "guest_cluster_db": c_guest}
    speech = cls > 0
    # --- noise floor: both ISOs in frames where the MIX bus is quiet (nobody talks)
    qmask = LV["mix"] <= np.percentile(LV["mix"], 10) + 3
    floor = {k: float(np.median(LV[k][qmask])) for k in ("guest", "host", "mix")}
    floor_p5 = {k: float(np.percentile(LV[k], 5)) for k in ("guest", "host")}
    spm = {"guest": float(np.median(LV["guest"][cls == 1])) if (cls == 1).sum() > 20 else None,
           "host": float(np.median(LV["host"][cls == 2])) if (cls == 2).sum() > 20 else None}
    r["levels"] = {"frame_s": 1 / fs, "floor_dbfs_quiet_frames": floor, "floor_p5_dbfs": floor_p5,
                   "speech_median_dbfs": spm, "p90_dbfs": p90,
                   "snr_db": {k: (spm[k] - floor[k]) if spm[k] is not None else None for k in spm},
                   "needed_gain_db_to_-20dBFS_speech": {k: (-20 - spm[k]) if spm[k] is not None else None for k in spm},
                   "floor_after_gain_dbfs": {k: (floor[k] + (-20 - spm[k])) if spm[k] is not None else None for k in spm}}
    # --- peaks: speech peak level (p99.5 of 100 ms block maxima in own-speaker frames) + loudest transient events
    bm = {k: np.abs(X[k][: n * hop].reshape(n, hop)).max(1) for k in ("guest", "host")}
    sp_peak, events = {}, {}
    for k in ("guest", "host"):
        m_ = cls == PROB[k]
        sp_peak[k] = float(20 * np.log10(np.percentile(bm[k][m_], 99.5) + 1e-12)) if m_.sum() > 20 else None
        ev, used = [], []
        for i in np.argsort(-bm[k])[:200]:
            if all(abs(i - u) > 50 for u in used):
                used.append(i); ev.append({"t": float(i / fs), "peak_dbfs": float(20 * np.log10(bm[k][i] + 1e-12))})
            if len(ev) >= 3:
                break
        events[k] = ev
    r["levels"]["speech_peak_p995_dbfs"] = sp_peak
    r["levels"]["extra_gain_possible_db_to_-10dBFS_speech_peaks"] = {k: (-10 - v) if v is not None else None for k, v in sp_peak.items()}
    r["levels"]["loudest_transients"] = events
    r["hum"] = {k: hum_peaks(X[k], qmask, hop) for k in ("guest", "host")}
    # --- speaking shares, pauses
    tot = n / fs
    r["shares"] = {"guest": float((cls == 1).sum() / fs / tot), "host": float((cls == 2).sum() / fs / tot),
                   "crosstalk": float((cls == 3).sum() / fs / tot), "silence": float((cls == 0).sum() / fs / tot)}
    closed = binary_closing(speech, structure=np.ones(3, bool))
    lab, nl = label(~closed)
    pmin = float(ap.get("pause_min_s", 2.5))
    pauses = []
    for i in range(1, nl + 1):
        idx = np.flatnonzero(lab == i)
        d = len(idx) / fs
        if d >= pmin and idx[0] > 0 and idx[-1] < n - 1:
            pauses.append({"t": idx[0] / fs, "dur_s": d})
    r["pauses"] = {"count": len(pauses), "min_s": pmin, "longest": sorted(pauses, key=lambda p: -p["dur_s"])[:15]}
    # --- cross-bleed
    bleed = {}
    if not only:
        ref_g = cls == 1; ref_h = cls == 2
        if transcript:  # use transcript: frames strictly inside one speaker's segments, >=0.5 s away from the other's
            pure = {"guest": np.zeros(n, bool), "host": np.zeros(n, bool)}
            segs = transcript["segments"]
            for sg in segs:
                a, b = int(sg["start"] * fs), int(sg["end"] * fs)
                pure[sg["spk"]][a:b] = True
            for who, oth in (("guest", "host"), ("host", "guest")):
                near = binary_closing(pure[oth], structure=np.ones(int(1.0 * fs) + 1, bool))
                pure[who] &= ~near
            ref_g, ref_h = pure["guest"], pure["host"]
        for src, dst, m in (("guest", "host", ref_g), ("host", "guest", ref_h)):
            m = m & (LV[src] > thr[src] + 6)
            if m.sum() < 100:
                bleed[f"{src}_into_{dst}"] = None
                continue
            d = LV[dst][m] - LV[src][m]
            at_floor = float(np.mean(LV[dst][m] < floor[dst] + 3))
            bleed[f"{src}_into_{dst}"] = {"frames": int(m.sum()), "median_db": float(np.median(d)), "p10_db": float(np.percentile(d, 10)),
                                          "p90_db": float(np.percentile(d, 90)), "share_at_noise_floor": at_floor,
                                          "isolation_db": float(-np.median(d)), "method": "transcript" if transcript else "energy"}
        sep = np.abs(dd - tau)[speech]
        r["separation"] = {"frames_gt_6db_apart": float((sep > 6).mean()), "median_db": float(np.median(sep))}
    r["bleed"] = bleed
    # --- level drift / floor per 5-min block (gain changes)
    r["blocks_5min"] = {w: blocks_stat(LV[w], (cls == PROB[w]), 300) for w in ("guest", "host") if not (only and w != only)}
    # --- phrase outliers (units: transcript segments if available, else energy runs); gated speech only
    ph_all = []
    pmin = float(ap.get("phrase_min_s", 2.5))
    if transcript:
        for sg in transcript["segments"]:
            who = sg["spk"]
            if sg.get("cross") or sg["end"] - sg["start"] < pmin:
                continue
            i0, i1 = int(sg["start"] * fs), int(sg["end"] * fs)
            fr = LV[who][i0:i1]
            fr = fr[fr > thr[who]]
            if len(fr) < 5:
                continue
            ph_all.append({"spk": who, "t": float(sg["start"]), "dur_s": sg["end"] - sg["start"],
                           "level_db": float(10 * np.log10((10 ** (fr / 10)).mean())), "text": sg["text"][:90]})
    else:
        gap = int(float(ap.get("phrase_gap_s", 0.4)) * fs)
        for who in (["host"] if only == "host" else ["guest"] if only == "guest" else ["guest", "host"]):
            c = PROB[who]
            act = (cls == c) | (cls == 3)
            cl = binary_closing(act, structure=np.ones(gap + 1, bool))
            lab2, n2 = label(cl)
            for i in range(1, n2 + 1):
                idx = np.flatnonzero(lab2 == i)
                if len(idx) / fs < pmin:
                    continue
                cc = cls[idx]
                if (cc == 3).mean() > 0.4:
                    continue
                a_idx = idx[(cc == c)]
                if len(a_idx) < 5:
                    continue
                L = 10 * np.log10((10 ** (LV[who][a_idx] / 10)).mean())
                ph_all.append({"spk": who, "t": float(idx[0] / fs), "dur_s": len(idx) / fs, "level_db": float(L)})
    out = []
    for who in ("guest", "host"):
        ph = [p for p in ph_all if p["spk"] == who]
        lv_ = np.array([p["level_db"] for p in ph])
        for k, p in enumerate(ph):
            nb = [j for j in range(max(0, k - 14), min(len(ph), k + 15)) if j != k]
            if len(nb) < 5:
                continue
            med = float(np.median(lv_[nb]))
            d = p["level_db"] - med
            if abs(d) >= float(ap.get("outlier_db", 4.0)):
                out.append({**p, "local_median_db": med, "delta_db": d})
    out.sort(key=lambda o: -abs(o["delta_db"]))
    r["phrases"] = {"unit": "transcript_segments" if transcript else "energy_runs", "min_s": pmin, "count": len(ph_all), "outliers": out[:30], "outlier_count": len(out)}
    # warm-up: host speech level comparison is done by caller (intro vs conversation)
    return r


def _run(cfg: Config, ap: dict):
    res = {"sessions": {}}
    flags, L = [], [f"# analyse {cfg.raw['episode']} (dBFS, 100 ms frames, 16 kHz cache; mix time)"]
    for nm, s in cfg.sessions.items():
        if not s.get("mixpre"):
            continue
        tpath = cfg.outp(f"transcript_{nm}.json")
        transcript = json.load(open(tpath, encoding="utf8")) if os.path.exists(tpath) else None
        log(f"analyse {nm} (transcript: {'yes' if transcript else 'no'})")
        r = _session(cfg, nm, s, ap, transcript)
        res["sessions"][nm] = r
    # cross-session: host speech level
    conv, intro = res["sessions"].get("conversation"), res["sessions"].get("intro")
    if conv and intro:
        a, b = conv["levels"]["speech_median_dbfs"]["host"], intro["levels"]["speech_median_dbfs"]["host"]
        if a is not None and b is not None:
            res["host_level_intro_minus_conversation_db"] = b - a
    for nm, r in res["sessions"].items():
        lv, w, ph = r["levels"], r["wav"], r["phrases"]
        L.append(f"## {nm} ({tc(r['duration_s'])})")
        L.append(f"- WAV peak dBFS guest {w['peak_dbfs']['guest']:.1f} / host {w['peak_dbfs']['host']:.1f} / mixL {w['peak_dbfs']['mixL']:.1f}; "
                 f"speech p99.5 peak guest {_f(lv['speech_peak_p995_dbfs']['guest'])} / host {_f(lv['speech_peak_p995_dbfs']['host'])}")
        for k in ("guest", "host"):
            if lv["speech_median_dbfs"][k] is None:
                continue
            ex = lv["extra_gain_possible_db_to_-10dBFS_speech_peaks"][k]
            L.append(f"- {k}: speech median {lv['speech_median_dbfs'][k]:.1f}, floor {lv['floor_dbfs_quiet_frames'][k]:.1f}, SNR {lv['snr_db'][k]:.0f} dB; "
                     f"gain to -20 dBFS {lv['needed_gain_db_to_-20dBFS_speech'][k]:+.0f} dB (floor then {lv['floor_after_gain_dbfs'][k]:.0f}); "
                     f"could be +{ex:.0f} dB hotter on set")
        tr = [f"{k} {v[0]['peak_dbfs']:.0f} dBFS @{tc(v[0]['t'])}" for k, v in lv["loudest_transients"].items() if v]
        hum = [f"{k} " + ",".join(f"{x['hz']:.0f}Hz(+{x['prominence_db']:.0f})" for x in v) for k, v in r["hum"].items() if v]
        L.append("- loudest transients: " + "; ".join(tr) + ("; tonal: " + "; ".join(hum) if hum else ""))
        bl = []
        for k, b_ in r["bleed"].items():
            if b_:
                bl.append(f"{k.replace('_into_', '->')} {b_['isolation_db']:.0f} dB (p10-p90 {-b_['p90_db']:.0f}..{-b_['p10_db']:.0f}, {b_['method']})")
                if b_["isolation_db"] < 15:
                    flags.append(f"{nm}: {k} bleed only {b_['isolation_db']:.0f} dB isolation, energy switching needs hysteresis")
        sh = r["shares"]
        L.append("- " + ("bleed " + "; ".join(bl) + "; " if bl else "") + (f"separation {r['separation']['frames_gt_6db_apart'] * 100:.0f}% frames >6 dB apart; " if "separation" in r else "")
                 + f"shares G {sh['guest'] * 100:.0f}% H {sh['host'] * 100:.0f}% cross {sh['crosstalk'] * 100:.0f}% silence {sh['silence'] * 100:.0f}%; "
                 + f"pauses>{r['pauses']['min_s']}s: {r['pauses']['count']}" + (f" (max {r['pauses']['longest'][0]['dur_s']:.1f}s @{tc(r['pauses']['longest'][0]['t'])})" if r['pauses']['longest'] else ""))
        bs = []
        for wk, rows in r["blocks_5min"].items():
            med = [x["speech_med_db"] for x in rows if x["speech_med_db"] is not None and not x.get("partial")]
            fl = [x["floor_p10_db"] for x in rows]
            if med:
                bs.append(f"{wk} speech {min(med):.1f}..{max(med):.1f} (span {max(med) - min(med):.1f}), floor {min(fl):.0f}..{max(fl):.0f}")
                if max(med) - min(med) > 4:
                    flags.append(f"{nm}/{wk}: speech level varies {max(med) - min(med):.1f} dB across 5-min blocks (gain change?)")
        if bs:
            L.append("- 5-min blocks dB: " + "; ".join(bs))
        L.append(f"- phrase loudness ({ph['unit']}, >= {ph['min_s']}s, >= {ap.get('outlier_db', 4.0)} dB off local median): {ph['outlier_count']}/{ph['count']}"
                 + (": " + "; ".join(f"{tc(o['t'])} {o['spk'][0].upper()} {o['dur_s']:.0f}s {o['delta_db']:+.1f}" for o in ph["outliers"][:5]) if ph["outliers"] else ""))
        if ph["count"] and ph["outlier_count"] / ph["count"] > 0.1:
            flags.append(f"{nm}: {ph['outlier_count']}/{ph['count']} phrases flagged: threshold too tight / unstable levels, do not act on single items")
    if "host_level_intro_minus_conversation_db" in res:
        L.append(f"- host speech level intro minus conversation: {res['host_level_intro_minus_conversation_db']:+.1f} dB")
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L
