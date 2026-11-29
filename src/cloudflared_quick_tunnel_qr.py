"""Render a Relay key locally without writing a copy to disk."""

import re
from io import BytesIO


def relay_qr_png(key: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("Invalid Relay key")
    import qrcode
    from qrcode.image.pil import PilImage

    image = qrcode.make(key, image_factory=PilImage, box_size=9, border=4)
    with BytesIO() as png:
        image.save(png, format="PNG")
        return png.getvalue()
