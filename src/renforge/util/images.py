"""Keep gameplay images small enough for common MCP event limits."""
from __future__ import annotations

import io
import struct
import zlib

MCP_PNG_MAX_BYTES = 384 * 1024


def _check_png_chunks(png: bytes) -> None:
    """Raise ValueError unless every chunk is whole, named by four ASCII
    letters, with a correct CRC, and the first IEND is empty and ends the data.

    Pillow stops at the IEND type without reading its CRC, so a cut or damaged
    end chunk passes verify(), load() and convert(); load() also skips a
    misnamed chunk after the image data, which verify() refused.
    """
    offset = 8
    while True:
        if offset + 12 > len(png):
            raise ValueError("not a whole PNG image: data ends inside a chunk, before IEND")
        length, kind = struct.unpack(">I4s", png[offset:offset + 8])
        if not all(65 <= byte <= 90 or 97 <= byte <= 122 for byte in kind):
            raise ValueError("not a whole PNG image: chunk type %r is not four ASCII letters" % kind)
        end = offset + 12 + length
        if end > len(png):
            raise ValueError("not a whole PNG image: chunk %r is cut short" % kind)
        (crc,) = struct.unpack(">I", png[end - 4:end])
        if zlib.crc32(png[offset + 4:end - 4]) != crc:
            raise ValueError("not a whole PNG image: chunk %r has a bad CRC" % kind)
        if kind == b"IEND":
            if length:
                raise ValueError("not a whole PNG image: IEND has data")
            if end != len(png):
                raise ValueError("not a whole PNG image: %d bytes after IEND" % (len(png) - end))
            return
        offset = end


def bounded_png(png: bytes) -> tuple[bytes, dict]:
    """Return ``png`` at most ``MCP_PNG_MAX_BYTES`` long, with its size metadata.

    A PNG under the limit comes back unchanged. A larger one is fitted within
    1280x1280 and shrunk until it fits. The metadata gives ``width`` and
    ``height`` (of the returned image), ``original_width``/``original_height``
    and ``scaled``. Data that is not a whole PNG (no image header, a missing
    or corrupt chunk, pixel data that does not decode, an end chunk that is
    missing, cut short or corrupt, or bytes after it) raises ValueError,
    whatever its size.
    """
    from PIL import Image

    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ValueError("not a PNG image")
    _check_png_chunks(png)
    try:
        with Image.open(io.BytesIO(png), formats=["PNG"]) as source:
            # The chunk CRCs are checked above; decoding the pixels catches
            # image data that is corrupt under correct CRCs.
            source.load()
            image = source.convert("RGB") if len(png) > MCP_PNG_MAX_BYTES else None
    except Exception as exc:
        raise ValueError("not a whole PNG image: %s" % exc) from exc
    if image is None:
        width, height = struct.unpack(">II", png[16:24])
        return png, {"width": width, "height": height,
                     "original_width": width, "original_height": height,
                     "scaled": False}

    original_width, original_height = image.size
    image.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    while True:
        output = io.BytesIO()
        # optimize=True tries every filter at zlib level 9: about 8x slower
        # for ~6% less, and observations wait on it (2.7 s per 1080p frame).
        image.save(output, format="PNG", compress_level=6)
        data = output.getvalue()
        if len(data) <= MCP_PNG_MAX_BYTES:
            return data, {"width": image.width, "height": image.height,
                          "original_width": original_width, "original_height": original_height,
                          "scaled": image.size != (original_width, original_height)}
        # PNG size grows with the pixel count: aim just under the limit.
        factor = min(0.9, max(0.5, (MCP_PNG_MAX_BYTES / len(data)) ** 0.5 * 0.95))
        image = image.resize((max(1, int(image.width * factor)), max(1, int(image.height * factor))),
                             Image.Resampling.LANCZOS)
