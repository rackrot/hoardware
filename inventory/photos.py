"""Photo validation and re-encoding (docs/PLAN.md 2.7). Pure functions, no DB or storage."""

import hashlib
import io
import uuid
import warnings
from dataclasses import dataclass

from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError

ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP"}
WEBP_QUALITY = 85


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


def _encode(img: Image.Image, side: int) -> tuple[bytes, int, int]:
    # Rebuild from raw pixels so no info/exif/icc from the source can reach the encoder.
    fresh = Image.frombytes(img.mode, img.size, img.tobytes())
    fresh.thumbnail((side, side))
    buf = io.BytesIO()
    fresh.save(buf, "WEBP", quality=WEBP_QUALITY)
    return buf.getvalue(), fresh.width, fresh.height


def process(data: bytes) -> ProcessedPhoto:
    if len(data) > settings.HOARDWARE_PHOTO_MAX_BYTES:
        raise PhotoRejected("Photo is too large.")
    Image.MAX_IMAGE_PIXELS = settings.HOARDWARE_PHOTO_MAX_PIXELS
    try:
        # Pillow only warns between 1x and 2x the pixel cap; make every bomb an error.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                if img.format not in ACCEPTED_FORMATS:
                    raise PhotoRejected("Photo must be a JPEG, PNG or WebP image.")
                if getattr(img, "n_frames", 1) > 1:
                    raise PhotoRejected("Animated images are not supported.")
                width, height = img.size
                if (
                    max(width, height) > settings.HOARDWARE_PHOTO_MAX_SIDE
                    or width * height > settings.HOARDWARE_PHOTO_MAX_PIXELS
                ):
                    raise PhotoRejected("Photo dimensions are too large.")
                img.load()
                oriented = ImageOps.exif_transpose(img)
                has_alpha = (
                    "A" in oriented.getbands() or "transparency" in oriented.info
                )
                rgb = oriented.convert("RGBA" if has_alpha else "RGB")
    except PhotoRejected:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
        EOFError,
    ) as exc:
        raise PhotoRejected("Photo could not be read as an image.") from exc
    full, out_w, out_h = _encode(rgb, settings.HOARDWARE_PHOTO_STORE_SIDE)
    thumb, _, _ = _encode(rgb, settings.HOARDWARE_PHOTO_THUMB_SIDE)
    return ProcessedPhoto(full, thumb, out_w, out_h, hashlib.sha256(full).hexdigest())
