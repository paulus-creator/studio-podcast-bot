"""Stage `camplan`: automatic multicam switching for the body (3 cams: guest, host, wide; also 2 cams: guest + host
without a wide, or wide + one close-up; 1 cam = one shot). Any frame rate: speaker energy is measured on the exact
video-frame grid (29.97/23.976 fps included, no drift). body.in_word_s missing -> derived from the transcript.
Energy-based speaker state on the ISO channels at 1 frame (40 ms) with a gain-independent boundary (tau),
Schmitt hysteresis + hold time against bleed, backchannel merge, anticipatory handoff cuts at the end of the
previous speaker's last word (transcript words), wide cutaways on long monologues / crosstalk, min shot length,
shot split at every per-camera offset step. Output: camplan.json (EDL) + edl_body.csv + short summary."""
from __future__ import annotations
import csv, math
import numpy as np
from .common import (Config, run_stage, log, tc, load_result, ensure_cache, load_f32, frame_db, frame_db_fps, speaker_split,
                     active_gate, CACHE_SR)
from .offsets import off_at


def snap_min(e, t, lo, hi, hop_s):
    """time of the energy minimum within [t+lo, t+hi] on frame energy e (hop_s)."""
    a, b = max(0, int((t + lo) / hop_s)), min(len(e) - 1, int((t + hi) / hop_s))
    if b <= a:
        return t
    return (a + int(np.argmin(e[a:b + 1]))) * hop_s + hop_s / 2


def speaker_state(lg, lh, tau, hyst, hold):
    n = len(lg)
    from scipy.ndimage import uniform_filter1d
    d = uniform_filter1d(lg - lh, 5)
    act = (lg > active_gate(lg)) | (lh > active_gate(lh))
    cand = np.full(n, -1)
    cand[act & (d > tau + hyst)] = 0      # guest
    cand[act & (d < tau - hyst)] = 1      # host
    st = np.zeros(n, int)
    cur = 0 if (cand[cand >= 0][:1] == 0).all() else 1
    run_c, run_start = -1, 0
    for i in range(n):
        c = cand[i]
        if c >= 0 and c != cur:
            if c != run_c:
                run_c, run_start = c, i
            if i - run_start + 1 >= hold:
                st[run_start:i + 1] = c
                cur = c
                run_c = -1
                continue
        elif c == cur:
            run_c = -1
        st[i] = cur
    both = act & (lg > active_gate(lg)) & (lh > active_gate(lh)) & (np.abs(d - tau) < 4)
    return st, both, d


def segments(st, hop_s):
    out, s = [], 0
    for i in range(1, len(st) + 1):
        if i == len(st) or st[i] != st[s]:
            out.append([s * hop_s, i * hop_s, int(st[s])]); s = i
    return out


def merge_short(segs, min_s):
    changed = True
    while changed:
        changed = False
        for i, sg in enumerate(segs):
            if sg[1] - sg[0] < min_s and 0 < i < len(segs) - 1:
                if segs[i - 1][2] == segs[i + 1][2]:
                    segs[i - 1][1] = segs[i + 1][1]; del segs[i:i + 2]
                else:
                    segs[i - 1][1] = sg[1]; del segs[i]
                changed = True
                break
    j = 0
    while j < len(segs) - 1:
        if segs[j][2] == segs[j + 1][2]:
            segs[j][1] = segs[j + 1][1]; del segs[j + 1]
        else:
            j += 1
    return segs


def auto_body_in(T, win_s=60.0, min_cover=0.5):
    """First word of the first segment that starts sustained conversation (>= min_cover speech in the next win_s)."""
    segs = sorted((s for s in T if s.get("words") or s.get("text")), key=lambda s: s["start"])
    for i, s in enumerate(segs):
        a = s["start"]
        cover = sum(max(0.0, min(x["end"], a + win_s) - max(x["start"], a)) for x in segs[i:i + 80] if x["start"] < a + win_s)
        if cover >= min_cover * win_s:
            w = s.get("words") or []
            return float(w[0]["s"] if w else a)
    return float(segs[0]["start"]) if segs else 0.0


