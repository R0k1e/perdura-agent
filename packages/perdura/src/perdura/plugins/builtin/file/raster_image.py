"""Raster decoding behind `file.show`: this plugin's one module that loads Pillow.

`FileResource` names this module by reference and the Host resolves it the
first time a raster image is shown, so registering the plugin does not load the
SDK.
"""

from __future__ import annotations

import io
import warnings

from PIL import Image, UnidentifiedImageError


def raster_decode_failure(raw: bytes) -> str | None:
    """Why `raw` is not a decodable raster image, or None when it is one.

    Decodable means Pillow opens the bytes and loads the first frame. An image
    whose header declares more pixels than Pillow's own limit is not decoded.
    """
    limit = Image.MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            # The pixel limit is compared below, so the answer does not depend
            # on how the process filters this warning.
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                width, height = image.size
                if limit is not None and width * height > limit:
                    return (
                        f"image declares {width}x{height} pixels, above the "
                        f"decoder limit of {limit}"
                    )
                image.load()
    except UnidentifiedImageError:
        return "the bytes are not an image the decoder recognises"
    except Image.DecompressionBombError as error:
        return f"image is above the decoder limit: {error}"
    except (OSError, SyntaxError, ValueError) as error:
        return f"image data does not decode: {error}"
    return None


__all__ = ["raster_decode_failure"]
