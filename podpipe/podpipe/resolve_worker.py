"""DaVinci Resolve worker for `build_timeline` (stdlib only; run with ANY python that can import DaVinciResolveScript:
    python resolve_worker.py plan.json result.json
Reads a plan (project, timeline, media, V1 items, audio tracks), builds it through the Resolve scripting API, saves the
project and writes a read-back of the finished timeline for verification. Never deletes projects, timelines or media;
an existing timeline with the same name is only read back (bump the version instead)."""
import json, os, subprocess, sys, time


APP = "/Applications/DaVinci Resolve/DaVinci Resolve.app"


def load_api():
    """Import DaVinciResolveScript with a specific message for each failure mode."""
    api = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
    os.environ.setdefault("RESOLVE_SCRIPT_API", api)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", APP + "/Contents/Libraries/Fusion/fusionscript.so")
    if not os.path.isdir(APP) and not os.path.exists(os.environ["RESOLVE_SCRIPT_LIB"]):
        raise SystemExit("RESOLVE-DIAG not-installed: DaVinci Resolve Studio is not installed in /Applications "
                         "(install it from blackmagicdesign.com, then start it once)")
    mod = os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules")
    if not os.path.exists(os.path.join(mod, "DaVinciResolveScript.py")):
        raise SystemExit(f"RESOLVE-DIAG api-missing: scripting module not found in {mod} (reinstall Resolve Studio)")
    sys.path.insert(0, mod)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:      # wrong python arch/version for fusionscript.so, damaged install, ...
        raise SystemExit(f"RESOLVE-DIAG api-load-error: cannot load the Resolve scripting library ({type(e).__name__}: {e}). "
                         f"Python used: {sys.executable} {sys.version.split()[0]}; set timeline.python to a python3 that "
                         "matches your Mac (e.g. /usr/bin/python3 or $(brew --prefix)/bin/python3)")
    if dvr is None or not hasattr(dvr, "scriptapp"):
        raise SystemExit("RESOLVE-DIAG api-load-error: DaVinciResolveScript loaded without scriptapp (fusionscript.so missing?)")
    return dvr


def _running():
    try:
        return subprocess.run(["pgrep", "-f", "DaVinci Resolve.app/Contents/MacOS/Resolve"], capture_output=True).returncode == 0
    except Exception:
        return None


def connect(dvr, launch=True):
    r = dvr.scriptapp("Resolve")
    if r is None and launch and not _running():
        subprocess.run(["open", "-a", "DaVinci Resolve"], check=False)
        for _ in range(60):
            time.sleep(2)
            r = dvr.scriptapp("Resolve")
            if r:
                time.sleep(5)
                break
    if r is None:
        if _running() is False:
            raise SystemExit("RESOLVE-DIAG not-running: DaVinci Resolve is not running and could not be started; open it "
                             "(and close any project-manager dialog), then run again")
        raise SystemExit("RESOLVE-DIAG scripting-off: Resolve runs but refuses scripting. Either it is the free edition "
                         "(external scripting needs Resolve STUDIO) or Preferences > System > General > 'External "
                         "scripting using' is not 'Local' (set it, then QUIT and restart Resolve)")
    prod = ""
    try:
        prod = r.GetProductName() or ""
    except Exception:
        pass
    if prod and "studio" not in prod.lower():
        raise SystemExit(f"RESOLVE-DIAG free-edition: connected to '{prod}'; podpipe needs DaVinci Resolve Studio")
    return r


def _fr(v):
    try:
        return float(str(v).split()[0])
    except (TypeError, ValueError, IndexError):
        return 0.0


def bin_path(root, path, create=True, mp=None):
    f = root
    for part in [p for p in path.split("/") if p]:
        nxt = next((s for s in f.GetSubFolderList() if s.GetName() == part), None)
        if nxt is None:
            if not create:
                return None
            nxt = mp.AddSubFolder(f, part)
        f = nxt
    return f


def find_clip(folder, path):
    for c in folder.GetClipList() or []:
        if os.path.realpath(c.GetClipProperty("File Path") or "") == os.path.realpath(path):
            return c
    for sf in folder.GetSubFolderList() or []:
        x = find_clip(sf, path)
        if x:
            return x
    return None


def tl_items(tl, kind, idx):
    its = tl.GetItemListInTrack(kind, idx) or []
    return sorted(its, key=lambda i: i.GetStart())


