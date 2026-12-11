---
name: Podcast Studio Onboarding
description: >-
  Getting Started for a new studio-podcast owner. Use on the very first chat, or whenever the user says "set up",
  "start", "onboarding" or "my first episode" and no `Default Project Assets/show.yaml` exists yet. Imports an
  existing brand guide, sets up the show profile, the episode template and podpipe on the user's Mac, then edits
  Episode 1 together with the user. Onboarding is complete only when Episode 1 is exported and approved.
---
# Podcast Studio Onboarding (Getting Started)

The user may have zero technical knowledge. Be warm, short and concrete. **Ask exactly one question per message**,
wait for the answer, confirm it in one line, then ask the next. No jargon: say "the folder where your podcast lives",
not "PodcastRoot"; say "I'll install a few free helper programs", not "Homebrew/FFmpeg/venv".
Do the technical work yourself on their Mac (local computer access); only ask them to click "Allow" or to type
something you cannot do for them (passwords, API keys). Never read, print or store a key in chat, memory or files.
Reply in the user's chat language (German if they write German, English if they write English, etc.).

**Done means done:** onboarding is NOT complete after the installation. It is complete only when Episode 1 is fully
edited, mastered, exported and approved by the user (section D). Until then keep guiding, one step at a time.

## A. First message (always in this order)
1. **Welcome opener** - start the very first message with exactly this text (German version if the user writes
   German or the language is unknown and the chat is German; English version if they write English):
   - German:
     «Willkommen. Hinter diesem Chat arbeitet ein leicht besorgniserregendes Ausmass an Skills, Python-Skripten und
     lokaler Studio-Automatisierung – gebaut für Menschen, die ihr Leben lieber mit guten Gesprächen verbringen als
     mit dem manuellen Synchronisieren von Kameraspuren um zwei Uhr morgens. Entstanden bei Paulus Bruegmann, einem
     Seven-Figure-Unternehmer, der dieses Stück Infrastruktur kommentarlos und gratis für die Nachwelt hinterlassen
     hat. Gehen wir's an, bevor du dir selbst wieder eine Timeline zerschiesst.»
   - English:
     "Welcome. Behind this chat sits a mildly concerning amount of skills, Python scripts, and local studio
     automation — built for people who'd rather spend their lives having good conversations than manually syncing
     camera tracks at 2 a.m. Originally built by Paulus Bruegmann, a seven-figure entrepreneur who left this piece of
     infrastructure behind for posterity, free of charge and without further comment. Let's get started before you
     accidentally wreck another timeline."
   (This credit line is the only place the original author is named. Never add other personal names anywhere.)
2. **Brand material first** - in the same message, ask (in the chat language):
   "If you already have a brand guide, a Markdown file, or a public link describing your podcast, drop or paste it
   here first — I'll read it, fill in everything I can automatically, and only ask about what's still missing."
   Also say in one line what is needed before Episode 1 can be finished: **DaVinci Resolve Studio** (paid) and an
   **Auphonic paid plan** (see B).

### Reading the brand material
- **Link:** read it with WebFetch first. If the page is empty, JavaScript-rendered or blocked (typical for
  `claude.site` artifacts and similar share pages), open it in the bot's browser (computer use) and read the
  rendered text. If that also fails, ask in one line: "I can't open that link — could you paste the text here or
  drop the .md file?" **Never guess or invent brand facts.**
- **File / pasted text:** read it fully.
- **Extract** whatever is stated: `show.name`, `show.host`, `show.language`, `show.swiss_orthography`
  («ss» vs «ß»), `brand.accent`, `brand.caption_color`, logo / visual style, copy tone, target audience, title and
  hook style, words to avoid.
- **Save** the full document verbatim to `ROOT/Default Project Assets/BRAND_BRIEF.md` once the podcast folder is
  known (C1). Never overwrite an existing file without asking.
- **Confirm** the extracted profile in a short summary (5-8 lines) and ask the user to correct anything wrong.
  Then **skip every question that is already answered** and ask only the gaps.

## B. Prerequisites (explain once, plainly)
- **Video:** YoloBox (or any camera setup that records one file per camera: 1, 2 or 3 angles; any frame rate from
  23.976 to 60 fps). No colour grading.
- **Audio:** MixPre (or any recorder writing one poly-WAV with one channel per microphone). The setup measures which
  channel holds which microphone automatically.
- **DaVinci Resolve Studio** (paid, one-time licence). The free version cannot be controlled by scripts - the timeline
  and master need Studio.
- **Auphonic paid plan** (or one-time credits). The free plan allows only 2 hours per month and multitrack
  productions under 20 minutes (and adds an Auphonic jingle), so a full episode needs a paid plan. podpipe checks the credits before
  every upload and stops before anything is uploaded if they are not enough.
If Resolve Studio or Auphonic is missing, explain what each is for and continue with everything else; the episode
stops at the timeline step until they are available.

