"""podpipe CLI
  podpipe init ROOT [-o episode.yaml] [--show show.yaml]     draft episode.yaml from the files in an episode folder
  podpipe <stage> episode.yaml [--force] [--show show.yaml]  run one stage (idempotent)
  podpipe all episode.yaml                                    run every stage that is ready; stop at the next decision
  podpipe status episode.yaml                                 what is done, what is next
  podpipe whisper-check [--audio FILE] [--hours 1.5] [--language en]   download the model + 60 s speed test / ETA
Show settings come from <PodcastRoot>/Default Project Assets/show.yaml (found automatically one level above the
episode folder, or via --show / $PODPIPE_SHOW); episode.yaml overrides them."""
from __future__ import annotations
import argparse, json, os, sys
from .common import Config, load_result

STAGES = ["ingest", "sync", "transcribe", "analyse", "offsets", "audio", "camplan", "trailer", "deess", "intro", "captions",
          "build_timeline", "master", "chapters", "copy", "thumb_stills"]
OPTIONAL = {"deess"}          # only when episode.yaml has the section
SECTION = {"build_timeline": "timeline"}


def _on(cfg, key, default=True):
    v = cfg.get(*key.split("."), default=default)
    return default if v is None else bool(v)


def readiness(cfg: Config, st: str, act: bool = False):
    """-> ('run', None) | ('skip', why) | ('stop', next step for the human). Decision points are where podpipe needs a
    human choice (or an external step such as the Auphonic production) before it may continue."""
    if st in OPTIONAL and not cfg.ep(SECTION.get(st, st)):
        return "skip", "no section in episode.yaml"
    use_intro = _on(cfg, "timeline.intro", True)
    if st == "audio":
        if not (cfg.sessions.get("conversation") or {}).get("mixpre"):
            return "skip", "no MixPre file for the conversation"
    if st in ("intro", "captions") and not use_intro:
        return "skip", "timeline.intro: false (simple cut, no trailer/intro)"
    if st == "intro":
        T = load_result(cfg, "trailer") or {}
        from .intro import missing_inputs
        why = missing_inputs(cfg)
        if why:
            if "variant" in why:
                return "stop", ("DECISION 1 - trailer: read PROJECT/_pipeline/trailer_candidates.md, choose 6-10 bites, add them "
                                "as trailer.picks (id, t, who, start/end words), list their order under trailer.variants "
                                "{A: [ids]} and set intro.variant: A - or set timeline.intro: false for a simple cut. "
                                f"({why})")
            return "stop", "NEXT - " + why
    if st == "captions":
        c = cfg.get("captions", default={})
        if c is False or (isinstance(c, dict) and c.get("enabled") is False):
            return "skip", "captions disabled"
    if st == "build_timeline":
        if use_intro and not load_result(cfg, "intro"):
            return "stop", "intro not built yet"
        if not ((cfg.get("timeline", "audio", default=None)) or
                ((cfg.get("intro", "audio_files", default={}) or {}).get(cfg.get("intro", "audio_version", default="v1")) or {}).get("mix")):
            return "stop", ("NEXT - Auphonic: run `podpipe.sh auphonic episode.yaml` (or the auphonic runner) with the stems from "
                            "audio.json, then set intro.audio_files.v1 {mix, guest, host}")
    if st == "master":
        if not load_result(cfg, "build_timeline"):
            return "stop", "timeline not built yet"
        if not _on(cfg, "timeline.approved", False):
            return "stop", ("DECISION 2 - timeline review: open the timeline in DaVinci Resolve, check the preview clips / QC "
                            "sheet, fix anything by hand, then set timeline.approved: true (podpipe never renders unapproved)")
    if st == "chapters":
        if not load_result(cfg, "master"):
            return "stop", "master not rendered yet"
        if not cfg.get("chapters", "items", default=None):
            return "stop", ("DECISION 3 - chapters: choose 5-12 chapter starts from paragraph_index_conversation.txt and write "
                            "chapters.items [{at: P012, title: ...}]")
    if st == "copy":
        cp = cfg.get("copy", default={}) or {}
        src = cfg.p(cp.get("source") or "PROJECT/_pipeline/copy_source.md")
        if not os.path.exists(src):
            p = src
            if act:      # `all` writes the skeleton in show.language; `status` never writes anything
                from .copy import write_skeleton
                p = write_skeleton(cfg, cp)
            return "stop", (f"DECISION 4 - copy: fill {p} (titles, YouTube + Spotify text, links; on-brand per BRAND_BRIEF.md / "
                            "SHOW.md), then run again")
    if st == "thumb_stills":
        if not cfg.get("thumb_stills", "topics", default=None):
            return "stop", ("DECISION 5 - thumbnails: list 4-8 topics with a paragraph id and a 2-3 line headline under "
                            "thumb_stills.topics [{key, at: P012, headline: [[TEXT, white], [TEXT, accent]]}]")
    return "run", None


