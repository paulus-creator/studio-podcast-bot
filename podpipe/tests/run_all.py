"""Run every podpipe test script with this python:  python tests/run_all.py   (exit 0 = all OK)"""
import os, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
bad = []
for t in ("test_show_config.py", "test_sync_synth.py", "test_postproc.py", "test_hardening.py"):
    r = subprocess.run([sys.executable, os.path.join(HERE, t)], capture_output=True, text=True)
    last = (r.stdout.strip().splitlines() or [""])[-1]
    print(f"{t:22s} {'OK' if r.returncode == 0 else 'FAIL'}  {last if r.returncode == 0 else ''}")
    if r.returncode:
        bad.append(t); print((r.stdout + r.stderr)[-3000:])
print("ALL OK" if not bad else "FAILED: " + ", ".join(bad))
sys.exit(1 if bad else 0)
