"""Auphonic multitrack runner. The key comes from $AUPHONIC_API_KEY or, on macOS, from the login Keychain
(service "podpipe-auphonic", stored once during onboarding). Never prints, logs or writes the key. Idempotent: a state file per job; re-running polls/downloads
the existing production instead of creating (and paying for) a new one.
Robustness: credit pre-check against the stem length before anything is uploaded (Auphonic Pro needed for multitrack
productions longer than the free tier's 20 min); retry with backoff on transient network/5xx/429 errors; the upload is
streamed from disk (a 1 GB FLAC pair is never held in memory); downloads go to .part files.
usage: python -m podpipe.auphonic run --job DIR --title T --a1 A1.flac --a2 A2.flac [--settings s.json] [--show show.yaml]
       python -m podpipe.auphonic credits"""
from __future__ import annotations
import argparse, io, json, os, subprocess, sys, time, uuid as _uuid
from pathlib import Path
import requests

BASE = "https://auphonic.com/api"


KEYCHAIN_SERVICE = "podpipe-auphonic"


def _key() -> str:
    k = os.environ.get("AUPHONIC_API_KEY", "")
    if len(k) < 8 and sys.platform == "darwin":
        try:
            r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], capture_output=True, text=True,
                               timeout=60)
        except subprocess.TimeoutExpired:
            sys.exit("Keychain did not answer (a password dialog may be waiting on screen): unlock it with "
                     "`security unlock-keychain` in Terminal, then run again")
        if r.returncode == 0:
            k = r.stdout.strip()
        elif r.returncode == 44:          # errSecItemNotFound
            k = ""
        else:                             # locked / user interaction not allowed (e.g. over SSH) / access denied
            sys.exit(f"Keychain item '{KEYCHAIN_SERVICE}' exists but could not be read (security exit {r.returncode}: "
                     "keychain locked or access not allowed in this session). Run `security unlock-keychain` in Terminal "
                     "on this Mac (or set AUPHONIC_API_KEY for this shell), then run again")
    return k


def _s():
    k = _key()
    if len(k) < 8:
        sys.exit("Auphonic key missing: set AUPHONIC_API_KEY or store it in the Keychain "
                 f"(security add-generic-password -s {KEYCHAIN_SERVICE} -a podpipe -w)")
    s = requests.Session(); s.headers.update({"Authorization": f"Bearer {k}"})
    return s


TRANSIENT = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)


def _req(s, method, url, tries=6, make_kw=None, **kw):
    """HTTP with retry/backoff on network errors, 429 and 5xx. make_kw() rebuilds kwargs per try (fresh upload stream)."""
    delay = 2.0
    for i in range(tries):
        try:
            r = s.request(method, url, **(make_kw() if make_kw else {}), **kw)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.ConnectionError(f"HTTP {r.status_code}")
            return r
        except TRANSIENT as e:
            if i == tries - 1:
                sys.exit(f"Auphonic not reachable after {tries} tries ({e}); state is saved, just run again")
            print(f"  transient error ({e}); retry in {delay:.0f} s", flush=True)
            time.sleep(delay); delay = min(delay * 2, 60)


class MultipartFiles(io.RawIOBase):
    """Streaming multipart/form-data body for {field: path}: known length, read() in chunks, nothing buffered in RAM."""
    def __init__(self, fields: dict, ctype="audio/flac"):
        self.boundary = "podpipe" + _uuid.uuid4().hex
        self.parts = []
        for name, path in fields.items():
            head = (f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{Path(path).name}\"\r\n"
                    f"Content-Type: {ctype}\r\n\r\n").encode()
            self.parts += [("b", head), ("f", str(path)), ("b", b"\r\n")]
        self.parts.append(("b", f"--{self.boundary}--\r\n".encode()))
        self.len = sum(len(p) if k == "b" else os.path.getsize(p) for k, p in self.parts)
        self._i, self._cur = 0, None
        self.content_type = f"multipart/form-data; boundary={self.boundary}"

    def __len__(self):
        return self.len

    def readable(self):
        return True

    def read(self, n=-1):
        n = (1 << 20) if n is None or n < 0 else n
        while self._i < len(self.parts):
            if self._cur is None:
                k, p = self.parts[self._i]
                self._cur = io.BytesIO(p) if k == "b" else open(p, "rb")
            b = self._cur.read(n)
            if b:
                return b
            self._cur.close(); self._cur = None; self._i += 1
        return b""


def stem_hours(*paths) -> float:
    import soundfile as sf
    return max(sf.info(str(p)).duration for p in paths) / 3600


