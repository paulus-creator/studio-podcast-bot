"""Stage `ingest`: discover (init), probe every file, verify the channel map, flag problems.
Read-only on media. Writes <pipeline_dir>/ingest.json + ingest_summary.md."""
from __future__ import annotations
import glob, os, re, shutil, struct, yaml
from fractions import Fraction
from .common import Config, ffprobe, run_stage, log, tc, run as sh, find_show_yaml, load_show

YB_RE = re.compile(r"^(wide-all|guest-medium|host-medium)-(\d{8}-\d{6})\.mp4$")
AAC_RE = re.compile(r"^(\d{8}-\d{6})\.aac$")
ROLE = {"wide-all": "wide", "guest-medium": "guest", "host-medium": "host"}


# ------------------------------------------------------------------ init
def init_config(root: str, out: str | None, show: str | None = None):
    root = os.path.abspath(root)
    show_path = find_show_yaml(root, show)
    S = load_show(show_path)
    yb = os.path.join(root, "01_VIDEO", "YOLOBOX")
    sess = {}
    for f in sorted(os.listdir(yb)):
        m = YB_RE.match(f)
        if m:
            sess.setdefault(m.group(2), {"videos": {}})["videos"][ROLE[m.group(1)]] = f"01_VIDEO/YOLOBOX/{f}"
    # attach program audio (timestamp may be 1-2 s earlier than the video files)
    def secs(ts):
        h, mi, s = int(ts[9:11]), int(ts[11:13]), int(ts[13:15])
        return h * 3600 + mi * 60 + s
    for f in sorted(os.listdir(yb)):
        m = AAC_RE.match(f)
        if m:
            best = min(sess, key=lambda k: abs(secs(k) - secs(m.group(1))), default=None)
            if best and abs(secs(best) - secs(m.group(1))) <= 5:
                sess[best]["program_audio"] = f"01_VIDEO/YOLOBOX/{f}"
    for k, s in sess.items():
        s["duration_s"] = round(float(ffprobe(os.path.join(root, s["videos"]["wide"]))["format"]["duration"]), 2)
    order = sorted(sess, key=lambda k: -sess[k]["duration_s"])
    names = ["conversation", "intro"] + [f"extra{i}" for i in range(2, 10)]
    mix = {}
    for w in sorted(glob.glob(os.path.join(root, "02_AUDIO", "*.WAV")) + glob.glob(os.path.join(root, "02_AUDIO", "*.wav"))):
        mix[os.path.relpath(w, root)] = float(ffprobe(w)["format"]["duration"])
    used, sessions, ignore = set(), {}, []
    for k, nm in zip(order, names):
        cands = [(abs(d - sess[k]["duration_s"]), p) for p, d in mix.items() if p not in used and d > 5]
        s = {kk: vv for kk, vv in sess[k].items() if kk != "duration_s"}
        if cands:
            dd, p = min(cands)
            if dd < 120:
                s["mixpre"] = p
                used.add(p)
        s["yolobox_timestamp"] = k
        sessions[nm] = s
    ignore = [p for p in mix if p not in used]
    title = os.path.basename(root)
    guest = " ".join(w.capitalize() for w in title.split()[1:])
    # episode-specific fields only; show name, host, language, channels, fps, fonts, brand come from show.yaml
    gch, hch = S["audio"]["mixpre_guest_channel"], S["audio"]["mixpre_host_channel"]
    cfg = {
        "episode": title.split()[0], "title": title, "root": root, "pipeline_dir": "PROJECT/_pipeline",
        "people": {"guest": {"name": guest}},
        "glossary": {"names": [guest], "extra_prompt": "", "replace": {}},
        "sessions": sessions, "ignore": ignore,
        "sync": {"win_s": 60, "step_s": 60, "min_ncc": 0.35, "step_threshold_ms": 20},
        "transcribe": {"model": "large-v3-turbo", "compute_type": "int8", "beam_size": 5, "chunk_s": 600,
                       "merge_margin_db": 0.0, "compare_no_prompt_max_s": 300},
        "analyse": {"frame_s": 0.1, "phrase_gap_s": 0.4, "phrase_min_s": 2.5, "outlier_db": 4.0,
                    "pause_min_s": 2.5, "bleed_pctl": 10},
    }
    out = out or os.path.join(root, "PROJECT", "_pipeline", "episode.yaml")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if os.path.exists(out):
        raise SystemExit(f"{out} exists, not overwriting (idempotent); edit it by hand")
    with open(out, "w", encoding="utf8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    print(f"draft written: {out}\nshow file: {show_path or 'none found (defaults used)'}"
          f" (host {S['show']['host']!r}, MixPre guest ch{gch} / host ch{hch}, {S['video']['fps']} fps)"
          "\nCheck: guest spelling, channel map, glossary, ignore list.")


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
            if cid == b"iXML":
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
            if abs(v["fps"] - cfg.fps) > 0.01:
                flags.append(f"{nm}/{role}: fps {v['fps']} != {cfg.fps}")
            if abs(v["avg_fps"] - v["fps"]) > 0.01:
                flags.append(f"{nm}/{role}: variable frame rate (avg {v['avg_fps']})")
            if (v["w"], v["h"]) != (3840, 2160):
                flags.append(f"{nm}/{role}: resolution {v['w']}x{v['h']}")
        if s.get("program_audio"):
            r["files"]["program_audio"] = {"path": s["program_audio"], **probe_file(cfg.p(s["program_audio"]))}
        mp = cfg.p(s["mixpre"]) if s.get("mixpre") else None
        if mp:
            pr = probe_file(mp)
            pr["wav"] = wav_meta(mp)
            r["files"]["mixpre"] = {"path": s["mixpre"], **pr}
            tn = pr["wav"].get("track_names", [])
            want = {cfg.chan("guest"): "Ch1", cfg.chan("host"): "Ch2"}
            if tn and (tn[cfg.chan("guest") - 1:cfg.chan("guest")] != ["Ch1"] or tn[cfg.chan("host") - 1:cfg.chan("host")] != ["Ch2"]):
                flags.append(f"{nm}: iXML track names {tn} do not match channel map (guest=ch{cfg.chan('guest')}, host=ch{cfg.chan('host')})")
            if durs:
                vd = max(durs.values())
                r["video_minus_mixpre_s"] = round(vd - pr["duration_s"], 2)
        else:
            flags.append(f"{nm}: no MixPre file assigned")
        if durs and max(durs.values()) - min(durs.values()) > 0.5:
            flags.append(f"{nm}: camera durations differ by {max(durs.values()) - min(durs.values()):.2f}s")
        r["cam_duration_spread_s"] = round(max(durs.values()) - min(durs.values()), 3) if durs else None
        res["sessions"][nm] = r
    # channel-map check on the intro/host-only session: host ISO must be much louder than guest ISO
    chk = None
    for nm in ("intro",):
        s = cfg.sessions.get(nm)
        if s and s.get("mixpre"):
            gm, gp = vol(cfg.p(s["mixpre"]), cfg.chan("guest"))
            hm, hp = vol(cfg.p(s["mixpre"]), cfg.chan("host"))
            chk = {"session": nm, "guest_mean_db": gm, "host_mean_db": hm, "guest_peak_db": gp, "host_peak_db": hp,
                   "host_minus_guest_db": round(hm - gm, 1)}
            if hm - gm < 10:
                flags.append(f"channel map suspicious: in '{nm}' host ISO only {hm - gm:.1f} dB above guest ISO")
    res["channel_check"] = chk
    for rel in cfg.raw.get("ignore") or []:
        p = cfg.p(rel)
        if os.path.exists(p):
            res["ignored"][rel] = {"duration_s": round(float(ffprobe(p)["format"]["duration"]), 3)}
    free = shutil.disk_usage(cfg.out).free / 1e9
    res["pipeline_dir_free_gb"] = round(free, 0)
    res["flags"] = flags
    # summary
    L = [f"# ingest {cfg.raw['episode']} {cfg.raw['title']}", f"root: {cfg.root}"]
    for nm, r in res["sessions"].items():
        v = r["files"].get("video_wide") or next((x for k, x in r["files"].items() if k.startswith("video")), None)
        m = r["files"].get("mixpre")
        vv = v["video"] if v else {}
        L.append(f"- {nm}: video {tc(v['duration_s'])} ({v['duration_s']}s) {vv.get('w')}x{vv.get('h')} {vv.get('fps')}fps "
                 f"{vv.get('codec')} {vv.get('bits')}bit {vv.get('pix_fmt')} {vv.get('space')}/{vv.get('range')}; cam spread {r['cam_duration_spread_s']}s")
        if m:
            L.append(f"  MixPre {m['path'].split('/')[-1]}: {tc(m['duration_s'])} ({m['duration_s']}s), "
                     f"{m['audio']['codec']} {m['audio']['sr']}Hz {m['audio']['ch']}ch, tracks {m['wav'].get('track_names')}, "
                     f"video-mixpre {r['video_minus_mixpre_s']}s")
    if chk:
        L.append(f"channel check ({chk['session']}): host ISO mean {chk['host_mean_db']} dB vs guest ISO {chk['guest_mean_db']} dB "
                 f"(+{chk['host_minus_guest_db']} dB host) -> map {'OK' if chk['host_minus_guest_db'] >= 10 else 'SUSPICIOUS'}")
    if res["ignored"]:
        L.append("ignored: " + ", ".join(f"{k} ({v['duration_s']}s)" for k, v in res["ignored"].items()))
    L.append(f"disk free at pipeline dir: {res['pipeline_dir_free_gb']:.0f} GB")
    L.append("FLAGS: " + ("none" if not flags else ""))
    L += [f"  ! {x}" for x in flags]
    return res, L
