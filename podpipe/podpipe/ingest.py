"""Stage `ingest` + `init`: discover the episode files (init), probe every file, check the MixPre channel map, flag problems.
Read-only on media. `init` writes a complete, annotated draft episode.yaml; `ingest` writes <pipeline_dir>/ingest.json +
ingest_summary.md.

Camera files: show.yaml `video.camera_patterns` (regex per role wide/guest/host, named group `ts` = take timestamp;
default = YoloBox ISO names `wide-all-YYYYMMDD-HHMMSS.mp4`, `guest-medium-…`, `host-medium-…`). If nothing matches,
files are auto-discovered by keywords (wide/total/all, guest/gast, host/moderator) and a timestamp in the name; if that
also fails, init stops with the list of files it found and the exact setting to add. 2-camera setups (guest+host, or
wide+one close-up) are fine.

MixPre channels: numbers are WAV FILE channels (1-based). On MixPre polyphonic WAVs channels 1-2 are usually the L/R mix
and channels 3.. are the physical inputs 1.. (file ch 3 = Input 1). `channel_report` measures every channel."""
from __future__ import annotations
import fnmatch, glob, os, re, shutil, struct
from fractions import Fraction
import numpy as np
from .common import (Config, ffprobe, run_stage, log, tc, run as sh, find_show_yaml, load_show, parse_fps, fps_label,
                     dump_yaml, check_mounted, free_gb)

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mxf")
AUDIO_EXT = (".wav",)
AAC_RE = re.compile(r"^(\d{8}-\d{6})\.(aac|m4a)$", re.I)
TS_RE = re.compile(r"(\d{8})[-_T ]?(\d{6})")
KEYWORDS = {"wide": ("wide", "total", "totale", "overview", "master", "-all", "_all", "all-"),
            "guest": ("guest", "gast"), "host": ("host", "moderator", "moderation")}
SPLIT_BYTES = 3.8e9            # FAT32 cards end a file at 4 GiB and continue in a new one
SPLIT_SUFFIX = re.compile(r"^(?P<base>.+?)(?:[ _-]?\((?P<p>\d+)\)|[_-](?:part|teil)?(?P<n>\d{1,3}))$", re.I)
MIN_INTRO_S = 20.0             # shorter takes are false starts, never the host intro
PARTICLES = {"von", "van", "de", "da", "di", "du", "der", "den", "la", "le", "del", "zu", "ten", "ter"}


# ------------------------------------------------------------------ names
def _cap_part(p: str) -> str:
    return p[:1].upper() + p[1:].lower() if p else p


def nice_name(words: list[str]) -> str:
    """'JEAN-LUC' -> 'Jean-Luc', "O'BRIEN" -> "O'Brien", 'MARA VON BEISPIEL' -> 'Mara von Beispiel';
    words that already have mixed case (McDonald) are kept as typed."""
    out = []
    for i, w in enumerate(words):
        if w != w.upper() and w != w.lower():
            out.append(w); continue
        if i > 0 and w.lower() in PARTICLES:
            out.append(w.lower()); continue
        out.append("-".join("'".join(_cap_part(q) for q in part.split("'")) for part in w.split("-")))
    return " ".join(out)


# ------------------------------------------------------------------ discovery
def _secs(ts: str | None):
    if not ts:
        return None
    m = TS_RE.search(ts)
    if not m:
        return None
    d, t = m.group(1), m.group(2)
    import datetime as _dt
    try:
        return _dt.datetime.strptime(d + t, "%Y%m%d%H%M%S").timestamp()
    except ValueError:
        return None


def _compile(pat: str):
    if "(" not in pat and any(c in pat for c in "*?["):       # glob like CAM1_*.mp4
        return re.compile(fnmatch.translate(pat), re.I)
    return re.compile(pat, re.I)


