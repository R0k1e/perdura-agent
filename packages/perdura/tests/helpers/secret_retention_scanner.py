"""Reusable byte scanner for credential-retention tests.

Scans files, SQLite databases (including ``-wal``, ``-shm``, and hex blobs from
``iterdump``), and in-memory byte buffers for tracked secrets in raw,
URL-encoded, base64, SMTP ``AUTH PLAIN`` base64, JSON ``\\u00XX``-escaped, and
zlib-compressed forms.
"""

from __future__ import annotations

import base64
import re
import sqlite3
import urllib.parse
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_ZLIB_HEADERS = (b"\x78\x01", b"\x78\x5e", b"\x78\x9c", b"\x78\xda")
_SQL_HEX_BLOB = re.compile(r"X'([0-9A-Fa-f]{16,})'")


@dataclass(frozen=True)
class Needle:
    key_name: str
    encoding: str
    pattern: bytes


@dataclass(frozen=True)
class LeakHit:
    key_name: str
    encoding: str
    place: str
    detail: str


def json_unicode_escape(text: str) -> bytes:
    """Encode ``text`` with ``\\u00XX`` escapes for its first two characters."""
    if len(text) < 2:
        return text.encode("utf-8")
    return f"\\u{ord(text[0]):04x}\\u{ord(text[1]):04x}{text[2:]}".encode()


def build_needles(
    keys: Mapping[str, str], *, mail_user: str | None = None
) -> list[Needle]:
    needles: list[Needle] = []
    for name, secret in keys.items():
        raw = secret.encode("utf-8")
        candidates: list[tuple[str, bytes]] = [
            ("raw", raw),
            ("url", urllib.parse.quote(secret, safe="").encode("utf-8")),
            ("b64", base64.b64encode(raw)),
            ("json_u", json_unicode_escape(secret)),
        ]
        if mail_user is not None and name == "mail_pass":
            auth_plain = base64.b64encode(f"\x00{mail_user}\x00{secret}".encode())
            candidates.append(("smtp_auth_plain_b64", auth_plain))
        seen: set[bytes] = set()
        for encoding, pattern in candidates:
            if len(pattern) >= 8 and pattern not in seen:
                seen.add(pattern)
                needles.append(Needle(name, encoding, pattern))
    return needles


def _extract_zlib_streams(blob: bytes) -> list[bytes]:
    streams: list[bytes] = []
    for header in _ZLIB_HEADERS:
        start = 0
        while True:
            idx = blob.find(header, start)
            if idx < 0:
                break
            try:
                out = zlib.decompressobj().decompress(blob[idx:], 2_000_000)
                if out:
                    streams.append(out)
            except zlib.error:
                pass
            start = idx + 2
    return streams


def scan_bytes(
    blob: bytes,
    *,
    needles: list[Needle],
    place: str,
    detail: str,
    scan_zlib: bool = False,
) -> list[LeakHit]:
    hits: list[LeakHit] = []
    for needle in needles:
        if needle.pattern in blob:
            hits.append(LeakHit(needle.key_name, needle.encoding, place, detail))
    if scan_zlib:
        for inflated in _extract_zlib_streams(blob):
            for needle in needles:
                if needle.pattern in inflated:
                    hits.append(
                        LeakHit(
                            needle.key_name,
                            f"zlib+{needle.encoding}",
                            place,
                            detail,
                        )
                    )
    return hits


def _scan_sqlite_db(db_path: Path, needles: list[Needle], place: str) -> list[LeakHit]:
    hits: list[LeakHit] = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            hits.extend(
                scan_bytes(
                    candidate.read_bytes(),
                    needles=needles,
                    place=place,
                    detail=candidate.name,
                    scan_zlib=True,
                )
            )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for statement in conn.iterdump():
                hits.extend(
                    scan_bytes(
                        statement.encode("utf-8", errors="ignore"),
                        needles=needles,
                        place=place,
                        detail=f"{db_path.name}:dump",
                    )
                )
                for match in _SQL_HEX_BLOB.finditer(statement):
                    hits.extend(
                        scan_bytes(
                            bytes.fromhex(match.group(1)),
                            needles=needles,
                            place=place,
                            detail=f"{db_path.name}:blob",
                            scan_zlib=True,
                        )
                    )
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return hits


