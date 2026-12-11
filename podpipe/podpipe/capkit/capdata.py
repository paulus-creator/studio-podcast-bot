"""Caption data for render.py, loaded from the JSON spec written by the podpipe `captions` stage (env CAPSPEC).
Exports: FPS, W_, H_, CUTS, LOGO, SPK, SIDE, FACES, head_rect, zone, shot_of, OUT_END, build."""
import json, os
_S = json.load(open(os.environ["CAPSPEC"], encoding="utf8"))
FPS = _S["fps"]; W_, H_ = 1920, 1080
CUTS = _S["cuts"]; LOGO = _S["logo"]
SPK = _S["spk"]; SIDE = _S["side"]
FACES = {int(k): v for k, v in _S["faces"].items()}
HAIR = _S["hair"]
MARGIN = _S.get("zone_margin", 40)
ZY = _S.get("zone_y", [110, 970])
OUT_END = _S["out_end"]


def head_rect(sh):
    x0, y0, x1, y1 = FACES[sh]; w = x1 - x0; h = y1 - y0
    k = HAIR[sh]
    return (x0 - k * w, 0, x1 + k * w, y1 + 0.55 * h)


def zone(sh):
    hx0, _, hx1, _ = head_rect(sh); m = MARGIN
    if SIDE[sh] == "right":
        return (int(hx1 + m), ZY[0], _S.get("zone_x_max", 1860), ZY[1])
    return (_S.get("zone_x_min", 70), ZY[0], int(hx0 - m), ZY[1])


def shot_of(t):
    return max(k for k, c in enumerate(CUTS[:-1]) if t >= c - 1e-6)


def build():
    return [dict(p, toks=[list(x) for x in p["toks"]]) for p in _S["phrases"]]