def media_files(root: str, sub: str, exts) -> list[str]:
    """Relative paths of media files below root/sub (2 levels), skipping macOS dotfiles (._*, .DS_Store)."""
    base = os.path.join(root, sub)
    out = []
    for d, dirs, files in os.walk(base):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        if os.path.relpath(d, base).count(os.sep) >= 2:
            continue
        for f in files:
            if f.startswith(".") or not f.lower().endswith(exts):
                continue
            out.append(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/"))
    return sorted(out)


def discover_videos(root: str, patterns: dict) -> tuple[dict, list, str]:
    """-> ({take_key: {role: relpath}}, notes, method). Raises SystemExit with the file list when nothing matches."""
    vdir = "01_VIDEO"
    if not os.path.isdir(os.path.join(root, vdir)):
        cands = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)) and not d.startswith(".")]
        raise SystemExit(f"No 01_VIDEO folder in {root}. Put the camera files into 01_VIDEO/YOLOBOX "
                         f"(folders found: {', '.join(sorted(cands)) or 'none'}).")
    files = media_files(root, vdir, VIDEO_EXT)
    notes = []
    if not os.path.isdir(os.path.join(root, vdir, "YOLOBOX")):
        notes.append("01_VIDEO/YOLOBOX missing; camera files were searched in all of 01_VIDEO")
    comp = {role: _compile(p) for role, p in (patterns or {}).items() if p}
    takes, method = {}, "camera_patterns"

    def add(key, role, rel):
        t = takes.setdefault(key, {})
        if role in t:                       # same role twice in one take -> keep the first, report the rest
            notes.append(f"two {role} files for one take: {t[role]} and {rel} (split recording?)")
            return
        t[role] = rel

    unmatched = []
    for rel in files:
        name = os.path.basename(rel)
        hit = None
        for role, rx in comp.items():
            m = rx.match(name)
            if m:
                hit = (role, (m.groupdict().get("ts") or (TS_RE.search(name).group(0) if TS_RE.search(name) else None)))
                break
        if hit:
            add(hit[1] or "?", hit[0], rel)
        else:
            unmatched.append(rel)
    if not takes:
        method = "keywords"
        for rel in unmatched:
            low = os.path.basename(rel).lower()
            role = next((r for r, kws in KEYWORDS.items() if any(k in low for k in kws)), None)
            if role:
                m = TS_RE.search(os.path.basename(rel))
                add(m.group(0) if m else "?", role, rel)
        if takes:
            notes.append("camera file names did not match video.camera_patterns; roles were guessed from keywords - CHECK the "
                         "camera roles in episode.yaml (and set video.camera_patterns in show.yaml for next time)")
    if not takes:
        listing = "\n  ".join(files[:30]) or "(no video files)"
        raise SystemExit(
            "No camera recordings recognised in 01_VIDEO.\nFiles found:\n  " + listing +
            "\nTell podpipe how your camera files are named: in Default Project Assets/show.yaml set e.g.\n"
            "  video:\n    camera_patterns:\n      wide: '^CAM1_(?P<ts>\\d{8}-\\d{6})\\.mp4$'\n"
            "      guest: '^CAM2_(?P<ts>\\d{8}-\\d{6})\\.mp4$'\n      host: '^CAM3_(?P<ts>\\d{8}-\\d{6})\\.mp4$'\n"
            "(simple globs like 'CAM1_*.mp4' work too), then run init again.")
    # files without a timestamp: the k-th file of each role forms take k
    if "?" in takes:
        loose = takes.pop("?")
        takes.setdefault("take01", {}).update({r: p for r, p in loose.items() if r not in takes.get("take01", {})})
    return takes, notes, method


def detect_splits(root: str, rels: list[str], durations: dict | None = None) -> list[str]:
    """Likely 4-GB (FAT32) split recordings: files >= 3.8 GB, '(1)'/'_part2' style sequences of one base name, and
    takes that start within 10 s of the end of the previous take (continuation file with a new timestamp)."""
    flags, groups = [], {}
    for rel in rels:
        p = os.path.join(root, rel)
        sz = os.path.getsize(p) if os.path.exists(p) else 0
        if sz >= SPLIT_BYTES:
            flags.append(f"{rel} is {sz / 1e9:.2f} GB: recordings on FAT32 cards stop at 4 GB and continue in a NEW file. "
                         "If a continuation exists, join the parts into a working copy before sync (never edit the originals): "
                         "ffmpeg -f concat -safe 0 -i parts.txt -c copy <name>_JOINED.<ext>")
        stem, ext = os.path.splitext(os.path.basename(rel))
        m = SPLIT_SUFFIX.match(stem)
        if m:
            groups.setdefault((os.path.dirname(rel), m.group("base").lower(), ext.lower()), []).append((rel, sz, m))
    for (d, base, ext), mem in groups.items():
        if len(mem) < 2:
            continue
        styled = any(x[2].group("p") or re.search(r"(part|teil)", x[0], re.I) for x in mem)
        if styled or any(x[1] >= SPLIT_BYTES for x in mem[:-1]):
            flags.append(f"possible split sequence: {', '.join(sorted(x[0] for x in mem))} - join into one working copy before sync")
    if durations:
        st = sorted((_secs(k), k, v) for k, v in durations.items() if _secs(k) is not None)
        for (a, ka, da), (b, kb, _) in zip(st[:-1], st[1:]):
            if 0 <= b - (a + da) <= 10:
                flags.append(f"take {kb} starts {b - (a + da):.0f} s after take {ka} ends: likely one recording split into two files "
                             "(4-GB limit) - join them into a working copy before sync")
    return flags


