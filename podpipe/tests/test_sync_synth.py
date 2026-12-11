"""Synthetic test: known offset 3.370 s with a +0.122 s step at 300 s and small drift; checks sync algorithms."""
import numpy as np, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from podpipe import sync
from podpipe.common import CACHE_SR as SR
rng = np.random.default_rng(1)
dur = 700
n = dur * SR
env = np.convolve(np.abs(rng.standard_normal(dur * 20)), np.ones(4) / 4, "same") ** 2   # 20 Hz syllable-ish
env = np.repeat(env, SR // 20)[:n]
env = env * (np.repeat((rng.random(dur // 3 + 1) > 0.3).astype(float), 3 * SR)[:n])    # pauses
m = (rng.standard_normal(n) * env * 0.01).astype(np.float32)
v = (rng.standard_normal(n + 10 * SR) * 0.0005).astype(np.float32)
STEP, O1, O2 = 300.0, 3.370, 3.492
a = int(STEP * SR)
v[int(O1 * SR): int(O1 * SR) + a] += m[:a] * 3
v[int((STEP + O2) * SR): int((STEP + O2) * SR) + n - a] += m[a:] * 3
me, ve = sync.band_env(m), sync.band_env(v)
co, z = sync.coarse_offset(me, ve, 60)
print("coarse", co, "z", z)
rows = sync.window_offsets(me, ve, 5, dur - 5, 60, 30, co, 0.35)
segs, cuts = sync.segments_from(rows, 0.02)
for g in segs: print({k: round(x, 3) for k, x in g.items()})
print("cuts", cuts)
fr = sync.refine_step(me, ve, cuts[0][0], cuts[0][1], segs[0]["median_offset_s"], segs[1]["median_offset_s"], 0.35)
print("refined", fr)
assert min(abs(co - O1), abs(co - O2)) < 0.02
assert len(segs) == 2 and abs(segs[0]["median_offset_s"] - O1) < 0.003 and abs(segs[1]["median_offset_s"] - O2) < 0.003
assert fr and abs(fr["step_time_s"] - STEP) < 3
print("OK")