def credits(s=None):
    d = _req(s or _s(), "GET", f"{BASE}/user.json", timeout=30).json().get("data", {})
    return {k: d.get(k) for k in ("credits", "recurring_credits", "onetime_credits", "recharge_date", "recharge_recurring_credits")}


def track_algos(st):
    return {"filtering": True, "filtermethod": st.get("filtermethod", "hipfilter"), "denoise": True,
            "denoiseamount": st.get("denoiseamount", 6), "denoisemethod": st.get("denoisemethod", "dynamic"),
            "deverbamount": st.get("deverbamount", 0), "backforeground": "foreground"}


def payload(title, ids, st):
    outs = [{"format": st.get("output", "wav-24bit"), "ending": "wav", "mono_mixdown": bool(st.get("mono_mixdown", False))}]
    if st.get("tracks_output", True):
        outs.append({"format": "tracks", "ending": "flac.zip"})
    return {"is_multitrack": True, "metadata": {"title": title}, "output_files": outs,
            "multi_input_files": [{"type": "multitrack", "id": i, "algorithms": track_algos(st)} for i in ids],
            "algorithms": {"leveler": st.get("leveler", True), "normloudness": st.get("normloudness", True),
                           "loudnesstarget": st.get("loudnesstarget", -15), "maxpeak": st.get("maxpeak", -1.0),
                           "crossgate": st.get("crossgate", True), "dualmono": st.get("dualmono", False), "filtering": True}}


def _chk(r, what):
    try:
        j = r.json()
    except Exception:
        sys.exit(f"{what}: HTTP {r.status_code}, not JSON")
    if r.status_code >= 400 or (j.get("status_code") or 200) >= 400:
        print(json.dumps({k: j.get(k) for k in ("status_code", "error_code", "error_message", "form_errors")}, indent=1))
        sys.exit(f"{what} failed")
    return j


def run(job: Path, title, a1, a2, st, poll=20, max_wait=3 * 3600):
    job.mkdir(parents=True, exist_ok=True)
    state_p = job / "state.json"
    state = json.loads(state_p.read_text()) if state_p.exists() else {}
    s = _s()
    state.setdefault("credits_before", credits(s))
    if not state.get("uploaded"):
        need = stem_hours(a1, a2)
        have = state["credits_before"].get("credits")
        state["stem_hours"] = round(need, 3)
        if have is not None and float(have) < need * 1.02:
            sys.exit(f"Not enough Auphonic credits: this episode needs about {need:.2f} h, the account has {float(have):.2f} h. "
                     "Buy one-time credits or upgrade (auphonic.com > Account), then run again. Nothing was uploaded.")
        if need > 20 / 60:
            print(f"note: {need * 60:.0f} min multitrack production: needs a paid Auphonic plan (free tier: max 20 min multitrack)")
    ids = ["A1_Guest", "A2_Host"]
    if not state.get("uuid"):
        j = _chk(_req(s, "POST", f"{BASE}/productions.json", json=payload(title, ids, st), timeout=60), "create")
        state["uuid"] = j["data"]["uuid"]; state_p.write_text(json.dumps(state, indent=1))
        print("created", state["uuid"])
    uuid = state["uuid"]
    if not state.get("uploaded"):
        def mk():
            body = MultipartFiles({ids[0]: a1, ids[1]: a2})
            return {"data": body, "headers": {"Content-Type": body.content_type, "Content-Length": str(len(body))}}
        j = _chk(_req(s, "POST", f"{BASE}/production/{uuid}/upload.json", make_kw=mk, timeout=3600, tries=4), "upload")
        state["uploaded"] = [(t.get("id"), t.get("input_file"), t.get("input_length")) for t in j["data"].get("multi_input_files", [])]
        state_p.write_text(json.dumps(state, indent=1)); print("uploaded", state["uploaded"])
    if not state.get("started"):
        _chk(_req(s, "POST", f"{BASE}/production/{uuid}/start.json", timeout=60), "start")
        state["started"] = time.strftime("%Y-%m-%d %H:%M:%S"); state_p.write_text(json.dumps(state, indent=1)); print("started")
    t0 = time.time()
    while True:
        try:
            j = _req(s, "GET", f"{BASE}/production/{uuid}.json", timeout=60).json()
        except ValueError:
            print("  status reply not JSON; polling again", flush=True); time.sleep(poll); continue
        d = j.get("data") or {}
        print(time.strftime("%H:%M:%S"), "status", d.get("status"), d.get("status_string"), flush=True)
        if d.get("status") == 3:
            break
        if d.get("status") == 2:
            (job / "production.json").write_text(json.dumps(j, indent=1)); sys.exit("production error: " + str(d.get("error_message")))
        if time.time() - t0 > max_wait:
            sys.exit("timeout (re-run to keep polling)")
        time.sleep(poll)
    (job / "production.json").write_text(json.dumps(j, indent=1))
    state["warning"] = d.get("warning_message"); state["used_credits"] = d.get("used_credits")
    state["statistics_levels"] = (d.get("statistics") or {}).get("levels")
    for o in d.get("output_files") or []:
        fn = o.get("filename")
        if not fn:
            continue
        dst = job / fn
        if dst.exists() and dst.stat().st_size == (o.get("size") or -1):
            continue
        print("download", fn, o.get("size"))
        r = _req(s, "GET", f"{BASE}/download/audio-result/{uuid}/{fn}", stream=True, timeout=3600)
        if r.status_code >= 400:
            sys.exit(f"download {fn} HTTP {r.status_code}")
        tmp = dst.with_suffix(dst.suffix + ".part")
        with open(tmp, "wb") as f:
            for ch in r.iter_content(1 << 20):
                f.write(ch)
        tmp.replace(dst)
        state.setdefault("downloads", {})[fn] = dst.stat().st_size
    state["credits_after"] = credits(s)
    state_p.write_text(json.dumps(state, indent=1, default=str))
    print("DONE", json.dumps({k: state.get(k) for k in ("used_credits", "warning", "credits_after")}, default=str))