# ------------------------------------------------------------------ channels
def channel_report(path: str, max_s: float = 1200.0, block_s: float = 0.5) -> dict:
    """Per WAV file channel (1-based): RMS / peak dBFS and speech-activity share over the first max_s seconds.
    MixPre poly WAVs: ch 1-2 = L/R mix, ch 3.. = physical inputs 1.. (input = file ch - 2)."""
    import soundfile as sf
    info = sf.info(path)
    nch, sr = int(info.channels), int(info.samplerate)
    bs = int(sr * block_s)
    lim = int(min(info.frames, max_s * sr))
    rows, done = [], 0
    for blk in sf.blocks(path, blocksize=bs * 60, dtype="float32", always_2d=True, frames=lim):
        n = len(blk) // bs
        if n == 0:
            break
        b = blk[: n * bs].reshape(n, bs, nch).astype(np.float64)
        rows.append(10 * np.log10((b ** 2).mean(1) + 1e-20))
        done += len(blk)
    lv = np.concatenate(rows) if rows else np.full((1, nch), -200.0)
    poly = nch >= 3
    out = []
    for c in range(nch):
        x = lv[:, c]
        act = float((x > max(-50.0, np.percentile(x, 10) + 12)).mean())
        out.append({"file_ch": c + 1, "physical_input": (c - 1) if poly and c >= 2 else None,
                    "role_guess": ("mix L" if c == 0 else "mix R") if poly and c < 2 else "mic",
                    "rms_db": round(float(10 * np.log10(np.mean(10 ** (x / 10)) + 1e-20)), 1),
                    "p90_db": round(float(np.percentile(x, 90)), 1), "active_share": round(act, 3)})
    mics = [r for r in out if r["role_guess"] == "mic"]
    top = sorted(mics, key=lambda r: (-r["active_share"], -r["p90_db"]))[:2]
    return {"file": os.path.basename(path), "channels": nch, "samplerate": sr, "seconds_analysed": round(done / sr, 1),
            "poly_with_mix": poly, "per_channel": out, "speech_channels": sorted(r["file_ch"] for r in top if r["active_share"] > 0.02)}


def channel_verdict(rep: dict, gch: int, hch: int, host_only: bool) -> tuple[dict, list[str]]:
    """Compare the configured map with the measured channels. host_only: session where only the host talks."""
    flags = []
    pc = {r["file_ch"]: r for r in rep["per_channel"]}
    sug = {"guest": gch, "host": hch}
    for who, ch in (("guest", gch), ("host", hch)):
        if ch not in pc:
            flags.append(f"{who} mapped to file channel {ch}, but {rep['file']} has only {rep['channels']} channels")
    sp = rep["speech_channels"]
    if len(sp) == 2 and set(sp) != {gch, hch}:
        a, b = sp
        if host_only and pc[a]["p90_db"] != pc[b]["p90_db"]:
            h = a if pc[a]["p90_db"] > pc[b]["p90_db"] else b
            sug = {"host": h, "guest": b if h == a else a}
        else:
            sug = {"guest": a, "host": b}
        flags.append(f"speech found on WAV file channels {a} and {b} (physical inputs {pc[a]['physical_input']}/{pc[b]['physical_input']}), "
                     f"but the map says guest=ch{gch}, host=ch{hch}: suggested guest=ch{sug['guest']}, host=ch{sug['host']} - "
                     "verify by listening (who speaks first?)")
    elif host_only and gch in pc and hch in pc and pc[hch]["p90_db"] - pc[gch]["p90_db"] < 10:
        flags.append(f"host-only take: host channel {hch} only {pc[hch]['p90_db'] - pc[gch]['p90_db']:.1f} dB above guest channel {gch} "
                     "- guest/host channels may be swapped")
    return sug, flags


