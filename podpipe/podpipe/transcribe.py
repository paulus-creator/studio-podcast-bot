"""Stage `transcribe`: faster-whisper per ISO channel with word timestamps, bleed-aware speaker merge,
glossary, hallucination filter and a compact timecoded paragraph index.

Canonical time axis = MixPre time (the ISO WAVs). Video time comes from the `sync` offsets table."""
from __future__ import annotations
import collections, difflib, hashlib, json, os, re, time
import numpy as np
from .common import (Config, _fsig, speaker_split, ensure_cache, load_f32, frame_db, run_stage, log, tc, CACHE_SR, write_json, load_result)

# Whisper hallucinations on silence/music (only dropped when the whole segment is <= 8 words and matches)
HALLU_DE = [r"untertitel", r"amara\.org", r"vielen dank fürs zuschauen", r"zdf", r"\bswr\b", r"abonnier",
            r"bis zum nächsten mal", r"musik$", r"untertitelung"]
HALLU_EN = [r"subtitles? by", r"captions? by", r"transcri(bed|ption) by", r"thanks? (you )?for watching", r"please subscribe",
            r"like and subscribe", r"see you (in the )?next (time|video)", r"^\W*music\W*$", r"^\W*\[?(music|applause)\]?\W*$",
            r"www\.", r"♪"]
HALLU = HALLU_DE + HALLU_EN + [r"copyright", r"amara\.org"]


def threads() -> int:
    """All performance cores minus one for the system (Apple silicon 8-24 cores, Intel 4-16)."""
    return max(2, min(16, (os.cpu_count() or 4) - 1))
HOP = int(0.1 * CACHE_SR)


def norm_gain(x: np.ndarray, target_peak=0.7, max_db=50.0) -> tuple[np.ndarray, float]:
    pk = float(np.percentile(np.abs(x[:: 7]), 99.95)) + 1e-9
    g = min(target_peak / pk, 10 ** (max_db / 20))
    return (x * g).astype(np.float32), 20 * np.log10(g)


def chunk_bounds(x: np.ndarray, chunk_s: float) -> list[tuple[int, int]]:
    """Split at the quietest 100 ms frame within +-15 s of each nominal boundary (never mid-word)."""
    n = len(x)
    lv = frame_db(x, HOP)
    b = [0]
    t = chunk_s
    while t * CACHE_SR < n - 0.3 * chunk_s * CACHE_SR:
        i0, i1 = int((t - 15) * 10), int((t + 15) * 10)
        k = i0 + int(np.argmin(lv[i0:i1]))
        b.append(k * HOP)
        t = k / 10 + chunk_s
    b.append(n)
    return list(zip(b[:-1], b[1:]))


def transcribe_array(model, x, name, prompt, hotwords, chunk_s, beam, lang, words=True):
    segs_out, warn = [], []
    t0 = time.time()
    for ci, (a, b) in enumerate(chunk_bounds(x, chunk_s)):
        off = a / CACHE_SR
        chunk = x[a:b]
        got = None
        for ww in ([True, False] if words else [False]):
            try:
                kw = dict(language=lang, beam_size=beam, word_timestamps=ww, vad_filter=True,
                          vad_parameters=dict(min_silence_duration_ms=500, speech_pad_ms=200),
                          condition_on_previous_text=False)
                if prompt:
                    kw["initial_prompt"] = prompt
                if hotwords:
                    kw["hotwords"] = hotwords
                gen, _ = model.transcribe(chunk, **kw)
                got = [(s, ww) for s in gen]
                break
            except Exception as e:  # known faster-whisper IndexError in find_alignment -> retry without word timestamps
                warn.append(f"{name} chunk {ci}: word_timestamps={ww} failed ({type(e).__name__}: {str(e)[:60]})")
        for s, ww in got or []:
            segs_out.append({
                "start": round(s.start + off, 3), "end": round(s.end + off, 3), "text": s.text.strip(),
                "avg_logprob": round(float(s.avg_logprob), 3), "no_speech_prob": round(float(s.no_speech_prob), 3),
                "words_ok": bool(ww),
                "words": [{"w": w.word, "s": round(w.start + off, 3), "e": round(w.end + off, 3), "p": round(float(w.probability), 2)}
                          for w in (s.words or [])]})
        log(f"  {name}: chunk {ci + 1} [{tc(off)}-{tc(b / CACHE_SR)}] {len(segs_out)} segs, {time.time() - t0:.0f}s elapsed")
    return segs_out, warn


