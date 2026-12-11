"""Resolve render worker (stdlib only):  python resolve_render.py job.json result.json
job: {project?, timeline, target_dir, name, format, codec, settings{...}, poll_s}
Renders one timeline through the Resolve render queue, waits, removes only its own queue entry. Never edits the timeline."""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(__file__))
from resolve_worker import load_api, connect


def main(jp, rp):
    job = json.load(open(jp, encoding="utf8"))
    r = connect(load_api())
    pm = r.GetProjectManager()
    p = pm.GetCurrentProject()
    if job.get("project") and (p is None or p.GetName() != job["project"]):
        p = pm.LoadProject(job["project"]) or sys.exit(f"cannot load project {job['project']}")
    tl = next((p.GetTimelineByIndex(i) for i in range(1, p.GetTimelineCount() + 1) if p.GetTimelineByIndex(i).GetName() == job["timeline"]), None)
    if tl is None:
        sys.exit(f"timeline {job['timeline']} not found in {p.GetName()}")
    p.SetCurrentTimeline(tl)
    ok_fmt = p.SetCurrentRenderFormatAndCodec(job.get("format", "mov"), job.get("codec", "H264"))
    s = dict(job.get("settings") or {}, TargetDir=job["target_dir"], CustomName=job["name"], UseUniqueFilenames=False)
    if job.get("mark"):
        s.update(SelectAllFrames=False, MarkIn=job["mark"][0], MarkOut=job["mark"][1])
    else:
        s["SelectAllFrames"] = True
    ok_set = p.SetRenderSettings(s)
    if not ok_fmt or not ok_set:      # never render with silently ignored settings
        bad = {"status": {"JobStatus": "Aborted"}, "format_ok": bool(ok_fmt), "settings_ok": bool(ok_set),
               "error": ("render format/codec %s/%s rejected" % (job.get("format", "mov"), job.get("codec", "H264")) if not ok_fmt
                         else "render settings rejected: %s" % sorted(s))}
        json.dump(bad, open(rp, "w", encoding="utf8"), indent=1)
        sys.exit("RENDER-ABORT " + bad["error"] + " (check Resolve > Deliver; codec names: "
                 + json.dumps(p.GetRenderCodecs(job.get("format", "mov")) or {}) + ")")
    jid = p.AddRenderJob()
    if not jid:
        sys.exit("AddRenderJob failed")
    t0 = time.time()
    p.StartRendering([jid])
    while p.IsRenderingInProgress():
        st = p.GetRenderJobStatus(jid)
        print(time.strftime("%H:%M:%S"), st, flush=True)
        time.sleep(float(job.get("poll_s", 30)))
    st = p.GetRenderJobStatus(jid)
    p.DeleteRenderJob(jid)          # only our own queue entry
    res = {"status": st, "elapsed_s": round(time.time() - t0, 1), "format_ok": bool(ok_fmt), "settings_ok": bool(ok_set),
           "timeline": tl.GetName(), "tl_frames": tl.GetEndFrame() - tl.GetStartFrame(), "start_tc": tl.GetStartTimecode(),
           "file": os.path.join(job["target_dir"], job["name"] + "." + job.get("format", "mov"))}
    json.dump(res, open(rp, "w", encoding="utf8"), indent=1)
    print(json.dumps(res))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
