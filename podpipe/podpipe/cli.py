"""podpipe CLI:  podpipe init ROOT [-o episode.yaml] [--show show.yaml]  |  podpipe <stage> episode.yaml [--force] [--show show.yaml]
Show settings come from <PodcastRoot>/Default Project Assets/show.yaml (found automatically one level above the
episode folder, or via --show / $PODPIPE_SHOW); episode.yaml overrides them."""
from __future__ import annotations
import argparse
from .common import Config

STAGES = ["ingest", "sync", "transcribe", "analyse", "offsets", "audio", "camplan", "trailer", "deess", "intro", "captions", "build_timeline", "master", "chapters", "copy", "thumb_stills"]
OPTIONAL = {"audio", "deess", "intro", "captions", "build_timeline", "master", "chapters", "copy", "thumb_stills"}
SECTION = {"build_timeline": "timeline"}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="podpipe")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init", help="discover files in an episode folder and write a draft episode.yaml")
    pi.add_argument("root")
    pi.add_argument("-o", "--out", default=None)
    pi.add_argument("--show", default=None, help="path to show.yaml (default: auto-detect)")
    for st in STAGES + ["all"]:
        p = sub.add_parser(st)
        p.add_argument("config")
        p.add_argument("--force", action="store_true")
        p.add_argument("--show", default=None, help="path to show.yaml (default: auto-detect)")
    a = ap.parse_args(argv)
    if a.cmd == "init":
        from .ingest import init_config
        init_config(a.root, a.out, a.show)
        return
    cfg = Config(a.config, show=a.show)
    todo = STAGES if a.cmd == "all" else [a.cmd]
    for st in todo:
        # optional stages only run in `all` when episode.yaml itself has their section (show.yaml never enables a stage)
        if a.cmd == "all" and st in OPTIONAL and not cfg.ep(SECTION.get(st, st)):
            continue
        mod = __import__(f"podpipe.{st}", fromlist=["run"])
        mod.run(cfg, force=a.force)


if __name__ == "__main__":
    main()
