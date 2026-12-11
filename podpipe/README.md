# podpipe (v0.3) – scripted post-production for YoloBox + MixPre studio podcasts

Code only. Raw media is read-only; all outputs go to `<episode>/PROJECT/_pipeline/` (JSON + ≤30-line `*_summary.md`).
Every stage is idempotent (input fingerprint); `--force` redoes it.

    ./podpipe.sh init  "<PodcastRoot>/001 GUEST NAME"     # draft episode.yaml (never overwrites)
    ./podpipe.sh ingest|sync|transcribe|analyse <episode.yaml> [--force]
    ./podpipe.sh all <episode.yaml>                       # every ready stage; stops at the next decision point
    ./podpipe.sh status <episode.yaml>                    # done / next / waiting
    ./podpipe.sh auphonic <episode.yaml>                  # Auphonic multitrack (credit check, resume, download)
    ./podpipe.sh whisper-check [--audio F] [--language en] # model download + 60 s speed test / ETA
    ./podpipe.sh music search --bpm 70-85 --mood calming,relaxed   # free intro-music fallback (Incompetech, CC BY 4.0)

## Show settings
`<PodcastRoot>/Default Project Assets/show.yaml` is found automatically (one level above the episode folder; or
`--show path` / `$PODPIPE_SHOW`). `episode.yaml` is merged on top, so any show value can be overridden per episode.
`init` writes only episode-specific fields. Example: `examples/Default Project Assets/show.yaml`, `examples/001_episode.yaml`.

| key | default |
|---|---|
| `show.name`, `show.host`, `show.glossary` | "My Podcast", "Host", [] |
| `show.language` / `show.swiss_orthography` / `show.locale` | `de` (de-CH, en-US, English, Deutsch are normalized) / `false` (true: «ß» → «ss») / = language |
| `brand.accent`, `brand.caption_color` | `#E0457B` |
| `fonts.serif/sans/display` | bundled OFL fonts: Instrument Serif Italic, Inter Tight, Anton (`podpipe/capkit/fonts/`) |
| `intro.logo_src` | empty (no logo: generated 2.5 s title card; `intro.logo.mode: omit` = no logo, no gap) |
| `audio.target_lufs`, `audio.auphonic_target_lufs`, `audio.max_true_peak` | −12.2, −15, −1.0 |
| `audio.mixpre_guest_channel`, `audio.mixpre_host_channel` | 3, 4 (WAV file channels, 1-based: ch1-2 L/R mix, ch3 = Input 1, ch4 = Input 2; init measures and suggests) |
| `video.fps`, `video.resolution` | 25, 3840×2160 (init measures the real values: 23.976-60 fps) |
| `video.camera_patterns`, `video.camera_subjects` | YoloBox names (`wide-all-…`, `guest-medium-…`, `host-medium-…`); keyword fallback; loud failure with file list |
| `tools.resolve_dir`, `tools.homebrew_bin`, `tools.work_dir` | macOS auto-detect, auto-detect, `~/podpipe_work` |

## Stages
| stage | does | main outputs |
|---|---|---|
| init | discovers camera takes (patterns/keywords), MixPre by duration, fps/resolution, channel map, 4-GB splits, false starts; skeleton blocks | episode.yaml |
| ingest | ffprobe all files, iXML track names, channel-map check, flags | ingest.json |
| sync | MixPre mix vs camera/program audio: offset, drift, steps (video = mix + offset) | sync.json |
| transcribe | faster-whisper per ISO, glossary, bleed-aware speaker merge, paragraph index | transcript_*.json/.txt |
| analyse | levels, noise floor, hum, bleed, shares, pauses, drift, phrase outliers | analyse.json |
| offsets | per-camera offset tables (+ visual verification of assumed cams) | offsets.json |
| audio | stems for Auphonic (gain, high-pass, hum notch, limiter); upload: `podpipe.sh auphonic episode.yaml` | audio.json |
| camplan | energy-based multicam EDL; wides on long monologues; cut on every sync step | camplan.json, edl_body.csv |
| trailer | guest-bite candidates + phrase-anchored picks, variants (text only) | trailer_picks.md |
| deess / intro / captions | static de-ess of single bites, cold open + logo + lower third + music, KINETIK captions | intro.json, INTRO/* |
| build_timeline | Resolve project/timeline via the scripting API (no grading), read-back verification, QC previews | build_timeline.json |
| master / chapters / copy | master (H.264 High 26 Mbps, episode fps/res) + loudness + QC, chapter list, distribution copy | master.json, *_Distribution_Copy.txt |
| thumb_stills | 4K face-reference stills (+ quick text drafts) | THUMBNAIL/FROM PROJECT/ |

Time axis everywhere: MixPre time. Video time = mix + offset from `sync.json` (`recommended`).

Setup (macOS): `brew install ffmpeg python@3.12 && python3.12 -m venv venv && venv/bin/pip install -r requirements.txt -c constraints.txt`.
Auphonic key: `$AUPHONIC_API_KEY` or Keychain (`security add-generic-password -U -s podpipe-auphonic -a podpipe -w`).
Resolve: DaVinci Resolve **Studio**, Preferences → System → General → External scripting using: Local, then restart Resolve.
Tests: `python tests/test_hardening.py`, `python tests/test_sync_synth.py`, `python tests/test_postproc.py`, `python tests/test_show_config.py`.
Fonts: SIL Open Font License 1.1 (see `podpipe/capkit/fonts/OFL_*.txt`).
