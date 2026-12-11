"""Stage `copy`: distribution copy assembled from an episode-specific source file + the chapters stage.
episode.yaml `copy: {source: PROJECT/_pipeline/copy_source.md, spotify_target: [1800, 2200]}`.
Source file sections (lines starting with '## '): NOTES, TITLES, RECOMMENDATION, YOUTUBE, SPOTIFY, LINKS, TAGS, PINNED.
YOUTUBE/SPOTIFY may contain {{CHAPTERS}}, {{LINKS}} and {{MUSIC_CREDIT}} (MUSIC/*.CREDIT.txt;
appended automatically when the placeholder is missing). Checks: Swiss spelling when show.swiss_orthography is true (no «ß»; fixed to «ss»
and flagged),
titles <= 100 chars, Spotify length, every http(s) link fetched (status recorded; social sites that block bots are
marked 'not machine-verifiable')."""
from __future__ import annotations
import glob, os, re, subprocess, time
from .common import Config, run_stage, log, load_result, tc

SKELETON = {
    "de": """## NOTES
- (offene Punkte für die Freigabe)

## TITLES
1. 
2. 
3. 

## RECOMMENDATION
Empfehlung: Titel 1, weil …

## YOUTUBE
(2-3 Sätze Hook: worum geht es, warum jetzt hören)

{{CHAPTERS}}

{{LINKS}}

{{MUSIC_CREDIT}}

## SPOTIFY
(gleicher Inhalt ohne Kapitel, 1800-2200 Zeichen)

{{LINKS}}

{{MUSIC_CREDIT}}

## LINKS
- Gast: https://
- Podcast: https://

## TAGS
#podcast

## PINNED
(angehefteter Kommentar)
""",
    "en": """## NOTES
- (open points for approval)

## TITLES
1. 
2. 
3. 

## RECOMMENDATION
Recommended: title 1, because …

## YOUTUBE
(2-3 sentence hook: what it is about, why listen now)

{{CHAPTERS}}

{{LINKS}}

{{MUSIC_CREDIT}}

## SPOTIFY
(same content without chapters, 1800-2200 characters)

{{LINKS}}

{{MUSIC_CREDIT}}

## LINKS
- Guest: https://
- Podcast: https://

## TAGS
#podcast

## PINNED
(pinned comment)
""",
}

SECTIONS = ["NOTES", "TITLES", "RECOMMENDATION", "YOUTUBE", "SPOTIFY", "LINKS", "TAGS", "PINNED"]
BOTWALL = ("instagram.com", "facebook.com", "tiktok.com", "linkedin.com")
LABELS = {   # header/section labels by show.locale (language part: "de-CH" -> "de")
    "de": {"episode": "FOLGE", "draft": "DISTRIBUTION COPY (ENTWURF ZUR FREIGABE)", "basis": "Basis: finaler {res}-Master",
           "runtime": "Laufzeit", "thumb": "Thumbnail", "thumb_none": "noch nicht gewählt",
           "status": "Stand: {d}. Nichts davon wurde irgendwo veröffentlicht.", "notes": "HINWEISE / OFFENE PUNKTE",
           "linkcheck": "Link-Prüfung", "titles": "TITELVORSCHLÄGE", "chars": "Zeichen",
           "title_rule": "Alle Titel höchstens 100 Zeichen (YouTube-Limit).", "yt": "YOUTUBE-BESCHREIBUNG (komplett kopierbar)",
           "sp": "SPOTIFY-BESCHREIBUNG (komplett kopierbar, ohne Kapitel)", "sp_note": "Hinweis: Länge {n} Zeichen (Spotify-Limit 4000).",
           "chapters": "KAPITEL", "separate": "separat"},
    "en": {"episode": "EPISODE", "draft": "DISTRIBUTION COPY (DRAFT FOR APPROVAL)", "basis": "Based on final {res} master",
           "runtime": "runtime", "thumb": "Thumbnail", "thumb_none": "not chosen yet",
           "status": "As of {d}. Nothing has been published anywhere.", "notes": "NOTES / OPEN POINTS",
           "linkcheck": "Link check", "titles": "TITLE OPTIONS", "chars": "chars",
           "title_rule": "All titles at most 100 characters (YouTube limit).", "yt": "YOUTUBE DESCRIPTION (copy-ready)",
           "sp": "SPOTIFY DESCRIPTION (copy-ready, no chapters)", "sp_note": "Note: {n} characters (Spotify limit 4000).",
           "chapters": "CHAPTERS", "separate": "separate"},
}