def is_halluc(seg) -> bool:
    t = seg["text"].lower().strip()
    return len(t.split()) <= 8 and any(re.search(p, t) for p in HALLU)


def fix_first_word(seg, max_gap=2.0):
    """Whisper sometimes pins the first word of a segment to the previous speech/chunk start (seen: 'Mein' at 1.9 s,
    next word at 48.7 s). Snap it to just before the second word."""
    w = seg.get("words") or []
    if len(w) >= 2 and w[1]["s"] - w[0]["e"] > max_gap:
        d = min(0.4, max(0.1, w[0]["e"] - w[0]["s"]))
        w[0]["s"], w[0]["e"] = round(w[1]["s"] - d, 2), round(w[1]["s"], 2)
        seg["start"] = w[0]["s"]
        seg["start_fixed"] = True
    return seg


def is_prompt_echo(seg, name_tokens) -> bool:
    """Segment made only of glossary name tokens with very low word confidence = prompt echo at a take end."""
    toks = [t.strip(".,;:!?").lower() for t in seg["text"].split()]
    if not toks or not all(t in name_tokens for t in toks):
        return False
    ps = [w.get("p", 1.0) for w in (seg.get("words") or [])]
    return (sum(ps) / len(ps) if ps else 0.0) < 0.3 or (seg["end"] - seg["start"]) < 0.5


def swiss(text: str) -> str:
    return text.replace("ß", "ss").replace("ẞ", "SS")


def apply_replace(text: str, rep: dict) -> str:
    for k, v in (rep or {}).items():
        text = re.sub(k[3:], v, text) if k.startswith("re:") else text.replace(k, v)
    return text


def merge_speakers(per_chan: dict, lv: dict, margin: float):
    """per_chan: {'guest': segs, 'host': segs}; lv: {'guest': dB frames, 'host': dB frames} (100 ms).
    A segment is kept only in the channel that is louder *relative to the session's speaker boundary*
    (tau from 2-means on guest-host dB difference), so bleed copies of the other speaker are dropped."""
    kept, dropped = [], 0
    tau = speaker_split(lv["guest"], lv["host"])[0] if len(per_chan) > 1 else 0.0
    n = min(len(lv["guest"]), len(lv["host"]))
    d_all = lv["guest"][:n] - lv["host"][:n]
    for who, segs in per_chan.items():
        for s in segs:
            i0, i1 = int(s["start"] * 10), max(int(s["end"] * 10), int(s["start"] * 10) + 1)
            dm = float(np.mean(d_all[i0:i1])) if i1 <= n else 0.0
            dom = (dm - tau) if who == "guest" else (tau - dm)
            if len(per_chan) == 1 or dom > margin:
                s2 = dict(s); s2["spk"] = who; s2["dom_db"] = round(dom, 1); s2["cross"] = bool(len(per_chan) > 1 and dom < 4)
                kept.append(s2)
            else:
                dropped += 1
    kept.sort(key=lambda s: s["start"])
    return kept, dropped


def paragraphs(segs, max_gap=2.0, max_len=75.0, back_words=3, back_dur=2.0):
    """Group diarized segments into paragraphs. Short interjections by the other speaker (<=3 words) do not break one."""
    def is_back(s, prev, nxt):
        return (len(s["text"].split()) <= back_words and s["end"] - s["start"] <= back_dur and prev and nxt
                and prev["spk"] == nxt["spk"] != s["spk"] and nxt["start"] - prev["end"] < 5)
    P, cur = [], None
    for i, s in enumerate(segs):
        nxt = segs[i + 1] if i + 1 < len(segs) else None
        back = is_back(s, segs[i - 1] if i else None, nxt)
        if cur and (back or (cur["spk"] == s["spk"] and s["start"] - max(cur["end"], cur["tail"]) <= max_gap and s["end"] - cur["start"] <= max_len)):
            if back:
                cur["backchannels"] += 1; cur["tail"] = s["end"]
            else:
                cur["segs"].append(s); cur["end"] = s["end"]; cur["tail"] = s["end"]
            continue
        if cur:
            P.append(cur)
        cur = {"spk": s["spk"], "start": s["start"], "end": s["end"], "tail": s["end"], "segs": [s], "backchannels": 0}
    if cur:
        P.append(cur)
    return P