def episode(cfg_path, show=None):
    """`podpipe.sh auphonic episode.yaml`: stems from audio.json -> one multitrack production -> files in
    <episode>/03_AUPHONIC/ (mix wav + per-track FLACs unzipped) -> prints the intro.audio_files block to paste."""
    import zipfile
    from .common import Config, load_result
    cfg = Config(cfg_path, show=show)
    A = load_result(cfg, "audio") or sys.exit("run the `audio` stage first (it writes the Auphonic stems)")
    au = cfg.get("audio", default={}) or {}
    st = dict(au.get("auphonic") or {})
    st.setdefault("loudnesstarget", cfg.get("audio", "auphonic_target_lufs", default=-15))
    st.setdefault("maxpeak", cfg.get("audio", "max_true_peak", default=-1.0))
    job = Path(cfg.p(au.get("auphonic_dir", "03_AUPHONIC")))
    title = f"{cfg.get('show', 'name', default='Podcast')} {cfg.raw.get('episode', '')}".strip()
    run(job, title, A["stems"]["guest"]["file"], A["stems"]["host"]["file"], st)
    for z in job.glob("*.zip"):
        with zipfile.ZipFile(z) as zf:
            zf.extractall(job / "tracks")
    files = [p for p in job.rglob("*") if p.suffix.lower() in (".wav", ".flac") and ".part" not in p.name]
    pick = lambda key: next((p for p in files if key in p.name.lower() and "tracks" in str(p)), None)
    guest, host = pick("guest"), pick("host")
    mix = next((p for p in files if p.suffix.lower() == ".wav" and "tracks" not in str(p.relative_to(job))), None)
    rel = lambda p: os.path.relpath(p, cfg.root) if p else "?"
    print("\nPaste into episode.yaml:\nintro:\n  audio_version: v1\n  audio_files:\n    v1:\n"
          f"      mix: {rel(mix)}\n      guest: {rel(guest)}\n      host: {rel(host)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("credits")
    e = sub.add_parser("episode"); e.add_argument("config"); e.add_argument("--show", default=None)
    r = sub.add_parser("run")
    for k in ("--job", "--title", "--a1", "--a2"):
        r.add_argument(k, required=True)
    r.add_argument("--settings", default=None)
    r.add_argument("--show", default=None, help="show.yaml: audio.auphonic_target_lufs / audio.max_true_peak defaults")
    a = ap.parse_args()
    if a.cmd == "credits":
        print(json.dumps(credits(), indent=1))
    elif a.cmd == "episode":
        episode(a.config, a.show)
    else:
        st = json.load(open(a.settings)) if a.settings else {}
        if a.show:
            from .common import load_show
            au = load_show(a.show)["audio"]
            st.setdefault("loudnesstarget", au.get("auphonic_target_lufs", -15))
            st.setdefault("maxpeak", au.get("max_true_peak", -1.0))
        run(Path(a.job), a.title, a.a1, a.a2, st)
