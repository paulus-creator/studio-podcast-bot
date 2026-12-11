---
name: Studio Podcast Post-Production
description: >-
  Use when editing, mastering, scoring, and exporting a multi-cam studio video podcast episode (YoloBox or any
  one-file-per-camera setup + MixPre or any poly-WAV recorder) from raw footage to a verified YouTube/Spotify master
  with podpipe, DaVinci Resolve Studio and Auphonic (with free fallbacks for music and thumbnails).
---
# Studio Podcast Post-Production

End-to-end recipe for a studio video podcast: intake, sync, transcript, editorial cold open, multitrack audio,
intro music, thumbnails and a verified master. The scripted parts run through **podpipe** (`~/podpipe/podpipe.sh`)
on the user's Mac. **At the start of every episode read** `<PodcastRoot>/Default Project Assets/show.yaml`,
`SHOW.md` and - if it exists - `BRAND_BRIEF.md`; titles, hooks, thumbnails and copy must follow the brand's tone,
audience and visual style. If show.yaml is missing, run the **Podcast Studio Onboarding** skill first.
Reply in the user's chat language; on-screen text and copy follow `show.language`.

## 1. Studio setup & tools

| Stage | Standard | Fallback |
|---|---|---|
| Video | **YoloBox** ISO files (guest / host / wide) + program audio; also 2 cameras or 1; any fps 23.976-60 | names via `video.camera_patterns` |
| Audio recording | **MixPre** poly-WAV; WAV file channels 1-based (ch1-2 = L/R mix, ch3 = Input 1, ch4 = Input 2); any channel count | init measures and suggests the map |
| Edit | **DaVinci Resolve Studio** via scripting API (`build_timeline` / `master`) | - (Studio required) |
| Transcript | local faster-whisper large-v3-turbo (word timestamps, show + episode glossary), DE/EN/... | - |
| Audio mastering | **Auphonic** multitrack (`podpipe.sh auphonic episode.yaml`) | - (paid plan / credits required) |
| Intro music | **Artlist / Audiio** short versions, instrumental | **Incompetech** (`podpipe.sh music`, CC BY 4.0) → Mixkit / YouTube Audio Library |
| Thumbnails | built-in image generator (6 directions) + scripted typography | optional **Higgsfield** 4K upscale |
| QC | `ffprobe`, `ebur128`, podpipe summaries | - |

**No colour grading** by default. **No AI-generated music** (sounds synthetic, voice artefacts).

## 2. Non-negotiable guardrails
1. Raw footage and recordings are strictly read-only: never modify, move, rename or delete them (split files are
   joined into working copies only).
2. Never overwrite existing timelines or masters: bump `timeline.version`; keep `A1`/`A2` as backup.
3. Never auto-post or publish. Deliver files locally; publishing needs the user's explicit sign-off.
4. Verify before claiming done (`ffprobe`, loudness/true peak, still checks on every render).
5. Spelling follows `show.swiss_orthography` (true: «ss», never «ß») in transcripts, captions, thumbnails and copy.

## 3. How podpipe runs
- `podpipe.sh init "<episode folder>"` → `PROJECT/_pipeline/episode.yaml` (root is relative, so a renamed drive or a
  moved folder keeps working). It measures fps, resolution, camera roles, channel map, false starts (< 20 s →
  `unused_takes`) and 4-GB split files, and writes skeleton blocks for every later stage.
- `podpipe.sh all "<episode.yaml>"` runs every stage that is ready, skips what is switched off and **stops at the next
  decision point with a plain-language next step**. Re-running never redoes finished stages.
- `podpipe.sh status "<episode.yaml>"` shows done / next / waiting. Single stages: `podpipe.sh <stage> episode.yaml
  [--force]`.
- Preflights: missing drive → "plug in the drive" (no traceback); free disk space is checked before the stems and
  before the master; the launcher keeps the Mac awake (`caffeinate`).
- Every stage writes `<stage>_summary.md` with FLAGS. Read them and resolve every FLAG before moving on.

## 4. Workflow

### Step 1 - Intake
- Episode folder = unzipped `000 DEFAULT PROJECT.zip`, renamed `NNN GUEST NAME`; copy (never move) camera files into
  `01_VIDEO/YOLOBOX/`, WAVs into `02_AUDIO/`.
- `podpipe.sh init` - then confirm with the user: guest spelling (`people.guest.name`, `glossary.names`), camera
  roles (one still per camera; swap in `cameras.subjects`), channel map, split-file flags (join as printed).
- Unrecognised camera names: init lists the files; set `video.camera_patterns` in show.yaml (regex with `(?P<ts>...)`
  or a glob like `CAM1_*.mp4`) and run init again.
- `podpipe.sh all` → ingest, sync, transcribe, analyse, offsets, audio stems, camplan, trailer candidates.

### Step 2 - Cold open (DECISION 1)
- Read `trailer_candidates.md` (ranked guest bites, edge checks) and, if there is a host-intro take, the host pieces.
  No host-intro take is fine: the trailer is built from guest bites only.
- Propose a cold open: 6-10 bites, open loop at the end, no spoilers; keep the host intro uncut and in order (split
  only at sentence boundaries). Write `trailer.picks` (id, t, who, start/end words), `trailer.variants {A: [...]}`,
  `intro.variant: A`. Simple cut without trailer: `timeline.intro: false`.
- Hook pacing: pauses ≥ 0.3 s inside hooks are trimmed; filler lead-ins (DE "Und/Also", EN "So/And/Well") are cut.

