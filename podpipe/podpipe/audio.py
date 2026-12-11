"""Stage `audio`: episode stems for Auphonic. Layout (from episode.yaml `audio.layout`) concatenates session
ranges on one stem timeline; per ISO: gain, high-pass, optional hum notch (guest), soxr 44.1->48 kHz,
peak-safety limiter (only rare transients), FLAC 24-bit mono. Raw WAVs are only read. Measures level, floor
and hum before/after. The Auphonic upload itself is `podpipe auphonic` (key from $AUPHONIC_API_KEY or the macOS Keychain)."""
from __future__ import annotations
import os
import numpy as np
from scipy.signal import welch, resample_poly
from .common import (Config, run_stage, log, tc, run as sh, load_result, ensure_cache, load_f32, frame_db, CACHE_SR, _fsig,
                     require_free_space, check_mounted)

DEFAULT_LAYOUT = [{"session": "conversation"}]


def layout_parts(cfg, lay):
    """-> list of {kind:'src'|'gap', session, from, to, ep_from, ep_to}"""
    parts, t = [], 0.0
    for it in lay:
        if "gap_s" in it:
            parts.append({"kind": "gap", "from": 0, "to": it["gap_s"], "ep_from": t, "ep_to": t + it["gap_s"]})
            t += it["gap_s"]
            continue
        s = cfg.sessions[it["session"]]
        dur = float(it.get("to") or 0) or None
        if dur is None:
            import soundfile as sf
            dur = sf.info(cfg.p(s["mixpre"])).duration
        a = float(it.get("from", 0.0))
        parts.append({"kind": "src", "session": it["session"], "from": a, "to": dur, "ep_from": t, "ep_to": t + dur - a,
                      "mute": it.get("mute", [])})
        t += dur - a
    return parts


def _filters(who, ap, gain_db):
    f = [f"volume={gain_db:.2f}dB"]
    hp = float(ap.get("highpass_hz", 80))
    for _ in range(int(ap.get("highpass_stages", 2))):
        f.append(f"highpass=f={hp}:poles=2")
    for n in (ap.get("notch", {}) or {}).get(who, []):
        f.append(f"bandreject=f={n['f']}:width_type=h:w={n.get('w', 2)}")
    f.append("aresample=48000:resampler=swr:filter_size=128:phase_shift=12:cutoff=0.97:filter_type=kaiser:kaiser_beta=12")
    lim = float(ap.get("limit_dbfs", -1.0))
    f.append(f"alimiter=limit={10 ** (lim / 20):.4f}:attack=1:release=50:level=disabled:asc=0")
    return ",".join(f)


def _band_db(x, sr, lo, hi):
    f, p = welch(x.astype(np.float64), fs=sr, nperseg=min(len(x), sr * 4))
    m = (f >= lo) & (f <= hi)
    return float(10 * np.log10(p[m].sum() * (f[1] - f[0]) + 1e-30))


