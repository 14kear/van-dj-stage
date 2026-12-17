from pathlib import Path

import pytest

from van_dj.show import ShowError, load_show

ROOT = Path(__file__).resolve().parent.parent


def test_bundled_show_loads_without_audio():
    show = load_show(ROOT / "show" / "show.toml", ROOT / "media")
    assert len(show.cues) == 5 and len(show.slides) == 5 and len(show.gestures) == 4 and len(show.reactions) == 8
    assert {g["action_id"] for g in show.gestures} == {26, 17, 23, 31}


def test_audio_files_and_fallbacks(media):
    root, path = media
    show = load_show(path, root)
    first, missing = show.cues
    assert first["audio"]["exists"] and first["audio"]["url"] == "/media/phrases/one.wav"
    assert first["seconds"] == pytest.approx(1.5)
    assert not missing["audio"]["exists"] and missing["audio"]["url"] is None and missing["seconds"] == 12
    assert show.reactions[0]["seconds"] == pytest.approx(0.5)


@pytest.mark.parametrize("bad,message", [
    ('[[cue]]\ntitle="x"\naudio="../secret.wav"\n', "inside the media"),
    ('[[cue]]\ntitle="x"\naudio="/etc/passwd"\n', "inside the media"),
    ('[[cue]]\ntitle="x"\ngesture="nope"\n', "unknown gesture"),
    ('[[cue]]\ntitle="x"\nslide=3\n[[slide]]\ntitle="s"\n', "slide"),
    ('[[gesture]]\nkey="g"\nlabel="g"\naction_id="17"\n[[cue]]\ntitle="x"\n', "action_id"),
    ('title="no cues"\n', "at least one"),
    ('[[cue]]\naudio="a.wav"\n', "'title' is required"),
])
def test_mistakes_are_explained(tmp_path, bad, message):
    path = tmp_path / "show.toml"
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(ShowError, match=message):
        load_show(path, tmp_path)
