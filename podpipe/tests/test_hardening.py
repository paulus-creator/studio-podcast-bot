"""Hardening tests (v0.3): run with the podpipe venv python:  python tests/test_hardening.py
Synthetic media only (ffmpeg testsrc + generated WAVs); no network, no Resolve, no Auphonic account needed."""
import os, re, shutil, subprocess, sys, tempfile, traceback
from fractions import Fraction
import numpy as np
import soundfile as sf
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path.insert(0, KIT)
from podpipe import common, ingest, trailer, cli                        # noqa: E402
from podpipe.common import (parse_fps, fps_label, fps_rational, frames_to_samples, tc, normalize_language, hex_rgb,
                            check_mounted, resolve_root, Config, dump_yaml)  # noqa: E402

TMP = tempfile.mkdtemp(prefix="podpipe_hard_")
RESULTS = []


def test(fn):
    try:
        fn(); RESULTS.append((fn.__name__, "OK", ""))
    except BaseException as e:
        RESULTS.append((fn.__name__, "FAIL", f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}"))
    return fn


def expect_exit(f, *a, **k):
    try:
        f(*a, **k)
    except SystemExit as e:
        return str(e)
    raise AssertionError("expected SystemExit")


def video(path, secs, fps="25", size="160x90", audio=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={secs}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}:sample_rate=48000", "-c:a", "aac", "-shortest"]
    subprocess.run(cmd + ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path], check=True)


def mixpre(path, secs, nch, speech=(2, 3), sr=48000):
    """nch-channel WAV; alternating 'speech' bursts on the two given 0-based channels; ch0/1 = L/R mix."""
    rng = np.random.default_rng(1)
    n = int(secs * sr)
    t = np.arange(n) / sr
    env = (np.sin(2 * np.pi * 0.7 * t) > 0).astype(np.float32)
    x = rng.normal(0, 1e-4, (n, nch)).astype(np.float32)
    a, b = speech
    x[:, a] += 0.2 * rng.normal(0, 1, n).astype(np.float32) * env
    if b != a:
        x[:, b] += 0.2 * rng.normal(0, 1, n).astype(np.float32) * (1 - env)
    if nch > 2:
        x[:, 0] += 0.5 * (x[:, a] + x[:, b]); x[:, 1] += 0.5 * (x[:, a] + x[:, b])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sf.write(path, np.clip(x, -1, 1), sr, subtype="PCM_24")


ROLEFILE = {"wide": "wide-all", "guest": "guest-medium", "host": "host-medium"}


def episode(name, takes, fps="25", nch=6, names=None, aac=True):
    """takes: list of (timestamp, seconds, roles)."""
    root = os.path.join(TMP, "Podcast", name)
    for i, (ts, secs, roles) in enumerate(takes):
        for r in roles:
            fn = (names or {}).get(r, "{r}-{ts}.mp4").format(r=ROLEFILE[r], ts=ts)
            video(os.path.join(root, "01_VIDEO", "YOLOBOX", fn), secs, fps)
        if aac:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=300:duration={secs}", "-c:a", "aac",
                            os.path.join(root, "01_VIDEO", "YOLOBOX", f"{ts}.aac")], check=True)
        mixpre(os.path.join(root, "02_AUDIO", f"MixPre-{i + 1:03d}.WAV"), secs, nch)
    return root


def show_yaml(lang="en"):
    d = os.path.join(TMP, "Podcast", "Default Project Assets")
    os.makedirs(d, exist_ok=True)
    s = {"show": {"name": "Test Show", "host": "Alex Host", "language": lang},
         "audio": {"mixpre_guest_channel": 3, "mixpre_host_channel": 4}}
    dump_yaml(s, os.path.join(d, "show.yaml"))
    return os.path.join(d, "show.yaml")