# ------------------------------------------------------------------ init
def default_subjects(roles, show_subjects: dict | None) -> dict:
    sub = {}
    for r in roles:
        v = (show_subjects or {}).get(r)
        shows = (v.get("shows") if isinstance(v, dict) else v) or ("both" if r == "wide" else r)
        sub[r] = {"shows": shows}
    return sub


def probe_video(path: str) -> dict:
    j = ffprobe(path)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), None)
    if not v:
        raise SystemExit(f"{path}: no video stream")
    rate = v.get("avg_frame_rate") if v.get("avg_frame_rate") not in (None, "0/0") else v.get("r_frame_rate")
    return {"duration_s": float(j["format"].get("duration") or v.get("duration") or 0), "w": int(v["width"]), "h": int(v["height"]),
            "fps": parse_fps(v.get("r_frame_rate") if v.get("r_frame_rate") not in (None, "0/0") else rate),
            "avg_fps": parse_fps(rate) if rate else None, "has_audio": any(s["codec_type"] == "audio" for s in j["streams"])}


EPISODE_HEADER = """# episode.yaml - written by `podpipe init`, then checked by the agent/user. Full annotated reference of every
# block: podpipe/examples/001_episode.yaml. Show-wide values (name, host, language, MixPre channels, fonts, brand)
# come from <PodcastRoot>/Default Project Assets/show.yaml; anything repeated here overrides the show value.
# Editorial blocks left empty here (trailer picks, intro, chapters, copy, thumbnail topics) are filled at the decision
# points; `podpipe all` runs every stage that is ready and stops with a clear next step at the first one that is not."""


