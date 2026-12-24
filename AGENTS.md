---
description: Automatically draft server-owner update notices in /admin/updates after notable bot updates.
---

# Auto-Generate Server-Owner Update Notice Drafts

Whenever you complete a user-facing update, new feature, slash command change, or significant bug fix for `erlc-bot`:

1. Queue a pending update notice draft into `data/bot.db` so the bot owner can review and approve it in one click at `https://vector.joeysamf.dev/admin/updates`:
   ```bash
   /home/joey/.venv/bin/python -m erlc_bot.update_drafts \
     --title "<Short update title or version>" \
     --preview "<Bullet-point preview of what changed for server owners/users>" \
     --action "<Any /setup, /customize, permission, or config steps server owners need to take (omit or leave empty if none)>"
   ```
2. Skip queuing a draft for tiny internal/owner-only tweaks (like `.gitignore`, CI lint fixes, or private `/admin` panel-only changes) unless the user asks for one.
3. Mention in your final reply that a pending update notice draft is ready for approval at `https://vector.joeysamf.dev/admin/updates`.

# Verify GitHub Actions CI After Every Push

Whenever you push commits to GitHub for this repository:

1. Run `ruff check erlc_bot tests`, `mypy erlc_bot`, and `pytest -q` locally before pushing.
2. After `git push`, check the resulting GitHub Actions workflow run via `https://api.github.com/repos/Joeysamf/Vector/actions/runs?per_page=1` until `status == "completed"`.
3. If `conclusion != "success"`, inspect the failing job/step, fix the issue, re-push, and verify the new CI run passes before finishing.

# Ask Before Pushing Code Updates

Whenever the user asks you to update code in this repository (and has not already asked you to push):

1. After finishing and verifying the requested code changes, always ask the user at the end of your reply whether they want you to push the updates to GitHub.
