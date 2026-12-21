"""Validated image upload storage for per-guild banners, logos, and bot avatars."""

from __future__ import annotations

import time
from pathlib import Path

import discord

ALLOWED_UPLOAD_SLOTS: tuple[str, ...] = (
    "status_banner",
    "vote_banner",
    "session_banner",
    "shutdown_banner",
    "reminder_banner",
    "ticket_banner",
    "ticket_logo",
    "bot_avatar",
)

DEFAULT_UPLOADS_DIR: Path = Path(__file__).resolve().parent.parent / "data" / "uploads"
MAX_UPLOAD_BYTES: int = 8 * 1024 * 1024  # 8 MB

_ALLOWED_EXTENSIONS: tuple[str, ...] = ("png", "jpg", "gif", "webp")


def detect_image_extension(data: bytes) -> str | None:
    """Detect PNG, JPEG, GIF, or WEBP format from magic bytes."""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_and_save_upload(
    data: bytes,
    filename: str,
    content_type: str | None,
    guild_id: int,
    slot: str,
    *,
    uploads_dir: Path | None = None,
    public_base_url: str | None = None,
    fallback_url: str | None = None,
) -> tuple[str, bytes]:
    """Validate image magic bytes and size (<= 8 MB), save to disk, and return ``(url, data)``."""
    _ = (filename, content_type)

    if slot not in ALLOWED_UPLOAD_SLOTS:
        raise ValueError(f"Unsupported upload slot: {slot!r}")

    if not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0:
        raise ValueError(f"Invalid guild_id: {guild_id!r}")

    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ValueError("Uploaded image data is empty.")

    raw = bytes(data)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(
            f"Uploaded image exceeds maximum size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )

    ext = detect_image_extension(raw)
    if ext is None:
        raise ValueError(
            "Unsupported image format. Only PNG, JPEG, GIF, and WEBP images are allowed."
        )

    base_dir = uploads_dir if uploads_dir is not None else DEFAULT_UPLOADS_DIR
    guild_dir = base_dir / str(guild_id)
    guild_dir.mkdir(parents=True, exist_ok=True)

    # Remove older files for the same slot with a different extension so disk stays tidy.
    for other_ext in _ALLOWED_EXTENSIONS:
        if other_ext != ext:
            stale = guild_dir / f"{slot}.{other_ext}"
            if stale.exists():
                stale.unlink()

    target_path = guild_dir / f"{slot}.{ext}"
    target_path.write_bytes(raw)

    cleaned_base = public_base_url.strip().rstrip("/") if isinstance(public_base_url, str) else ""
    if cleaned_base:
        url = f"{cleaned_base}/uploads/{guild_id}/{slot}.{ext}?v={int(time.time())}"
    else:
        url = fallback_url or ""

    return (url, raw)


async def save_uploaded_attachment(
    attachment: discord.Attachment,
    guild_id: int,
    slot: str,
    *,
    uploads_dir: Path | None = None,
    public_base_url: str | None = None,
) -> tuple[str, bytes]:
    """Download a Discord attachment, validate it, save it to disk, and return ``(url, data)``."""
    reported_size = getattr(attachment, "size", None)
    if isinstance(reported_size, int) and reported_size > MAX_UPLOAD_BYTES:
        raise ValueError(
            f"Uploaded image exceeds maximum size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )

    data = await attachment.read()
    return validate_and_save_upload(
        data,
        getattr(attachment, "filename", "upload"),
        getattr(attachment, "content_type", None),
        guild_id,
        slot,
        uploads_dir=uploads_dir,
        public_base_url=public_base_url,
        fallback_url=getattr(attachment, "url", None),
    )