def build_episode(root: str, S: dict, show_path: str | None) -> tuple[dict, list[str]]:
    notes = []
    vcfg = S.get("video") or {}
    takes, dnotes, method = discover_videos(root, vcfg.get("camera_patterns") or {})
    notes += dnotes
    probes, sess = {}, {}
    for key, vids in takes.items():
        ref = vids.get("wide") or next(iter(vids.values()))
        pr = probe_video(os.path.join(root, ref))
        probes[key] = pr
        sess[key] = {"videos": dict(sorted(vids.items())), "duration_s": round(pr["duration_s"], 2)}
    # program audio (YoloBox .aac; timestamp may be 1-2 s earlier than the video files)
    for rel in media_files(root, "01_VIDEO", (".aac", ".m4a")):
        m = AAC_RE.match(os.path.basename(rel))
        if not m:
            continue
        t = _secs(m.group(1))
        best = min((k for k in sess if _secs(k) is not None), key=lambda k: abs(_secs(k) - t), default=None)
        if best and abs(_secs(best) - t) <= 5:
            sess[best]["program_audio"] = rel
    # naming: longest = conversation, next take >= 20 s = intro (host alone), false starts -> extraN
    order = sorted(sess, key=lambda k: -sess[k]["duration_s"])
    named, n_extra, unused = {}, 1, {}
    for i, k in enumerate(order):
        d = sess[k]["duration_s"]
        if i == 0:
            nm = "conversation"
        elif d < MIN_INTRO_S:
            unused[k] = {"videos": sess[k]["videos"], "duration_s": d}
            notes.append(f"take {k} is only {d:.0f} s (false start?) -> not used (listed under unused_takes)")
            continue
        elif "intro" not in named:
            nm = "intro"
        else:
            n_extra += 1; nm = f"extra{n_extra}"
        named[nm] = k
    # MixPre WAVs (top level and one subfolder of 02_AUDIO), matched by duration
    mix = {}
    if not os.path.isdir(os.path.join(root, "02_AUDIO")):
        notes.append("02_AUDIO folder missing: put the MixPre WAV files there")
    for rel in media_files(root, "02_AUDIO", AUDIO_EXT):
        try:
            mix[rel] = float(ffprobe(os.path.join(root, rel))["format"]["duration"])
        except Exception as e:
            notes.append(f"{rel}: cannot be read ({str(e)[:80]})")
    used, sessions = set(), {}
    for nm, k in named.items():
        s = {kk: vv for kk, vv in sess[k].items() if kk != "duration_s"}
        cands = sorted((abs(d - sess[k]["duration_s"]), p) for p, d in mix.items() if p not in used and d > 5)
        if cands and cands[0][0] < 120:
            s["mixpre"] = cands[0][1]; used.add(cands[0][1])
        elif nm in ("conversation", "intro"):
            notes.append(f"session '{nm}' ({tc(sess[k]['duration_s'])}): no MixPre WAV with a matching length (+-2 min) - "
                         "assign sessions." + nm + ".mixpre by hand" + (f"; WAVs found: {', '.join(mix)}" if mix else "; no WAVs found"))
        s["yolobox_timestamp"] = k
        if nm == "intro":
            s["only"] = "host"
        sessions[nm] = s
    ignore = [p for p in mix if p not in used]
    notes += detect_splits(root, [v for s in sess.values() for v in s["videos"].values()] + list(mix),
                           {k: v["duration_s"] for k, v in sess.items()})
    # frame rate + resolution from the real footage (conversation, reference camera)
    pc = probes[named["conversation"]]
    fps = pc["fps"]
    if pc["avg_fps"] and abs(float(pc["avg_fps"]) - float(fps)) > 0.01:
        notes.append(f"variable frame rate in the conversation take (avg {float(pc['avg_fps']):.3f} vs {float(fps):.3f} fps)")
    if abs(float(parse_fps(vcfg.get("fps", 25))) - float(fps)) > 0.001:
        notes.append(f"footage is {fps_label(fps)} fps (show.yaml says {vcfg.get('fps', 25)}): episode uses {fps_label(fps)}")
    title = os.path.basename(os.path.abspath(root))
    parts = title.split()
    guest = nice_name(parts[1:]) if len(parts) > 1 else "Guest"
    roles = sorted({r for s in sessions.values() for r in s["videos"]})
    gch, hch = int(S["audio"]["mixpre_guest_channel"]), int(S["audio"]["mixpre_host_channel"])
    people = {"guest": {"name": guest}}
    # channel map from the real recording (host-only intro preferred, else the conversation)
    chk_nm = "intro" if sessions.get("intro", {}).get("mixpre") else ("conversation" if sessions["conversation"].get("mixpre") else None)
    chrep = None
    if chk_nm:
        chrep = channel_report(os.path.join(root, sessions[chk_nm]["mixpre"]))
        sug, cflags = channel_verdict(chrep, gch, hch, chk_nm == "intro")
        notes += cflags
        if sug["guest"] != gch:
            people["guest"]["mixpre_channel"] = sug["guest"]
        if sug["host"] != hch:
            people["host"] = {"mixpre_channel": sug["host"]}
    cfg = {
        "episode": parts[0] if parts else "001", "title": title,
        "root": "../..", "pipeline_dir": "PROJECT/_pipeline",
        "video": {"fps": fps_label(fps) if fps.denominator == 1 else f"{fps.numerator}/{fps.denominator}",
                  "resolution": [pc["w"], pc["h"]]},
        "people": people,
        "glossary": {"names": [guest], "extra_prompt": "", "replace": {}},
        "sessions": sessions, "ignore": ignore,
        "unused_takes": unused,
        "cameras": {"subjects": default_subjects(roles, vcfg.get("camera_subjects")), "discovered_by": method},
        "sync": {"win_s": 60, "step_s": 60, "min_ncc": 0.35, "step_threshold_ms": 20},
        "transcribe": {"model": "large-v3-turbo", "compute_type": "int8", "beam_size": 5, "chunk_s": 600,
                       "merge_margin_db": 0.0, "compare_no_prompt_max_s": 300},
        "analyse": {"frame_s": 0.1, "phrase_gap_s": 0.4, "phrase_min_s": 2.5, "outlier_db": 4.0,
                    "pause_min_s": 2.5, "bleed_pctl": 10},
        "body": {"in_word_s": None, "out_word_s": None},
        "audio": {"layout": [{"session": "conversation"}]},
        "camplan": {},
        "trailer": {"picks": [], "variants": {}, "hook_words": []},
        "intro": {"variant": None, "audio_files": {}, "music": {"file": None, "bpm": None, "out": "MUSIC/INTRO_MUSIC_CUT.wav"},
                  "lower_third": {"line1": guest, "line2": "", "png": "INTRO/LOWER_THIRD.png", "mov": "INTRO/LOWER_THIRD.mov"}},
        "captions": {},
        "timeline": {"intro": True, "version": 1, "approved": False},
        "master": {},
        "chapters": {"items": []},
        "copy": {"source": "PROJECT/_pipeline/copy_source.md"},
        "thumb_stills": {"topics": []},
    }
    return cfg, notes, chrep