def status(cfg: Config):
    rows = []
    for st in STAGES:
        done = bool(load_result(cfg, st))
        state, why = readiness(cfg, st)
        rows.append((st, "done" if done else state, why or ""))
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(prog="podpipe")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init", help="discover files in an episode folder and write a draft episode.yaml")
    pi.add_argument("root")
    pi.add_argument("-o", "--out", default=None)
    pi.add_argument("--show", default=None, help="path to show.yaml (default: auto-detect)")
    pw = sub.add_parser("whisper-check", help="download the Whisper model and measure speed (onboarding)")
    pw.add_argument("--audio", default=None); pw.add_argument("--hours", type=float, default=1.5)
    pw.add_argument("--language", default="en"); pw.add_argument("--model", default="large-v3-turbo")
    pw.add_argument("--seconds", type=int, default=60)
    for st in STAGES + ["all", "status"]:
        p = sub.add_parser(st)
        p.add_argument("config")
        p.add_argument("--force", action="store_true")
        p.add_argument("--show", default=None, help="path to show.yaml (default: auto-detect)")
    a = ap.parse_args(argv)
    if a.cmd == "init":
        from .ingest import init_config
        init_config(a.root, a.out, a.show)
        return 0
    if a.cmd == "whisper-check":
        from .transcribe import speed_test
        from .common import normalize_language
        r = speed_test(a.model, a.seconds, a.audio, a.hours, normalize_language(a.language, "en"))
        print(json.dumps(r, ensure_ascii=False, indent=1))
        print(f"\nWhisper ready. Speed {1 / max(r['realtime_factor'], 1e-6):.1f}x realtime -> transcribing a "
              f"{a.hours:g} h episode (2 microphones) takes about {r['eta_minutes_for_episode']} min.")
        return 0
    cfg = Config(a.config, show=a.show)
    if a.cmd == "status":
        for st, s, why in status(cfg):
            print(f"{st:15s} {s:5s} {why}")
        return 0
    if a.cmd != "all":
        mod = __import__(f"podpipe.{a.cmd}", fromlist=["run"])
        mod.run(cfg, force=a.force)
        return 0
    for st in STAGES:
        state, why = readiness(cfg, st, act=True)
        if state == "skip":
            print(f"[all] skip {st}: {why}", flush=True)
            continue
        if state == "stop":
            print(f"\n[all] STOPPED before `{st}` - waiting for a decision.\n{why}\n"
                  f"Edit {a.config}, then run `podpipe.sh all {a.config}` again (finished stages are not redone).", flush=True)
            return 0
        mod = __import__(f"podpipe.{st}", fromlist=["run"])
        mod.run(cfg, force=a.force)
        cfg = Config(a.config, show=a.show)      # stages may write results/defaults that later checks read
    print("\n[all] every stage done: master, chapters, copy and thumbnails are ready for your review (nothing was posted).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
