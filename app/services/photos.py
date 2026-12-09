"""Pictures of a chat made small enough to hand to Claude: a WhatsApp photo is a few MB, and what Claude needs to tell
what is in it fits in a fraction of that. Kept the same size whether it is saved in the history or goes straight with
a question, so what one costs is always the same (about a thousand tokens)."""

import io
import logging

from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger("tox.photos")

MAX_SIDE = 1024  # pixels of the longest side: about 1000-1400 tokens for Claude
JPEG_QUALITY = 80


def shrink(data: bytes) -> bytes | None:
    """`data` (any picture Pillow reads: JPEG, PNG, a WEBP sticker...) as a JPEG of at most MAX_SIDE pixels a side, or
    None when it is not a picture. Only the first frame of an animated one."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)  # phones save the photo sideways and say so in the EXIF
            image.thumbnail((MAX_SIDE, MAX_SIDE))
            if image.mode in ("RGBA", "LA", "P"):
                # A sticker's transparent background turns white rather than black: what is drawn on it stays visible
                image = image.convert("RGBA")
                flat = Image.new("RGB", image.size, "white")
                flat.paste(image, mask=image.getchannel("A"))
                image = flat
            out = io.BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=JPEG_QUALITY)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        logger.warning("PHOTO could not be read: %s", error)
        return None