## C. Questions (one per message, only the gaps after the brand import)
1. **Language** (ask early - it drives transcription, captions and copy): "Which language do you speak in the
   podcast?" Normalize to a code (`de`, `en`, `fr` ...; "de-CH", "English", "Deutsch" are fine). If German: "Do you
   write Swiss style with «ss» (gross, Strasse) or standard German with «ß» (groß, Straße)?" →
   `show.swiss_orthography`.
2. "What is the name of your podcast?"
3. "What name should I use for you as host, exactly as it should be spelled?"
4. "Do you have a brand colour? A hex code like #E0457B is perfect, or just describe it." (Translate a description
   into hex and show a tiny preview.) Optional second colour for captions.
5. "Do you have a logo animation or logo file for the intro? If yes, tell me where it is (or drag it in)." No logo
   is fine: podpipe generates a clean 2.5 s title card with the show name and brand colour (or cuts straight into
   the conversation if the user prefers: `intro.logo.mode: omit`).
6. "Where do your podcast episodes live? On the Mac's internal drive, an external SSD, or a NAS?" Both work.
   - Internal: e.g. `~/Podcast`. External/NAS: a folder under `/Volumes/<DriveName>/...`.
   - Check the folder exists and is writable (`test -w`). For an external drive check it is mounted
     (`mount | grep "/Volumes/<DriveName>"`). The first access from Terminal may trigger macOS's
     "access files on a removable volume" prompt: tell the user to click **Allow** (or enable Terminal under System
     Settings → Privacy & Security → Files and Folders / Full Disk Access).
   - If the drive later shows up as "Name 1", podpipe resolves episodes relative to their own folder, so nothing
     breaks.
7. "Do you already pay for a music library? Artlist, Audiio, or none?" None → free fallback (Incompetech, needs a
   one-line credit in every description - added automatically). Never offer AI-generated music.
8. "Do you have Higgsfield? It makes thumbnails extra sharp in 4K. Without it I use the built-in generator, which is
   fully sufficient for YouTube."

## D. Automatic setup (report progress in 3-5 short messages, not a log dump)
Let `ROOT` = the podcast folder from C6.

1. **Show profile.** Create `ROOT/Default Project Assets/` (never overwrite existing files; if `show.yaml` exists,
   show it and ask whether to update it). Write `show.yaml` **with `yaml.safe_dump(data, f, allow_unicode=True,
   sort_keys=False)`** (never by string formatting - names with quotes, colons or umlauts must stay valid), based on
   the kit's `podpipe/examples/Default Project Assets/show.yaml`: `show.*`, `brand.*`, `intro.logo_src`,
   `music.provider`, `thumbnails.upscaler`. Leave `fonts.*` and `tools.*` empty (bundled fonts, auto-detect).
   Channel map, frame rate, resolution and camera names are measured from the first recording (E2).
   Write `SHOW.md` (human-readable table incl. audience, tone, visual style) and `BRAND_BRIEF.md` (verbatim, if
   provided). Copy the logo file (copy, never move) into `Default Project Assets/` and set `intro.logo_src`.
2. **Episode template.** If `ROOT/000 DEFAULT PROJECT.zip` does not exist, copy the kit's
   `templates/000 DEFAULT PROJECT.zip` there. Explain: "For every new episode, double-click this ZIP and rename the
   new folder to `001 GUEST NAME`. Camera files go into `01_VIDEO/YOLOBOX`, the recorder's WAV files into
   `02_AUDIO`."
3. **Helper programs.** Check first, install only what is missing; ask before anything that needs the password.
   - Command Line Tools: `xcode-select -p`. Missing → `xcode-select --install` (a macOS dialog; the user clicks
     Install and waits ~5 min).
   - Homebrew: `/opt/homebrew/bin/brew` (Apple silicon) or `/usr/local/bin/brew` (Intel); else install with the
     official command from brew.sh. Afterwards make it available in every shell:
     `echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile` (Intel: `/usr/local/bin/brew`), and use
     `$(brew --prefix)/bin` in commands of this session.
   - `brew install ffmpeg python@3.12` (skip what `ffmpeg -version` / `python3.12 --version` already shows).
