"""Shared helpers: config, ffmpeg/ffprobe, audio cache, idempotent stage runner."""
from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, time, unicodedata, urllib.request
from fractions import Fraction
import numpy as np
import yaml
from . import __version__

CACHE_SR = 16000          # all analysis audio is cached as mono float32 @16 kHz


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def tc(t: float, frames: bool = False, fps: float = 25) -> str:
    """seconds -> h:mm:ss (or h:mm:ss:ff; ff counts nominal frames, e.g. 0..29 at 29.97 fps)."""
    neg = t < 0
    t = abs(t)
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    base = f"{h}:{m:02d}:{s:02d}"
    if frames:
        nom = max(1, int(round(float(fps))))
        base += f":{min(nom - 1, int((t - int(t)) * float(fps) + 1e-6)):02d}"
    return ("-" if neg else "") + base


# ---------------------------------------------------------------- frame rates
_NTSC = {23.976: Fraction(24000, 1001), 23.98: Fraction(24000, 1001), 29.97: Fraction(30000, 1001),
         47.952: Fraction(48000, 1001), 59.94: Fraction(60000, 1001), 119.88: Fraction(120000, 1001)}


def parse_fps(v) -> Fraction:
    """25 | 29.97 | "29.97" | "30000/1001" | Fraction -> exact Fraction (NTSC rates snap to n*1000/1001)."""
    if isinstance(v, Fraction):
        fr = v
    elif v is None or str(v).strip() in ("", "0", "0/0"):
        raise ValueError(f"invalid frame rate {v!r}")
    else:
        s = str(v).strip()
        fr = Fraction(s) if "/" in s else Fraction(s).limit_denominator(1001)
    if fr <= 0:
        raise ValueError(f"invalid frame rate {v!r}")
    for k, exact in _NTSC.items():
        if abs(float(fr) - k) < 0.006:
            return exact
    if fr.denominator != 1 and abs(fr - round(fr)) < Fraction(1, 1000):
        return Fraction(round(fr))
    return fr


def fps_label(fr) -> str:
    """Fraction -> the label Resolve/editors use: '25', '29.97', '23.976', '59.94'."""
    fr = parse_fps(fr)
    if fr.denominator == 1:
        return str(fr.numerator)
    f = float(fr)
    for k in (23.976, 29.97, 47.952, 59.94, 119.88):
        if abs(f - k) < 0.006:
            return str(k)
    return f"{f:.3f}".rstrip("0").rstrip(".")


def fps_rational(fr) -> str:
    fr = parse_fps(fr)
    return f"{fr.numerator}/{fr.denominator}"


def frames_to_samples(frames: int, sr: int, fps) -> int:
    """Exact sample index of a frame boundary (no integer-division drift: 30 fps @16 kHz is 533.33 samples)."""
    fr = parse_fps(fps)
    return int(round(Fraction(int(frames)) * int(sr) / fr))


def frame_db_fps(x: np.ndarray, sr: int, fps) -> np.ndarray:
    """Power per VIDEO frame in dBFS on the exact frame grid (frame k = samples [round(k*sr/fps), round((k+1)*sr/fps)))."""
    fr = parse_fps(fps)
    n = int(len(x) * fr / sr)
    if n <= 0:
        return np.zeros(0)
    edges = np.array([int(round(Fraction(k) * sr / fr)) for k in range(n + 1)], dtype=np.int64)
    sq = np.concatenate([[0.0], np.cumsum(x[: edges[-1]].astype(np.float64) ** 2)])
    p = (sq[edges[1:]] - sq[edges[:-1]]) / np.maximum(1, edges[1:] - edges[:-1])
    return 10 * np.log10(p + 1e-20)


# ---------------------------------------------------------------- language
_LANG_NAMES = {"english": "en", "englisch": "en", "anglais": "en", "deutsch": "de", "german": "de", "allemand": "de",
               "schweizerdeutsch": "de", "swiss german": "de", "français": "fr", "francais": "fr", "french": "fr",
               "französisch": "fr", "italiano": "it", "italian": "it", "italienisch": "it", "español": "es",
               "espanol": "es", "spanish": "es", "spanisch": "es", "nederlands": "nl", "dutch": "nl", "português": "pt",
               "portuguese": "pt"}


