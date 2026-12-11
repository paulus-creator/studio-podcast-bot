---
name: Studio Podcast Post-Production
description: >-
  Use when editing, mastering, scoring, and exporting a YoloBox + MixPre multi-cam studio video podcast episode
  from raw footage to a verified YouTube/Spotify 4K master with podpipe, DaVinci Resolve Studio and Auphonic
  (with free fallbacks for music and thumbnails).
---
# Studio Podcast Post-Production

End-to-end recipe for a studio video podcast: intake, sync, transcript, editorial cold open, multitrack audio,
intro music, six-direction AI thumbnails and a verified 4K master. The scripted parts run through **podpipe**
(`~/podpipe/podpipe.sh`) on the user's Mac. Show settings live in `<PodcastRoot>/Default Project Assets/show.yaml`
(written by the **Podcast Studio Onboarding** skill). Read it and `SHOW.md` at the start of every episode; if they
are missing, run onboarding first.

## 1. Studio setup & tools

| Stage | Standard | Fallback |
|---|---|---|
| Video | **YoloBox** (guest / host / wide ISO files + program audio), 25 fps (`video.fps`) | – |
| Audio recording | **MixPre** 32-bit float, guest = `audio.mixpre_guest_channel` (3), host = `audio.mixpre_host_channel` (4) | – |
| Edit | **DaVinci Resolve Studio** via scripting API (`podpipe build_timeline` / `master`) | – (Studio is required) |
| Transcript | local faster-whisper in podpipe (word timestamps, show + episode glossary) | – |
| Audio mastering | **Auphonic** multitrack (`podpipe audio` stems → `python -m podpipe.auphonic run`) | – (required) |
| Intro music | **Artlist / Audiio** short versions, Instrumental only | **Incompetech** (`podpipe.sh music`, CC BY 4.0) → **Mixkit / YouTube Audio Library** (manual download) |
| Thumbnails | built-in image generator (6 directions) + scripted typography | optional **Higgsfield** 4K upscale of the winning pick |
| QC | `ffprobe`, `ffmpeg ebur128`, podpipe summaries | – |

**No colour grading** by default: YoloBox footage stays as recorded. Grade only when the user explicitly asks.
**No AI-generated music:** tested, sounds synthetic and can contain voice artefacts. Use real library tracks.

## 2. Non-negotiable guardrails
1. Raw footage and recordings are strictly read-only: never modify, move, rename or delete them.
2. Never overwrite existing timelines or masters: new versions (`Edit-VA01`, `VA02`, …); keep `A1`/`A2` as backup.
3. Never auto-post or publish. Deliver files locally; publishing needs the user's explicit sign-off.
4. Verify before claiming done (`ffprobe`, loudness/true peak, still checks on every render).
5. Spelling follows `show.swiss_orthography` (true: «ss», never «ß») in transcripts, captions, thumbnails and copy.

## 3. Workflow

### Step 1 – Intake
- Episode folder = unzipped `000 DEFAULT PROJECT.zip`, renamed `NNN GUEST NAME`. YoloBox files in
  `01_VIDEO/YOLOBOX/`, MixPre WAVs in `02_AUDIO/`.
- `podpipe.sh init "<episode folder>"` drafts `PROJECT/_pipeline/episode.yaml` (episode fields only; show values come
  from `show.yaml`). Confirm the guest's exact spelling with the user and add episode terms to `glossary.names`.
- `podpipe.sh ingest`, `sync`, `transcribe`, `analyse`, `offsets` on the episode.yaml; read each `*_summary.md` and
  resolve every FLAG (channel map, fps, drift steps) before editing.

### Step 2 – Editorial beat map & cold open (decision point 1)
- `podpipe.sh camplan` (automatic 3-cam switching) and `trailer` (ranked guest bites + host intro pieces).
- Propose a cold-open script: guest bites intercut with the host's recorded intro.
  - **Host intro integrity:** keep the host intro uncut and in order; split only at sentence boundaries. Only a
    closing sign-off may be dropped to end on an open loop.
  - **No spoilers:** end on an unresolved open loop with a hard 0-frame cut onto the logo.
- The user picks the variant; write it to `trailer.picks` / `intro.variant`.

### Step 3 – Precision intro, logo, lower third
- `podpipe.sh intro` builds pieces with waveform-verified edges, the logo from `intro.logo_src` (Default Project
  Assets) and the lower third in the show fonts. A missing logo is flagged, never a crash.
- Hook pacing: trim pauses ≥ 0.3 s inside hooks to ~0.15–0.25 s; drop filler lead-ins ("Und", "Also", "And").
- Logo: hard cut, speech silent during the logo, 25–35 ms fade on the last word into the logo.
- Check the first 30–60 s after the logo; cut low-energy warm-up so the episode opens on substance.
- Lower third on the first cut to the guest after the logo. `podpipe.sh captions` for the KINETIK trailer captions
  (`brand.caption_color`).

### Step 4 – Multitrack audio (Auphonic)
- `podpipe.sh audio` writes 48 kHz/24-bit mono stems (guest, host). Upload with
  `python -m podpipe.auphonic run --job DIR --title T --a1 guest.flac --a2 host.flac --show "<show.yaml>"`:
  multitrack, crossgate, leveler, `loudnesstarget` = `audio.auphonic_target_lufs` (−15), `maxpeak` =
  `audio.max_true_peak` (−1.0), hipfilter, dynamic denoise (amount 6), deverb 0, no studio voice.