def parse(path):
    cur, out = None, {}
    for line in open(path, encoding="utf8").read().splitlines():
        m = re.match(r"^## (\w+)\s*$", line)
        if m and m.group(1) in SECTIONS:
            cur = m.group(1); out[cur] = []; continue
        if cur:
            out[cur].append(line)
    return {k: "\n".join(v).strip("\n") for k, v in out.items()}


def check_link(u):
    if any(b in u for b in BOTWALL):
        return "not machine-verifiable (login wall)"
    r = subprocess.run(["curl", "-sL", "-o", "/dev/null", "-m", "20", "-A", "Mozilla/5.0", "-w", "%{http_code}", u], capture_output=True, text=True)
    return r.stdout.strip() or "error"


def copy_language(cfg, cp) -> str:
    """copy.locale > show.language (normalized: de-CH -> de, English -> en)."""
    from .common import normalize_language
    return normalize_language(cp.get("locale") or cfg.language, "en")


def credit_files(cfg, cp) -> list:
    """Credit only for music actually used: the selected intro.music.file (its <name>.CREDIT.txt) + copy.music_credits."""
    out = []
    mf = (cfg.get("intro", default={}) or {}).get("music", {}) or {}
    if mf.get("file"):
        c = os.path.splitext(cfg.p(mf["file"]))[0] + ".CREDIT.txt"
        if os.path.exists(c):
            out.append(c)
    for x in cp.get("music_credits") or []:
        c = cfg.p(x)
        if os.path.exists(c) and c not in out:
            out.append(c)
    return out