### Step 3 - Multitrack audio (Auphonic)
- `podpipe.sh auphonic "<episode.yaml>"`: checks the credits against the stem length **before** uploading (stops
  with a clear message if they are short), streams the upload, retries transient errors, resumes an existing
  production instead of paying twice, downloads into `03_AUPHONIC/`, and prints the `intro.audio_files.v1` block to
  paste. Settings: multitrack, crossgate, leveler, `loudnesstarget` = `audio.auphonic_target_lufs` (−15),
  `maxpeak` = `audio.max_true_peak` (−1.0), hipfilter, dynamic denoise 6, deverb 0.
- Key from `$AUPHONIC_API_KEY` or the Keychain; a locked Keychain gives a one-line fix (`security unlock-keychain`).
- Harsh sibilance on one bite: add a `deess:` block, `podpipe.sh deess`.

### Step 4 - Intro music, logo, lower third, captions
- Music by `music.provider`: Artlist/Audiio (~60 s short versions, 70-85 BPM, natural ending, 4-5 picks to audition)
  → Incompetech: `podpipe.sh music search --bpm 70-85 --mood calming,relaxed,uplifting`, user picks, then
  `podpipe.sh music download "<Title>" --episode "<episode folder>"` (prints BPM and the episode.yaml line). Set
  `intro.music.file`; `bpm` may stay empty (estimated). Only the selected track's credit goes into the copy.
- `podpipe.sh intro` (via `all`): frame-exact pieces, crossfaded trailer audio, music plateau end on the logo cut (a
  short track simply enters later), logo = `intro.logo_src` with its real length; no logo → generated 2.5 s title
  card (show name, brand colour); `intro.logo.mode: omit` → body directly after the trailer (no gap). Lower third on
  the guest's first body shot.
- `captions` renders the KINETIK trailer captions (`brand.caption_color`), EN or DE word rules by `show.language`.

### Step 5 - Timeline (DECISION 2)
- `build_timeline` creates a new versioned timeline in Resolve Studio at the episode's fps and resolution, reads it
  back, verifies items/frames/gaps and renders 30 s QC previews. Resolve problems come back as one diagnosis:
  `RESOLVE-DIAG not-installed | api-load-error | not-running | scripting-off | free-edition` - fix exactly that.
- The user reviews the timeline / previews and does any punch-ins, then `timeline.approved: true`.

### Step 6 - Master & QC
- `master`: H.264 **High**, 26 Mbps default (25-28 keeps ~75 min under Spotify's 20 GB), episode resolution + fps
  (29.97/23.976 exact), PCM from Resolve → loudness outside Resolve to `audio.target_lufs` (−12.2 LUFS-I), true peak
  ≤ `audio.max_true_peak`, AAC 320 kbps, video stream copied bit-exact. A rejected Resolve render format/setting
  aborts (never a silent default render). Output `_OUTPUT/YYYY-MM-DD HH.MMh MASTER/`.
- QC: exact resolution/fps, frame count = timeline, A/V lag ≤ 1 ms at 3 points, LUFS/TP, QC stills (caption end,
  logo cut, lower third, body).

### Step 7 - Chapters, copy, thumbnails (DECISIONS 3-5)
- **Chapters:** 5-12 starts from `paragraph_index_conversation.txt` → `chapters.items [{at: P012, title}]`.
- **Copy:** `all` writes `copy_source.md` as a skeleton in `show.language`; fill titles (≤ 100 chars), YouTube and
  Spotify text, links - in the brand's tone (BRAND_BRIEF.md / SHOW.md). `copy` adds chapters, links check and the
  music credit, and flags «ß» when Swiss spelling is on.
- **Thumbnails:** `thumb_stills.topics` (4-8 moments + 2-3-word headline, white/accent words) → sharp stills (face
  model downloads on demand) + drafts. Then six visual directions with the built-in image generator, stills as face
  references, scripted typography in the show fonts and `brand.accent`, 2×3 contact sheet with a top-2
  recommendation. Higgsfield upscale of the winner's text-free base if connected; otherwise 1920×1080 is enough.
  Deliver to `THUMBNAIL/YOUTUBE/` (JPG ≤ 2 MB + PNG).
- The user signs off master, copy and thumbnail. Nothing is published by the bot.

## 5. episode.yaml block reference (full annotated example: `podpipe/examples/001_episode.yaml`)

| Block | Stage | Filled by | Key fields |
|---|---|---|---|
| `episode`, `title`, `root`, `video` | all | init | `root: ../..` (relative), `video.fps`, `video.resolution` |
| `people`, `glossary` | transcribe, intro, copy | init + you | guest name, optional `mixpre_channel`, `names`, `replace` |
| `sessions` | ingest/sync | init | `videos {wide,guest,host}`, `program_audio`, `mixpre`, `only` |
| `cameras.subjects` | camplan, intro, thumbs | init + you | who each camera file shows (swap here) |
| `sync`, `transcribe`, `analyse`, `offsets` | analysis | defaults | windows, model, thresholds |
| `body` | camplan | auto | `in_word_s`/`out_word_s` null = derived from transcript |
| `audio.layout` | audio | default | sessions/ranges on the stems (default: whole conversation) |
| `camplan` | camplan | defaults | shot lengths, wide share, hysteresis |
| `trailer` | trailer, intro | DECISION 1 | `picks`, `variants`, `hook_words` |
| `intro` | intro | you + auphonic | `variant`, `audio_files.v1`, `music.file`/`bpm`, `logo`, `lower_third` |
| `captions` | captions | defaults | `enabled`, `color`, `phrases` |
| `timeline` | build_timeline, master | DECISION 2 | `intro`, `version`, `approved` |
| `master` | master | defaults | `kbps` (26000), `target_lufs` |
| `chapters` | chapters | DECISION 3 | `items [{at, title}]` |
| `copy` | copy | DECISION 4 | `source`, `spotify_target`, `music_credits` |
| `thumb_stills` | thumb_stills | DECISION 5 | `subject`, `topics`, `pick` |