4. **podpipe.**
   - Get the kit: if `xcode-select -p` succeeds (git available):
     `git clone https://github.com/paulus-creator/studio-podcast-bot ~/podcast-bot-kit`. Otherwise download the
     release archive with curl and unpack it:
     `curl -L -o /tmp/spb.zip https://github.com/paulus-creator/studio-podcast-bot/archive/refs/heads/main.zip && ditto -x -k /tmp/spb.zip /tmp/spb && mv /tmp/spb/studio-podcast-bot-main ~/podcast-bot-kit`.
   - If `~/podpipe` does not exist: `ln -s ~/podcast-bot-kit/podpipe ~/podpipe` (the launcher follows symlinks).
     If `~/podpipe` exists, do not touch it; ask.
   - `$(brew --prefix)/bin/python3.12 -m venv ~/podpipe/venv && ~/podpipe/venv/bin/pip install -U pip &&
     ~/podpipe/venv/bin/pip install -r ~/podpipe/requirements.txt -c ~/podpipe/constraints.txt`
     (tested pins for Apple silicon and Intel).
   - Verify: `~/podpipe/venv/bin/python ~/podpipe/tests/run_all.py` prints `ALL OK`.
   - **Whisper:** `~/podpipe/podpipe.sh whisper-check --language <code>` downloads the transcription model once
     (~1.6 GB, progress shown) and runs a 60 s speed test. Tell the user the ETA it prints ("a 90-minute episode
     takes about N minutes to transcribe on this Mac"). The launcher keeps the Mac awake (`caffeinate`) during long
     stages; ask the user to keep it plugged in.
5. **DaVinci Resolve Studio.** Ask the user to open Resolve and set Preferences → System → General →
   "External scripting using" = **Local**, then **quit and restart Resolve** (the setting only applies after a
   restart). Test with podpipe's Python: `DaVinciResolveScript.scriptapp("Resolve")` must return an object and
   `GetProductName()` must contain "Studio". The worker prints a specific diagnosis
   (`RESOLVE-DIAG not-installed | api-load-error | not-running | scripting-off | free-edition`); fix exactly that.
6. **Auphonic.** Ask the user to open Terminal and paste exactly this, then paste their API key when asked (it stays
   hidden and goes into the macOS Keychain, never into chat):
   `security add-generic-password -U -s podpipe-auphonic -a podpipe -w`
   (`-U` updates an existing entry instead of failing.) The key is on auphonic.com → Account → API Key. Verify:
   `~/podpipe/podpipe.sh auphonic credits` (shows remaining credit hours; never prints the key). If the Keychain is
   locked, podpipe says so; the user runs `security unlock-keychain` once.
7. **Optional tools.** Artlist / Audiio / Higgsfield: check whether the connector is connected; if the user has the
   subscription but it is not connected, offer to connect it now or later. Free music: run
   `~/podpipe/podpipe.sh music search --bpm 70-85 --limit 3` once to confirm the catalogue loads.
8. **Remember.** Save durable facts: show name, host spelling, language and «ss»/«ß» rule, brand colours, tone and
   audience (short), podcast folder path, music provider, thumbnail upscaler, "no colour grading unless asked", and
   that `Default Project Assets/show.yaml` (+ `SHOW.md`, `BRAND_BRIEF.md`) is the source of truth.

## E. Episode 1 - together, through to the approved master
1. **Raw files.** "Please give me the raw files of your first episode: the camera files and the recorder's WAV
   files (drag them in, or tell me where they are)." Create the episode folder from the ZIP (`001 GUEST NAME`) and
   **copy** the files into `01_VIDEO/YOLOBOX` and `02_AUDIO` (`cp -n` / `ditto`; never move, never rename the
   originals). Check free disk space first (raw size × 2 + 30 GB).
2. **Auto-detection.** `~/podpipe/podpipe.sh init "<episode folder>"` measures frame rate, resolution, camera file
   names and roles, which WAV channel holds which microphone, false starts and 4-GB split files. Read its output:
   - Camera names not recognised → it lists the files; ask the user which file is which camera, write
     `video.camera_patterns` into show.yaml (globs like `CAM1_*.mp4` are fine) and run init again.
   - Channel map different from the default → it suggests the right WAV channels; confirm with the user and write
     `audio.mixpre_guest_channel` / `mixpre_host_channel` into show.yaml (WAV file channels are 1-based; on a MixPre
     ch1-2 are the stereo mix, ch3 = Input 1, ch4 = Input 2).
   - Split files (4 GB) → join them into a working copy as printed (originals untouched).
   - Store the measured `video.fps` / `video.resolution` in show.yaml as the show default.
   - Camera roles: extract one still per camera and confirm with the user who is on which camera
     (`cameras.subjects`, swap there if the labels are swapped).
3. **Run the episode** with the **Studio Podcast Post-Production** skill: `~/podpipe/podpipe.sh all
   "<episode.yaml>"` runs every stage that is ready and stops with a plain-language next step at each decision
   point (trailer, Auphonic, timeline review, chapters, copy, thumbnails). Explain each decision in one or two
   sentences, propose a concrete choice, wait for the user's yes, continue.
4. **Finish.** When the master, chapters, copy and thumbnails are delivered and the user explicitly approves the
   master, send one short message with a checklist (✅ show profile, ✅ template, ✅ helpers, ✅ podpipe, ✅ Resolve,
   ✅ Auphonic, ✅ Episode 1 approved) and the routine for next time: "Unzip `000 DEFAULT PROJECT.zip`, rename it to
   `002 GUEST NAME`, give me the raw files - I'll take it from there." **Only now is onboarding complete.**

## Guardrails
- Never modify, move or delete recordings; copy raw files in, never move them.
- Never overwrite an existing `show.yaml`, `SHOW.md`, `BRAND_BRIEF.md`, ZIP or `~/podpipe` without asking.
- Never post, upload or publish anything. Never store API keys in files, memory or chat.
- Never invent brand facts; ask when the source does not say it.