def write_skeleton(cfg, cp) -> str:
    p = cfg.p(cp.get("source") or "PROJECT/_pipeline/copy_source.md")
    if not os.path.exists(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w", encoding="utf8").write(SKELETON.get(copy_language(cfg, cp), SKELETON["en"]))
    return p


def _run(cfg: Config, cp: dict):
    src = parse(cfg.p(cp["source"]))
    miss = [s for s in ("YOUTUBE", "SPOTIFY") if not src.get(s, "").strip()]
    if miss:
        raise SystemExit(f"copy source {cp['source']} has no {miss} section text yet")
    M = load_result(cfg, "master") or {}; C = load_result(cfg, "chapters") or {}
    from .chapters import hms
    chapters = "\n".join(f"({hms(c['s'])}) - {c['title']}" for c in C.get("chapters", []))
    probs, fixed = [], 0
    sw = cfg.swiss
    loc = copy_language(cfg, cp)
    T = LABELS.get(loc, LABELS["en"])
    def swiss(t):
        nonlocal fixed
        if not sw:
            return t
        n = t.count("ß"); fixed += n
        return t.replace("ß", "ss")
    src = {k: swiss(v) for k, v in src.items()}
    titles = [re.sub(r"^\s*\d+\.\s*", "", t).strip() for t in src.get("TITLES", "").splitlines() if t.strip()]
    for t in titles:
        if len(t) > 100: probs.append(f"title > 100 chars: {t}")
    links = src.get("LINKS", "")
    # music credits (e.g. Incompetech CC BY 4.0) written by `podpipe.music_fallback download` next to the MP3
    credits = "\n\n".join(open(f, encoding="utf8").read().strip() for f in credit_files(cfg, cp))
    def fill(t):
        t = t.replace("{{CHAPTERS}}", chapters).replace("{{LINKS}}", links)
        if "{{MUSIC_CREDIT}}" in t:
            return t.replace("{{MUSIC_CREDIT}}", credits)
        return t + ("\n\n" + ("Musik" if loc == "de" else "Music") + ":\n" + credits if credits and credits.splitlines()[0] not in t else "")
    yt, sp = fill(src["YOUTUBE"]), fill(src["SPOTIFY"])
    lo, hi = cp.get("spotify_target", [1800, 2200])
    if not lo <= len(sp) <= hi: probs.append(f"Spotify text {len(sp)} chars (target {lo}-{hi})")
    if len(yt) > 5000: probs.append(f"YouTube description {len(yt)} chars > 5000")
    urls = sorted(set(re.findall(r"https?://[^\s)»]+", yt + "\n" + sp)))
    lk = {u: check_link(u) for u in urls}
    for u, st in lk.items():
        if st not in ("200",) and not st.startswith("not machine"):
            probs.append(f"link {u} -> {st}")
    tl = M.get("timeline", ""); spec = M.get("spec", {})
    dur = spec.get("duration_s", 0)
    show = cp.get("show") or cfg.get("show", "name", default="")
    guest = cp.get("guest") or cfg.get("people", "guest", "name", default="")
    h = spec.get("h") or cfg.resolution[1]
    res_l = "4K" if h >= 2160 else f"{h}p"
    head = [f"{str(show).upper()} – {T['episode']} {cp.get('number', cfg.raw.get('episode', ''))} – {str(guest).upper()} – {T['draft']}",
            f"{T['basis'].format(res=res_l)} {os.path.basename(M.get('master', ''))}, {T['runtime']} {tc(dur, True, cfg.fps)} (= {dur:.2f} s), {cfg.fps_label} fps",
            f"{T['thumb']}: {cp.get('thumbnail', T['thumb_none'])}",
            T["status"].format(d=time.strftime('%Y-%m-%d')), ""]
    bar = "=" * 62
    def sec(n, t, body): return [bar, f"{n}. {t}", bar, body, ""]
    link_notes = "\n".join(f"  {u}: {('HTTP ' + st) if st.isdigit() else st}" for u, st in lk.items())
    tl_lines = "\n".join(f"  {i}. {t}   [{len(t)} {T['chars']}]" for i, t in enumerate(titles, 1))
    body = head
    body += sec(0, T["notes"], src.get("NOTES", "") + f"\n- {T['linkcheck']} ({time.strftime('%Y-%m-%d %H:%M')}):\n" + link_notes)
    body += sec(1, f"{T['titles']} ({len(titles)})", tl_lines + "\n\n" + src.get("RECOMMENDATION", "") + "\n" + T["title_rule"])
    body += sec(2, T["yt"], yt + ("\n\n" + src["TAGS"] if src.get("TAGS") else "") + ("\n\n" + src["PINNED"] if src.get("PINNED") else ""))
    body += sec(3, T["sp"], sp + "\n\n" + T["sp_note"].format(n=len(sp)))
    body += sec(4, f"{T['chapters']} ({len(C.get('chapters', []))}, {T['separate']})", chapters)
    text = "\n".join(body)
    if sw and "ß" in text: probs.append("ß left in text")
    out_dir = M.get("out_dir") or cfg.outp("")
    name = cp.get("out_name") or (tl.rsplit("-Edit-", 1)[0] + "-Distribution_Copy.txt" if tl else "Distribution_Copy.txt")
    op = os.path.join(out_dir, name)
    open(op, "w", encoding="utf8").write(text)
    res = {"file": op, "titles": titles, "youtube_chars": len(yt), "spotify_chars": len(sp), "links": lk, "sz_fixed": fixed, "problems": probs}
    L = [f"# copy -> {op}", f"- {len(titles)} titles; YouTube {len(yt)} chars; Spotify {len(sp)} chars; chapters {len(C.get('chapters', []))}",
         f"- ß→ss fixed: {fixed}"] + [f"- link {u}: {st}" for u, st in lk.items()][:20]
    L.append("FLAGS: " + ("; ".join(probs) if probs else "none"))
    return res, L


def run(cfg: Config, force=False):
    cp = dict(cfg.get("copy", default=None) or {})
    cp.setdefault("source", "PROJECT/_pipeline/copy_source.md")
    if not os.path.exists(cfg.p(cp["source"])):
        p = write_skeleton(cfg, cp)
        raise SystemExit(f"copy: wrote a skeleton source file {p}; fill in titles and descriptions (on-brand, see "
                         "BRAND_BRIEF.md / SHOW.md), then run `copy` again")
    ins = [cfg.p(cp["source"]), cfg.outp("chapters.json"), cfg.outp("master.json")] + credit_files(cfg, cp)
    run_stage(cfg, "copy", lambda: _run(cfg, cp), cp, ins, force)
