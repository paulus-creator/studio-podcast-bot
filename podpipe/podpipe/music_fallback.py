"""Free intro-music fallback: Incompetech (Kevin MacLeod), licensed CC BY 4.0. Stdlib only.

Used when the show has no paid music subscription (Artlist / Audiio). Fetches and caches the official catalogue
(https://incompetech.com/music/royalty-free/pieces.json), filters by BPM range, mood ("feel"), genre and duration,
downloads the chosen MP3 into <episode>/MUSIC/ and writes the exact CC BY 4.0 credit block that MUST go into the
YouTube/Spotify description (also saved next to the MP3 as <title>.CREDIT.txt).

    python -m podpipe.music_fallback search [--bpm 70-85] [--mood calming,relaxed] [--genre contemporary] [--limit 10]
    python -m podpipe.music_fallback download "Title" --episode "<episode folder>"
    python -m podpipe.music_fallback credit "Title"

Duration preference: 45-90 s pieces first (fit a ~60 s intro without editing); longer pieces with a known BPM are
kept as "cuttable" (bar-aligned cut in the intro stage); stings < 30 s are skipped unless --allow-short.
"""
from __future__ import annotations
import argparse, json, os, re, sys, time, urllib.parse, urllib.request

BASE = "https://incompetech.com/music/royalty-free"
PIECES_URL = f"{BASE}/pieces.json"
GENRE_URL = f"{BASE}/genre.json"
MP3_URL = f"{BASE}/mp3-royaltyfree/" + "{filename}"
CACHE_DIR = os.path.expanduser(os.environ.get("PODPIPE_CACHE", "~/.cache/podpipe"))
TTL_S = 7 * 24 * 3600
UA = {"User-Agent": "Mozilla/5.0 (podpipe music_fallback)"}
CREDIT = ('"{title}" Kevin MacLeod (incompetech.com)\n'
          "Licensed under Creative Commons: By Attribution 4.0\n"
          "https://creativecommons.org/licenses/by/4.0/")


def _get(url: str, timeout=60) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _cached_json(url: str, name: str, refresh=False):
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = os.path.join(CACHE_DIR, name)
    if not refresh and os.path.exists(p) and time.time() - os.path.getmtime(p) < TTL_S:
        return json.load(open(p, encoding="utf8"))
    try:
        data = json.loads(_get(url).decode("utf8"))
    except Exception as e:                      # offline: fall back to a stale cache if there is one
        if os.path.exists(p):
            print(f"warning: {url} not reachable ({e}); using cached copy", file=sys.stderr)
            return json.load(open(p, encoding="utf8"))
        raise
    tmp = p + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf8"))
    os.replace(tmp, p)
    return data


def catalogue(refresh=False) -> list[dict]:
    pieces = _cached_json(PIECES_URL, "incompetech_pieces.json", refresh)
    try:
        genres = {str(g["id"]): g["genre"] for g in _cached_json(GENRE_URL, "incompetech_genre.json", refresh)}
    except Exception:
        genres = {}
    out = []
    for p in pieces:
        h, m, s = (list(map(int, re.findall(r"\d+", p.get("length") or "0:0:0"))) + [0, 0, 0])[:3]
        out.append({
            "title": p.get("title", ""), "filename": p.get("filename", ""),
            "bpm": int(p["bpm"]) if str(p.get("bpm") or "").isdigit() else None,
            "duration_s": h * 3600 + m * 60 + s,
            "genre": genres.get(str(p.get("genre")), str(p.get("genre") or "")),
            "moods": [f.strip().lower() for f in (p.get("feel") or "").split(",") if f.strip()],
            "instruments": p.get("instruments") or "", "description": p.get("description") or "",
            "isrc": p.get("isrc"),
        })
    return out


def _range(s: str | None):
    if not s:
        return None
    a, _, b = str(s).partition("-")
    return float(a), float(b or a)


