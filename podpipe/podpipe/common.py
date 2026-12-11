"""Shared helpers: config, ffmpeg/ffprobe, audio cache, idempotent stage runner."""
from __future__ import annotations
import hashlib, json, os, subprocess, sys, time
import numpy as np
import yaml
from . import __version__

CACHE_SR = 16000          # all analysis audio is cached as mono float32 @16 kHz


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def tc(t: float, frames: bool = False, fps: int = 25) -> str:
    """seconds -> h:mm:ss (or h:mm:ss:ff)."""
    neg = t < 0
    t = abs(t)
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    base = f"{h}:{m:02d}:{s:02d}"
    if frames:
        base += f":{int(round((t - int(t)) * fps)) % fps:02d}"
    return ("-" if neg else "") + base


PKG_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(PKG_DIR, "capkit", "fonts")
SHOW_DIRNAME = "Default Project Assets"
SHOW_FILE = "show.yaml"


def _first_existing(*paths, default=""):
    for p in paths:
        if p and os.path.exists(os.path.expanduser(p)):
            return os.path.expanduser(p)
    return default


def _macos_tool_defaults() -> dict:
    return {
        "resolve_dir": _first_existing(
            "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
            os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"),
            default="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"),
        "resolve_lib": _first_existing(
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
            default="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"),
        "homebrew_bin": _first_existing("/opt/homebrew/bin", "/usr/local/bin", default="/opt/homebrew/bin"),
        "work_dir": "~/podpipe_work",
    }


# Defaults for <PodcastRoot>/Default Project Assets/show.yaml. Every key can be overridden in show.yaml,
# and every show.yaml key can be overridden again in episode.yaml (episode wins).
SHOW_DEFAULTS = {
    "show": {"name": "My Podcast", "host": "Host", "language": "de", "swiss_orthography": False,
             "locale": "de", "glossary": []},
    "brand": {"accent": "#E0457B", "caption_color": "#E0457B"},
    "fonts": {"serif": os.path.join(FONT_DIR, "InstrumentSerif-Italic.ttf"),
              "sans": os.path.join(FONT_DIR, "InterTight-VariableFont_wght.ttf"),
              "display": os.path.join(FONT_DIR, "Anton-Regular.ttf")},
    "intro": {"logo_src": ""},
    "audio": {"target_lufs": -12.2, "auphonic_target_lufs": -15, "max_true_peak": -1.0,
              "mixpre_guest_channel": 3, "mixpre_host_channel": 4},
    "video": {"fps": 25},
    "tools": {},
}


def deep_merge(base: dict, over: dict) -> dict:
    """Recursive dict merge; values from `over` win, lists/scalars are replaced, never mutates the inputs."""
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def find_show_yaml(root: str | None = None, explicit: str | None = None, episode_path: str | None = None) -> str | None:
    """--show / $PODPIPE_SHOW / <episode root>/../Default Project Assets/show.yaml (also tried next to episode.yaml)."""
    for c in (explicit, os.environ.get("PODPIPE_SHOW")):
        if c:
            c = os.path.abspath(os.path.expanduser(c))
            if os.path.isdir(c):
                c = os.path.join(c, SHOW_FILE)
            if not os.path.exists(c):
                raise SystemExit(f"show file not found: {c}")
            return c
    seen = []
    for base in (root, os.path.dirname(os.path.abspath(episode_path)) if episode_path else None):
        d = os.path.abspath(base) if base else None
        for _ in range(4):          # episode root, its parent, ... (episode.yaml may sit in PROJECT/_pipeline/)
            if not d or d in seen:
                break
            seen.append(d)
            for cand in (os.path.join(d, SHOW_DIRNAME, SHOW_FILE), os.path.join(os.path.dirname(d), SHOW_DIRNAME, SHOW_FILE)):
                if os.path.exists(cand):
                    return cand
            d = os.path.dirname(d)
    return None


def load_show(path: str | None) -> dict:
    show = {}
    if path:
        with open(path, encoding="utf8") as f:
            show = yaml.safe_load(f) or {}
    merged = deep_merge(SHOW_DEFAULTS, show)
    merged["tools"] = deep_merge(_macos_tool_defaults(), {k: v for k, v in (merged.get("tools") or {}).items() if v not in (None, "")})
    return merged