def init_config(root: str, out: str | None, show: str | None = None):
    root = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root):
        check_mounted(root)
        raise SystemExit(f"episode folder not found: {root}")
    show_path = find_show_yaml(root, show)
    S = load_show(show_path)
    out = out or os.path.join(root, "PROJECT", "_pipeline", "episode.yaml")
    if os.path.exists(out):
        raise SystemExit(f"{out} exists, not overwriting (idempotent); edit it by hand or delete it to re-run init")
    cfg, notes, chrep = build_episode(root, S, show_path)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cfg["root"] = os.path.relpath(root, os.path.dirname(os.path.abspath(out))).replace(os.sep, "/")
    dump_yaml(cfg, out, EPISODE_HEADER)
    g = cfg["people"]["guest"].get("mixpre_channel", S["audio"]["mixpre_guest_channel"])
    h = (cfg["people"].get("host") or {}).get("mixpre_channel", S["audio"]["mixpre_host_channel"])
    print(f"draft written: {out}\nshow file: {show_path or 'NONE FOUND - generic defaults used (put show.yaml into <PodcastRoot>/Default Project Assets/)'}")
    print(f"sessions: " + ", ".join(f"{k} ({len(v['videos'])} cam: {', '.join(v['videos'])}{', MixPre ' + os.path.basename(v['mixpre']) if v.get('mixpre') else ', NO MixPre'})"
                                    for k, v in cfg["sessions"].items()))
    print(f"footage: {cfg['video']['fps']} fps, {cfg['video']['resolution'][0]}x{cfg['video']['resolution'][1]}; "
          f"MixPre map (WAV file channels): guest ch{g}, host ch{h}")
    if chrep:
        print("channels in " + chrep["file"] + ": " + "; ".join(
            f"ch{r['file_ch']}" + (f"=In{r['physical_input']}" if r["physical_input"] else f"={r['role_guess']}") +
            f" {r['p90_db']:.0f} dB, speech {r['active_share'] * 100:.0f}%" for r in chrep["per_channel"]))
    for n in notes:
        print(f"  ! {n}")
    print("Check: guest spelling, camera roles (cameras.subjects), channel map, glossary, ignore list.")
    return out


# ------------------------------------------------------------------ wav metadata
def wav_meta(path: str) -> dict:
    out = {}
    with open(path, "rb") as f:
        hdr = f.read(12)
        if hdr[:4] not in (b"RIFF", b"RF64"):
            return out
        while True:
            h = f.read(8)
            if len(h) < 8:
                break
            cid, size = h[:4], struct.unpack("<I", h[4:])[0]
            if cid == b"ds64":                       # RF64: real 64-bit data size lives here
                b = f.read(size)
                out["rf64_data_size"] = struct.unpack("<Q", b[8:16])[0] if len(b) >= 16 else None
            elif cid == b"iXML":
                x = f.read(size).decode("utf8", "ignore")
                out["track_names"] = re.findall(r"<NAME>([^<]*)</NAME>", x)
                m = re.search(r"<TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_LO>(\d+)<", x)
                if m:
                    out["samples_since_midnight_lo"] = int(m.group(1))
                m = re.search(r"<FILE_SAMPLE_RATE>(\d+)<", x)
                if m:
                    out["ixml_sample_rate"] = int(m.group(1))
            elif cid == b"bext":
                b = f.read(size)
                out["bext_origination"] = (b[320:330] + b" " + b[330:338]).decode("ascii", "ignore")
            else:
                if size == 0xFFFFFFFF:
                    size = out.get("rf64_data_size") or 0
                    if not size:
                        break
                f.seek(size, 1)
            if size % 2:
                f.seek(1, 1)
    return out