# ------------------------------------------------------------------------------------------------ fps (H2)
@test
def fps_exact_math():
    assert parse_fps("30000/1001") == Fraction(30000, 1001)
    assert parse_fps(29.97) == Fraction(30000, 1001) and parse_fps("23.976") == Fraction(24000, 1001)
    assert parse_fps(25) == 25 and parse_fps("60") == 60 and parse_fps(59.94) == Fraction(60000, 1001)
    assert fps_label(Fraction(30000, 1001)) == "29.97" and fps_label(30) == "30" and fps_label(Fraction(24000, 1001)) == "23.976"
    assert fps_rational(29.97) == "30000/1001"
    assert frames_to_samples(107892, 48000, "30000/1001") == round(Fraction(107892) * 48000 / Fraction(30000, 1001))
    assert frames_to_samples(3, 16000, 30) == 1600 and frames_to_samples(1, 16000, 30) == 533
    assert frames_to_samples(25, 48000, 25) == 48000
    assert tc(1.0, True, 30) == "0:00:01:00" and tc(1.5, True, 30).endswith(":15")
    assert tc(10.0, True, Fraction(30000, 1001)).startswith("0:00:10")


@test
def init_29_97_and_30fps():
    from podpipe.build_timeline import monitor_format
    for i, fps in enumerate(("30000/1001", "30")):
        show_yaml()
        root = episode(f"00{i + 1} FPS TEST", [("20270115-100012", 30, ("wide", "guest", "host"))], fps=fps)
        out = ingest.init_config(root, None)
        ep = yaml.safe_load(open(out))
        assert str(ep["video"]["fps"]) == fps, ep["video"]
        c = Config(out)
        assert abs(c.fps - float(parse_fps(fps))) < 1e-9 and c.fps_rational == fps_rational(fps), (c.fps, c.fps_rational)
        assert monitor_format([3840, 2160], c.fps_label) == f"UHD 2160p {c.fps_label}"
        assert list(c.resolution) == [160, 90]


# --------------------------------------------------------------------------------------- analyse nch (C3)
@test
def analyse_peaks_any_channel_count_and_channel_report():
    from podpipe.analyse import exact_peaks
    for nch in (2, 4, 5, 6, 8, 12):
        p = os.path.join(TMP, f"wav{nch}.wav")
        mixpre(p, 6, nch, speech=(2, 3) if nch >= 4 else (0, 1))
        pk = exact_peaks(p)
        pk = pk[0] if isinstance(pk, tuple) else pk
        assert len(pk) == nch, (nch, len(pk))
    rep = ingest.channel_report(os.path.join(TMP, "wav6.wav"))
    ch = rep["per_channel"]
    assert len(ch) == 6 and ch[2]["file_ch"] == 3 and ch[2]["physical_input"] == 1 and ch[3]["physical_input"] == 2, ch
    assert not ch[0]["physical_input"] and ch[0]["role_guess"]
    sug, flags = ingest.channel_verdict(rep, 3, 4, False)
    assert {sug["guest"], sug["host"]} == {3, 4}, (sug, flags)


# ---------------------------------------------------------------------------- camera names & 2 cams (C2)
@test
def custom_camera_names_and_two_cams():
    names = {"wide": "CAM1_{ts}.mp4", "guest": "CAM2_{ts}.mp4", "host": "CAM3_{ts}.mp4"}
    root = episode("010 CUSTOM NAMES", [("20270201-090000", 30, ("wide", "guest", "host"))], names=names)
    msg = expect_exit(ingest.discover_videos, root, common.SHOW_DEFAULTS["video"]["camera_patterns"])
    assert "CAM1_20270201-090000.mp4" in msg and "camera_patterns" in msg
    pats = {"wide": "CAM1_*.mp4", "guest": r"^CAM2_(?P<ts>\d{8}-\d{6})\.mp4$", "host": "CAM3_*.mp4"}
    takes, notes, method = ingest.discover_videos(root, pats)
    assert method == "camera_patterns" and set(list(takes.values())[0]) == {"wide", "guest", "host"}, takes
    # keyword fallback (e.g. 'Totale_..', 'Gast_..')
    kroot = os.path.join(TMP, "Podcast", "010b KEYWORDS")
    for n in ("Totale_20270201-090000.mp4", "Gast_20270201-090000.mp4", "Host_20270201-090000.mp4"):
        video(os.path.join(kroot, "01_VIDEO", n), 2)
    takes, notes, method = ingest.discover_videos(kroot, {})
    assert method == "keywords" and any("YOLOBOX missing" in n for n in notes), (takes, notes)
    # two cameras only (no wide)
    root2 = episode("011 TWO CAMS", [("20270202-090000", 30, ("guest", "host"))])
    show_yaml()
    out = ingest.init_config(root2, None)
    ep = yaml.safe_load(open(out))
    v = ep["sessions"]["conversation"]["videos"]
    assert set(v) == {"guest", "host"} and ep["cameras"]["subjects"]["guest"]["shows"] == "guest", ep["cameras"]
    from podpipe.camplan import camera_map
    cm = camera_map({"guest": {"shows": "guest"}, "host": {"shows": "host"}}, v)
    assert cm, cm