def font_path(cfg_or_show, kind: str) -> str:
    """Font for kind in (serif, sans, display); relative paths are resolved against Default Project Assets."""
    fonts = (cfg_or_show.get("fonts", default={}) if isinstance(cfg_or_show, Config) else cfg_or_show.get("fonts", {})) or {}
    p = fonts.get(kind) or SHOW_DEFAULTS["fonts"][kind]
    p = os.path.expanduser(p)
    if not os.path.isabs(p) and isinstance(cfg_or_show, Config) and cfg_or_show.show_dir:
        p = os.path.join(cfg_or_show.show_dir, p)
    return p if os.path.exists(p) else SHOW_DEFAULTS["fonts"][kind]


def load_font(path: str, size: int, weight: int | None = None):
    """PIL font; for variable fonts (Inter Tight) the weight axis is set when given."""
    from PIL import ImageFont
    f = ImageFont.truetype(path, int(size))
    if weight:
        try:
            f.set_variation_by_axes([weight])
        except Exception:
            pass
    return f


def hex_rgb(h: str) -> tuple:
    h = str(h).lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def to_ss(text: str) -> str:
    return text.replace("ß", "ss").replace("ẞ", "SS")


def add_tool_path(homebrew_bin: str | None = None):
    for d in (homebrew_bin, "/opt/homebrew/bin", "/usr/local/bin"):
        if d and d not in os.environ.get("PATH", "").split(":"):
            os.environ["PATH"] = os.environ.get("PATH", "") + ":" + d


add_tool_path()


class Config:
    """episode.yaml merged over <PodcastRoot>/Default Project Assets/show.yaml (episode wins) over SHOW_DEFAULTS.
    `raw` = merged view used by all stages, `episode_raw` = episode.yaml only (decides which stages are configured)."""

    def __init__(self, path: str, show: str | None = None):
        self.path = os.path.abspath(path)
        with open(self.path, encoding="utf8") as f:
            self.episode_raw = yaml.safe_load(f) or {}
        ep = self.episode_raw
        self.root = ep["root"]
        self.show_path = find_show_yaml(self.root, show or ep.get("show_file"), self.path)
        self.show_dir = os.path.dirname(self.show_path) if self.show_path else None
        raw = deep_merge(load_show(self.show_path), ep)
        sh, au = raw["show"], raw["audio"]
        raw.setdefault("fps", raw["video"].get("fps", 25))
        raw.setdefault("language", sh.get("language", "de"))
        people = raw.setdefault("people", {})
        people["host"] = deep_merge({"name": sh.get("host", "Host"), "mixpre_channel": au.get("mixpre_host_channel", 4)}, people.get("host") or {})
        people["guest"] = deep_merge({"name": "Guest", "mixpre_channel": au.get("mixpre_guest_channel", 3)}, people.get("guest") or {})
        gl = raw.setdefault("glossary", {}) or {}
        names = list(gl.get("names") or [])
        for n in [people["guest"]["name"], people["host"]["name"], sh.get("name")] + list(sh.get("glossary") or []):
            if n and n not in names:
                names.append(n)
        gl["names"] = names
        raw["glossary"] = gl
        self.raw = raw
        add_tool_path(raw["tools"].get("homebrew_bin"))
        self.fps = int(raw.get("fps", 25))
        self.out = os.path.join(self.root, self.raw.get("pipeline_dir", "PROJECT/_pipeline"))
        self.cache_dir = os.path.join(self.out, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)

    def p(self, rel: str) -> str:
        return rel if os.path.isabs(rel) else os.path.join(self.root, rel)

    def get(self, *keys, default=None):
        d = self.raw
        for k in keys:
            if not isinstance(d, dict) or k not in d:
                return default
            d = d[k]
        return d

    @property
    def sessions(self) -> dict:
        return self.raw["sessions"]

    @property
    def people_fp(self) -> dict:
        return {k: [v.get('name'), v.get('mixpre_channel')] for k, v in self.raw['people'].items()}

    def chan(self, who: str) -> int:
        return int(self.raw["people"][who]["mixpre_channel"])

    def name(self, who: str) -> str:
        return self.raw["people"][who]["name"]

    def outp(self, name: str) -> str:
        return os.path.join(self.out, name)

    def ep(self, *keys, default=None):
        """Lookup in episode.yaml only (stage sections are opt-in per episode)."""
        d = self.episode_raw
        for k in keys:
            if not isinstance(d, dict) or k not in d:
                return default
            d = d[k]
        return d

    @property
    def swiss(self) -> bool:
        return bool(self.get("show", "swiss_orthography", default=False))

    def show_asset(self, rel: str | None) -> str | None:
        """Path relative to Default Project Assets (or absolute); None when empty or missing."""
        if not rel:
            return None
        p = os.path.expanduser(str(rel))
        if not os.path.isabs(p):
            p = os.path.join(self.show_dir or self.root, p)
        return p if os.path.exists(p) else None

    def resolve_env(self) -> dict:
        t = self.get("tools", default={}) or {}
        env = dict(os.environ)
        if t.get("resolve_dir"):
            env.setdefault("RESOLVE_SCRIPT_API", t["resolve_dir"])
        if t.get("resolve_lib"):
            env.setdefault("RESOLVE_SCRIPT_LIB", t["resolve_lib"])
        return env


