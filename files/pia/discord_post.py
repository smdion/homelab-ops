"""Post the Discord embed of tasks/common/notify.yaml from a script that runs outside Ansible.

Used by pia_wg_rotate.py, pia_port_forward.py and files/sonarr/alton_brown_sync.py on liberty. Their User Scripts jobs
(vars/configs/user_scripts/) copy this file and filter_plugins/discord_embed.py (Discord's size limits, the same filter
notify.yaml applies before every post; pure Python) next to them. Same shape as every other Ansible alert:
"{name} {operation}" title, "Status — detail" description, the host as author, colors and images from group_vars via
"discord" in the script's config.
"""

import json
import urllib.request
from datetime import datetime, timezone

from discord_embed import discord_embed_limits


def build(style, title, status, detail, fields):
    """The webhook payload. fields: (name, value, inline) tuples; status "successful" = success color, else failure.

    The embed is clamped to Discord's limits (discord_embed_limits), so a long error text can never make Discord
    refuse the whole post.
    """
    icon = style.get("icon", "")
    embed = {
        "title": title,
        "description": f"{status.capitalize()} — {detail}",
        "color": int(style["color_success"] if status == "successful" else style["color_failure"]),
        "fields": [{"name": n, "value": v, "inline": i} for n, v, i in fields],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "author": {"name": style.get("author", "liberty"), "icon_url": icon},
        "thumbnail": {"url": style.get("thumbnail", "")},
    }
    return {"username": "Ansible Bot", "avatar_url": icon, "embeds": [discord_embed_limits(embed)]}


def post(style, title, status, detail, fields, agent):
    """Post the embed. Returns None when sent or when no webhook is configured, else the error text.

    Never raises: an alert must not be the reason the script that sends it fails.
    """
    style = style or {}
    if not style.get("webhook_id"):
        return None
    url = f"https://discord.com/api/webhooks/{style['webhook_id']}/{style['webhook_token']}"
    try:
        payload = build(style, title, status, detail, fields)
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": agent})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:  # any failure, see the docstring
        return str(exc)
    return None
