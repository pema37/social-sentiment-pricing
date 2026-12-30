# backend/core/uploads.py
"""
Reading an uploaded image, with bounds.

NEW (2026-12-15): the routes that send a screenshot or a chart to the AI providers
(visual pricing, launch detection, market trends) each had their own copy of these checks.
The market trends routes had no size check, and all of them read the upload into memory
whole before looking at its size.
"""

from fastapi import HTTPException, UploadFile

from core.request_body import MIB, body_limit

# The largest image a route takes.
MAX_IMAGE_BYTES = 10 * MIB

NOT_AN_IMAGE = "File must be an image (PNG, JPEG, or WebP)"
IMAGE_TOO_LARGE = "Image too large. Maximum size is 10MB."

# For a route with an image in its form (below its @router line): room for the largest image and the other
# fields. A larger request is refused while it arrives (413).
takes_an_image = body_limit(MAX_IMAGE_BYTES + MIB, IMAGE_TOO_LARGE)


def image_type_of(data: bytes) -> str | None:
    """
    "png", "jpeg" or "webp", read from the image's first bytes: what a client calls its
    image can be wrong ("image/pjpeg", a HEIC file named .png). None for anything else, an empty
    file too: it is refused (until 2026-12-24 it was sent to the AI provider as "png": BUG-720).
    A GIF is refused as well: it is on none of Google's lists of the images Gemini reads.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


async def read_image_upload(upload: UploadFile) -> tuple[bytes, str]:
    """
    The bytes of an uploaded image and its type ("png", "jpeg" or "webp").

    400 when the upload is not declared as an image, is not of a type image_type_of
    knows, or is larger than MAX_IMAGE_BYTES. At most MAX_IMAGE_BYTES + 1 bytes are read into memory, whatever the
    upload's size.

    This bounds the memory a request takes and what is sent on to an AI provider. What a client can send is
    bounded by takes_an_image: the framework has received the whole upload by the time a route runs, and holds
    it in a temporary file.
    """
    content_type = upload.content_type or ""
    if not content_type.lower().startswith("image/"):
        raise HTTPException(status_code=400, detail=NOT_AN_IMAGE)

    # The size the framework counted while it received the upload, when it gives one.
    size = getattr(upload, "size", None)
    if isinstance(size, int) and size > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail=IMAGE_TOO_LARGE)

    # One byte more than the bound is enough to know that the upload is too large.
    data = await upload.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail=IMAGE_TOO_LARGE)

    image_type = image_type_of(data)
    if image_type is None:
        raise HTTPException(status_code=400, detail=NOT_AN_IMAGE)

    return data, image_type
