"""Bot lifecycle webhook notifications (startup, restart, update, shutdown) with GitHub commit links."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from erlc_bot.utils import safe_http_url

logger = logging.getLogger(__name__)

DEFAULT_GITHUB_REPO_URL = "https://github.com/Joeysamf/Vector"
RESTART_WINDOW_SECONDS = 120.0
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GITHUB_REPO_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$")

META_LAST_COMMIT_SHA = "lifecycle_last_commit_sha"
META_LAST_STATE = "lifecycle_last_state"
META_LAST_SHUTDOWN_AT = "lifecycle_last_shutdown_at"


@dataclass(frozen=True)
class CommitInfo:
    sha: str | None = None
    message: str | None = None
    repo_url: str = DEFAULT_GITHUB_REPO_URL

    @property
    def short_sha(self) -> str | None:
        return self.sha[:7] if self.sha else None

    @property
    def commit_url(self) -> str | None:
        if not self.sha or not self.repo_url:
            return None
        return f"{self.repo_url.rstrip('/')}/commit/{self.sha}"

    def compare_url(self, previous_sha: str | None) -> str | None:
        if not previous_sha or not self.sha or not self.repo_url:
            return None
        if previous_sha == self.sha:
            return None
        return f"{self.repo_url.rstrip('/')}/compare/{previous_sha[:7]}...{self.sha[:7]}"


def _resolve_git_dir(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return None
        if raw.lower().startswith("gitdir:"):
            target = raw.split(":", 1)[1].strip()
            resolved = (repo_root / target).resolve()
            if resolved.is_dir():
                return resolved
    return None


def _read_sha_from_git_dir(git_dir: Path) -> str | None:
    head_path = git_dir / "HEAD"
    if not head_path.is_file():
        return None
    try:
        head = head_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not head:
        return None

    if head.startswith("ref:"):
        ref_name = head.split(":", 1)[1].strip()
        ref_file = git_dir / ref_name
        if ref_file.is_file():
            try:
                sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
                if _SHA_RE.fullmatch(sha):
                    return sha.lower()
            except OSError:
                pass
        packed_refs = git_dir / "packed-refs"
        if packed_refs.is_file():
            try:
                for line in packed_refs.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split(None, 1)
                    if len(parts) == 2 and parts[1].strip() == ref_name and _SHA_RE.fullmatch(parts[0]):
                        return parts[0].lower()
            except OSError:
                pass
        return None

    if _SHA_RE.fullmatch(head):
        return head.lower()
    return None


def _read_subject_from_loose_object(git_dir: Path, sha: str) -> str | None:
    if len(sha) < 40:
        return None
    obj_path = git_dir / "objects" / sha[:2] / sha[2:]
    if not obj_path.is_file():
        return None
    try:
        raw = zlib.decompress(obj_path.read_bytes())
    except (OSError, zlib.error):
        return None
    nul_idx = raw.find(b"\x00")
    if nul_idx < 0:
        return None
    body = raw[nul_idx + 1 :].decode("utf-8", errors="replace")
    sep_idx = body.find("\n\n")
    if sep_idx < 0:
        return None
    message = body[sep_idx + 2 :].strip()
    if not message:
        return None
    return message.splitlines()[0].strip()[:200] or None


def _read_subject_from_reflog(git_dir: Path, sha: str) -> str | None:
    log_path = git_dir / "logs" / "HEAD"
    if not log_path.is_file():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if "\t" not in line:
            continue
        meta, note = line.split("\t", 1)
        parts = meta.split()
        if len(parts) < 2 or not parts[1].lower().startswith(sha.lower()):
            continue
        cleaned = note.strip()
        for prefix in ("commit (initial): ", "commit (amend): ", "commit: "):
            if cleaned.startswith(prefix):
                return cleaned[len(prefix) :].strip()[:200] or None
    return None


def _read_git_via_cli(repo_root: Path, sha: str | None) -> tuple[str | None, str | None]:
    resolved_sha = sha
    subject: str | None = None
    try:
        if not resolved_sha:
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0:
                candidate = proc.stdout.strip()
                if _SHA_RE.fullmatch(candidate):
                    resolved_sha = candidate.lower()
        if resolved_sha:
            proc_msg = subprocess.run(
                ["git", "log", "-1", "--pretty=%s", resolved_sha],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc_msg.returncode == 0:
                subject = proc_msg.stdout.strip()[:200] or None
    except (OSError, subprocess.SubprocessError):
        pass
    return resolved_sha, subject


def read_local_git_commit(repo_root: Path | None = None) -> CommitInfo:
    """Resolve current commit SHA, subject, and GitHub URL from env vars or local ``.git``."""
    root = repo_root or Path(__file__).resolve().parent.parent
    raw_repo = (os.getenv("GITHUB_REPO_URL", "") or DEFAULT_GITHUB_REPO_URL).strip()
    repo_url = (safe_http_url(raw_repo) or DEFAULT_GITHUB_REPO_URL).rstrip("/")

    env_sha = (
        os.getenv("GIT_COMMIT_SHA", "").strip()
        or os.getenv("GITHUB_SHA", "").strip()
    )
    sha: str | None = env_sha.lower() if _SHA_RE.fullmatch(env_sha) else None
    message: str | None = os.getenv("GIT_COMMIT_MESSAGE", "").strip()[:200] or None

    git_dir = _resolve_git_dir(root)
    if not sha and git_dir is not None:
        sha = _read_sha_from_git_dir(git_dir)

    if sha and not message and git_dir is not None:
        message = (
            _read_subject_from_loose_object(git_dir, sha)
            or _read_subject_from_reflog(git_dir, sha)
        )

    if (not sha or not message) and git_dir is not None:
        cli_sha, cli_msg = _read_git_via_cli(root, sha)
        sha = sha or cli_sha
        message = message or cli_msg

    return CommitInfo(sha=sha, message=message, repo_url=repo_url)


async def enrich_commit_message(info: CommitInfo) -> CommitInfo:
    """Best-effort fetch of commit subject from GitHub API when only SHA is known."""
    if not info.sha or info.message:
        return info
    match = _GITHUB_REPO_RE.match(info.repo_url)
    if not match:
        return info
    owner, repo = match.group(1), match.group(2)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{info.sha}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as sess:
            async with sess.get(
                api_url,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "Vector-Bot"},
            ) as resp:
                if resp.status != 200:
                    return info
                data = await resp.json()
                commit_obj = data.get("commit") if isinstance(data, dict) else None
                raw_msg = commit_obj.get("message") if isinstance(commit_obj, dict) else None
                if isinstance(raw_msg, str) and raw_msg.strip():
                    subject = raw_msg.strip().splitlines()[0].strip()[:200]
                    return CommitInfo(sha=info.sha, message=subject, repo_url=info.repo_url)
    except Exception:
        logger.debug("Could not fetch commit subject from GitHub API", exc_info=True)
    return info


def classify_startup_event(
    *,
    previous_sha: str | None,
    current_sha: str | None,
    previous_state: str | None,
    last_shutdown_at: float | None,
    now: float | None = None,
) -> tuple[str, str | None]:
    """Classify a bot boot into ``('updated' | 'restarted' | 'online', note)``."""
    now_ts = time.time() if now is None else now
    if previous_sha and current_sha and previous_sha.lower() != current_sha.lower():
        return "updated", None
    if previous_state == "running":
        return "restarted", "Previous session ended unexpectedly or was forcefully restarted."
    if (
        previous_state == "stopped"
        and last_shutdown_at is not None
        and (now_ts - last_shutdown_at) <= RESTART_WINDOW_SECONDS
    ):
        elapsed = max(0, int(round(now_ts - last_shutdown_at)))
        return "restarted", f"Back online {elapsed}s after shutdown."
    return "online", None


def format_uptime(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def build_lifecycle_webhook_payload(
    *,
    event: str,
    commit: CommitInfo,
    bot_name: str,
    bot_id: int | None = None,
    guild_count: int = 0,
    previous_sha: str | None = None,
    uptime_seconds: float | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Build a Discord webhook embed payload for a bot lifecycle event."""
    meta = {
        "online": ("🟢 Bot Online", 0x23A55A, f"**{bot_name}** has turned on and connected to Discord."),
        "restarted": ("🔄 Bot Restarted", 0xF0B232, f"**{bot_name}** has restarted and reconnected to Discord."),
        "updated": ("🚀 Bot Updated", 0x5865F2, f"**{bot_name}** has been updated to a new commit and is back online."),
        "shutdown": ("🔴 Bot Shutting Down", 0xED4245, f"**{bot_name}** is shutting down gracefully."),
    }
    title, color, description = meta.get(
        event,
        ("ℹ️ Bot Status", 0x281F1A, f"**{bot_name}** lifecycle event: `{event}`."),
    )
    if note:
        description = f"{description}\n{note}"

    fields: list[dict[str, Any]] = []
    if commit.sha and commit.commit_url:
        commit_val = f"[`{commit.short_sha}`]({commit.commit_url})"
        if event == "updated" and previous_sha and previous_sha.lower() != commit.sha.lower():
            prev_short = previous_sha[:7]
            prev_url = f"{commit.repo_url.rstrip('/')}/commit/{previous_sha}"
            cmp_url = commit.compare_url(previous_sha)
            commit_val = f"[`{prev_short}`]({prev_url}) → [`{commit.short_sha}`]({commit.commit_url})"
            if cmp_url:
                commit_val += f" • [View Diff]({cmp_url})"
        fields.append({"name": "GitHub Commit", "value": commit_val, "inline": False})
    else:
        fields.append(
            {
                "name": "Repository",
                "value": f"[{commit.repo_url.removeprefix('https://')}]({commit.repo_url})",
                "inline": False,
            }
        )

    if commit.message:
        fields.append({"name": "Commit Message", "value": commit.message[:256], "inline": False})

    fields.append({"name": "Servers", "value": str(guild_count), "inline": True})
    if uptime_seconds is not None:
        fields.append({"name": "Uptime", "value": format_uptime(uptime_seconds), "inline": True})
    if bot_id is not None:
        fields.append({"name": "Bot ID", "value": f"`{bot_id}`", "inline": True})

    embed: dict[str, Any] = {
        "title": title,
        "description": description,
        "color": color,
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if commit.commit_url:
        embed["url"] = commit.commit_url
    return {"embeds": [embed]}


async def send_lifecycle_webhook(
    webhook_url: str | None,
    payload: dict[str, Any],
) -> bool:
    """Deliver a lifecycle webhook payload to Discord; returns True on 2xx."""
    cleaned = safe_http_url(webhook_url or "")
    if not cleaned:
        return False
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as sess:
            async with sess.post(cleaned, json=payload) as resp:
                if 200 <= resp.status < 300:
                    return True
                logger.warning("Lifecycle webhook returned HTTP %s", resp.status)
                return False
    except Exception:
        logger.debug("Lifecycle webhook delivery failed", exc_info=True)
        return False
