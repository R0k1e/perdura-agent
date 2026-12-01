"""Safe, exclusive ZIP artifact writing shared by offline exporters."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from perdura.primitive.durable_io import PublicationMode, ensure_directory, staged_file


def write_zip_exclusive(
    output_path: Path, files: Mapping[str, bytes | Iterable[bytes]]
) -> Path:
    """Write a ZIP without replacing an existing destination."""

    output_path = output_path.resolve(strict=False)
    ensure_directory(output_path.parent)
    if output_path.exists():
        raise FileExistsError(output_path)

    with staged_file(
        output_path, permissions=0o600, mode=PublicationMode.EXCLUSIVE
    ) as stream:
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            for relative_path, content in files.items():
                member = Path(relative_path)
                if member.is_absolute() or ".." in member.parts:
                    raise ValueError(
                        f"ZIP member path escapes archive root: {relative_path!r}"
                    )
                with archive.open(
                    relative_path, "w", force_zip64=True
                ) as member_stream:
                    chunks = (content,) if isinstance(content, bytes) else content
                    for chunk in chunks:
                        member_stream.write(chunk)
    return output_path


__all__ = ["write_zip_exclusive"]
