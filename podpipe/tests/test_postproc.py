"""Synthetic test of merge_speakers + paragraphs (no whisper)."""
import sys, os, numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from podpipe.transcribe import merge_speakers, paragraphs, para_line
n = 3000   # 300 s of 100 ms frames
lg = np.full(n, -80.0); lh = np.full(n, -80.0)
lg[100:400] = -50; lh[100:400] = -70          # guest speaks 10-40 s, host bleed -16 dB
lh[500:600] = -50; lg[500:600] = -70          # host speaks 50-60 s
lg[700:2000] = -52; lh[700:2000] = -72; lh[1000:1010] = -45; lg[1000:1010] = -70
def seg(a, b, t): return {"start": a, "end": b, "text": t, "avg_logprob": -.2, "no_speech_prob": 0, "words_ok": True, "words": []}
per = {"guest": [seg(10, 40, "Ich bin da mit dem Motorrad gefahren."), seg(50, 60, "Frage bleed"), seg(70, 99, "Weiter erzählen hier ganz lang."), seg(102, 120, "und noch mehr.")],
       "host": [seg(10, 40, "Ich bin bleed"), seg(50, 60, "Wie erlebst du dich?"), seg(100, 101, "Mhm")]}
kept, dropped = merge_speakers(per, {"guest": lg, "host": lh}, 0.0)
print([(k["spk"], k["start"], round(k["dom_db"], 1)) for k in kept], dropped)
assert dropped == 2 and [k["spk"] for k in kept] == ["guest", "host", "guest", "host", "guest"], kept
P = paragraphs(kept)
print(len(P)); [print(para_line(i, p, {"guest": "G", "host": "H"})) for i, p in enumerate(P, 1)]
assert len(P) == 3 and P[2]["backchannels"] == 1
print("OK")

# --- first-word fix, prompt echo, swiss orthography
from podpipe.transcribe import fix_first_word, is_prompt_echo, swiss
sg = {"start": 1.94, "end": 78.0, "text": "Mein heutiger Gast", "words": [{"w": " Mein", "s": 1.94, "e": 2.68, "p": 1}, {"w": " heutiger", "s": 48.72, "e": 49.1, "p": 1}, {"w": " Gast", "s": 49.1, "e": 49.4, "p": 1}]}
fix_first_word(sg); assert 48.2 < sg["start"] < 48.7 and sg["words"][0]["e"] == 48.72, sg
nt = {"mara", "beispiel", "alex"}
assert is_prompt_echo({"text": "Mara Beispiel Alex", "start": 78.12, "end": 78.2, "words": [{"p": 0.0}]}, nt)
assert not is_prompt_echo({"text": "Mara Beispiel und Passionsfrüchte", "start": 1, "end": 4, "words": [{"p": 0.9}]}, nt)
assert swiss("heißes Wasser, groß") == "heisses Wasser, gross"
print("OK2")
