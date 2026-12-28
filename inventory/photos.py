"""Photo validation and re-encoding (docs/PLAN.md 2.7). Pure functions, no DB or storage."""

import hashlib
import io
import uuid
from dataclasses import dataclass

from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError

ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP"}
WEBP_QUALITY = 85
# Backstop only: Pillow raises at 2x this value. The exact cap is the explicit pixel check in
# process(), done from the header before decoding. Set once here, not per call (global state).
Image.MAX_IMAGE_PIXELS = settings.HOARDWARE_PHOTO_MAX_PIXELS


class PhotoRejected(Exception):
    """The upload is not an acceptable photo (message is safe to show the user)."""


@dataclass(frozen=True)
class ProcessedPhoto:
    full: bytes
    thumb: bytes
    width: int
    height: int
    sha256: str


def new_names() -> tuple[str, str]:
    token = uuid.uuid4().hex
    base = f"photos/{token[:2]}/{token}"
    return f"{base}.webp", f"{base}_thumb.webp"


def _webp(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=WEBP_QUALITY)
    return buf.getvalue()


def process(data: bytes) -> ProcessedPhoto:
    if len(data) > settings.HOARDWARE_PHOTO_MAX_BYTES:
        raise PhotoRejected("Photo is too large.")
    store = settings.HOARDWARE_PHOTO_STORE_SIDE
    try:
        with Image.open(io.BytesIO(data)) as img:
            # A multi-picture (MPF) JPEG opens as "MPO"; its first picture is kept.
            fmt = "JPEG" if img.format == "MPO" else img.format
            if fmt not in ACCEPTED_FORMATS:
                raise PhotoRejected("Photo must be a JPEG, PNG or WebP image.")
            if fmt != "JPEG" and getattr(img, "n_frames", 1) > 1:
                raise PhotoRejected("Animated images are not supported.")
            width, height = img.size
            if (
                max(width, height) > settings.HOARDWARE_PHOTO_MAX_SIDE
                or width * height > settings.HOARDWARE_PHOTO_MAX_PIXELS
            ):
                raise PhotoRejected("Photo dimensions are too large.")
            if fmt == "JPEG":
                img.draft(None, (store, store))  # decode at a reduced scale
            img.load()
            ImageOps.exif_transpose(img, in_place=True)
            if img.mode.startswith("I"):  # 16-bit grey: convert() clips it to white
                img = img.point(lambda v: v * (1 / 256)).convert("L")
                img.info.pop("transparency", None)  # a 16-bit key, meaningless now
            target = (
                "RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB"
            )
            if img.mode in ("RGB", "RGBA", "L"):
                # Downscale before converting so the large buffer is never copied.
                img.thumbnail((store, store))
                small = img if img.mode == target else img.convert(target)
            else:  # palette and exotic modes resample badly; convert first
                converted = img.convert(target)
                converted.thumbnail((store, store))
                small = converted
                del converted
            # Rebuild from raw pixels so no info/exif/icc from the source reaches the encoder.
            full_img = Image.frombytes(small.mode, small.size, small.tobytes())
            del small
    except PhotoRejected:
        raise
    except (
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
        EOFError,
    ) as exc:
        raise PhotoRejected("Photo could not be read as an image.") from exc
    full = _webp(full_img)
    out_w, out_h = full_img.size
    full_img.thumbnail(
        (settings.HOARDWARE_PHOTO_THUMB_SIDE,) * 2
    )  # from the downscaled image
    thumb = _webp(full_img)
    return ProcessedPhoto(full, thumb, out_w, out_h, hashlib.sha256(full).hexdigest())