def normalize_language(v, default: str = "de") -> str:
    """'de-CH' -> 'de', 'en_US'/'en-GB' -> 'en', 'English' -> 'en', 'Deutsch' -> 'de' (faster-whisper codes)."""
    if v is None or str(v).strip() == "":
        return default
    s = str(v).strip().lower()
    if s in _LANG_NAMES:
        return _LANG_NAMES[s]
    s = re.split(r"[-_ ]", s)[0]
    if s in _LANG_NAMES:
        return _LANG_NAMES[s]
    if re.fullmatch(r"[a-z]{2,3}", s):
        return s
    raise SystemExit(f"show.language {v!r} is not a language code; use e.g. en, de, fr")


# ---------------------------------------------------------------- volumes / disk
VOLUMES_ROOT = "/Volumes"


def check_mounted(path: str, volumes_root: str | None = None):
    """If path lives on /Volumes/<name>, that volume must be mounted and writable (never fall through to
    PermissionError: '/Volumes' or silently write onto the internal disk)."""
    vr = os.path.abspath(volumes_root or VOLUMES_ROOT)
    p = os.path.abspath(os.path.expanduser(path))
    if not p.startswith(vr + os.sep):
        return
    vol = os.path.join(vr, p[len(vr) + 1:].split(os.sep)[0])
    mounted = os.path.ismount(vol) or (volumes_root is not None and os.path.isdir(vol))
    if not mounted:
        others = sorted(x for x in os.listdir(vr) if not x.startswith(".")) if os.path.isdir(vr) else []
        hint = f" Mounted volumes: {', '.join(others)}." if others else ""
        sim = [o for o in others if o.split(" ")[0] == os.path.basename(vol).split(" ")[0] and o != os.path.basename(vol)]
        if sim:
            hint += f" '{sim[0]}' looks like the same drive under a new name: open its episode.yaml from there (root is resolved relative to it)."
        raise SystemExit(f"Drive '{os.path.basename(vol)}' is not connected/mounted ({vol}). Plug in the drive (and allow access "
                         f"if macOS asks about a removable volume), then run again.{hint}")
    if not os.access(vol, os.W_OK):
        raise SystemExit(f"Drive '{os.path.basename(vol)}' is mounted read-only or not writable ({vol}). "
                         "Check Finder > Get Info > Sharing & Permissions, or the macOS 'removable volume' permission.")


def free_gb(path: str) -> float:
    p = os.path.abspath(path)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    return shutil.disk_usage(p).free / 1e9


def require_free_space(path: str, need_gb: float, what: str):
    have = free_gb(path)
    if have < need_gb:
        raise SystemExit(f"Not enough free disk space for {what}: {have:.1f} GB free at {path}, need about {need_gb:.0f} GB. "
                         "Free up space (or point the output to another drive) and run again.")
    return have


def atomic_download(url: str, dst: str, timeout: float = 60, min_bytes: int = 1000) -> str:
    """Download to dst.tmp and rename only when complete (a partial file is never mistaken for a cache hit)."""
    if os.path.exists(dst) and os.path.getsize(dst) >= min_bytes:
        return dst
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    tmp = dst + ".tmp"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (podpipe)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        if os.path.getsize(tmp) < min_bytes:
            raise RuntimeError(f"download too small ({os.path.getsize(tmp)} bytes)")
        os.replace(tmp, dst)
    except Exception as e:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise SystemExit(f"download failed: {url} ({type(e).__name__}: {e}). Check the internet connection and run again.")
    return dst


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
             "locale": "", "glossary": []},
    "brand": {"accent": "#E0457B", "caption_color": "#E0457B"},
    "fonts": {"serif": os.path.join(FONT_DIR, "InstrumentSerif-Italic.ttf"),
              "sans": os.path.join(FONT_DIR, "InterTight-VariableFont_wght.ttf"),
              "display": os.path.join(FONT_DIR, "Anton-Regular.ttf")},
    "intro": {"logo_src": ""},
    "audio": {"target_lufs": -12.2, "auphonic_target_lufs": -15, "max_true_peak": -1.0,
              "mixpre_guest_channel": 3, "mixpre_host_channel": 4},
    "video": {"fps": 25, "resolution": [3840, 2160],
              # regex per camera role; named group ts = recording timestamp (groups the files of one take)
              "camera_patterns": {"wide": r"^wide-all-(?P<ts>\d{8}-\d{6})\.mp4$",
                                  "guest": r"^guest-medium-(?P<ts>\d{8}-\d{6})\.mp4$",
                                  "host": r"^host-medium-(?P<ts>\d{8}-\d{6})\.mp4$"},
              # which person each camera FILE shows (wide = both); swap here if the YoloBox labels are swapped
              "camera_subjects": {}},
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