# ---------------------------------------------------------------- ffmpeg
def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def ffprobe(path: str) -> dict:
    r = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {r.stderr[:300]}")
    return json.loads(r.stdout)


def probe_duration(path: str) -> float:
    return float(ffprobe(path)["format"]["duration"])


def _fsig(path: str) -> str:
    st = os.stat(path)
    return f"{path}|{st.st_size}|{int(st.st_mtime)}"


def ensure_cache(cfg: Config, session: str) -> dict:
    """Mono float32 16 kHz files for MixPre (mix, guest, host), camera audio and program audio.
    Returns {name: path}. Re-uses existing files if source size/mtime match (idempotent)."""
    s = cfg.sessions[session]
    meta_path = os.path.join(cfg.cache_dir, f"{session}_cache.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    out = {}
    # MixPre: one pass for the three mono feeds
    mp = cfg.p(s["mixpre"])
    names = {"mix": None, "guest": cfg.chan("guest"), "host": cfg.chan("host")}
    paths = {k: os.path.join(cfg.cache_dir, f"{session}_{k}.f32") for k in names}
    sig = _fsig(mp)
    if not (all(os.path.exists(p) for p in paths.values()) and meta.get("mixpre") == sig):
        log(f"cache: extracting MixPre {session} ({os.path.basename(mp)})")
        g, h = cfg.chan("guest") - 1, cfg.chan("host") - 1
        fc = ("[0:a]asplit=3[a][b][c];[a]pan=mono|c0=0.5*c0+0.5*c1[m];"
              f"[b]pan=mono|c0=c{g}[g];[c]pan=mono|c0=c{h}[h]")
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", mp, "-filter_complex", fc]
        for lab, key in (("m", "mix"), ("g", "guest"), ("h", "host")):
            cmd += ["-map", f"[{lab}]", "-ar", str(CACHE_SR), "-f", "f32le", paths[key] + ".tmp"]
        r = run(cmd)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg cache failed: " + r.stderr[:500])
        for k, p in paths.items():
            os.replace(p + ".tmp", p)
        meta["mixpre"] = sig
    out.update(paths)
    # cameras + program audio (used by sync only)
    srcs = {f"cam_{k}": v for k, v in (s.get("videos") or {}).items()}
    if s.get("program_audio"):
        srcs["program"] = s["program_audio"]
    for k, rel in srcs.items():
        src = cfg.p(rel)
        dst = os.path.join(cfg.cache_dir, f"{session}_{k}.f32")
        sg = _fsig(src)
        if not (os.path.exists(dst) and meta.get(k) == sg):
            log(f"cache: extracting {k} {session} ({os.path.basename(src)})")
            r = run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-map", "0:a:0", "-ac", "1",
                     "-ar", str(CACHE_SR), "-f", "f32le", dst + ".tmp"])
            if r.returncode != 0:
                raise RuntimeError(f"ffmpeg cache failed for {k}: {r.stderr[:500]}")
            os.replace(dst + ".tmp", dst)
            meta[k] = sg
        out[k] = dst
    json.dump(meta, open(meta_path, "w"), indent=1)
    return out