def vol(path: str, ch: int) -> tuple[float, float]:
    r = sh(["ffmpeg", "-v", "info", "-i", path, "-af", f"pan=mono|c0=c{ch - 1},volumedetect", "-f", "null", "-"])
    import re as _re
    m = _re.search(r"mean_volume: (-?[\d.]+) dB", r.stderr)
    p = _re.search(r"max_volume: (-?[\d.]+) dB", r.stderr)
    return (float(m.group(1)) if m else float("nan"), float(p.group(1)) if p else float("nan"))


def probe_file(path: str) -> dict:
    j = ffprobe(path)
    d = {"size_mb": round(int(j["format"]["size"]) / 1e6, 1), "duration_s": round(float(j["format"]["duration"]), 3),
         "bit_rate_kbps": round(int(j["format"].get("bit_rate", 0)) / 1000)}
    for s in j["streams"]:
        if s["codec_type"] == "video" and "video" not in d:
            fr = Fraction(s["r_frame_rate"]) if s.get("r_frame_rate", "0/0") != "0/0" else Fraction(0)
            av = Fraction(s["avg_frame_rate"]) if s.get("avg_frame_rate", "0/0") != "0/0" else Fraction(0)
            d["video"] = {"codec": s["codec_name"], "profile": s.get("profile"), "w": s["width"], "h": s["height"],
                          "fps": float(fr), "avg_fps": float(av), "pix_fmt": s.get("pix_fmt"),
                          "bits": s.get("bits_per_raw_sample"), "range": s.get("color_range"),
                          "space": s.get("color_space"), "trc": s.get("color_transfer"),
                          "prim": s.get("color_primaries"), "frames": s.get("nb_frames")}
        elif s["codec_type"] == "audio" and "audio" not in d:
            d["audio"] = {"codec": s["codec_name"], "sr": int(s["sample_rate"]), "ch": s["channels"]}
    return d


# ------------------------------------------------------------------ stage
def run(cfg: Config, force=False):
    files = []
    for nm, s in cfg.sessions.items():
        for k, v in (s.get("videos") or {}).items():
            files.append(cfg.p(v))
        for k in ("program_audio", "mixpre"):
            if s.get(k):
                files.append(cfg.p(s[k]))
    params = {"sessions": cfg.sessions, "people": cfg.people_fp, "fps": cfg.fps, "ignore": cfg.raw.get("ignore")}
    run_stage(cfg, "ingest", lambda: _ingest(cfg), params, files, force)