@test
def missing_video_folder_is_loud():
    root = os.path.join(TMP, "Podcast", "012 EMPTY"); os.makedirs(os.path.join(root, "Footage"))
    msg = expect_exit(ingest.discover_videos, root, {})
    assert "01_VIDEO" in msg and "Footage" in msg


# --------------------------------------------------------------------- single session / no intro (H6)
@test
def single_session_no_intro():
    show_yaml()
    root = episode("013 SOLO TAKE", [("20270203-090000", 40, ("wide", "guest", "host")),
                                     ("20270203-100000", 8, ("wide", "guest", "host"))])     # 8 s false start
    out = ingest.init_config(root, None)
    ep = yaml.safe_load(open(out))
    assert set(ep["sessions"]) == {"conversation"}, ep["sessions"].keys()
    assert "20270203-100000" in ep["unused_takes"]
    c = Config(out)
    assert not trailer.has_intro_session(c)
    st, why = cli.readiness(c, "intro")
    assert st == "stop" and "trailer" in why.lower(), (st, why)
    ep["trailer"]["variants"] = {"A": ["X99"]}; ep["intro"]["variant"] = "A"
    dump_yaml(ep, out)
    c = Config(out)
    st, why = cli.readiness(c, "intro")
    assert st == "stop" and "Auphonic" in why, why
    assert cli.readiness(c, "master")[0] == "stop"
    assert cli.readiness(c, "deess")[0] == "skip"
    ep["timeline"]["intro"] = False; dump_yaml(ep, out)
    c = Config(out)
    assert cli.readiness(c, "intro")[0] == "skip" and cli.readiness(c, "captions")[0] == "skip"


# --------------------------------------------------------------------------- language (M6)
@test
def language_normalization_and_english_lists():
    for v, w in (("de-CH", "de"), ("en-US", "en"), ("en_GB", "en"), ("English", "en"), ("Deutsch", "de"), ("EN", "en"),
                 ("fr", "fr"), (None, "de"), ("", "de")):
        assert normalize_language(v) == w, (v, normalize_language(v))
    f, h, o = trailer.lang_lists("en")
    assert {"um", "uh"} <= f and o, (f, o)
    assert all("mixpre" not in str(x).lower() for x in list(f) + list(h) + list(o))
    assert "MixPre-003" not in open(os.path.join(KIT, "podpipe", "trailer.py"), encoding="utf8").read()
    from podpipe import captions, copy, transcribe
    assert "the" in captions.STOP and "the" in captions.WEAK and captions._norm("Ça-va!") == "çava"
    assert any(re.search(p, "thanks for watching") for p in transcribe.HALLU)
    assert any(re.search(p, "subtitles by the amara.org community") for p in transcribe.HALLU)
    assert "## YOUTUBE" in copy.SKELETON["en"] and "## TITLES" in copy.SKELETON["de"]
    assert copy.LABELS["en"]["draft"].startswith("DISTRIBUTION")


@test
def copy_language_from_show_and_selected_credit():
    show_yaml("English")
    root = episode("014 COPY TEST", [("20270204-090000", 25, ("wide", "guest", "host"))])
    out = ingest.init_config(root, None)
    c = Config(out)
    from podpipe import copy
    assert c.language == "en" and copy.copy_language(c, {}) == "en"
    os.makedirs(os.path.join(root, "MUSIC"), exist_ok=True)
    for n in ("Used Track", "Other Track"):
        open(os.path.join(root, "MUSIC", n + ".mp3"), "wb").write(b"x")
        open(os.path.join(root, "MUSIC", n + ".CREDIT.txt"), "w").write(f'"{n}" Kevin MacLeod (incompetech.com)')
    ep = yaml.safe_load(open(out)); ep["intro"]["music"]["file"] = "MUSIC/Used Track.mp3"; dump_yaml(ep, out)
    c = Config(out)
    cf = copy.credit_files(c, {})
    assert len(cf) == 1 and cf[0].endswith("Used Track.CREDIT.txt"), cf
    st, why = cli.readiness(c, "copy", act=True)
    sk = os.path.join(root, "PROJECT", "_pipeline", "copy_source.md")
    assert st == "stop" and os.path.exists(sk) and "## YOUTUBE" in open(sk).read()