def camera_map(subj: dict, vids: dict) -> dict:
    """subject (guest/host/both) -> camera role key; missing subjects fall back to the best available camera."""
    cam_of = {}
    for k, v in (subj or {}).items():
        if k in vids:
            cam_of.setdefault(v.get("shows") if isinstance(v, dict) else v, k)
    for r in vids:                                       # roles without a subjects entry: name = subject
        cam_of.setdefault("both" if r == "wide" else r, r)
    any_cam = next(iter(vids))
    for who in ("guest", "host", "both"):
        if who not in cam_of:
            cam_of[who] = cam_of.get("both") or any_cam if who != "both" else None
    return cam_of


def _run(cfg: Config, cp: dict):
    fps = cfg.fps
    hop_s = 1 / fps
    body = dict(cfg.get("body", default={}) or {})
    tr = load_result(cfg, "transcribe")
    import json
    T = json.load(open(cfg.outp("transcript_conversation.json"), encoding="utf8"))["segments"]
    offs = load_result(cfg, "offsets")["sessions"]["conversation"]
    cache = ensure_cache(cfg, "conversation")
    lg, lh = frame_db_fps(load_f32(cache["guest"]), CACHE_SR, cfg.fps_frac), frame_db_fps(load_f32(cache["host"]), CACHE_SR, cfg.fps_frac)
    n = min(len(lg), len(lh)); lg, lh = lg[:n], lh[:n]
    emix = np.maximum(lg, lh)
    words = {"guest": [], "host": []}
    for s in T:
        for w in s.get("words") or []:
            words[s["spk"]].append((w["s"], w["e"]))
    for k in words:
        words[k].sort()
    allw = sorted(words["guest"] + words["host"])
    # body in / out
    auto_in = body.get("in_word_s") in (None, "", "auto")
    if auto_in:
        body["in_word_s"] = auto_body_in(T)
        log(f"[camplan] body.in_word_s not set -> auto {body['in_word_s']:.2f} s (first sustained conversation); set it in episode.yaml to override")
    t_in = snap_min(emix, float(body["in_word_s"]) - float(body.get("pre_s", 0.18)), -0.06, 0.04, hop_s)
    if body.get("out_word_s"):
        t_out = float(body["out_word_s"])
    else:
        t_out = n * hop_s
    t_out = snap_min(emix, t_out + float(body.get("post_s", 0.6)), -0.1, 0.2, hop_s)
    a, b = int(round(t_in * fps)), int(round(t_out * fps))
    tau = speaker_split(lg[a:b], lh[a:b])[0]
    st, both, d = speaker_state(lg, lh, tau, float(cp.get("hyst_db", 3.0)), int(round(float(cp.get("hold_s", 0.6)) * fps)))
    segs = [s for s in segments(st[a:b], hop_s)]
    for s in segs:
        s[0] += t_in; s[1] += t_in
    segs = merge_short(segs, float(cp.get("backchannel_s", 2.0)))
    spk_name = {0: "guest", 1: "host"}
    # handoff cut placement: end of previous speaker's last word (+delay), never later than new onset - lead
    delay, lead = float(cp.get("cut_delay_s", 0.1)), float(cp.get("min_lead_s", 0.12))
    for i in range(1, len(segs)):
        prev_spk = spk_name[segs[i - 1][2]]
        onset = segs[i][0]
        # last word end of the previous speaker that is still before the new onset (cut in that pause)
        wl = [e for s_, e in words[prev_spk] if segs[i - 1][0] <= e <= onset - lead + 0.02]
        if wl:
            e_last = max(wl)
            nxt_words = [s_ for s_, e in allw if s_ > e_last]
            room = (min(nxt_words) - e_last) if nxt_words else 1.0
            cut = e_last + min(delay, room / 2)
        else:
            cut = onset - lead
        cut = max(cut, segs[i - 1][0] + 0.5)
        segs[i - 1][1] = cut; segs[i][0] = cut
    shots = [{"a": s[0], "b": s[1], "who": spk_name[s[2]], "reason": "speaker"} for s in segs if s[1] - s[0] > 0.04]
    # crosstalk -> wide
    out = []
    cross_min = float(cp.get("crosstalk_wide_s", 1.5))
    from scipy.ndimage import binary_closing, label
    subj = cfg.get("cameras", "subjects", default={}) or {}
    vids = cfg.sessions["conversation"]["videos"]
    cam_of = camera_map(subj, vids)
    has_wide = bool(cam_of.get("both"))
    bc = binary_closing(both[a:b], structure=np.ones(max(1, int(round(0.4 * fps))), bool))
    lab, nl = label(bc)
    cross = []
    for k in range(1, nl + 1):
        idx = np.flatnonzero(lab == k)
        if len(idx) * hop_s >= cross_min:
            cross.append((t_in + idx[0] * hop_s - 0.2, t_in + (idx[-1] + 1) * hop_s + 0.3))
    # wide cutaways on long monologues: at word gaps >= gap_s near evenly spaced points
    max_s, wide_s, gap_min = float(cp.get("max_shot_s", 25)), float(cp.get("wide_s", 3.0)), float(cp.get("gap_s", 0.25))
    gaps = [(e1, s2) for (s1, e1), (s2, e2) in zip(allw[:-1], allw[1:]) if s2 - e1 >= gap_min]
    gap_starts = np.array([g[0] for g in gaps])
    if not has_wide:
        cross = []
    wides = list(cross)
    # monologue cutaways: only on shots longer than wide_min_shot_s (default = max_shot_s), k = floor(L / wide_every_s) (>= 1),
    # longest monologues first, until the optional budget wide_target_share (of the body, crosstalk wides included) is used
    min_mono = float(cp.get("wide_min_shot_s", max_s))
    every = float(cp.get("wide_every_s", 22))
    legacy = "wide_min_shot_s" not in cp
    budget = None
    if cp.get("wide_target_share"):
        budget = float(cp["wide_target_share"]) * (t_out - t_in) - sum(e - s_ for s_, e in cross)
    for sh in (sorted(shots, key=lambda x: x["a"] - x["b"]) if has_wide else []):
        L = sh["b"] - sh["a"]
        if L <= min_mono:
            continue
        k = (int(math.ceil(L / every)) - 1) if legacy else max(1, int(L // every))
        for j in range(1, k + 1):
            target = sh["a"] + L * j / (k + 1)
            if not len(gap_starts):
                break
            gi = int(np.argmin(np.abs(gap_starts - target)))
            ws = gaps[gi][0] + 0.06
            # end on the next gap after >= wide_s
            nxt = [g for g in gaps if g[0] >= ws + wide_s and g[0] <= ws + wide_s + 3.0]
            we = (nxt[0][0] + 0.06) if nxt else ws + wide_s
            if ws > sh["a"] + 4 and we < sh["b"] - 4:
                if budget is not None and budget < (we - ws):
                    continue
                wides.append((ws, we))
                if budget is not None:
                    budget -= (we - ws)
    wides.sort()
    # apply wides as overlays
    for ws, we in wides:
        new = []
        for sh in shots:
            if sh["b"] <= ws or sh["a"] >= we or sh["who"] == "wide":
                new.append(sh); continue
            if sh["a"] < ws:
                new.append({**sh, "b": ws})
            new.append({"a": max(ws, sh["a"]), "b": min(we, sh["b"]), "who": "wide",
                        "reason": "crosstalk" if (ws, we) in cross else "cutaway"})
            if sh["b"] > we:
                new.append({**sh, "a": we})
        shots = new
    # merge adjacent wide pieces, then enforce minimum shot length (merge into previous)
    m = []
    for sh in shots:
        if m and m[-1]["who"] == sh["who"]:
            m[-1]["b"] = sh["b"]
        else:
            m.append(dict(sh))
    min_s = float(cp.get("min_shot_s", 1.0))
    i = 0
    while i < len(m):
        if m[i]["b"] - m[i]["a"] < min_s and len(m) > 1:
            j = i - 1 if i > 0 else i + 1
            if j < i:
                m[j]["b"] = m[i]["b"]
            else:
                m[j]["a"] = m[i]["a"]
            del m[i]
            k = 0
            while k < len(m) - 1:
                if m[k]["who"] == m[k + 1]["who"]:
                    m[k]["b"] = m[k + 1]["b"]; del m[k + 1]
                else:
                    k += 1
            i = max(0, i - 1)
            continue
        i += 1
    shots = m
    # hide every sync step behind a camera change: the YoloBox video jumps on all cams at once, so a cut exactly
    # on the step frame makes the jump invisible (splitting the shot instead shows a visible frame skip)
    all_steps = sorted({round(st_["t"], 3) for k_, v_ in offs["steps"].items() for st_ in v_})
    for stp in all_steps:
        if not (t_in < stp < t_out):
            continue
        fstep = math.ceil((stp - t_in) * fps) / fps + t_in
        for j, sh in enumerate(shots):
            if sh["a"] < fstep < sh["b"]:
                if min(fstep - sh["a"], sh["b"] - fstep) < 1.0:     # a cut is already within 1 s: move it onto the step
                    if fstep - sh["a"] < 1.0 and j > 0:
                        shots[j - 1]["b"] = fstep; sh["a"] = fstep
                    elif j < len(shots) - 1:
                        sh["b"] = fstep; shots[j + 1]["a"] = fstep
                    break
                nxt = [g for g in gaps if g[0] >= fstep + 2.5 and g[0] <= fstep + 6]
                we = min((nxt[0][0] + 0.06) if nxt else fstep + 3.0, sh["b"])
                other = "wide" if (sh["who"] != "wide" and has_wide) else ({"guest": "host", "host": "guest"}.get(sh["who"]) if sh["who"] != "wide" else None) or ("guest" if sum(1 for w in words["guest"] if fstep <= w[0] <= we) >= sum(1 for w in words["host"] if fstep <= w[0] <= we) else "host")
                rest = {**sh, "a": we} if sh["b"] - we > 0.04 else None
                shots[j] = {**sh, "b": fstep}
                shots.insert(j + 1, {"a": fstep, "b": we, "who": other, "reason": "step_cut"})
                if rest:
                    shots.insert(j + 2, rest)
                break
    # frame grid + step splits
    edl, n_split = [], 0
    for sh in shots:
        cam = cam_of["both"] if (sh["who"] == "wide" and has_wide) else cam_of[sh["who"] if sh["who"] != "wide" else "guest"]
        tab = offs["tables"][f"cam_{cam}"]
        steps = [s["t"] for s in offs["steps"][f"cam_{cam}"]]
        fa, fb = int(round((sh["a"] - t_in) * fps)), int(round((sh["b"] - t_in) * fps))
        cuts = [fa]
        for stp in steps:
            fs_ = int(math.ceil((stp - t_in) * fps))
            if fa < fs_ < fb:
                cuts.append(fs_); n_split += 1
        cuts.append(fb)
        for x0, x1 in zip(cuts[:-1], cuts[1:]):
            if x1 <= x0:
                continue
            tm = t_in + x0 / fps
            src = int(round((tm + off_at(tab, tm)) * fps))
            edl.append({"tl_in_f": x0, "dur_f": x1 - x0, "cam": cam, "file": vids[cam], "subject": sh["who"],
                        "src_in_f": src, "mix_in_s": round(tm, 3), "mix_out_s": round(t_in + x1 / fps, 3),
                        "offset_s": round(off_at(tab, tm), 4), "reason": sh["reason"] + ("+step_split" if x0 in cuts[1:-1] else ""),
                        "assumed_offset": f"cam_{cam}" in offs.get("assumed", {})})
    for i, e in enumerate(edl, 1):
        e["id"] = i
    # stats
    tot = sum(e["dur_f"] for e in edl)
    lens = np.array([e["dur_f"] / fps for e in edl])
    share = {c: sum(e["dur_f"] for e in edl if e["cam"] == c) / tot for c in vids}
    nshots = {c: sum(1 for e in edl if e["cam"] == c) for c in vids}
    with open(cfg.outp("edl_body.csv"), "w", newline="", encoding="utf8") as f:
        w = csv.writer(f)
        w.writerow(["id", "tl_in", "tl_in_f", "dur_f", "cam", "subject", "src_in_f", "mix_in_s", "mix_out_s", "offset_s", "reason"])
        for e in edl:
            w.writerow([e["id"], tc(e["tl_in_f"] / fps, True, fps), e["tl_in_f"], e["dur_f"], e["cam"], e["subject"], e["src_in_f"],
                        e["mix_in_s"], e["mix_out_s"], e["offset_s"], e["reason"]])
    shows = {c: next((s_ for s_, k in cam_of.items() if k == c and s_ in ("guest", "host", "both") and
                      (s_ != "both" or has_wide)), "unused") for c in vids}
    for c in vids:      # explicit subjects mapping wins for the report
        v = subj.get(c)
        if v:
            shows[c] = v.get("shows") if isinstance(v, dict) else v
    res = {"fps": fps, "body_in_mix_s": t_in, "body_out_mix_s": t_out, "tau_db": tau, "params": cp, "edl": edl,
           "cam_subjects": shows, "auto_body_in": auto_in}
    L = [f"# camplan {cfg.raw.get('episode', '')} body: mix {tc(t_in)}.{int(t_in % 1 * 100):02d} -> {tc(t_out)}.{int(t_out % 1 * 100):02d} = {tc(tot / fps)} ({tot} f); tau {tau:+.1f} dB, hysteresis ±{cp.get('hyst_db', 3.0)} dB, hold {cp.get('hold_s', 0.6)} s",
         f"- shots {len(edl)}; mean {lens.mean():.1f} s, median {np.median(lens):.1f} s, min {lens.min():.1f} s, max {lens.max():.1f} s",
         "- per camera (file -> subject): " + "; ".join(f"{c} ({shows[c]}) {share[c] * 100:.0f}% / {nshots[c]} shots" for c in vids),
         f"- wide: {sum(1 for e in edl if has_wide and e['cam'] == cam_of['both'] and e['reason'].startswith('crosstalk'))} crosstalk, "
         f"{sum(1 for e in edl if has_wide and e['cam'] == cam_of['both'] and e['reason'].startswith('cutaway'))} monologue cutaways{'' if has_wide else ' (no wide camera: 2-cam mode)'}; cuts placed on sync steps {sum(1 for e in edl if e['reason'] == 'step_cut')}; uncorrected step spans {n_split}",
         f"- shots > {cp.get('max_shot_s', 25)} s left: {int((lens > float(cp.get('max_shot_s', 25)) + 0.01).sum())}; shots < 2 s: {int((lens < 2).sum())}",
         "- files: camplan.json (EDL, body timeline frames from in-point), edl_body.csv"]
    flags = []
    if n_split:
        flags.append(f"{n_split} shot(s) still span a sync step (split with new offset = visible skip)")
    if any(e["assumed_offset"] for e in edl):
        flags.append("a camera without its own audio sync uses an ASSUMED offset table; see offsets_summary.md (visual check)")
    if auto_in:
        flags.append(f"body start auto-detected at mix {tc(body['in_word_s'])} ({body['in_word_s']:.2f} s): check the first sentence, "
                     "set body.in_word_s to override")
    if lens.min() < float(cp.get("min_shot_s", 1.0)) - 1e-6:
        flags.append(f"shot shorter than min ({lens.min():.2f} s)")
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L


def run(cfg: Config, force=False):
    cp = cfg.get("camplan", default={}) or {}
    ins = [cfg.outp("offsets.json"), cfg.outp("transcript_conversation.json")]
    run_stage(cfg, "camplan", lambda: _run(cfg, cp), {"c": cp, "body": cfg.get("body"), "cams": cfg.get("cameras")}, ins, force)
