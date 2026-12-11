"""show.yaml discovery + merge (episode wins), init-style episode fields, missing-logo handling. No media needed."""
import os, sys, shutil, tempfile, yaml
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from podpipe.common import Config, font_path

HERE = os.path.dirname(os.path.abspath(__file__))
EX = os.path.join(HERE, "..", "examples")
tmp = tempfile.mkdtemp()
try:
    root = os.path.join(tmp, "Podcast")
    shutil.copytree(os.path.join(EX, "Default Project Assets"), os.path.join(root, "Default Project Assets"))
    ep_dir = os.path.join(root, "001 MARA BEISPIEL", "PROJECT", "_pipeline")
    os.makedirs(ep_dir)
    ep = yaml.safe_load(open(os.path.join(EX, "001_episode.yaml"), encoding="utf8"))
    ep["root"] = os.path.join(root, "001 MARA BEISPIEL")
    ep.pop("intro")                      # test the show-level intro.logo_src fallback
    p = os.path.join(ep_dir, "episode.yaml")
    yaml.safe_dump(ep, open(p, "w", encoding="utf8"), allow_unicode=True)
    c = Config(p)
    assert c.show_path.endswith(os.path.join("Default Project Assets", "show.yaml")), c.show_path
    assert c.fps == 25 and c.raw["language"] == "de" and c.swiss is True
    assert c.chan("guest") == 3 and c.chan("host") == 4 and c.name("host") == "Alex Muster"
    assert "Mara Beispiel" in c.raw["glossary"]["names"] and "Alex Muster" in c.raw["glossary"]["names"]
    assert c.get("audio", "target_lufs") == -12.2 and c.get("brand", "caption_color") == "#F2C14E"
    assert not c.ep("intro") and c.get("intro", "logo_src") == "LOGO_ANIMATION.mov"
    assert c.show_asset(c.get("intro", "logo_src")) is None          # logo file absent -> None, no crash
    open(os.path.join(root, "Default Project Assets", "LOGO_ANIMATION.mov"), "wb").close()
    assert c.show_asset(c.get("intro", "logo_src")).endswith("LOGO_ANIMATION.mov")
    assert all(os.path.exists(font_path(c, k)) for k in ("serif", "sans", "display"))
    ep["video"]["fps"] = 30
    ep.update({"show": {"swiss_orthography": False}, "people": {"guest": {"name": "Mara Beispiel"}, "host": {"name": "Co Host"}}})
    yaml.safe_dump(ep, open(p, "w", encoding="utf8"), allow_unicode=True)
    c2 = Config(p)
    assert c2.fps == 30 and c2.swiss is False and c2.name("host") == "Co Host" and c2.get("show", "name") == "Studio Gespräche"
    print("OK")
finally:
    shutil.rmtree(tmp)