# ------------------------------------------------------------------- relative root & mounts (M1/M2)
@test
def relative_root_and_mount_preflight():
    root = os.path.join(TMP, "Podcast", "014 COPY TEST")
    out = os.path.join(root, "PROJECT", "_pipeline", "episode.yaml")
    ep = yaml.safe_load(open(out))
    assert ep["root"] == "../..", ep["root"]
    moved = os.path.join(TMP, "Moved", "014 COPY TEST")
    shutil.copytree(root, moved)
    c = Config(os.path.join(moved, "PROJECT", "_pipeline", "episode.yaml"))
    assert os.path.realpath(c.root) == os.path.realpath(moved), c.root
    e2 = dict(ep, root="/Volumes/GONE_DRIVE/Podcast/014 COPY TEST")
    assert os.path.realpath(resolve_root(e2, os.path.join(moved, "PROJECT", "_pipeline", "episode.yaml"))) == os.path.realpath(moved)
    vr = os.path.join(TMP, "Volumes"); os.makedirs(os.path.join(vr, "PODCAST_SSD 1"))
    msg = expect_exit(check_mounted, os.path.join(vr, "PODCAST_SSD", "x"), vr)
    assert "not connected" in msg and "PODCAST_SSD 1" in msg
    check_mounted(os.path.join(vr, "PODCAST_SSD 1", "x"), vr)
    assert "Not enough free disk space" in expect_exit(common.require_free_space, TMP, 1e9, "a test")


@test
def fingerprint_survives_move():
    a = os.path.join(TMP, "fp_a", "MixPre-001.WAV"); mixpre(a, 2, 2, (0, 1))
    b = os.path.join(TMP, "fp_b", "MixPre-001.WAV"); os.makedirs(os.path.dirname(b)); shutil.copy(a, b)
    os.utime(b, (1, 1))
    assert common._fsig(a) == common._fsig(b)


# ------------------------------------------------------------ YAML / hex / names (M3, M7)
@test
def yaml_hex_and_names():
    p = os.path.join(TMP, "y.yaml")
    d = {"name": "O'Brien: «Zürich» #1", "x": [1, 2]}
    dump_yaml(d, p)
    assert yaml.safe_load(open(p, encoding="utf8")) == d and "Zürich" in open(p, encoding="utf8").read()
    assert tuple(hex_rgb("#f0a")) == (255, 0, 170) and tuple(hex_rgb("E0457B")) == (224, 69, 123)
    assert ingest.nice_name(["o'brien"]) == "O'Brien" and ingest.nice_name(["jean-luc", "picard"]) == "Jean-Luc Picard"
    assert ingest.nice_name(["anna", "von", "berg"]) == "Anna von Berg"
    from podpipe.build_timeline import _slug
    assert _slug("René Çelik-Straße") == "RENE_CELIK_STRASSE"


# ------------------------------------------------------------- intro music (M5)
@test
def music_missing_bpm_and_short_track():
    from podpipe.intro import music_cut, estimate_bpm
    sr, bpm, secs = 44100, 90.0, 40
    t = np.arange(int(secs * sr)) / sr
    beat = np.zeros_like(t); period = 60 / bpm
    for k in range(int(secs / period)):
        i = int(k * period * sr); seg = beat[i:i + 2000]; seg += np.hanning(4000)[2000:2000 + len(seg)] * (1.0 if k % 4 == 0 else 0.6)
    y = 0.3 * beat * np.sin(2 * np.pi * 220 * t) + 0.05 * np.sin(2 * np.pi * 110 * t)
    src = os.path.join(TMP, "track.wav"); sf.write(src, np.stack([y, y], 1), sr)
    est = estimate_bpm(y, sr)
    assert est and min(abs(est - bpm), abs(est - 2 * bpm), abs(est - bpm / 2) * 2) < 6, est
    r = music_cut(src, os.path.join(TMP, "cut.wav"), 20.0, {"bpm": None})
    assert r["bpm"] and os.path.exists(r["out"]), r
    short = os.path.join(TMP, "short.wav"); sf.write(short, np.stack([y[: 8 * sr], y[: 8 * sr]], 1), sr)
    r2 = music_cut(short, os.path.join(TMP, "cut2.wav"), 30.0, {})
    assert r2["start_delay_s"] > 0 and r2["notes"], r2
    src_mf = open(os.path.join(KIT, "podpipe", "music_fallback.py"), encoding="utf8").read()
    assert "BPM:" in src_mf