def readback(tl, nv, na):
    out = {"video": {}, "audio": {}}
    for kind, n in (("video", nv), ("audio", na)):
        for ti in range(1, n + 1):
            rows = []
            for it in tl_items(tl, kind, ti):
                mpi = it.GetMediaPoolItem()
                rows.append({"start": it.GetStart(), "end": it.GetEnd(), "dur": it.GetDuration(),
                             "src_in": it.GetLeftOffset(), "src_t": it.GetSourceStartTime(), "api_src_start": it.GetSourceStartFrame(),   # GetSourceStartFrame is unreliable (off by one on ~7% of items); LeftOffset + SourceStartTime agree
                             
                             "file": mpi.GetClipProperty("File Path") if mpi else None, "color": it.GetClipColor(),
                             "enabled": it.GetClipEnabled(),
                             "props": {k: it.GetProperty(k) for k in (("Pan", "Tilt", "ZoomX", "ZoomY") if kind == "video" else ("AudioVolume",))} if ti > 1 or kind == "audio" else {}})
            out[kind][str(ti)] = {"name": tl.GetTrackName(kind, ti), "sub": tl.GetTrackSubType(kind, ti) if kind == "audio" else None,
                                  "enabled": tl.GetIsTrackEnabled(kind, ti), "items": rows}
    return out


