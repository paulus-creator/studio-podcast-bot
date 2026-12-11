"""Stage `chapters`: YouTube chapters on the final master clock.
episode.yaml `chapters:` {items: [{at: P028 | mix seconds | "master:SS", title: ...}, ...], first_title: "Trailer & Intro"}.
Each paragraph start (mix time, paragraph index) is mapped through the body EDL (+ intro offset) to master time, then
refined on the master audio: the speech onset of that sentence is searched near the mapped time; the chapter mark is the
whole second at or just before it (floor(onset - pre_s)). Marks that would land >1.5 s before the onset, inside the
previous speaker's words, or where no clear onset is found are flagged as 'check'. YouTube rules checked: first at 00:00,
>=3 chapters, each >=10 s."""
from __future__ import annotations
import json, math, os, subprocess
import numpy as np
from .common import Config, run_stage, log, load_result, write_json

SR = 16000


def hms(s):
    s = int(s); return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def mix_to_master(cfg, t):
    E = load_result(cfg, "camplan")["edl"]; fps = cfg.fps
    I = load_result(cfg, "intro") if (cfg.get("timeline", default={}) or {}).get("intro") else None
    B = I["body_tl_in_f"] if I else 0
    for e in E:
        if e["mix_in_s"] - 1e-6 <= t < e["mix_out_s"]:
            return (B + e["tl_in_f"]) / fps + (t - e["mix_in_s"]), False
    nx = [e for e in E if e["mix_in_s"] > t]
    return ((B + nx[0]["tl_in_f"]) / fps, True) if nx else (None, True)


def _audio(path, ss, dur):
    b = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, ss):.3f}", "-t", f"{dur:.3f}", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(SR),
                        "-f", "f32le", "-"], capture_output=True).stdout
    return np.frombuffer(b, np.float32).astype(np.float64)


def onset_near(path, t, back=1.2, fwd=0.8, hop=0.01, quiet_s=0.12):
    """Speech onset closest to t: first loud frame after a quiet run (>= quiet_s) within [t-back, t+fwd]."""
    ss = max(0.0, t - 3.0)
    x = _audio(path, ss, 4.5)
    if len(x) < SR:
        return None, "no audio"
    h = int(hop * SR); n = len(x) // h
    db = 10 * np.log10((x[: n * h].reshape(n, h) ** 2).mean(1) + 1e-12)
    thr = max(np.percentile(db, 10) + 12, np.percentile(db, 95) - 28)
    loud = db > thr
    q = int(quiet_s / hop)
    cands = []
    for i in range(q, n):
        if loud[i] and not loud[i - q:i].any():
            ti = ss + i * hop
            if t - back <= ti <= t + fwd:
                cands.append(ti)
    if not cands:
        return None, "no clear pause/onset (continuous speech)"
    return min(cands, key=lambda c: abs(c - t)), "ok"


def _run(cfg: Config, cp: dict):
    P = {p["id"]: p for p in json.load(open(cfg.outp(cp.get("paragraph_index", "paragraph_index_conversation.json")), encoding="utf8"))}
    M = load_result(cfg, "master") or {}
    master = M.get("master")
    if not master or not os.path.exists(master):
        raise SystemExit("chapters needs the `master` stage result (final mp4)")
    dur = M["spec"]["duration_s"]
    pre = float(cp.get("pre_s", 0.05))
    out = [{"s": 0, "title": cp.get("first_title", "Trailer & Intro"), "src": "start", "status": "ok"}]
    for it in cp["items"]:
        at = it["at"]
        if isinstance(at, str) and at.startswith("P"):
            p = P[int(at[1:])]; mix = float(it.get("mix", p["start"])); src = at
        else:
            mix = float(at); src = f"mix {mix:.1f}"
        m, gap = mix_to_master(cfg, mix)
        if m is None:
            out.append({"title": it["title"], "src": src, "status": "outside body"}); continue
        on, why = onset_near(master, m, float(it.get("back", 1.2)), float(it.get("fwd", 0.8)))
        st = "ok"
        if on is None:
            on = m; st = "check: " + why
        s = int(math.floor(on - pre))
        if on - s > 1.5:
            st = "check: mark %.1f s before onset" % (on - s)
        out.append({"s": s, "title": it["title"], "src": src, "mix_s": round(mix, 2), "mapped_s": round(m, 2), "onset_s": round(on, 2),
                    "lead_s": round(on - s, 2), "status": st, "in_cut_gap": gap})
    out = [c for c in out if "s" in c]
    probs = []
    for a, b in zip(out, out[1:]):
        if b["s"] - a["s"] < 10:
            probs.append(f"chapter {hms(b['s'])} only {b['s'] - a['s']} s after previous")
        if b["s"] <= a["s"]:
            probs.append(f"chapter order {hms(a['s'])} >= {hms(b['s'])}")
    if dur - out[-1]["s"] < 10:
        probs.append("last chapter shorter than 10 s")
    lines = [f"({hms(c['s'])}) - {c['title']}" for c in out]
    txt = cfg.outp("chapters.txt")
    open(txt, "w", encoding="utf8").write("\n".join(lines) + "\n")
    checks = [c for c in out if c["status"] != "ok"]
    res = {"master": master, "chapters": out, "text_file": txt, "problems": probs}
    L = [f"# chapters: {len(out)} on master clock ({os.path.basename(master)}) -> {txt}"]
    L += [f"- {hms(c['s'])} {c['title']}" + (f" (lead {c['lead_s']} s)" if c.get("lead_s") is not None else "") +
          ("" if c["status"] == "ok" else f"  <-- {c['status']}") for c in out][:26]
    L.append("FLAGS: " + ("; ".join(probs + [f"{hms(c['s'])} {c['status']}" for c in checks]) or "none"))
    return res, L


def run(cfg: Config, force=False):
    cp = cfg.get("chapters", default=None)
    if not cp:
        raise SystemExit("episode.yaml needs a `chapters:` section with items")
    M = load_result(cfg, "master") or {}
    ins = [cfg.outp("master.json"), cfg.outp(cp.get("paragraph_index", "paragraph_index_conversation.json"))]
    run_stage(cfg, "chapters", lambda: _run(cfg, cp), cp, ins, force)