# --------------------------------------------------------------- logo title card (H5)
@test
def logo_title_card_frames_no_gap():
    from podpipe.intro import title_card, _probe_frames
    for fps in (25, Fraction(30000, 1001), 30):
        out = os.path.join(TMP, f"tc_{float(fps):.2f}.mov")
        _, frames = title_card(out, "Test Show", (224, 69, 123), None, fps, (640, 360), 2.5)
        assert frames == int(round(2.5 * float(fps)))
        assert abs(_probe_frames(out, fps) - frames) <= 1, (_probe_frames(out, fps), frames)
    still = os.path.join(TMP, "logo.png")
    from PIL import Image
    Image.new("RGB", (300, 100), (255, 0, 0)).save(still)
    _, fr = title_card(os.path.join(TMP, "still.mov"), "", (0, 0, 0), None, 25, (640, 360), 2.5, still=still)
    assert fr == 62
    logo = os.path.join(TMP, "logo.mov"); video(logo, 3, "25", "320x180", audio=False)
    assert _probe_frames(logo, 25) == 75
    src = open(os.path.join(KIT, "podpipe", "intro.py"), encoding="utf8").read()
    assert "body_f = T + logo_f" in src and '"omit"' in src and "logo_f = 0" in src.replace("logo_dst, logo_f, logo_kind = None, 0", "logo_f = 0")


# ----------------------------------------------------------- 4-GB split (H7)
@test
def four_gb_split_detection():
    d = os.path.join(TMP, "split"); os.makedirs(os.path.join(d, "01_VIDEO"))
    big = os.path.join(d, "01_VIDEO", "guest-medium-20270101-100000.mp4")
    with open(big, "wb") as f:
        f.truncate(int(3.9e9))               # sparse file: no real disk use
    for n in ("wide (1).mp4", "wide (2).mp4"):
        open(os.path.join(d, "01_VIDEO", n), "wb").write(b"x")
    fl = ingest.detect_splits(d, ["01_VIDEO/guest-medium-20270101-100000.mp4", "01_VIDEO/wide (1).mp4", "01_VIDEO/wide (2).mp4"],
                              {"20270101-100000": 100.0, "20270101-100145": 50.0})
    txt = "\n".join(fl)
    assert "3.90 GB" in txt and "concat" in txt and "possible split sequence" in txt and "likely one recording split" in txt, txt
    assert not ingest.detect_splits(d, ["02_AUDIO/MixPre-001.WAV", "02_AUDIO/MixPre-002.WAV"], None)


# ----------------------------------------------------------- Auphonic (H3)
@test
def auphonic_streaming_retry_and_credit_check():
    from podpipe import auphonic
    a = os.path.join(TMP, "A1.flac"); b = os.path.join(TMP, "A2.flac")
    sf.write(a, np.zeros(48000 * 90, np.float32), 48000, format="FLAC")
    sf.write(b, np.zeros(48000 * 60, np.float32), 48000, format="FLAC")
    m = auphonic.MultipartFiles({"A1_Guest": a, "A2_Host": b})
    data = b"".join(iter(lambda: m.read(65536), b""))
    assert len(data) == len(m) and data.count(m.boundary.encode()) == 3 and open(a, "rb").read() in data
    assert abs(auphonic.stem_hours(a, b) - 90 / 3600) < 1e-6
    auphonic.time.sleep = lambda s: None

    class R:
        status_code = 200

    class FakeS:
        n = 0
        def request(self, *a, **k):
            self.n += 1
            if self.n < 3:
                raise auphonic.requests.ConnectionError("boom")
            return R()
    s = FakeS()
    assert auphonic._req(s, "GET", "x").status_code == 200 and s.n == 3
    # not enough credits -> stop before any upload
    job = os.path.join(TMP, "aujob")
    auphonic._s = lambda: object()
    auphonic.credits = lambda s=None: {"credits": 0.01}
    msg = expect_exit(auphonic.run, auphonic.Path(job), "t", a, b, {})
    assert "Not enough Auphonic credits" in msg and "Nothing was uploaded" in msg


