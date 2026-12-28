import io

import PIL.features
import pytest
from PIL import Image

from inventory import photos
from inventory.photos import PhotoRejected, new_names, process


def image_bytes(fmt="JPEG", size=(40, 20), color=(200, 30, 30), mode="RGB", **save):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, fmt, **save)
    return buf.getvalue()


def reopen(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def test_webp_support_is_available() -> None:
    assert PIL.features.check("webp")


def test_exif_gps_is_stripped() -> None:
    exif = Image.Exif()
    exif[0x010F] = "Camera Maker"
    exif.get_ifd(0x8825).update({1: "N", 2: (51.0, 30.0, 0.0)})
    exif_jpeg = image_bytes(exif=exif.tobytes())
    assert "exif" in Image.open(io.BytesIO(exif_jpeg)).info  # fixture really has EXIF

    for blob in (process(exif_jpeg).full, process(exif_jpeg).thumb):
        out = reopen(blob)
        assert out.format == "WEBP"
        assert "exif" not in out.info
        assert "gps" not in out.info
        assert not out.getexif()


def test_icc_profile_is_stripped() -> None:
    from PIL import ImageCms

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    out = reopen(process(image_bytes(icc_profile=profile)).full)
    assert "icc_profile" not in out.info


def test_exif_orientation_is_applied() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees: 40x20 becomes 20x40
    result = process(image_bytes(size=(40, 20), exif=exif.tobytes()))
    assert (result.width, result.height) == (20, 40)
    assert reopen(result.full).size == (20, 40)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_accepted_formats_always_become_webp(fmt) -> None:
    result = process(image_bytes(fmt))
    assert reopen(result.full).format == "WEBP"
    assert reopen(result.thumb).format == "WEBP"
    assert len(result.sha256) == 64


def test_alpha_is_kept() -> None:
    out = reopen(process(image_bytes("PNG", mode="RGBA", color=(0, 0, 0, 0))).full)
    assert "A" in out.getbands()


def test_16_bit_greyscale_png_keeps_its_grey() -> None:
    out = reopen(process(image_bytes("PNG", mode="I;16", color=0x6000)).full)
    assert abs(out.convert("L").getpixel((0, 0)) - 0x60) <= 2


def test_multi_picture_jpeg_keeps_the_first_picture() -> None:
    first, second = (Image.new("RGB", (40, 20), c) for c in ("red", "blue"))
    buf = io.BytesIO()
    first.save(buf, "MPO", save_all=True, append_images=[second])
    r, _, b = reopen(process(buf.getvalue()).full).convert("RGB").getpixel((0, 0))
    assert r > 150 and b < 80


def test_16_bit_transparency_key_does_not_hit_other_greys() -> None:
    # The key 0x0060 must not make the pixels of value 0x6000 (8-bit 0x60) transparent.
    data = image_bytes("PNG", mode="I;16", color=0x6000, transparency=0x60)
    assert reopen(process(data).full).convert("RGBA").getpixel((0, 0))[3] == 255


def animated(fmt: str) -> bytes:
    frames = [Image.new("RGB", (10, 10), c) for c in ("red", "blue")]
    buf = io.BytesIO()
    frames[0].save(buf, fmt, save_all=True, append_images=frames[1:], duration=50)
    return buf.getvalue()


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(animated("GIF"), id="gif"),
        pytest.param(image_bytes("GIF", mode="P", color=0), id="static-gif"),
        pytest.param(animated("WEBP"), id="animated-webp"),
        pytest.param(animated("PNG"), id="animated-png"),
        pytest.param(
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            id="svg",
        ),
        pytest.param(b"just some text, not an image", id="text-named-jpg"),
        pytest.param(image_bytes("JPEG", size=(300, 300))[:200], id="truncated-jpeg"),
        pytest.param(b"", id="empty"),
    ],
)
def test_non_photos_are_rejected(payload) -> None:
    with pytest.raises(PhotoRejected):
        process(payload)


def test_oversize_payload_is_rejected_before_decode(settings, monkeypatch) -> None:
    settings.HOARDWARE_PHOTO_MAX_BYTES = 100

    def boom(*args, **kwargs):
        raise AssertionError("Image.open must not be called")

    monkeypatch.setattr(photos.Image, "open", boom)
    with pytest.raises(PhotoRejected):
        process(b"x" * 101)


def test_pixel_cap_is_enforced(settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_PIXELS = 1000
    with pytest.raises(PhotoRejected):
        process(image_bytes(size=(40, 40)))  # 1600 px, between 1x and 2x the cap


def test_far_beyond_pixel_cap_is_rejected(settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_PIXELS = 100
    with pytest.raises(PhotoRejected):
        process(image_bytes(size=(60, 60)))


def test_side_cap_is_enforced(settings) -> None:
    settings.HOARDWARE_PHOTO_MAX_SIDE = 50
    with pytest.raises(PhotoRejected):
        process(image_bytes(size=(51, 5)))
    process(image_bytes(size=(50, 5)))


def test_outputs_are_downscaled() -> None:
    result = process(image_bytes("PNG", size=(4000, 1000)))
    assert max(reopen(result.full).size) == 2048
    assert (result.width, result.height) == reopen(result.full).size
    assert max(reopen(result.thumb).size) == 320


def test_small_images_are_not_upscaled() -> None:
    result = process(image_bytes(size=(40, 20)))
    assert (result.width, result.height) == (40, 20)


def test_new_names_are_server_generated_and_unique() -> None:
    pairs = [new_names() for _ in range(1000)]
    assert len({full for full, _ in pairs}) == 1000
    for full, thumb in pairs:
        shard, name = full.removeprefix("photos/").split("/")
        assert len(shard) == 2
        assert len(name) == 32 + len(".webp")
        assert name.startswith(shard)
        assert thumb == full.removesuffix(".webp") + "_thumb.webp"