def main(plan_path, res_path):
    P = json.load(open(plan_path, encoding="utf8"))
    log = []
    def say(*a):
        s = " ".join(str(x) for x in a); log.append(s); print(s, flush=True)
    dvr = load_api()
    r = connect(dvr, P.get("launch", True))
    pm = r.GetProjectManager()
    say("Resolve", r.GetVersionString(), getattr(r, "GetProductName", lambda: "")())
    exists = P["project"] in (pm.GetProjectListInCurrentFolder() or [])
    if exists:
        proj = pm.LoadProject(P["project"]); created = False
    else:
        proj = pm.CreateProject(P["project"]); created = True
    if proj is None:
        raise SystemExit("cannot open/create project " + P["project"])
    say("project", proj.GetName(), "created" if created else "existing")
    mp = proj.GetMediaPool(); root = mp.GetRootFolder()
    # existing timeline of that name -> read-back only
    tl = None
    for i in range(1, proj.GetTimelineCount() + 1):
        t = proj.GetTimelineByIndex(i)
        if t.GetName() == P["timeline"]:
            tl = t
    built = False
    if tl is None:
        if proj.GetTimelineCount() == 0:
            w, h = P["resolution"]
            for k, v in (("timelineResolutionWidth", str(w)), ("timelineResolutionHeight", str(h)),
                         ("timelineFrameRate", str(P.get("fps_label", P["fps"]))),
                         ("timelinePlaybackFrameRate", str(P.get("fps_label", P["fps"]))),
                         ("videoMonitorFormat", P.get("monitor_format") or "UHD 2160p %s" % P.get("fps_label", P["fps"]))):
                ok = proj.SetSetting(k, v); say("setting", k, v, ok)
        fr = _fr(proj.GetSetting("timelineFrameRate"))
        if abs(fr - float(P["fps"])) > 0.01 or str(proj.GetSetting("timelineResolutionWidth")) != str(P["resolution"][0]):
            raise SystemExit("project settings not as planned (fps %s, width %s); nothing built" % (fr, proj.GetSetting("timelineResolutionWidth")))
        # bins (mirror of the disk layout) + media
        for b in P["bins"]:
            bin_path(root, b, True, mp)
        byfile = {}
        for m in P["media"]:
            if m["path"] in byfile:
                continue
            c = find_clip(root, m["path"])          # already in the project (e.g. imported for an earlier version): reuse
            if c is not None:
                byfile[m["path"]] = c; say("reused", os.path.basename(m["path"])); continue
            folder = bin_path(root, m["bin"], True, mp)
            mp.SetCurrentFolder(folder)
            clips = mp.ImportMedia([m["path"]]) or []
            if not clips:
                raise SystemExit("import failed: " + m["path"])
            c = clips[0]
            fpath = c.GetClipProperty("File Path")
            if os.path.realpath(fpath) != os.path.realpath(m["path"]):
                raise SystemExit("imported path differs: %s vs %s" % (fpath, m["path"]))
            byfile[m["path"]] = c
            say("imported", os.path.basename(m["path"]), "fps", c.GetClipProperty("FPS"), "dur", c.GetClipProperty("Duration"))
        tfolder = bin_path(root, P["timeline_bin"], True, mp)
        mp.SetCurrentFolder(tfolder)
        tl = mp.CreateEmptyTimeline(P["timeline"])
        if tl is None:
            raise SystemExit("timeline create failed")
        proj.SetCurrentTimeline(tl)
        say("start tc", tl.SetStartTimecode("00:00:00:00"), tl.GetStartFrame())
        # tracks: audio exactly as planned (explicit mono tracks, default stereo A1 replaced)
        for t in P["audio_tracks"]:
            tl.AddTrack("audio", t["sub"])
        tl.DeleteTrack("audio", 1)
        while tl.GetTrackCount("video") < P.get("video_tracks", 1):
            tl.AddTrack("video")
        for i, t in enumerate(P["audio_tracks"], 1):
            tl.SetTrackName("audio", i, t["name"])
        tl.SetTrackName("video", 1, P.get("video_track_name", "Video 1"))
        for i, nm in enumerate(P.get("video_track_names", [])[1:], 2):
            tl.SetTrackName("video", i, nm)
        # V1 camera clips straight from the EDL (video only, no scratch audio)
        vi = P["video_items"]
        def info(it, off=0):
            c = byfile[it["path"]]
            return {"mediaPoolItem": c, "startFrame": it["src_in_f"], "endFrame": it["src_in_f"] + it["dur_f"] - off,
                    "mediaType": 1, "trackIndex": it.get("track", 1), "recordFrame": it["tl_in_f"]}
        off = 0
        res = mp.AppendToTimeline([info(vi[0], 0)])
        it0 = tl_items(tl, "video", 1)[0]
        if it0.GetDuration() != vi[0]["dur_f"]:
            say("calibrate: end exclusive/inclusive mismatch, duration", it0.GetDuration(), "want", vi[0]["dur_f"])
            tl.DeleteClips(tl_items(tl, "video", 1), False)
            off = 1
            mp.AppendToTimeline([info(vi[0], 1)])
            it0 = tl_items(tl, "video", 1)[0]
            if it0.GetDuration() != vi[0]["dur_f"]:
                raise SystemExit("cannot calibrate endFrame semantics")
        say("endFrame offset", off)
        for k in range(1, len(vi), 40):
            res = mp.AppendToTimeline([info(x, off) for x in vi[k:k + 40]])
            if not res or len(res) != len(vi[k:k + 40]):
                raise SystemExit("append failed at item %d" % k)
        # overlay video items (V2 lower third, V3 captions ...) with optional transform properties
        for it in P.get("overlay_items", []):
            res = mp.AppendToTimeline([info(it, off)])
            if not res:
                raise SystemExit("overlay append failed: " + it["path"])
            for k, v in (it.get("props") or {}).items():
                say("prop", os.path.basename(it["path"]), k, v, res[0].SetProperty(k, v))
        # audio tracks
        for ti, t in enumerate(P["audio_tracks"], 1):
            for it in t["items"]:
                c = byfile[it["path"]]
                res = mp.AppendToTimeline([{"mediaPoolItem": c, "startFrame": it["src_in_f"], "endFrame": it["src_in_f"] + it["dur_f"] - off,
                                            "mediaType": 2, "trackIndex": ti, "recordFrame": it["tl_in_f"]}])
                if not res:
                    raise SystemExit("audio append failed on track %d" % ti)
                for k, v in (it.get("props") or {}).items():
                    say("audio prop", ti, k, v, res[0].SetProperty(k, v), res[0].GetProperty(k))
            if not t.get("enabled", True):
                tl.SetTrackEnable("audio", ti, False)
        # labels only (no grading): clip colour by who is on screen, markers on sync steps
        colors = P.get("clip_colors", {})
        vit = tl_items(tl, "video", 1)
        for it, spec in zip(vit, sorted(vi, key=lambda x: x["tl_in_f"])):
            col = colors.get(spec["subject"])
            if col:
                it.SetClipColor(col)
        for m in P.get("markers", []):
            tl.AddMarker(m["frame"], m.get("color", "Yellow"), m["name"], m.get("note", ""), m.get("dur", 1))
        built = True
        proj.SetCurrentTimeline(tl)
        say("saved", pm.SaveProject())
    nv, na = tl.GetTrackCount("video"), tl.GetTrackCount("audio")
    rb = readback(tl, nv, na)
    out = {"project": proj.GetName(), "timeline": tl.GetName(), "built_now": built, "project_created": created,
           "fps": proj.GetSetting("timelineFrameRate"), "res": [proj.GetSetting("timelineResolutionWidth"), proj.GetSetting("timelineResolutionHeight")],
           "start_frame": tl.GetStartFrame(), "end_frame": tl.GetEndFrame(), "start_tc": tl.GetStartTimecode(),
           "color_science": proj.GetSetting("colorScienceMode"), "tracks": rb, "log": log}
    json.dump(out, open(res_path, "w", encoding="utf8"), ensure_ascii=False)
    say("readback written", res_path)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