# ----------------------------------------------------------- Resolve worker diagnostics (H4)
@test
def resolve_diagnostics_messages():
    from podpipe import resolve_worker as rw
    os.environ["RESOLVE_SCRIPT_API"] = os.path.join(TMP, "noapi"); os.environ["RESOLVE_SCRIPT_LIB"] = os.path.join(TMP, "nolib.so")
    rw.APP = os.path.join(TMP, "NoResolve.app")
    assert "RESOLVE-DIAG not-installed" in expect_exit(rw.load_api)

    class D:
        def scriptapp(self, n): return None
    rw._running = lambda: True
    msg = expect_exit(rw.connect, D(), False)
    assert "scripting-off" in msg and "Local" in msg and "STUDIO" in msg
    rw._running = lambda: False
    assert "not-running" in expect_exit(rw.connect, D(), False)

    class Free:
        def GetProductName(self): return "DaVinci Resolve"

    class D2:
        def scriptapp(self, n): return Free()
    assert "free-edition" in expect_exit(rw.connect, D2(), False)

    class Studio:
        def GetProductName(self): return "DaVinci Resolve Studio"

    class D3:
        def scriptapp(self, n): return Studio()
    assert rw.connect(D3(), launch=False)
    assert rw._fr("29.97 DF") == 29.97 and rw._fr("25") == 25.0
    src = open(os.path.join(KIT, "podpipe", "master.py"), encoding="utf8").read()
    assert '"kbps", 26000' in src and '"profile", "High"' in src and "format_ok" in src and "require_free_space" in src
    assert "RENDER-ABORT" in open(os.path.join(KIT, "podpipe", "resolve_render.py"), encoding="utf8").read()


# ----------------------------------------------------------- launcher (H8/H9)
@test
def launcher_symlink_and_missing_venv():
    sh = os.path.join(KIT, "podpipe.sh")
    bindir = os.path.join(TMP, "bin"); os.makedirs(bindir, exist_ok=True)
    link = os.path.join(bindir, "podpipe")
    os.symlink(sh, link)
    env = dict(os.environ, PODPIPE_PYTHON=sys.executable, PODPIPE_NO_CAFFEINATE="1")
    r = subprocess.run([link, "--help"], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "whisper-check" in r.stdout, (r.returncode, r.stdout, r.stderr)
    lone = os.path.join(TMP, "lonely"); os.makedirs(lone, exist_ok=True); shutil.copy(sh, lone)
    env2 = {k: v for k, v in os.environ.items() if k != "PODPIPE_PYTHON"}
    r2 = subprocess.run([os.path.join(lone, "podpipe.sh"), "status", "x.yaml"], capture_output=True, text=True, env=env2)
    assert r2.returncode == 127 and "venv" in r2.stderr and "pip install" in r2.stderr, (r2.returncode, r2.stderr)
    assert "caffeinate -dimsu" in open(sh).read()


# ----------------------------------------------------------- examples / skeleton (C1)
@test
def annotated_example_covers_every_stage():
    ex = yaml.safe_load(open(os.path.join(KIT, "examples", "001_episode.yaml"), encoding="utf8"))
    for k in ("episode", "people", "glossary", "sessions", "cameras", "sync", "transcribe", "analyse", "body", "audio", "trailer",
              "intro", "timeline", "captions", "chapters", "copy", "thumb_stills", "master"):
        assert k in ex, k
    assert "in_word_s" in ex["body"] and "subjects" in ex["cameras"] and "layout" in ex["audio"]
    ep = yaml.safe_load(open(os.path.join(TMP, "Podcast", "013 SOLO TAKE", "PROJECT", "_pipeline", "episode.yaml")))
    for k in ("body", "audio", "trailer", "intro", "timeline", "captions", "chapters", "copy", "thumb_stills"):
        assert k in ep, k


@test
def compileall_ok():
    r = subprocess.run([sys.executable, "-m", "compileall", "-q", os.path.join(KIT, "podpipe")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


if __name__ == "__main__":
    w = max(len(n) for n, _, _ in RESULTS)
    for n, s, e in RESULTS:
        print(f"{n:{w}s}  {s}")
        if e:
            print("   " + e.replace("\n", "\n   "))
    bad = [n for n, s, _ in RESULTS if s != "OK"]
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    print("OK" if not bad else "FAILED: " + ", ".join(bad))
    sys.exit(1 if bad else 0)