def search(bpm=None, mood=None, genre=None, min_s=30, max_s=600, prefer=(45, 90), limit=10, allow_short=False, refresh=False):
    """Ranked candidates. bpm: (lo, hi) or None; mood/genre: comma lists (any match)."""
    moods = [m.strip().lower() for m in (mood or "").split(",") if m.strip()]
    genres = [g.strip().lower() for g in (genre or "").split(",") if g.strip()]
    res = []
    for p in catalogue(refresh):
        d = p["duration_s"]
        if p["genre"].lower() == "stings" and not allow_short:
            continue
        if d < (1 if allow_short else min_s) or d > max_s:
            continue
        if bpm and (p["bpm"] is None or not bpm[0] <= p["bpm"] <= bpm[1]):
            continue
        if moods and not set(moods) & set(p["moods"]):
            continue
        if genres and p["genre"].lower() not in genres:
            continue
        fits = prefer[0] <= d <= prefer[1]
        cuttable = not fits and p["bpm"] is not None and d > prefer[1]
        score = (3.0 if fits else 1.5 if cuttable else 0.0) + len(set(moods) & set(p["moods"]))
        if bpm and p["bpm"]:
            score += 1.0 - abs(p["bpm"] - sum(bpm) / 2) / max(1.0, (bpm[1] - bpm[0]) / 2 + 1)
        res.append(dict(p, fit="fits" if fits else "cuttable" if cuttable else "edit", score=round(score, 2),
                        mp3_url=MP3_URL.format(filename=urllib.parse.quote(p["filename"]))))
    res.sort(key=lambda x: (-x["score"], abs(x["duration_s"] - 60)))
    return res[:limit]


def find(title: str) -> dict:
    t = title.strip().lower()
    cat = catalogue()
    hit = next((p for p in cat if p["title"].lower() == t), None) or next((p for p in cat if t in p["title"].lower()), None)
    if not hit:
        raise SystemExit(f"not in the Incompetech catalogue: {title!r}")
    return dict(hit, mp3_url=MP3_URL.format(filename=urllib.parse.quote(hit["filename"])))


def credit(title: str) -> str:
    return CREDIT.format(title=title)


def download(title: str, episode_root: str) -> dict:
    p = find(title)
    music = os.path.join(os.path.abspath(episode_root), "MUSIC")
    os.makedirs(music, exist_ok=True)
    dst = os.path.join(music, p["filename"])
    if not os.path.exists(dst):                 # idempotent: never re-download or overwrite
        tmp = dst + ".part"
        with open(tmp, "wb") as f:
            f.write(_get(p["mp3_url"], timeout=600))
        os.replace(tmp, dst)
    cr = credit(p["title"])
    cp = os.path.splitext(dst)[0] + ".CREDIT.txt"
    if not os.path.exists(cp):
        open(cp, "w", encoding="utf8").write(cr + "\n")
    return {"file": dst, "credit_file": cp, "credit": cr, "title": p["title"], "bpm": p["bpm"], "duration_s": p["duration_s"]}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="podpipe.music_fallback", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("--bpm", help="range like 70-85 (or single value)")
    s.add_argument("--mood", help="comma list of Incompetech feels, e.g. calming,relaxed,uplifting")
    s.add_argument("--genre", help="comma list, e.g. contemporary,soundtrack")
    s.add_argument("--min-s", type=float, default=30); s.add_argument("--max-s", type=float, default=600)
    s.add_argument("--limit", type=int, default=10); s.add_argument("--allow-short", action="store_true")
    s.add_argument("--refresh", action="store_true"); s.add_argument("--json", action="store_true")
    d = sub.add_parser("download"); d.add_argument("title"); d.add_argument("--episode", required=True)
    c = sub.add_parser("credit"); c.add_argument("title")
    a = ap.parse_args(argv)
    if a.cmd == "search":
        r = search(_range(a.bpm), a.mood, a.genre, a.min_s, a.max_s, limit=a.limit, allow_short=a.allow_short, refresh=a.refresh)
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=1)); return
        for x in r:
            m, sec = divmod(x["duration_s"], 60)
            print(f"{x['score']:5.2f}  {x['title'][:38]:38s} {x['bpm'] or '?':>4} BPM  {m}:{sec:02d}  {x['fit']:8s} {x['genre']:12s} {', '.join(x['moods'])}")
    elif a.cmd == "download":
        r = download(a.title, a.episode)
        print(f"saved {r['file']}\ncredit file {r['credit_file']}\n"
              f"BPM: {r['bpm'] if r['bpm'] else 'unknown (leave intro.music.bpm empty: it is estimated from the track)'}"
              f"   duration: {r['duration_s']} s\n"
              f"episode.yaml:  intro: {{music: {{file: MUSIC/{os.path.basename(r['file'])}"
              f"{', bpm: ' + str(r['bpm']) if r['bpm'] else ''}}}}}\n\n"
              f"Put this in the YouTube/Spotify description (added automatically by `copy`):\n{r['credit']}")
    else:
        print(credit(find(a.title)["title"]))


if __name__ == "__main__":
    main()
