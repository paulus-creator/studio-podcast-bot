"""Auphonic multitrack runner. The key comes from $AUPHONIC_API_KEY or, on macOS, from the login Keychain
(service "podpipe-auphonic", stored once during onboarding). Never prints, logs or writes the key. Idempotent: a state file per job; re-running polls/downloads
the existing production instead of creating (and paying for) a new one.
usage: python -m podpipe.auphonic run --job DIR --title T --a1 A1.flac --a2 A2.flac [--settings s.json] [--show show.yaml]
       python -m podpipe.auphonic credits"""
from __future__ import annotations
import argparse, json, os, subprocess, sys, time
from pathlib import Path
import requests

BASE = "https://auphonic.com/api"


KEYCHAIN_SERVICE = "podpipe-auphonic"


def _key() -> str:
    k = os.environ.get("AUPHONIC_API_KEY", "")
    if len(k) < 8 and sys.platform == "darwin":
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], capture_output=True, text=True)
        k = r.stdout.strip() if r.returncode == 0 else ""
    return k


def _s():
    k = _key()
    if len(k) < 8:
        sys.exit("Auphonic key missing: set AUPHONIC_API_KEY or store it in the Keychain "
                 f"(security add-generic-password -s {KEYCHAIN_SERVICE} -a podpipe -w)")
    s = requests.Session(); s.headers.update({"Authorization": f"Bearer {k}"})
    return s


def credits(s=None):
    d = (s or _s()).get(f"{BASE}/user.json", timeout=30).json().get("data", {})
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
    ids = ["A1_Guest", "A2_Host"]
    if not state.get("uuid"):
        j = _chk(s.post(f"{BASE}/productions.json", json=payload(title, ids, st), timeout=60), "create")
        state["uuid"] = j["data"]["uuid"]; state_p.write_text(json.dumps(state, indent=1))
        print("created", state["uuid"])
    uuid = state["uuid"]
    if not state.get("uploaded"):
        with open(a1, "rb") as f1, open(a2, "rb") as f2:
            j = _chk(s.post(f"{BASE}/production/{uuid}/upload.json", files={ids[0]: (Path(a1).name, f1, "audio/flac"),
                                                                             ids[1]: (Path(a2).name, f2, "audio/flac")}, timeout=3600), "upload")
        state["uploaded"] = [(t.get("id"), t.get("input_file"), t.get("input_length")) for t in j["data"].get("multi_input_files", [])]
        state_p.write_text(json.dumps(state, indent=1)); print("uploaded", state["uploaded"])
    if not state.get("started"):
        _chk(s.post(f"{BASE}/production/{uuid}/start.json", timeout=60), "start")
        state["started"] = time.strftime("%Y-%m-%d %H:%M:%S"); state_p.write_text(json.dumps(state, indent=1)); print("started")
    t0 = time.time()
    while True:
        j = s.get(f"{BASE}/production/{uuid}.json", timeout=60).json()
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
        r = s.get(f"{BASE}/download/audio-result/{uuid}/{fn}", stream=True, timeout=3600)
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


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("credits")
    r = sub.add_parser("run")
    for k in ("--job", "--title", "--a1", "--a2"):
        r.add_argument(k, required=True)
    r.add_argument("--settings", default=None)
    r.add_argument("--show", default=None, help="show.yaml: audio.auphonic_target_lufs / audio.max_true_peak defaults")
    a = ap.parse_args()
    if a.cmd == "credits":
        print(json.dumps(credits(), indent=1))
    else:
        st = json.load(open(a.settings)) if a.settings else {}
        if a.show:
            from .common import load_show
            au = load_show(a.show)["audio"]
            st.setdefault("loudnesstarget", au.get("auphonic_target_lufs", -15))
            st.setdefault("maxpeak", au.get("max_true_peak", -1.0))
        run(Path(a.job), a.title, a.a1, a.a2, st)