def para_line(i, p, tag, fps_offset=None, W=110, T=50):
    text = " ".join(s["text"] for s in p["segs"])
    nw = len(text.split())
    snip = text if len(text) <= W + T + 15 else text[:W].rstrip() + " … " + text[-T:].lstrip()
    return f"P{i:03d} {tc(p['start'])}-{tc(p['end'])} {tag[p['spk']]} {int(p['end'] - p['start'])}s/{nw}w: {snip}"


def run(cfg: Config, force=False):
    tp = cfg.get("transcribe", default={})
    ins = [cfg.p(s["mixpre"]) for s in cfg.sessions.values() if s.get("mixpre")]
    params = {"t": tp, "g": {k: (cfg.get("glossary") or {}).get(k) for k in ("names", "extra_prompt", "replace")}, "people": cfg.people_fp, "sessions": {k: v.get("only") for k, v in cfg.sessions.items()}}
    run_stage(cfg, "transcribe", lambda: _run(cfg, tp), params, ins, force)


def speed_test(model_name="large-v3-turbo", seconds=60, audio=None, hours=1.5, language="en"):
    """Onboarding: download the model once (shows progress), transcribe `seconds` of audio, report realtime factor and an
    ETA for an episode of `hours` (two ISO channels). Returns a dict."""
    from faster_whisper import WhisperModel, download_model
    t0 = time.time()
    path = download_model(model_name)
    dl = time.time() - t0
    model = WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=threads())
    if audio:
        import subprocess
        b = subprocess.run(["ffmpeg", "-v", "error", "-ss", "60", "-t", str(seconds), "-i", audio, "-ac", "1", "-ar", str(CACHE_SR),
                            "-f", "f32le", "-"], capture_output=True).stdout
        x = np.frombuffer(b, np.float32)
    else:      # synthetic speech-like signal (only measures compute; real audio gives the better estimate)
        t = np.arange(int(seconds * CACHE_SR)) / CACHE_SR
        x = (0.1 * np.sin(2 * np.pi * 180 * t) * (np.sin(2 * np.pi * 3 * t) > 0)).astype(np.float32)
    if len(x) < CACHE_SR * 5:
        raise SystemExit(f"speed test: could not read audio from {audio}")
    t1 = time.time()
    segs, _ = model.transcribe(x, language=language, beam_size=5, word_timestamps=True, vad_filter=True)
    text = " ".join(s.text for s in segs)
    dt = time.time() - t1
    rtf = dt / (len(x) / CACHE_SR)
    eta_min = rtf * hours * 3600 * 2 / 60
    return {"model": model_name, "model_path": path, "download_or_check_s": round(dl, 1), "audio_s": round(len(x) / CACHE_SR, 1),
            "compute_s": round(dt, 1), "realtime_factor": round(rtf, 3), "threads": threads(),
            "eta_minutes_for_episode": round(eta_min), "episode_hours": hours, "sample_text": text[:200]}


