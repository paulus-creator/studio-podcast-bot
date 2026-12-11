"""Stage `trailer`: (1) ranked guest-bite candidates for the cold-open trailer (cold-open guest bites + host
intro in pieces + open loop on a strong guest sentence before the logo), with edge-cleanliness checks; (2) host
intro split into verbatim sentence pieces; (3) timing + edge check of the trailer variants listed in
episode.yaml `trailer.variants` (text only, nothing is cut). The ranking is a heuristic; the agent picks."""
from __future__ import annotations
import json, os, re
import numpy as np
from .common import Config, run_stage, log, tc, load_result, ensure_cache, load_f32, frame_db, active_gate, CACHE_SR

# lead-in fillers trimmed from the head of a bite, per language (hesitations are always trimmed)
HESITATIONS = {"äh", "ähm", "ehm", "öhm", "hm", "mhm", "mm", "um", "uh", "uhm", "er", "erm", "ah", "eh"}
FILLERS_BY_LANG = {
    "de": {"und", "also", "ja", "genau", "so", "aber", "weil", "dann", "oder", "eben", "nee", "nein", "naja", "quasi", "halt"},
    "en": {"and", "so", "but", "well", "yeah", "yes", "okay", "ok", "right", "like", "because", "then", "or", "basically",
           "actually", "just", "oh", "no", "anyway"},
}
# generic emotional hook words per language; extend per show/episode via `trailer.hook_words`
HOOK_BY_LANG = {
    "de": ["angst", "druck", "nie ", "immer", "plötzlich", "ehrlich", "verletzlich", "mut", "kontrolle", "perfekt", "wut",
           "tränen", "frei", "liebe", "beziehung", "grenze", "spür", "tabu", "selbst", "verbot", "gefühl", "neugier", "erlaubt",
           "darf", "falsch", "richtig", "schön", "lebendig", "verrückt", "geheimnis", "scheitern", "erfolg", "wahrheit"],
    "en": ["never", "always", "suddenly", "honest", "fear", "scared", "secret", "truth", "failure", "failed", "free", "love",
           "wrong", "crazy", "shame", "pressure", "control", "perfect", "anger", "tears", "brave", "courage", "vulnerable",
           "boundary", "taboo", "nobody", "everything", "changed my life", "turning point", "the moment", "money", "lost",
           "broke", "quit", "risk", "mistake", "regret", "proud", "afraid", "alive", "power"],
}
# open loops: a sentence that makes the viewer want the rest (question, contrast, cliffhanger)
OPEN_LOOP_BY_LANG = {
    "de": ["aber dann", "und dann", "plötzlich", "das war der moment", "niemand", "bis ich", "was keiner", "die wahrheit ist",
           "ich hätte nie", "weisst du was", "weißt du was"],
    "en": ["but then", "and then", "suddenly", "that's when", "that was the moment", "nobody", "until i", "what no one",
           "the truth is", "i never thought", "here's the thing", "you know what", "turns out"],
}
FILLERS = HESITATIONS | FILLERS_BY_LANG["de"]          # backwards-compatible default (German)
HOOK = HOOK_BY_LANG["de"] + HOOK_BY_LANG["en"]


def lang_lists(lang: str):
    """(fillers, hooks, open-loop cues) for a Whisper language code; unknown languages get English + German."""
    if lang in FILLERS_BY_LANG:
        return HESITATIONS | FILLERS_BY_LANG[lang], HOOK_BY_LANG[lang], OPEN_LOOP_BY_LANG[lang]
    return (HESITATIONS | FILLERS_BY_LANG["en"] | FILLERS_BY_LANG["de"], HOOK_BY_LANG["en"] + HOOK_BY_LANG["de"],
            OPEN_LOOP_BY_LANG["en"] + OPEN_LOOP_BY_LANG["de"])
H_FRAME = 0.01   # 10 ms energy frames for edges