- Mono master duplicated L=R onto stereo `A3 MASTER`; `A1`/`A2` muted as backup (mute only works on the Fairlight page).
- Harsh sibilance on a single intro bite: `podpipe.sh deess` (static shelf, no dynamic pumping).
- The Auphonic key is read from `$AUPHONIC_API_KEY` or the macOS Keychain; never print it.

### Step 5 – Intro music (decision point inside Step 3)
Fallback chain, by `music.provider` in show.yaml and connected tools:
1. **Artlist / Audiio** (paid, connected): ~60 s **Short versions**, Instrumental only, steady drive ~70–85 BPM with a
   natural ending. Build an episode playlist with 4–5 picks so the user can audition. No AI-generated tracks.
2. **Incompetech** (free): `podpipe.sh music search --bpm 70-85 --mood calming,relaxed,uplifting` → pick 3–5
   (prefer "fits" = 45–90 s, else "cuttable"), let the user choose, then
   `podpipe.sh music download "<Title>" --episode "<episode folder>"`. The command saves the MP3 to `MUSIC/` and
   prints the **mandatory CC BY 4.0 credit**, which goes verbatim into the YouTube and Spotify description:
   `"<Title>" Kevin MacLeod (incompetech.com)` / `Licensed under Creative Commons: By Attribution 4.0` /
   `https://creativecommons.org/licenses/by/4.0/`
3. **Mixkit / YouTube Audio Library** (free, no API): give the user 3 concrete track links; they download into
   `MUSIC/`. Note each track's licence terms (credit required or not) in the copy notes.
- Mix: original file on stereo `A4 MUSIC`, flat gain ~7–9 LU under speech, no ducking. The music's natural end lands
  on the logo cut (intro stage handles bar-aligned trims). Test-render 65–90 s: if summed true peak > −0.2 dBTP,
  lower the flat music gain 1–2 dB; never micro-duck the music.

### Step 6 – Stills & six-direction thumbnails (decision point 3)
1. **Reference stills:** `podpipe.sh thumb_stills` exports 8–10 sharp 4K stills (guest close-ups with varied
   expressions, host not looking at notes, wide) into `THUMBNAIL/FROM PROJECT/`.
2. **Six visual ideas from the transcript:** never six texts over the same dark still. Pick 6 moments with strong
   visual storytelling (object, metaphor, contrast, scene) and a 2–6-word hook each (curiosity, number or taboo).
3. **Six looks:** each variant A–F gets its own style and bold palette (e.g. editorial on a bright backdrop,
   split portrait, warm studio two-shot with tape strip, halftone screen print with stamp, film poster,
   neon/mirror portrait). Never all dark. Guest is the main face in at least 4 of 6; one may be a host+guest two-shot.
4. **Generate text-free bases** with the built-in image generator, passing the best stills as references so faces
   stay recognisable: close, bright, sharp, expressive, eye contact, no microphone over the face. Inspect each
   result; regenerate where likeness drifts. Keep it YouTube-safe. Save every text-free base.
5. **Scripted typography & contact sheet** (Python/Pillow, show fonts, `brand.accent`): exact spelling per the show's
   orthography, mobile-readable, bottom-right timestamp corner kept clear. Build a 2×3 contact sheet (light
   background, guest name top-left, episode number top-right, labels A–F with style names), with a top-2
   recommendation and the transcript moment behind each.
6. **Winner:** if Higgsfield is connected (`thumbnails.upscaler: higgsfield`), upscale the winner's **text-free**
   base to 4K, then re-set the typography. Without Higgsfield, the built-in 1280×720 output upscaled (Lanczos +
   light sharpening) to 1920×1080 is fully sufficient for YouTube. Deliver to `THUMBNAIL/YOUTUBE/`:
   1920×1080 JPG (≤ 2 MB), 1920×1080 PNG, and the 4K PNG master when upscaled. Spotify/Instagram crops on request.

### Step 7 – Timeline, master & QC (decision points 2 and 4)
- `podpipe.sh build_timeline` (new versioned timeline, read-back verification, 30 s QC previews, A/V sync check) →
  user reviews the preview (decision point 2) and does any manual punch-ins.
- Pre-export checklist: empty scratch tracks removed, In/Out cleared, `A1`/`A2` muted, `A3`/`A4` active, 0 gaps.
- `podpipe.sh master`: MP4, H.264 High, 3840×2160, `video.fps`, 25–28 Mbps (keeps ~75 min under Spotify's 20 GB),
  AAC 320 kbps 48 kHz stereo, final loudness `audio.target_lufs` (−12.2 LUFS-I), true peak ≤ `audio.max_true_peak`,
  output to `_OUTPUT/YYYY-MM-DD HH.MMh/`.
- QC: size < 20 GB, exact resolution/fps, 0 frame drift, LUFS and true peak (first 90 s + full), 0 black frames
  outside the logo, 0 offline media, logo and lower third present.
- `podpipe.sh chapters` and `copy` (titles ≤ 100 chars, YouTube ≤ 5000 chars, Spotify text, link check, music
  credit included). The user signs off the master and copy (decision point 4). Nothing is published by the bot.
