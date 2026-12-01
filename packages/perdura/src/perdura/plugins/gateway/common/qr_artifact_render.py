"""Shared QR artifact rendering for gateway QR-login providers.

Both the Weixin (iLink) and Feishu onboarding flows hand the operator a QR the
user scans with their phone. Rendering a scannable vector image is one piece of
knowledge and must live in one place (DRY): this helper turns a QR payload into
an ``.svg`` file under a provider-owned directory and returns its path. SVG keeps
the dependency surface at stdlib + the already-declared ``qrcode`` package — no
raster backend (Pillow / pypng) is required, and the artifact opens in any
browser for scanning in headless environments.
"""

from __future__ import annotations

from pathlib import Path

import qrcode
import qrcode.image.svg as qrcode_svg
from perdura.primitive.durable_io import make_directories

QR_ARTIFACT_FILENAME = "qr.svg"


def write_qr_artifact(content: str, *, directory: Path) -> str:
    """Render *content* as a scannable QR SVG under *directory*.

    Args:
        content: The QR payload (the verification URL the user scans). Must be
            non-empty — an empty payload yields an unscannable artifact and is a
            programming error at the call site.
        directory: Provider-owned directory the artifact is written under. Created
            (with parents) when absent.

    Returns:
        The absolute path to the written ``.svg`` artifact, as a string.
    """
    if not content:
        raise ValueError(
            "write_qr_artifact: content must be a non-empty QR payload "
            f"(directory={directory!s})"
        )
    make_directories(directory)
    path = directory / QR_ARTIFACT_FILENAME
    image = qrcode.make(content, image_factory=qrcode_svg.SvgImage)
    with path.open("wb") as handle:
        image.save(handle)
    return str(path)
