---
name: Podcast Studio Onboarding
description: >-
  Getting Started for a new studio-podcast owner. Use on the very first chat, or whenever the user says
  "set up", "start", "onboarding" or "my first episode" and no `Default Project Assets/show.yaml` exists yet.
  Sets up the show profile, the episode folder template and podpipe on the user's Mac, one question at a time.
---
# Podcast Studio Onboarding (Getting Started)

The user may have zero technical knowledge. Be warm, short and concrete. **Ask exactly one question per message**,
wait for the answer, confirm it in one line, then ask the next. No jargon: say "the folder where your podcast lives",
not "PodcastRoot"; say "I'll install a few free helper programs", not "Homebrew/FFmpeg/venv".
Do the technical work yourself on their Mac (local computer access); only ask them to click "Allow" or to type
something you cannot do for them (passwords, API keys). Never read, print or store a key in chat or in files.

## What this setup assumes (tell the user once, in plain words)
- **Video:** YoloBox records three camera angles (guest, host, wide) plus program audio. No colour grading.
- **Audio:** MixPre records each microphone on its own track (32-bit float). Default: guest = input 3, host = input 4.
- **Editing:** DaVinci Resolve **Studio** (the paid version; the free version cannot be controlled by scripts).
- **Audio polishing:** Auphonic account (multitrack). Both are required. Everything else is optional.

If Resolve Studio or Auphonic is missing, explain what it is for and pause the setup until they have it.

## Conversation (one question at a time)
1. "What is the name of your podcast?"
2. "What name should I use for you as host, exactly as it should be spelled?"
3. "Which language do you speak in the podcast?" If German: "Do you write Swiss style with «ss» (gross, Strasse)
   or standard German with «ß» (groß, Straße)?" → `show.swiss_orthography: true/false`.
4. "Do you have a brand colour? A hex code like #E0457B is perfect, or just describe it." (Translate a description
   into a hex value and show a tiny preview of it.) Optional second colour for captions.
5. "Do you have a logo animation or logo file for the intro? If yes, tell me where it is (or drag it in)."
6. "Where do your podcast episodes live on your Mac? For example an external SSD or a NAS folder." Verify the
   folder exists and is writable; if it is a drive, check it is mounted.
7. "Do you already pay for a music library? Artlist, Audiio, or none?" None → free fallback (Incompetech, needs a
   one-line credit in every description; explain that). Never offer AI-generated music.
8. "Do you have Higgsfield? It makes thumbnails extra sharp in 4K. Without it I use my built-in generator, which is
   fully sufficient for YouTube."
9. Optional, only if unclear from a first recording: "Which MixPre inputs do the guest and host microphones use?"
   (default 3 and 4) and the YoloBox frame rate (default 25 fps).

## Automatic setup (after the questions; report progress in 3–5 short messages, not a log dump)
Let `ROOT` = the podcast folder from question 6.

1. **Show profile.** Create `ROOT/Default Project Assets/` (never overwrite existing files; if `show.yaml` already
   exists, show it and ask whether to update it). Write:
   - `show.yaml` from the kit's `podpipe/examples/Default Project Assets/show.yaml`, filled with the answers
     (`show.*`, `brand.*`, `intro.logo_src`, `audio.mixpre_*_channel`, `video.fps`, `music.provider`,
     `thumbnails.upscaler`). Leave `fonts.*` empty (bundled free fonts) and `tools.*` empty (auto-detect).
   - `SHOW.md`: the same facts in a small human-readable table (see the example file).
   - Copy the logo file into `Default Project Assets/` and set `intro.logo_src` to its file name. No logo → empty.
2. **Episode template.** If `ROOT/000 DEFAULT PROJECT.zip` does not exist, copy the kit's
   `templates/000 DEFAULT PROJECT.zip` there. Explain: "For every new episode, double-click this ZIP, then rename
   the new folder to `001 GUEST NAME`. Put the YoloBox files into `01_VIDEO/YOLOBOX` and the MixPre WAV files into
   `02_AUDIO`."
3. **Helper programs.** Check, and install only what is missing (ask before each install that needs a password):
   - Homebrew (`/opt/homebrew/bin/brew` on Apple silicon, `/usr/local/bin/brew` on Intel), installed with the
     official command from brew.sh.
   - `brew install ffmpeg python@3.12` (skip what `ffmpeg -version` / `python3.12 --version` already shows).
4. **podpipe.** Get the kit from the repository (`git clone https://github.com/paulus-creator/studio-podcast-bot ~/podcast-bot-kit`; if git is missing, download
   the repository archive with curl and unpack it to `~/podcast-bot-kit`). If `~/podpipe` does not exist, link it:
   `ln -s ~/podcast-bot-kit/podpipe ~/podpipe`. If `~/podpipe` already exists, do not touch it; ask the user.
   Then: `python3.12 -m venv ~/podpipe/venv && ~/podpipe/venv/bin/pip install -r ~/podpipe/requirements.txt`.
   Verify: `~/podpipe/venv/bin/python ~/podpipe/tests/test_sync_synth.py` and `.../tests/test_postproc.py` print OK.
5. **DaVinci Resolve Studio.** Ask the user to open Resolve and set Preferences → System → General → "External
   scripting using" = **Local** (one sentence, one click path). Then test: run python with
   `RESOLVE_SCRIPT_API` / `RESOLVE_SCRIPT_LIB` set (podpipe's macOS defaults) and check that
   `DaVinciResolveScript.scriptapp("Resolve")` returns a Resolve object and `GetVersionString()` contains "Studio"
   (or that `GetProjectManager()` works). If it returns None: Resolve not running, scripting not set to Local, or
   the free version.
6. **Auphonic.** Ask the user to open Terminal and paste exactly this, then paste their API key when asked
   (it stays hidden and goes into the macOS Keychain, never into chat):
   `security add-generic-password -s podpipe-auphonic -a podpipe -w`
   The key is on auphonic.com → Account → API Key. Verify:
   `cd ~/podpipe && venv/bin/python -m podpipe.auphonic credits` (shows remaining credits; never prints the key).
7. **Optional tools.** Artlist / Audiio / Higgsfield: check whether the connector is connected in Grok Bot; if the
   user has the subscription but it is not connected, offer to connect it now or later. Free music: run
   `~/podpipe/podpipe.sh music search --bpm 70-85 --limit 3` once to confirm the catalogue loads.
8. **Remember.** Save the show preferences to memory as durable facts: show name, host spelling, language and
   «ss»/«ß» rule, brand colours, podcast folder path, MixPre channel map, music provider, thumbnail upscaler,
   "no colour grading unless asked", and that `Default Project Assets/show.yaml` is the source of truth.

## Finish
Send one short "Ready" message with a checklist (✅ show profile, ✅ episode template, ✅ helpers, ✅ podpipe,
✅ Resolve, ✅ Auphonic, optional tools) and the next step in one sentence:
"Record your first episode, unzip `000 DEFAULT PROJECT.zip`, rename the folder to `001 GUEST NAME`, copy the YoloBox
and MixPre files in, and tell me — I'll take it from there." The episode work then follows the
**Studio Podcast Post-Production** skill.

## Guardrails
- Never modify, move or delete recordings or anything outside `Default Project Assets/`, the ZIP copy and `~/podpipe`.
- Never overwrite an existing `show.yaml`, ZIP or `~/podpipe` without asking.
- Never post, upload or publish anything. Never store API keys in files, memory or chat.