def _ingest(cfg: Config):
    flags, res = [], {"sessions": {}, "ignored": {}}
    for nm, s in cfg.sessions.items():
        r = {"files": {}}
        durs = {}
        for role, rel in (s.get("videos") or {}).items():
            pr = probe_file(cfg.p(rel))
            r["files"][f"video_{role}"] = {"path": rel, **pr}
            durs[role] = pr["duration_s"]
            v = pr["video"]
            if abs(v["fps"] - cfg.fps) > 0.001:
                flags.append(f"{nm}/{role}: footage is {v['fps']:.3f} fps but the episode is set to {cfg.fps_label} fps "
                             f"(set video.fps: {v['fps']:.3f} in episode.yaml)")
            if abs(v["avg_fps"] - v["fps"]) > 0.01:
                flags.append(f"{nm}/{role}: variable frame rate (avg {v['avg_fps']:.3f}); for frame-exact cuts make a CFR "
                             "working copy (ffmpeg -i in.mp4 -fps_mode cfr -r <fps> -c:v prores_ks ...), never edit the original")
            if [v["w"], v["h"]] != cfg.resolution:
                flags.append(f"{nm}/{role}: resolution {v['w']}x{v['h']} (episode timeline {cfg.resolution[0]}x{cfg.resolution[1]})")
        if s.get("program_audio"):
            r["files"]["program_audio"] = {"path": s["program_audio"], **probe_file(cfg.p(s["program_audio"]))}
        mp = cfg.p(s["mixpre"]) if s.get("mixpre") else None
        if mp:
            pr = probe_file(mp)
            pr["wav"] = wav_meta(mp)
            r["files"]["mixpre"] = {"path": s["mixpre"], **pr}
            tn = pr["wav"].get("track_names", [])
            nch = pr["audio"]["ch"]
            for who in ("guest", "host"):
                if cfg.chan(who) > nch:
                    flags.append(f"{nm}: {who} mapped to WAV file channel {cfg.chan(who)} but the file has {nch} channels")
            if tn:
                r["iXML_names_at_map"] = {who: (tn[cfg.chan(who) - 1] if cfg.chan(who) <= len(tn) else None) for who in ("guest", "host")}
            if durs:
                vd = max(durs.values())
                r["video_minus_mixpre_s"] = round(vd - pr["duration_s"], 2)
        else:
            flags.append(f"{nm}: no MixPre file assigned (sessions.{nm}.mixpre) - this session is skipped by sync/transcribe/analyse")
        if durs and max(durs.values()) - min(durs.values()) > 0.5:
            flags.append(f"{nm}: camera durations differ by {max(durs.values()) - min(durs.values()):.2f}s")
        r["cam_duration_spread_s"] = round(max(durs.values()) - min(durs.values()), 3) if durs else None
        res["sessions"][nm] = r
    # channel-map check: host-only intro take if there is one, else the conversation (all WAV channels measured)
    chk = None
    nm = "intro" if (cfg.sessions.get("intro") or {}).get("mixpre") else ("conversation" if (cfg.sessions.get("conversation") or {}).get("mixpre") else None)
    if nm:
        rep = channel_report(cfg.p(cfg.sessions[nm]["mixpre"]))
        host_only = cfg.sessions[nm].get("only") == "host"
        sug, cf = channel_verdict(rep, cfg.chan("guest"), cfg.chan("host"), host_only)
        pc = {x["file_ch"]: x for x in rep["per_channel"]}
        gp, hp = (pc.get(cfg.chan("guest")) or {}).get("p90_db"), (pc.get(cfg.chan("host")) or {}).get("p90_db")
        chk = {"session": nm, "host_only": host_only, "report": rep, "suggested": sug, "guest_p90_db": gp, "host_p90_db": hp,
               "host_minus_guest_db": round(hp - gp, 1) if gp is not None and hp is not None else None, "ok": not cf}
        flags += cf
    res["channel_check"] = chk
    allf = [x["path"] for r in res["sessions"].values() for x in r["files"].values()]
    flags += detect_splits(cfg.root, allf)
    for rel in cfg.raw.get("ignore") or []:
        p = cfg.p(rel)
        if os.path.exists(p):
            res["ignored"][rel] = {"duration_s": round(float(ffprobe(p)["format"]["duration"]), 3)}
    free = free_gb(cfg.out)
    res["pipeline_dir_free_gb"] = round(free, 0)
    res["flags"] = flags
    # summary
    L = [f"# ingest {cfg.raw['episode']} {cfg.raw['title']}", f"root: {cfg.root}"]
    for nm, r in res["sessions"].items():
        v = r["files"].get("video_wide") or next((x for k, x in r["files"].items() if k.startswith("video")), None)
        m = r["files"].get("mixpre")
        vv = v["video"] if v else {}
        if not v:
            continue
        L.append(f"- {nm}: video {tc(v['duration_s'])} ({v['duration_s']}s) {vv.get('w')}x{vv.get('h')} {vv.get('fps')}fps "
                 f"{vv.get('codec')} {vv.get('bits')}bit {vv.get('pix_fmt')} {vv.get('space')}/{vv.get('range')}; cam spread {r['cam_duration_spread_s']}s")
        if m:
            L.append(f"  MixPre {m['path'].split('/')[-1]}: {tc(m['duration_s'])} ({m['duration_s']}s), "
                     f"{m['audio']['codec']} {m['audio']['sr']}Hz {m['audio']['ch']}ch, tracks {m['wav'].get('track_names')}, "
                     f"video-mixpre {r.get('video_minus_mixpre_s')}s")
    if chk:
        L.append(f"channel check ({chk['session']}, WAV file channels; MixPre ch1-2 = L/R mix, ch3 = Input 1): " + "; ".join(
            f"ch{x['file_ch']} {x['p90_db']:.0f} dB speech {x['active_share'] * 100:.0f}%" for x in chk["report"]["per_channel"])
            + f" -> map guest=ch{cfg.chan('guest')} host=ch{cfg.chan('host')} {'OK' if chk['ok'] else 'CHECK'}")
    if res["ignored"]:
        L.append("ignored: " + ", ".join(f"{k} ({v['duration_s']}s)" for k, v in res["ignored"].items()))
    L.append(f"disk free at pipeline dir: {res['pipeline_dir_free_gb']:.0f} GB")
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L
