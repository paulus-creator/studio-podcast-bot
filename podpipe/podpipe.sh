#!/bin/bash
# podpipe launcher (macOS + Linux). Works through symlinks (e.g. ~/bin/podpipe -> ~/podpipe/podpipe.sh).
# usage: podpipe.sh <stage|all|status|init> <episode.yaml|EPISODE_FOLDER> [--force] [--show show.yaml]
#        podpipe.sh music search --bpm 70-85 --mood calming      free Incompetech fallback (CC BY 4.0)
#        podpipe.sh auphonic episode.yaml | auphonic credits    Auphonic multitrack production
#        podpipe.sh whisper-check [--audio FILE]                 download Whisper + speed test / ETA
SRC="${BASH_SOURCE[0]}"
if command -v python3 >/dev/null 2>&1; then
  SRC="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$SRC")"   # macOS has no readlink -f before 13
else
  while [ -L "$SRC" ]; do L="$(readlink "$SRC")"; case "$L" in /*) SRC="$L";; *) SRC="$(dirname "$SRC")/$L";; esac; done
fi
D="$(cd "$(dirname "$SRC")" && pwd)"
PY="${PODPIPE_PYTHON:-$D/venv/bin/python}"
if [ ! -x "$PY" ]; then
  echo "podpipe: Python environment not found at $D/venv" >&2
  echo "Install it once (takes ~3 min):" >&2
  echo "  cd \"$D\" && python3 -m venv venv && venv/bin/pip install -U pip && venv/bin/pip install -r requirements.txt -c constraints.txt" >&2
  echo "(no python3? install Homebrew from https://brew.sh, then: brew install python@3.12 ffmpeg)" >&2
  exit 127
fi
command -v ffmpeg >/dev/null 2>&1 || [ -x /opt/homebrew/bin/ffmpeg ] || [ -x /usr/local/bin/ffmpeg ] || {
  echo "podpipe: ffmpeg not found. Install it: brew install ffmpeg" >&2; exit 127; }
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PYTHONPATH="$D${PYTHONPATH:+:$PYTHONPATH}"
WRAP=()
# keep the Mac awake for long stages (transcribe, render); off with PODPIPE_NO_CAFFEINATE=1
if [ -z "$PODPIPE_NO_CAFFEINATE" ] && command -v caffeinate >/dev/null 2>&1; then WRAP=(caffeinate -dimsu); fi
case "$1" in
  music)    shift; exec "${WRAP[@]}" "$PY" -m podpipe.music_fallback "$@";;
  auphonic) shift; if [ "$1" = "credits" ] || [ "$1" = "run" ]; then exec "${WRAP[@]}" "$PY" -m podpipe.auphonic "$@";
            else exec "${WRAP[@]}" "$PY" -m podpipe.auphonic episode "$@"; fi;;
esac
exec "${WRAP[@]}" "$PY" -m podpipe "$@"
