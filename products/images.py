"""Normalise product photos so every upload works everywhere on the site.

Whatever the admin uploads (a 12 MB phone photo, a sideways shot, a PNG with a
transparent background, a WebP, a GIF), we store one predictable file:

* the right way up (camera EXIF rotation applied, then stripped),
* no bigger than MAX_SIDE pixels on its longest side,
* flattened onto white if it had transparency,
* saved as a progressive JPEG, which every browser and device can show.
"""
import io
import uuid

from django.core.files.base import ContentFile
from django.utils.text import slugify
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # what we accept from the browser
MAX_SIDE = 1600  # longest edge we store
MIN_SIDE = 200  # anything smaller looks blurry on product cards
JPEG_QUALITY = 85

# Optional: if pillow-heif is installed, iPhone HEIC photos work too.
try:  # pragma: no cover - depends on the environment
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:  # pragma: no cover
    HEIC_SUPPORTED = False


class ImageProblem(ValueError):
    """A friendly message explaining why an upload can't be used."""


def process_product_image(uploaded, product_name=""):
    if uploaded.size and uploaded.size > MAX_UPLOAD_BYTES:
        raise ImageProblem("That photo is over 15 MB. Please choose a smaller one.")

    try:
        uploaded.seek(0)
        image = Image.open(uploaded)
        image.load()
    except Image.DecompressionBombError:
        raise ImageProblem("That image is far too large to process. Please resize it first.")
    except (UnidentifiedImageError, OSError, SyntaxError):
        name = (getattr(uploaded, "name", "") or "").lower()
        if name.endswith((".heic", ".heif")) and not HEIC_SUPPORTED:
            raise ImageProblem("iPhone HEIC photos aren't supported yet. Please export it as JPG and try again.")
        raise ImageProblem("We couldn't read that file as an image. Please upload a JPG, PNG or WebP photo.")

    if getattr(image, "is_animated", False):
        image.seek(0)  # use the first frame of animated GIF/WebP

    image = ImageOps.exif_transpose(image)

    if min(image.size) < MIN_SIDE:
        raise ImageProblem(
            f"That photo is only {image.width}×{image.height} pixels and would look blurry. "
            f"Please use one at least {MIN_SIDE} pixels on each side."
        )

    # Flatten any transparency onto white instead of letting it turn black.
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")

    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)

    stem = slugify(product_name)[:50] or "product"
    return ContentFile(out.getvalue(), name=f"{stem}-{uuid.uuid4().hex[:8]}.jpg")
