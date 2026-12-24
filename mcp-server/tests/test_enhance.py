from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageCms, ImageDraw, features

import photos
from ads import AdError, AdStore
from enhance import enhance, to_srgb, white_balance_gains


@pytest.fixture
def store(project: Path) -> AdStore:
    return AdStore(project)


def scene(bg, item, size=(800, 600)) -> Image.Image:
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle((250, 150, 550, 450), fill=item)
    return img


def spread(px) -> int:
    return max(px) - min(px)


def inbox(project: Path, name: str, img: Image.Image, **kw) -> None:
    (project / "eingang").mkdir(exist_ok=True)
    img.save(project / "eingang" / name, "JPEG", quality=95, **kw)


def test_yellow_cast_on_neutral_wall_is_removed():
    img = scene((205, 200, 180), (103, 100, 90))  # graue Szene mit Gelbstich
    out = enhance(img)
    assert spread(img.getpixel((50, 50))) == 25
    assert spread(out.getpixel((50, 50))) <= 3
    assert spread(out.getpixel((400, 300))) <= 3


def test_saturated_yellow_background_does_not_tint_neutral_item():
    img = scene((235, 190, 40), (45, 45, 45))  # dunkler Artikel auf gelbem Stoffhocker
    assert white_balance_gains(img) is None
    assert spread(enhance(img).getpixel((400, 300))) <= 1


@pytest.mark.parametrize("color", [(200, 30, 30), (30, 60, 200)])
def test_uniform_color_keeps_its_ratios(color):
    out = enhance(Image.new("RGB", (400, 300), color)).getpixel((200, 150))
    assert out.index(max(out)) == color.index(max(color))
    assert all(abs(o / max(out) - c / max(color)) < 0.05 for o, c in zip(out, color, strict=True))


def test_changes_stay_small_and_black_stays_black():
    img = scene((225, 225, 225), (0, 0, 0))
    out = enhance(img)
    assert out.size == img.size
    assert out.getpixel((400, 300)) == (0, 0, 0)
    assert max(b for _, b in ImageChops.difference(img, out).getextrema()) <= 45


def test_nearly_flat_photo_is_not_stretched():
    img = scene((210, 210, 210), (190, 190, 190))
    out = enhance(img)
    assert abs(out.getpixel((50, 50))[0] - 210) <= 3 and abs(out.getpixel((400, 300))[0] - 190) <= 3


def test_grayscale_photo_works():
    assert enhance(scene((200, 200, 200), (60, 60, 60)).convert("L")).mode == "L"


def test_color_profile_handling():
    assert features.check("littlecms2")
    img = Image.new("RGB", (20, 20), (180, 90, 40))
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    assert max(b for _, b in ImageChops.difference(img, to_srgb(img, srgb)).getextrema()) <= 1
    assert to_srgb(img, b"kaputt") is img
    lab = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
    assert to_srgb(img, lab) is img


def test_enhanced_photos_keep_originals_out_of_the_ad(store, project):
    img = scene((205, 200, 180), (103, 100, 90))
    for name in ("aus.jpg", "an.jpg"):
        inbox(project, name, img)
    photos.take_photos(store, "ohne", ["aus.jpg"], enhance=False)
    res = photos.take_photos(store, "mit", ["an.jpg"], enhance=True)
    assert res["fotos"][0]["verbessert"] is True
    plain = (project / "anzeigen/ohne/bilder/01.jpg").read_bytes()
    better, original = project / "anzeigen/mit/bilder/01.jpg", project / "anzeigen/mit/bilder/_original/01.jpg"
    assert not (project / "anzeigen/ohne/bilder/_original").exists()
    assert original.read_bytes() == plain, "Original entspricht genau der Fassung ohne Verbesserung"
    assert better.read_bytes() != plain
    fields = {"title": "Testartikel mit Fotos", "description": "x", "category": "161/225", "shipping_type": "PICKUP"}
    assert store.save("mit", fields)["saved"]
    assert [i["path"] for i in store.detail("mit")["image_files"]] == ["bilder/01.jpg"]

    assert photos.restore_photos(store, "mit")["zurueckgesetzt"] == ["anzeigen/mit/bilder/01.jpg"]
    assert better.read_bytes() == plain and original.exists()


def test_numbering_ignores_originals_folder(store, project):
    for name in ("a.jpg", "b.jpg"):
        inbox(project, name, scene((200, 200, 200), (50, 50, 50)))
        photos.take_photos(store, "zwei", [name], enhance=True)
    bilder = project / "anzeigen/zwei/bilder"
    assert sorted(p.name for p in (bilder / "_original").iterdir()) == ["01.jpg", "02.jpg"]
    # Nummer eines gelöschten Fotos nicht neu vergeben, sonst gehörte das Original zum falschen Bild
    (bilder / "02.jpg").unlink()
    inbox(project, "c.jpg", scene((90, 90, 90), (50, 50, 50)))
    assert photos.take_photos(store, "zwei", ["c.jpg"])["fotos"][0]["ziel"].endswith("/03.jpg")


def test_pattern_reaching_originals_is_an_error(store, project):
    inbox(project, "a.jpg", scene((200, 200, 200), (50, 50, 50)))
    photos.take_photos(store, "muster", ["a.jpg"], enhance=True)
    ad = project / "anzeigen/muster/ad_muster.yaml"
    found, issues = store.resolve_images(ad, {"images": ["bilder/**/*.jpg"]})
    assert [i["path"] for i in found] == ["bilder/01.jpg"]
    assert any(i["level"] == "error" for i in issues)
    assert store.resolve_images(ad, {"images": ["bilder/*.jpg"]})[1] == []


@pytest.mark.parametrize("files", [None, ["99.jpg"]])
def test_restore_rejects_missing_originals(store, project, files):
    inbox(project, "a.jpg", scene((200, 200, 200), (50, 50, 50)))
    photos.take_photos(store, "fehlt", ["a.jpg"], enhance=files is not None)
    with pytest.raises(AdError):
        photos.restore_photos(store, "fehlt", files)