def _run(cfg: Config, tp: dict):
    from faster_whisper import WhisperModel
    gl = cfg.get("glossary", default={}) or {}
    names = gl.get("names", [])
    host, guest = cfg.name("host"), cfg.name("guest")
    show = cfg.get("show", "name", default="") or ""
    if cfg.language == "de":
        ctx = f" Gespräch im Podcast «{show}» zwischen {host} und {guest}. Begriffe: "
    else:
        ctx = f" Conversation on the podcast «{show}» between {host} and {guest}. Terms: "
    prompt = (gl.get("extra_prompt", "") + ctx + ", ".join(names) + ".").strip()
    hot = " ".join(names)
    model = WhisperModel(tp.get("model", "large-v3-turbo"), device="cpu", compute_type=tp.get("compute_type", "int8"),
                         cpu_threads=int(tp.get("cpu_threads") or threads()))
    lang = cfg.language
    res = {"model": tp.get("model", "large-v3-turbo"), "prompt": prompt, "sessions": {}}
    L = [f"# transcribe {cfg.raw['episode']} ({res['model']}, int8, {lang}); time axis = MixPre time (video = mix + offset, see sync)"]
    flags, tag = [], {"guest": "G", "host": "H"}
    for nm, s in cfg.sessions.items():
        if not s.get("mixpre"):
            continue
        cache = ensure_cache(cfg, nm)
        chans = [s["only"]] if s.get("only") else ["guest", "host"]
        raw, gains, warns, lv = {}, {}, [], {}
        for who in ("guest", "host"):
            lv[who] = frame_db(load_f32(cache[who]), HOP)
        for who in chans:
            x = load_f32(cache[who])
            xn, g = norm_gain(x)
            gains[who] = round(float(g), 1)
            log(f"transcribe {nm}/{who}: {len(x) / CACHE_SR:.0f}s, gain +{g:.1f} dB")
            key = hashlib.sha1(json.dumps([res["model"], prompt, hot, tp.get("beam_size", 5), tp.get("chunk_s", 600), lang,
                                           _fsig(cfg.p(s["mixpre"])), who], default=str).encode()).hexdigest()[:12]
            rawp = os.path.join(cfg.cache_dir, f"raw_asr_{nm}_{who}.json")   # resume point: survives a crash in post-processing
            cached = json.load(open(rawp, encoding="utf8")) if os.path.exists(rawp) else None
            if cached and cached.get("key") == key:
                log(f"transcribe {nm}/{who}: using saved raw ASR ({len(cached['segments'])} segs)")
                segs, w = cached["segments"], cached.get("warnings", [])
            else:
                segs, w = transcribe_array(model, xn, f"{nm}/{who}", prompt, hot, float(tp.get("chunk_s", 600)),
                                           int(tp.get("beam_size", 5)), lang)
                write_json(rawp, {"key": key, "segments": segs, "warnings": w})
            raw[who] = segs; warns += w
        n_hal = 0
        for who in raw:
            before = len(raw[who])
            name_tokens = {t.lower() for n in (guest, host, *(gl.get("names") or [])) for t in n.split()}
            raw[who] = [fix_first_word(sg) for sg in raw[who] if not is_halluc(sg) and not is_prompt_echo(sg, name_tokens)]
            n_hal += before - len(raw[who])
        kept, n_bleed = merge_speakers(raw, lv, float(tp.get("merge_margin_db", 0.0)))
        rep = gl.get("replace", {})
        for sg in kept:
            sg["text_raw"] = sg["text"]
            sg["text"] = apply_replace(sg["text"], rep)
            if tp.get("swiss_orthography", cfg.swiss):
                sg["text"] = swiss(sg["text"])
                for w in sg.get("words") or []:
                    w["w"] = swiss(w["w"])
        # outputs
        base = f"transcript_{nm}"
        write_json(cfg.outp(base + ".json"), {"session": nm, "time_axis": "mixpre_s", "segments": kept})
        with open(cfg.outp(base + ".txt"), "w", encoding="utf8") as f:
            for sg in kept:
                f.write(f"[{tc(sg['start'])}.{int(sg['start'] % 1 * 10)}] {tag[sg['spk']]}{'*' if sg['cross'] else ''}: {sg['text']}\n")
        # stats
        st = {}
        for who in ("guest", "host"):
            ss = [sg for sg in kept if sg["spk"] == who]
            words = sum(len(sg["text"].split()) for sg in ss)
            dur = sum(sg["end"] - sg["start"] for sg in ss)
            st[who] = {"segments": len(ss), "words": words, "speech_s": round(dur, 1), "wpm": round(words / dur * 60) if dur else 0,
                       "low_conf_segments": sum(1 for sg in ss if sg["avg_logprob"] < -1.0),
                       "no_word_ts_segments": sum(1 for sg in ss if not sg["words_ok"])}
        info = {"channels_transcribed": chans, "gain_db": gains, "dropped_bleed_segments": n_bleed,
                "dropped_hallucinations": n_hal, "stats": st, "warnings": warns,
                "files": [base + ".json", base + ".txt"]}
        # intro: compare with an un-prompted run (does the glossary bias names?)
        dur_s = len(lv["host"]) / 10
        if dur_s <= float(tp.get("compare_no_prompt_max_s", 300)) and s.get("only"):
            who = s["only"]
            xn, _ = norm_gain(load_f32(cache[who]))
            sg2, _ = transcribe_array(model, xn, f"{nm}/{who}/noprompt", "", "", 600, 5, lang)
            info["noprompt_text"] = " ".join(x["text"] for x in sg2)
            info["prompt_text"] = " ".join(x["text"] for x in raw[who])
        # paragraph index (conversation-sized sessions)
        if nm == "conversation" or dur_s > 300:
            P = paragraphs(kept)
            lines = [f"# paragraph index {cfg.raw['episode']} {nm}: P### mix-time start-end speaker(G={guest}, H={host}) length/words: text",
                     "# mix time; video time = mix + offset (see sync_summary.md). '*' not used here; backchannels folded into paragraphs."]
            lines += [para_line(i, p, tag) for i, p in enumerate(P, 1)]
            with open(cfg.outp(f"paragraph_index_{nm}.txt"), "w", encoding="utf8") as f:
                f.write("\n".join(lines) + "\n")
            write_json(cfg.outp(f"paragraph_index_{nm}.json"), [{"id": i, "start": p["start"], "end": p["end"], "spk": p["spk"],
                       "backchannels": p["backchannels"], "text": " ".join(x["text"] for x in p["segs"])} for i, p in enumerate(P, 1)])
            info["paragraphs"] = len(P)
            info["files"] += [f"paragraph_index_{nm}.txt", f"paragraph_index_{nm}.json"]
            info["index_chars"] = sum(len(x) for x in lines)
        # name-variant scan (fuzzy tokens near each part of the guest/host names)
        toks = collections.Counter(w.strip(".,;:!?«»„“”()\"'").lower() for sg in kept for w in sg["text"].split())
        raw_toks = collections.Counter(w.strip(".,;:!?«»„“”()\"'").lower() for sg in kept for w in sg["text_raw"].split())
        variants = {}
        for part in [p for n in (guest, host) for p in n.split()]:
            for t, c in raw_toks.items():
                if len(t) >= 3 and difflib.SequenceMatcher(None, part.lower(), t).ratio() >= 0.75 and len(t) >= 4 and t[0] == part[0].lower():
                    variants.setdefault(part, {})[t] = c
        info["name_variants_in_raw_text"] = {k: dict(sorted(v.items(), key=lambda kv: -kv[1])[:8]) for k, v in variants.items()}
        res["sessions"][nm] = info
        L.append(f"## {nm}: segs G {st['guest']['segments']} / H {st['host']['segments']}; words G {st['guest']['words']} ({st['guest']['wpm']} wpm) / "
                 f"H {st['host']['words']} ({st['host']['wpm']} wpm); speech G {st['guest']['speech_s'] / 60:.1f} min / H {st['host']['speech_s'] / 60:.1f} min")
        L.append(f"   gain applied before ASR: {gains} dB; bleed-duplicates dropped {n_bleed}; hallucinations dropped {n_hal}; "
                 f"low-confidence segs G {st['guest']['low_conf_segments']} / H {st['host']['low_conf_segments']}; no-word-ts segs "
                 f"{st['guest']['no_word_ts_segments'] + st['host']['no_word_ts_segments']}")
        if "paragraphs" in info:
            L.append(f"   paragraph index: {info['paragraphs']} paragraphs, {info['index_chars']} chars (~{info['index_chars'] // 3.5 // 1000:.0f}k tokens) -> paragraph_index_{nm}.txt")
        if "noprompt_text" in info:
            L.append(f"   intro text (glossary prompt): {info['prompt_text'][:330]}")
            L.append(f"   intro text (no prompt):       {info['noprompt_text'][:330]}")
        for part, vv in info["name_variants_in_raw_text"].items():
            L.append(f"   name '{part}' raw variants: {vv}")
        if warns:
            flags += warns[:3]
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L