def _words(T, spk=None):
    out = []
    for s in T:
        if spk and s["spk"] != spk:
            continue
        for w in s.get("words") or []:
            out.append({"w": w["w"].strip(), "s": w["s"], "e": w["e"], "p": w.get("p", 1.0), "spk": s["spk"], "seg": id(s)})
    return sorted(out, key=lambda x: x["s"])


def sentences(words):
    """split one speaker's word list into sentences (punctuation or pause >= 0.7 s)."""
    sents, cur = [], []
    for i, w in enumerate(words):
        if cur and (w["s"] - cur[-1]["e"] > 0.7):
            sents.append(cur); cur = []
        cur.append(w)
        if re.search(r"[.!?]$", w["w"]):
            sents.append(cur); cur = []
    if cur:
        sents.append(cur)
    return sents


class Edges:
    def __init__(self, cfg, session):
        c = ensure_cache(cfg, session)
        hop = int(CACHE_SR * H_FRAME)
        self.e = {k: frame_db(load_f32(c[k]), hop) for k in ("guest", "host")}
        self.gate = {k: active_gate(frame_db(load_f32(c[k]), CACHE_SR // 10)) for k in ("guest", "host")}

    def level(self, who, a, b):
        e = self.e[who]
        i0 = min(max(0, int(a / H_FRAME)), len(e) - 1)
        i1 = min(len(e), max(int(b / H_FRAME), i0 + 1))
        return float(np.max(e[i0:i1])) if i1 > i0 else -120.0       # window past the end of the recording

    def check(self, who, a, b, allw, pad=0.12):
        """edge report for a bite of `who` from word start a to word end b."""
        prev = [w for w in allw if w["e"] <= a - 0.01]
        nxt = [w for w in allw if w["s"] >= b + 0.01]
        pre_gap = a - prev[-1]["e"] if prev else 9.9
        post_gap = nxt[0]["s"] - b if nxt else 9.9
        oth = "host" if who == "guest" else "guest"
        over = [w for w in allw if w["spk"] == oth and w["e"] > a - 0.05 and w["s"] < b + 0.05]
        i0, i1 = int(a / H_FRAME), max(int(b / H_FRAME), int(a / H_FRAME) + 1)
        seg = self.e[who][i0:i1]
        med = float(np.median(seg[seg > self.gate[who]])) if (seg > self.gate[who]).sum() > 5 else float(np.max(seg))
        pre_lvl = self.level(who, a - pad, a - 0.03) - med      # relative to the bite's own speech median
        post_lvl = self.level(who, b + 0.05, b + pad + 0.03) - med
        issues = []
        if pre_gap < 0.15: issues.append(f"tight head ({pre_gap:.2f}s)")
        if post_gap < 0.15: issues.append(f"tight tail ({post_gap:.2f}s)")
        if over: issues.append("other speaker inside: " + " ".join(w["w"] for w in over[:4]))
        if pre_lvl > -10: issues.append(f"speech runs into head ({pre_lvl:+.0f} dB vs bite)")
        if post_lvl > -10: issues.append(f"speech runs on after tail ({post_lvl:+.0f} dB vs bite)")
        return {"pre_gap_s": round(pre_gap, 2), "post_gap_s": round(post_gap, 2), "other_inside": len(over),
                "pre_db_vs_bite": round(pre_lvl, 1), "post_db_vs_bite": round(post_lvl, 1), "issues": issues, "clean": not issues}


def candidates(cfg, tp, T, edges, t_in, t_out):
    fillers, hook_list, loops = lang_lists(cfg.get("language", default="de"))
    allw = _words(T)
    gw = [w for w in allw if w["spk"] == "guest" and t_in <= w["s"] <= t_out]
    S = sentences(gw)
    cands = []
    for i in range(len(S)):
        for k in (1, 2, 3):
            grp = S[i:i + k]
            if len(grp) < k:
                break
            ws = [w for s in grp for w in s]
            if any(b["s"] - a["e"] > 1.2 for a, b in zip(ws[:-1], ws[1:])):
                break
            # optional filler lead-in trim
            lead = []
            while ws and ws[0]["w"].lower().strip(",.…") in fillers and len(ws) > 3:
                lead.append(ws.pop(0)["w"])
            a, b = ws[0]["s"], ws[-1]["e"]
            d = b - a
            if d < float(tp.get("min_s", 2.0)) or d > float(tp.get("max_s", 12.0)):
                continue
            text = " ".join(w["w"] for w in ws)
            low = " " + text.lower() + " "
            hooks = sorted({h.strip() for h in hook_list + [str(x).lower() for x in (tp.get("hook_words") or [])] if h in low})
            open_loop = text.rstrip().endswith("?") or any(" " + c in low for c in loops)
            gaps = [round(y["s"] - x["e"], 2) for x, y in zip(ws[:-1], ws[1:]) if y["s"] - x["e"] >= 0.3]
            ed = edges.check("guest", a, b, allw)
            i0, i1 = int(a / H_FRAME), int(b / H_FRAME)
            seg = edges.e["guest"][i0:i1]
            act = seg[seg > edges.gate["guest"]]
            dyn = float(np.percentile(act, 95) - np.percentile(act, 30)) if len(act) > 20 else 0.0
            conf = float(np.mean([w["p"] for w in ws]))
            fit = 1.0 if 3 <= d <= 8 else (0.6 if d <= 11 else 0.3)
            complete = bool(re.search(r"[.!?]$", ws[-1]["w"]))
            score = (fit * 2 + min(len(hooks), 4) * 0.8 + (0.8 if complete else 0) + min(dyn, 20) / 10
                     + (conf - 0.8) * 3 + (1.0 if ed["clean"] else -0.6 * len(ed["issues"])) - (0.3 if lead else 0)
                     + (0.6 if open_loop else 0))
            cands.append({"a": round(a, 2), "b": round(b, 2), "dur_s": round(d, 2), "text": text, "lead_trim": " ".join(lead),
                          "hooks": hooks, "open_loop": open_loop, "dyn_db": round(dyn, 1), "conf": round(conf, 2), "complete": complete,
                          "internal_pauses": gaps, "edges": ed, "score": round(score, 2)})
    cands.sort(key=lambda c: -c["score"])
    picked = []
    for c in cands:     # no overlaps
        if all(c["b"] <= p["a"] - 0.3 or c["a"] >= p["b"] + 0.3 for p in picked):
            picked.append(c)
        if len(picked) >= int(tp.get("n_candidates", 45)):
            break
    for i, c in enumerate(picked, 1):
        c["id"] = f"G{i:02d}"
    return picked


def host_pieces(cfg, TI, edges_i):
    allw = _words(TI)
    hw = [w for w in allw if w["spk"] == "host"]
    out = []
    for i, s in enumerate(sentences(hw), 1):
        a, b = s[0]["s"], s[-1]["e"]
        txt = " ".join(w["w"] for w in s)
        out.append({"id": f"H{i}", "a": round(a, 2), "b": round(b, 2), "dur_s": round(b - a, 2), "text": txt,
                    "edges": edges_i.check("host", a, b, allw), "words": [(w["w"], w["s"], w["e"]) for w in s]})
    return out


def _norm(t):
    return re.sub(r"[^\wäöüéèàß' -]", "", t.lower()).replace("-", " ").split()


def resolve_pick(pk, words):
    """pk: {id, t (approx mix s), start: 'first words', end: 'last words', who}. -> word span (exact times)."""
    who = pk.get("who", "guest")
    ws = [w for w in words if w["spk"] == who and pk["t"] - 8 <= w["s"] <= pk["t"] + 90]
    toks = [(_norm(w["w"]) or [""])[0] for w in ws]
    st, en = _norm(pk["start"]), _norm(pk["end"])
    i0 = next((i for i in range(len(toks)) if toks[i:i + len(st)] == st), None)
    if i0 is None:
        return None
    i1 = next((i + len(en) - 1 for i in range(i0, len(toks)) if toks[i:i + len(en)] == en), None)
    if i1 is None:
        return None
    span = ws[i0:i1 + 1]
    return {"id": pk["id"], "who": who, "a": round(span[0]["s"], 2), "b": round(span[-1]["e"], 2),
            "dur_s": round(span[-1]["e"] - span[0]["s"], 2), "text": " ".join(w["w"] for w in span),
            "internal_pauses": [round(y["s"] - x["e"], 2) for x, y in zip(span[:-1], span[1:]) if y["s"] - x["e"] >= 0.3],
            "conf": round(float(np.mean([w["p"] for w in span])), 2), "session": pk.get("session", "conversation"),
            "why": pk.get("why", "")}


def _run(cfg: Config, tp: dict):
    T = json.load(open(cfg.outp("transcript_conversation.json"), encoding="utf8"))["segments"]
    has_intro = has_intro_session(cfg)
    TI = json.load(open(cfg.outp("transcript_intro.json"), encoding="utf8"))["segments"] if has_intro else []
    cam = load_result(cfg, "camplan")
    if not cam:
        raise SystemExit("trailer needs the camplan stage first (podpipe camplan episode.yaml)")
    t_in, t_out = cam["body_in_mix_s"], cam["body_out_mix_s"]
    E = Edges(cfg, "conversation")
    C = candidates(cfg, tp, T, E, t_in, t_out)
    EI = Edges(cfg, "intro") if has_intro else None
    H = host_pieces(cfg, TI, EI) if has_intro else []
    res = {"body": [t_in, t_out], "candidates": C, "host_pieces": H, "variants": {}}
    lines = [f"# trailer candidates {cfg.raw.get('episode', '')} (guest bites, ranked heuristic; mix time conversation). Body {tc(t_in)}-{tc(t_out)}",
             "# id score mix-tc dur | edges | text   (lead-trim = filler cut at head; pauses>=0.3s get trimmed to 0.2s)"]
    for c in C:
        ed = "clean" if c["edges"]["clean"] else "; ".join(c["edges"]["issues"])
        lines.append(f"{c['id']} {c['score']:.1f} {tc(c['a'])}.{int(c['a'] % 1 * 10)} {c['dur_s']:.1f}s | {ed} | "
                     + (f"[trim «{c['lead_trim']}»] " if c["lead_trim"] else "") + c["text"])
    lines.append("\n# host intro pieces (MixPre time of the intro take, verbatim)" if has_intro else
                 "\n# no separate host-intro take in this episode (simple-cut path: trailer from guest bites only)")
    for h in H:
        ed = "clean" if h["edges"]["clean"] else "; ".join(h["edges"]["issues"])
        lines.append(f"{h['id']} {h['a']:.2f}-{h['b']:.2f} {h['dur_s']:.1f}s | {ed} | {h['text']}")
    with open(cfg.outp("trailer_candidates.md"), "w", encoding="utf8") as f:
        f.write("\n".join(lines) + "\n")
    # agent picks (phrase anchors in yaml) -> exact spans + edge check
    allw = _words(T)
    allwi = _words(TI)
    picks = []
    for pk in tp.get("picks") or []:
        intro = pk.get("session") == "intro"
        if intro and not has_intro:
            picks.append({"id": pk["id"], "error": "pick refers to the intro session, but this episode has none", "start": pk.get("start"), "end": pk.get("end")}); continue
        r = resolve_pick(pk, allwi if intro else allw)
        if r is None:
            picks.append({"id": pk["id"], "error": "anchor not found", "start": pk["start"], "end": pk["end"]}); continue
        r["edges"] = (EI if intro else E).check(r["who"], r["a"], r["b"], allwi if intro else allw)
        picks.append(r)
    res["picks"] = picks
    if picks:
        pl = [f"# trailer picks {cfg.raw.get('episode', '')} (resolved from episode.yaml trailer.picks; times = MixPre time of the session)",
              "# id session tc dur conf | edges | text"]
        for r in picks:
            if "error" in r:
                pl.append(f"{r['id']} ERROR anchor not found: {r['start']} … {r['end']}"); continue
            ed = "clean" if r["edges"]["clean"] else "; ".join(r["edges"]["issues"])
            pl.append(f"{r['id']} {r['session'][:5]} {tc(r['a'])}.{int(r['a'] % 1 * 100):02d}-{tc(r['b'])}.{int(r['b'] % 1 * 100):02d} {r['dur_s']:.1f}s c{r['conf']:.2f} | {ed}"
                      + (f" | pauses {r['internal_pauses']}" if r["internal_pauses"] else "") + f" | {r['text']}")
        with open(cfg.outp("trailer_picks.md"), "w", encoding="utf8") as f:
            f.write("\n".join(pl) + "\n")
    # variants from yaml
    byid = {c["id"]: c for c in C} | {h["id"]: h for h in H} | {r["id"]: r for r in picks if "error" not in r}
    for vn, seq in ((tp.get("variants") or {}).items()):
        items, tot = [], 0.0
        for it in seq:
            if isinstance(it, dict):     # explicit range {who, a, b, text}
                c = dict(it); c.setdefault("id", "X")
                who = c.get("who", "guest")
                if who == "guest":
                    c["edges"] = E.check("guest", c["a"], c["b"], allw)
            else:
                c = byid.get(it)
                if c is None:
                    items.append({"id": it, "dur_s": 0.0, "text": "", "clean": False, "issues": [f"unknown id {it}"]}); continue
            gaps = [g for g in c.get("internal_pauses", []) if g >= 0.3]
            d = (c["b"] - c["a"]) - sum(g - 0.2 for g in gaps) + 0.2   # + head/tail air (~0.1 s each)
            items.append({"id": c["id"], "dur_s": round(d, 2), "text": c.get("text", ""), "clean": c.get("edges", {}).get("clean", True),
                          "issues": c.get("edges", {}).get("issues", [])})
            tot += d
        res["variants"][vn] = {"items": items, "total_s": round(tot, 1)}
    L = [f"# trailer {cfg.raw.get('episode', '')}: {len(picks)} resolved picks ({sum(1 for r in picks if 'error' not in r and r['edges']['clean'])} clean, {sum(1 for r in picks if 'error' in r)} unresolved); {len(C)} heuristic candidates ({sum(1 for c in C if c['edges']['clean'])} clean edges), {len(H)} host intro pieces",
         "- full list: trailer_candidates.md (≈1 line per bite); picks + variants: trailer_shortlist.md (agent, text only)"]
    for vn, v in res["variants"].items():
        L.append(f"- variant {vn}: {v['total_s']:.1f} s incl. logo-free speech; " + " + ".join(f"{x['id']}({x['dur_s']:.1f})" for x in v["items"]))
        bad = [x for x in v["items"] if not x["clean"]]
        if bad:
            L.append("    edge issues: " + "; ".join(f"{x['id']}: {', '.join(x['issues'])}" for x in bad))
    flags = [f"pick {r['id']}: {r['error']}" for r in picks if "error" in r]
    if not has_intro:
        flags.append("no host-intro take: host intro pieces skipped (simple cut, or record the host intro and add it as session 'intro')")
    for vn, v in res["variants"].items():
        if not 42 <= v["total_s"] <= 52:
            flags.append(f"variant {vn} is {v['total_s']:.1f} s (target 45-50 s)")
    res["flags"] = flags
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L


def has_intro_session(cfg) -> bool:
    s = cfg.sessions.get("intro") or {}
    return bool(s.get("mixpre")) and os.path.exists(cfg.outp("transcript_intro.json"))


def run(cfg: Config, force=False):
    tp = cfg.get("trailer", default={}) or {}
    ins = [cfg.outp("transcript_conversation.json"), cfg.outp("camplan.json")]
    if has_intro_session(cfg):
        ins.append(cfg.outp("transcript_intro.json"))
    run_stage(cfg, "trailer", lambda: _run(cfg, tp), {"t": tp}, ins, force)
