#!/bin/bash
# usage: ~/podpipe/podpipe.sh <stage|all|init> <episode.yaml|EPISODE_FOLDER> [--force] [--show show.yaml]
#        ~/podpipe/podpipe.sh music search --bpm 70-85 --mood calming   (free Incompetech fallback)
D="$(cd "$(dirname "$0")" && pwd)"
export PYTHONPATH="$D${PYTHONPATH:+:$PYTHONPATH}"
PY="$D/venv/bin/python"; [ -x "$PY" ] || PY="python3"
if [ "$1" = "music" ]; then shift; exec "$PY" -m podpipe.music_fallback "$@"; fi
exec "$PY" -m podpipe "$@"