def load_f32(path: str) -> np.ndarray:
    return np.fromfile(path, dtype=np.float32)


def frame_db(x: np.ndarray, hop: int) -> np.ndarray:
    """Power per frame in dBFS (10*log10(mean(x^2)))."""
    n = len(x) // hop
    if n == 0:
        return np.zeros(0)
    p = (x[: n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1)
    return 10 * np.log10(p + 1e-20)


# ---------------------------------------------------------------- stage runner
def fingerprint(stage: str, params: dict, inputs: list[str]) -> str:
    h = hashlib.sha1()
    h.update(__version__.encode())
    h.update(stage.encode())
    h.update(json.dumps(params, sort_keys=True, default=str).encode())
    for p in sorted(inputs):
        h.update((_fsig(p) if os.path.exists(p) else p + "|missing").encode())
    return h.hexdigest()[:16]


def write_json(path: str, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=_jd)
    os.replace(tmp, path)


def _jd(o):
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    return str(o)


def run_stage(cfg: Config, stage: str, func, params: dict, inputs: list[str], force=False):
    """Idempotent: skips when the stored fingerprint matches. func() -> (result, summary_lines<=30)."""
    jpath, spath = cfg.outp(f"{stage}.json"), cfg.outp(f"{stage}_summary.md")
    fp = fingerprint(stage, params, inputs)
    if not force and os.path.exists(jpath):
        try:
            if json.load(open(jpath, encoding="utf8")).get("fingerprint") == fp:
                log(f"[{stage}] up to date (fingerprint {fp}), use --force to redo")
                print(open(spath, encoding="utf8").read())
                return
        except Exception:
            pass
    t0 = time.time()
    result, lines = func()
    if len(lines) > 30:   # keep the FLAGS block, trim the middle
        i = next((k for k, x in enumerate(lines) if x.startswith("FLAGS:")), len(lines))
        tail = lines[i:][:12]
        lines = lines[: 30 - len(tail) - 1] + ["(… summary trimmed, full data in the JSON)"] + tail
    write_json(jpath, {"stage": stage, "version": __version__, "fingerprint": fp,
                       "created": time.strftime("%Y-%m-%d %H:%M:%S"), "elapsed_s": round(time.time() - t0, 1),
                       "params": params, "result": result})
    with open(spath, "w", encoding="utf8") as f:
        f.write("\n".join(lines) + "\n")
    log(f"[{stage}] done in {time.time() - t0:.0f}s -> {jpath}")
    print("\n".join(lines))


def load_result(cfg: Config, stage: str):
    p = cfg.outp(f"{stage}.json")
    if not os.path.exists(p):
        return None
    return json.load(open(p, encoding="utf8"))["result"]


def active_gate(lv: np.ndarray) -> float:
    """Speech gate: max(p10+14 dB, p90-24 dB)."""
    return max(float(np.percentile(lv, 10)) + 14, float(np.percentile(lv, 90)) - 24)


def speaker_split(lg: np.ndarray, lh: np.ndarray):
    """Gain-independent speaker boundary: d = guest_dB - host_dB over frames where either channel is active.
    1-D 2-means on d (guest cluster high, host cluster low). Returns (tau, c_host, c_guest, n_frames).
    A frame/segment is 'guest' if its mean d > tau. Robust to unequal gains and unequal speaking shares."""
    n = min(len(lg), len(lh))
    lg, lh = lg[:n], lh[:n]
    act = (lg > active_gate(lg)) | (lh > active_gate(lh))
    d = (lg - lh)[act]
    if len(d) < 50:
        return 0.0, -10.0, 10.0, int(len(d))
    c0, c1 = float(np.percentile(d, 2)), float(np.percentile(d, 98))
    for _ in range(30):
        tau = (c0 + c1) / 2
        lo, hi = d[d <= tau], d[d > tau]
        if len(lo) == 0 or len(hi) == 0:
            break
        c0n, c1n = float(lo.mean()), float(hi.mean())
        if abs(c0n - c0) + abs(c1n - c1) < 1e-3:
            break
        c0, c1 = c0n, c1n
    return float((c0 + c1) / 2), c0, c1, int(len(d))
