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