def _measure(cfg, parts, who, flac, gain_db, ap):
    """before (gain-adjusted original) vs after, on quiet frames and speech frames of the conversation part."""
    import soundfile as sf
    conv = next(p for p in parts if p["kind"] == "src" and not p.get("mute"))
    cache = ensure_cache(cfg, conv["session"])
    mix = frame_db(load_f32(cache["mix"]), CACHE_SR // 10)
    x = load_f32(cache[who])
    lv = frame_db(x, CACHE_SR // 10)
    i0, i1 = int(conv["from"] * 10), min(len(mix), int(conv["to"] * 10))
    q = np.flatnonzero(mix[i0:i1] <= np.percentile(mix[i0:i1], 10) + 3)[:1200] + i0
    sp = np.flatnonzero(lv[i0:i1] > np.percentile(lv[i0:i1], 80))[:6000] + i0
    y48, sr = sf.read(flac, dtype="float32")
    y = resample_poly(y48, 1, 3).astype(np.float32)          # 48k -> 16k for the same analysis
    g = 10 ** (gain_db / 20)

    def gather(sig, idx, src):   # src True: original timeline (mix time), else stem timeline
        hop = CACHE_SR // 10
        off = 0 if src else int(round((conv["ep_from"] - conv["from"]) * CACHE_SR))
        return np.concatenate([sig[i * hop + off:(i + 1) * hop + off] for i in idx if (i + 1) * hop + off <= len(sig)])
    out = {}
    for lab, src, sig in (("before", True, x * g), ("after", False, y)):
        qq, ss = gather(sig, q, src), gather(sig, sp, src)
        out[lab] = {"quiet_rms_dbfs": float(10 * np.log10(np.mean(qq.astype(np.float64) ** 2) + 1e-20)),
                    "speech_rms_dbfs": float(10 * np.log10(np.mean(ss.astype(np.float64) ** 2) + 1e-20)),
                    "hum_49_52_dbfs": _band_db(qq, CACHE_SR, 49, 52), "hum_99_102_dbfs": _band_db(qq, CACHE_SR, 99, 102),
                    "hum_149_152_dbfs": _band_db(qq, CACHE_SR, 149, 152), "band_200_4k_quiet_dbfs": _band_db(qq, CACHE_SR, 200, 4000)}
    out["peak_after_dbfs"] = float(20 * np.log10(np.abs(y48).max() + 1e-12))
    return out


def _run(cfg: Config, ap: dict):
    import soundfile as sf
    lay = ap.get("layout") or DEFAULT_LAYOUT
    for it in lay:
        if "session" in it and it["session"] not in cfg.sessions:
            raise SystemExit(f"audio.layout uses session '{it['session']}' but episode.yaml only has {sorted(cfg.sessions)}")
        if "session" in it and not cfg.sessions[it["session"]].get("mixpre"):
            raise SystemExit(f"session '{it['session']}' has no MixPre file (sessions.{it['session']}.mixpre); "
                             "the Auphonic stems are cut from the MixPre ISO channels")
    parts = layout_parts(cfg, lay)
    wd = os.path.expanduser(ap.get("work_dir") or os.path.join(cfg.get("tools", "work_dir", default="~/podpipe_work"), str(cfg.raw["episode"])))
    check_mounted(wd)
    os.makedirs(wd, exist_ok=True)
    # two 24-bit mono 48 kHz FLAC stems (~60% of PCM) + temp file
    require_free_space(wd, parts[-1]["ep_to"] * 48000 * 3 * 2 * 0.8 / 1e9 + 1, "the Auphonic stems")
    src_sr = int(sf.info(cfg.p(cfg.sessions[next(p for p in parts if p["kind"] == "src")["session"]]["mixpre"])).samplerate)
    an = load_result(cfg, "analyse")
    res = {"parts": parts, "work_dir": wd, "stems": {}, "measure": {}}
    L = [f"# audio {cfg.raw['episode']}: stems for Auphonic (48 kHz / 24-bit FLAC mono), stem time = layout below",
         "layout: " + " + ".join(f"{p['session']}[{tc(p['from'])}-{tc(p['to'])}]" + (f" mute {p['mute']}" if p.get('mute') else "")
                                 if p["kind"] == "src" else f"gap {p['to']}s" for p in parts) + f" = {tc(parts[-1]['ep_to'])}"]
    flags = []
    for who, tag in (("guest", "A1_GUEST"), ("host", "A2_HOST")):
        # gain: speech median -> target, capped so p99.5 speech peaks stay below limiter
        conv = next(p for p in parts if p["kind"] == "src" and not p.get("mute"))
        lv = an["sessions"][conv["session"]]["levels"]
        g_auto = float(ap.get("target_speech_dbfs", -30)) - lv["speech_median_dbfs"][who]
        g_cap = float(ap.get("limit_dbfs", -1.0)) - 3 - lv["speech_peak_p995_dbfs"][who]
        gain = float(ap.get("gain_db", {}).get(who)) if isinstance(ap.get("gain_db"), dict) and who in ap["gain_db"] else round(min(g_auto, g_cap), 1)
        ins, fc, k = [], [], 0
        for p in parts:
            if p["kind"] == "gap":
                fc.append(f"aevalsrc=0:d={p['to']}:s={src_sr}[p{k}]")
            else:
                s = cfg.sessions[p["session"]]
                path = cfg.p(s["mixpre"])
                if path not in ins:
                    ins.append(path)
                ii = ins.index(path)
                if who in p.get("mute", []):
                    fc.append(f"aevalsrc=0:d={p['to'] - p['from']:.6f}:s={src_sr}[p{k}]")
                else:
                    fc.append(f"[{ii}:a]pan=mono|c0=c{cfg.chan(who) - 1},atrim=start={p['from']:.6f}:end={p['to']:.6f},asetpts=N/SR/TB,"
                              f"aresample={src_sr}[p{k}]")
            k += 1
        fc.append("".join(f"[p{i}]" for i in range(k)) + f"concat=n={k}:v=0:a=1,{_filters(who, ap, gain)}[o]")
        out = os.path.join(wd, f"{tag}_{cfg.raw['episode']}.flac")
        cmd = ["ffmpeg", "-v", "error", "-y"]
        for pth in ins:
            cmd += ["-i", pth]
        cmd += ["-filter_complex", ";".join(fc), "-map", "[o]", "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24",
                "-ar", "48000", out + ".tmp.flac"]
        log(f"audio: rendering {tag} (gain {gain:+.1f} dB)")
        r = sh(cmd)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg stem failed: " + r.stderr[:800])
        os.replace(out + ".tmp.flac", out)
        # how many 100-ms blocks hit the limiter (original peak * gain above limit)
        import soundfile as sf
        hits, tot = 0, 0
        for p in parts:
            if p["kind"] != "src" or who in p.get("mute", []):
                continue
            with sf.SoundFile(cfg.p(cfg.sessions[p["session"]]["mixpre"])) as f:
                f.seek(int(p["from"] * f.samplerate))
                lim = 10 ** ((float(ap.get("limit_dbfs", -1.0)) - gain) / 20)
                left = int((p["to"] - p["from"]) * f.samplerate)
                while left > 0:
                    b = f.read(min(left, 441000), dtype="float32")
                    if len(b) == 0:
                        break
                    c = np.abs(b[:, cfg.chan(who) - 1])
                    n = len(c) // 4410
                    bm = c[: n * 4410].reshape(n, 4410).max(1)
                    hits += int((bm > lim).sum()); tot += n; left -= len(b)
        m = _measure(cfg, parts, who, out, gain, ap)
        info = sf.info(out)
        res["stems"][who] = {"file": out, "gain_db": gain, "gain_auto_db": round(g_auto, 1), "gain_cap_db": round(g_cap, 1),
                             "limiter_blocks_100ms": hits, "limiter_share": hits / max(tot, 1), "duration_s": info.duration,
                             "samplerate": info.samplerate, "subtype": info.subtype, "bytes": os.path.getsize(out), "src_sig": [_fsig(x) for x in ins]}
        res["measure"][who] = m
        b, a = m["before"], m["after"]
        L.append(f"- {tag}: gain {gain:+.1f} dB (auto {g_auto:+.1f}, peak cap {g_cap:+.1f}); limiter touched {hits} of {tot} 100-ms blocks "
                 f"({hits / max(tot, 1) * 100:.2f}%); {info.duration / 60:.1f} min, {os.path.getsize(out) / 1e6:.0f} MB")
        L.append(f"    speech {b['speech_rms_dbfs']:.1f} -> {a['speech_rms_dbfs']:.1f} dBFS; quiet floor {b['quiet_rms_dbfs']:.1f} -> {a['quiet_rms_dbfs']:.1f}; "
                 f"hum 50 Hz {b['hum_49_52_dbfs']:.1f} -> {a['hum_49_52_dbfs']:.1f} ({a['hum_49_52_dbfs'] - b['hum_49_52_dbfs']:+.1f} dB), "
                 f"100 Hz {a['hum_99_102_dbfs'] - b['hum_99_102_dbfs']:+.1f}, 150 Hz {a['hum_149_152_dbfs'] - b['hum_149_152_dbfs']:+.1f}; "
                 f"voice band in quiet frames {a['band_200_4k_quiet_dbfs'] - b['band_200_4k_quiet_dbfs']:+.1f} dB; peak {m['peak_after_dbfs']:.1f} dBFS")
        if hits / max(tot, 1) > 0.005:
            flags.append(f"{who}: limiter active on {hits / max(tot, 1) * 100:.1f}% of blocks, lower gain")
        if abs(info.duration - parts[-1]["ep_to"]) > 0.05:
            flags.append(f"{who}: stem length {info.duration:.3f}s != layout {parts[-1]['ep_to']:.3f}s")
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L


def run(cfg: Config, force=False):
    ap = cfg.get("audio", default={}) or {}
    ins = [cfg.p(s["mixpre"]) for s in cfg.sessions.values() if s.get("mixpre")] + [cfg.outp("analyse.json")]
    ap = dict(ap, layout=ap.get("layout") or DEFAULT_LAYOUT)
    run_stage(cfg, "audio", lambda: _run(cfg, ap), {"a": ap, "people": cfg.people_fp}, ins, force)