def hex_rgb(h) -> tuple:
    """'#E0457B' | 'E0457B' | '#e47' | 'e47b' -> (r, g, b); also CSS colour names ('white', 'teal')."""
    if isinstance(h, (list, tuple)) and len(h) >= 3:
        return tuple(int(x) for x in h[:3])
    s = str(h or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{3,4}", s):
        s = "".join(c * 2 for c in s[:3])
    if re.fullmatch(r"[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", s):
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    try:
        from PIL import ImageColor
        return tuple(ImageColor.getrgb(str(h).strip())[:3])
    except Exception:
        raise SystemExit(f"colour {h!r} is not a hex code like #E0457B")


def hex_str(h) -> str:
    """normalised 6-digit hex without '#'."""
    return "%02X%02X%02X" % hex_rgb(h)


def to_ss(text: str) -> str:
    return text.replace("ß", "ss").replace("ẞ", "SS")


def add_tool_path(homebrew_bin: str | None = None):
    for d in (homebrew_bin, "/opt/homebrew/bin", "/usr/local/bin"):
        if d and d not in os.environ.get("PATH", "").split(":"):
            os.environ["PATH"] = os.environ.get("PATH", "") + ":" + d


add_tool_path()


def resolve_root(ep: dict, episode_path: str, volumes_root: str | None = None) -> str:
    """Episode root: `root` may be relative to episode.yaml's folder (init writes '../..'). An absolute root that does not
    exist (drive remounted as 'NAME 1', folder moved/copied) falls back to the folder that holds `pipeline_dir`
    (default PROJECT/_pipeline) above episode.yaml, so a moved episode keeps working."""
    here = os.path.dirname(os.path.abspath(episode_path))
    r = ep.get("root")
    cands = []
    if r:
        r = os.path.expanduser(str(r))
        cands.append(os.path.normpath(r if os.path.isabs(r) else os.path.join(here, r)))
    pdir = str(ep.get("pipeline_dir") or "PROJECT/_pipeline").strip("/")
    d = here
    for _ in pdir.split("/"):
        d = os.path.dirname(d)
    derived = d if here.endswith(os.sep + pdir.replace("/", os.sep)) else None
    for c in cands:
        if os.path.isdir(c):
            return c
    if derived and os.path.isdir(derived):
        if cands:
            log(f"note: episode root {cands[0]} not found; using {derived} (derived from the episode.yaml location)")
        return derived
    if cands:
        check_mounted(cands[0], volumes_root)        # friendly 'drive not connected' instead of a traceback
        raise SystemExit(f"episode folder not found: {cands[0]} (set `root` in {episode_path})")
    return here


class Config:
    """episode.yaml merged over <PodcastRoot>/Default Project Assets/show.yaml (episode wins) over SHOW_DEFAULTS.
    `raw` = merged view used by all stages, `episode_raw` = episode.yaml only (decides which stages are configured)."""

    def __init__(self, path: str, show: str | None = None):
        self.path = os.path.abspath(path)
        with open(self.path, encoding="utf8") as f:
            self.episode_raw = yaml.safe_load(f) or {}
        ep = self.episode_raw
        self.root = resolve_root(ep, self.path)
        self.show_path = find_show_yaml(self.root, show or ep.get("show_file"), self.path)
        self.show_dir = os.path.dirname(self.show_path) if self.show_path else None
        raw = deep_merge(load_show(self.show_path), ep)
        sh, au = raw["show"], raw["audio"]
        raw.setdefault("fps", raw["video"].get("fps", 25))
        raw["language"] = normalize_language(raw.get("language") or sh.get("language"), "de")
        sh["locale"] = sh.get("locale") or raw["language"]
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
        self.fps_frac = parse_fps(raw.get("fps", 25))
        self.fps = float(self.fps_frac)            # float for time math; frame indices always via round()
        self.fps_label = fps_label(self.fps_frac)
        self.fps_rational = fps_rational(self.fps_frac)
        res = raw.get("resolution") or raw["video"].get("resolution") or [3840, 2160]
        self.resolution = [int(res[0]), int(res[1])]
        if not self.show_path:
            log("WARNING: no show.yaml found (expected <PodcastRoot>/Default Project Assets/show.yaml); "
                "using generic defaults (show 'My Podcast', host 'Host'). Pass --show or set show_file in episode.yaml.")
        self.out = os.path.join(self.root, self.raw.get("pipeline_dir", "PROJECT/_pipeline"))
        self.cache_dir = os.path.join(self.out, "cache")
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
        except OSError as e:
            raise SystemExit(f"cannot write the pipeline folder {self.out} ({e.strerror}). Is the drive connected and writable?")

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
    def language(self) -> str:
        """Whisper language code (normalized from show.language / episode language: de-CH -> de, English -> en)."""
        return self.raw.get("language") or "de"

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


_SIG_CACHE: dict = {}


def _fsig(path: str) -> str:
    """Location-independent file signature: basename + size (+ content hash for files < 64 MB). Moving the episode to
    another drive or a remount under a new name never invalidates caches (no absolute path, no mtime);
    editing a small text/JSON input always does."""
    st = os.stat(path)
    base = unicodedata.normalize("NFC", os.path.basename(path))
    if st.st_size >= 64 << 20:
        return f"{base}|{st.st_size}"
    key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    if key not in _SIG_CACHE:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        _SIG_CACHE[key] = h.hexdigest()[:16]
    return f"{base}|{st.st_size}|{_SIG_CACHE[key]}"


def audio_channels(path: str) -> int:
    import soundfile as sf
    return int(sf.info(path).channels)


def ensure_cache(cfg: Config, session: str) -> dict:
    """Mono float32 16 kHz files for MixPre (mix, guest, host), camera audio and program audio.
    Returns {name: path}. Re-uses existing files if source size/mtime match (idempotent)."""
    s = cfg.sessions[session]
    meta_path = os.path.join(cfg.cache_dir, f"{session}_cache.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    out = {}
    if not s.get("mixpre"):
        raise SystemExit(f"session '{session}' has no MixPre WAV assigned (sessions.{session}.mixpre in episode.yaml). "
                         "Add the matching WAV from 02_AUDIO, or remove the session / list it under `ignore`.")
    # MixPre: one pass for the three mono feeds
    mp = cfg.p(s["mixpre"])
    if not os.path.exists(mp):
        check_mounted(mp)
        raise SystemExit(f"MixPre file not found: {mp}")
    nch = audio_channels(mp)
    for who in ("guest", "host"):
        if not 1 <= cfg.chan(who) <= nch:
            raise SystemExit(f"{who} mic is mapped to WAV file channel {cfg.chan(who)}, but {os.path.basename(mp)} has only {nch} "
                             f"channel(s). Fix audio.mixpre_{who}_channel (file channels are 1-based; on MixPre poly WAVs 1-2 are "
                             "the L/R mix, 3.. are the physical inputs 1..).")
    names = {"mix": None, "guest": cfg.chan("guest"), "host": cfg.chan("host")}
    paths = {k: os.path.join(cfg.cache_dir, f"{session}_{k}.f32") for k in names}
    sig = f"{_fsig(mp)}|g{cfg.chan('guest')}|h{cfg.chan('host')}"
    if not (all(os.path.exists(p) for p in paths.values()) and meta.get("mixpre") == sig):
        log(f"cache: extracting MixPre {session} ({os.path.basename(mp)})")
        g, h = cfg.chan("guest") - 1, cfg.chan("host") - 1
        mixexpr = "0.5*c0+0.5*c1" if nch >= 2 else "c0"
        fc = (f"[0:a]asplit=3[a][b][c];[a]pan=mono|c0={mixexpr}[m];"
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
            if not os.path.exists(src):
                check_mounted(src)
                raise SystemExit(f"file not found: {src}")
            r = run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-map", "0:a:0", "-ac", "1",
                     "-ar", str(CACHE_SR), "-f", "f32le", dst + ".tmp"])
            if r.returncode != 0:
                if "matches no streams" in r.stderr or "does not contain any stream" in r.stderr:
                    log(f"cache: {k} {session} has no audio track; it cannot be audio-synced (offsets assumes another camera's table)")
                    if os.path.exists(dst + ".tmp"):
                        os.remove(dst + ".tmp")
                    continue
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


def dump_yaml(obj, path: str, header: str = ""):
    """Safe YAML write (any show/guest name, quotes, colons, '#', umlauts), atomic."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        if header:
            f.write(header.rstrip("\n") + "\n")
        yaml.safe_dump(obj, f, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000)
    os.replace(tmp, path)