def scan_directory(
    root: Path,
    *,
    needles: list[Needle],
    skip_secret_store: bool = True,
) -> list[LeakHit]:
    hits: list[LeakHit] = []
    if not root.exists():
        return hits
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if skip_secret_store and (
            "secret_store" in rel
            or rel.endswith("secrets.db")
            or rel == "secrets/secrets.json"
        ):
            continue
        if path.suffix in {".db", ".sqlite", ".sqlite3"}:
            hits.extend(_scan_sqlite_db(path, needles, place=rel))
        elif path.name.endswith(("-wal", "-shm")):
            hits.extend(
                scan_bytes(
                    path.read_bytes(),
                    needles=needles,
                    place=rel,
                    detail=path.name,
                    scan_zlib=True,
                )
            )
        else:
            hits.extend(
                scan_bytes(
                    path.read_bytes(),
                    needles=needles,
                    place=rel,
                    detail=path.name,
                    scan_zlib=path.suffix in {".cloudpickle", ".pkl", ".bin"},
                )
            )
    return hits


def prove_scanner(tmp_path: Path, marker_key: str) -> None:
    """Prove the scanner catches raw, URL, base64, JSON-escaped, and zlib WAL/DB."""
    proof_dir = tmp_path / "scanner-proof"
    proof_dir.mkdir(parents=True, exist_ok=True)
    needles = build_needles({"proof": marker_key})

    (proof_dir / "raw.log").write_text(f"token={marker_key}\n", encoding="utf-8")
    (proof_dir / "url.log").write_text(
        urllib.parse.quote(marker_key, safe=""), encoding="utf-8"
    )
    (proof_dir / "b64.log").write_text(
        base64.b64encode(marker_key.encode("utf-8")).decode("ascii"),
        encoding="utf-8",
    )
    (proof_dir / "json.log").write_bytes(json_unicode_escape(marker_key))

    db_path = proof_dir / "compressed.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE blobs (payload BLOB)")
        conn.execute(
            "INSERT INTO blobs VALUES (?)",
            (zlib.compress(marker_key.encode("utf-8")),),
        )
        conn.commit()
        hits = scan_directory(proof_dir, needles=needles, skip_secret_store=False)
    finally:
        conn.close()

    found_encodings = {hit.encoding for hit in hits if hit.key_name == "proof"}
    assert {"raw", "url", "b64", "json_u", "zlib+raw"} <= found_encodings, (
        f"Scanner missed encodings: {found_encodings}"
    )


def scan_retention_surfaces(
    store_root: Path,
    *,
    needles: list[Needle],
    prompts: list[str],
    surfaces: list[tuple[str, str]],
) -> list[LeakHit]:
    """Scan an instance tree, captured model prompts, and collected text surfaces."""
    hits: list[LeakHit] = [
        hit
        for hit in scan_directory(store_root, needles=needles, skip_secret_store=True)
        if not (hit.key_name == "api_token" and hit.place == "_instance/api-token")
    ]
    for index, prompt in enumerate(prompts):
        hits.extend(
            scan_bytes(
                prompt.encode("utf-8"),
                needles=needles,
                place="model_prompt",
                detail=f"prompt-{index}",
            )
        )
    for surface_name, text in surfaces:
        hits.extend(
            scan_bytes(
                text.encode("utf-8"),
                needles=needles,
                place=surface_name,
                detail=surface_name,
            )
        )
    return hits


__all__ = [
    "LeakHit",
    "Needle",
    "build_needles",
    "json_unicode_escape",
    "prove_scanner",
    "scan_bytes",
    "scan_directory",
    "scan_retention_surfaces",
]
