# Podcast Bot Kit

A Grok Bot kit that turns raw studio recordings into a review-ready YouTube/Spotify episode: synced multicam
edit in DaVinci Resolve, Auphonic-mastered audio, a cold-open intro with logo and music, six thumbnail directions
and a verified master (4K or HD, any frame rate). The bot never posts anything; you approve every step.
Onboarding ends only when your first episode is finished, exported and approved.

## What you need
- A Mac (Apple silicon or Intel) with Grok Bot and local computer access allowed
- **DaVinci Resolve Studio** (paid; the free version cannot be scripted)
- An **Auphonic paid plan** or one-time credits (the free plan only allows multitrack productions under 20 minutes)
- The studio setup this kit is built for: **YoloBox** (one file per camera: guest, host, wide; 2 or 1 cameras also
  work, any frame rate 23.976-60) + **MixPre** or any recorder writing one WAV with a channel per microphone
- Episodes on the internal drive, an external SSD or a NAS - all work
- Optional: Artlist or Audiio (music), Higgsfield (4K thumbnail upscale). Without them the bot uses free fallbacks.

Homebrew, FFmpeg, Python and podpipe are installed by the bot during onboarding.

## Install
**Option 1 – Grok Bot template link:** open the template link, click to add the bot, and start a chat. The
Getting Started onboarding begins on its own.

**Option 2 – this repository:** paste the GitHub URL of this repository into a chat with your Grok Bot and say:
"Create a podcast editor bot from this repository." It creates the bot with both skills from `skills/`, then
starts the onboarding.

Onboarding first invites an existing brand guide (Markdown file or public link) and fills in everything it can from
it, then asks only what is still missing, one question at a time (language and spelling, show name, host, brand
colour, logo, where your podcast folder lives, which optional tools you have), and sets everything up:
- `<PodcastRoot>/Default Project Assets/` with `show.yaml`, `SHOW.md`, `BRAND_BRIEF.md` (if provided) and your logo
- `<PodcastRoot>/000 DEFAULT PROJECT.zip` (double-click it for every new episode, rename to `001 GUEST NAME`)
- `~/podpipe` with its own Python environment (tested pins in `constraints.txt`), the Whisper model with a speed
  test, plus Resolve Studio scripting and Auphonic key checks
- then Episode 1, together, from your raw files to the approved master

## Folder layout
```
podcast-bot-kit/
├─ README.md
├─ podpipe/                         scripted post-production stages (Python)
│  ├─ podpipe/                      package (stages, music_fallback.py, capkit/ captions + OFL fonts)
│  ├─ examples/                     Default Project Assets/{show.yaml,SHOW.md}, 001_episode.yaml (fictional)
│  ├─ tests/                        synthetic tests (no media needed): python tests/test_hardening.py
│  ├─ podpipe.sh, requirements.txt, constraints.txt, pyproject.toml
├─ skills/
│  ├─ podcast-studio-onboarding/SKILL.md        Getting Started (first chat)
│  └─ studio-podcast-post-production/SKILL.md   the episode workflow
└─ templates/
   └─ 000 DEFAULT PROJECT.zip       empty episode folder structure
```

Episode folder (from the ZIP): `01_VIDEO/YOLOBOX`, `02_AUDIO/{EXPORT,ENHANCED}`, `04_TIMELINES`, `PROJECT`,
`_OUTPUT`, `PLATE`, `SEQUENZEN`, `MUSIC`, `BTS`, `INTRO`, `THUMBNAIL/{FROM PROJECT,YOUTUBE,SPOTIFY,INSTAGRAM}`,
`REELS/{HIGHLIGHTS,CLIPS}`.

## Music licence note
The free fallback uses Kevin MacLeod's Incompetech catalogue under CC BY 4.0. The credit line is required in every
description; podpipe writes it next to the MP3 and adds it to the distribution copy automatically.
