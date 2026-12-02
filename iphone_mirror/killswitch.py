"""Remote kill switch for 4LE Mirror — the owner can disable the app
for every user, anywhere, by flipping one file on GitHub.

How it works: on startup the app fetches kill-switch.json from the repo.
If it says {"disabled": true}, the app shows the message and quits.
If there is no internet, or the file cannot be read, the app works
normally (fail-open) — mirroring stays offline-first.
"""
import json
import logging
import urllib.request

log = logging.getLogger(__name__)

DEFAULT_URL = "https://raw.githubusercontent.com/kshyapk66-collab/iphone-mirror-windows/main/kill-switch.json"


def is_kill_switch_on(settings):
    """Return (disabled, message). Never raises — any failure means OFF."""
    url = (settings.get("kill_switch_url") or DEFAULT_URL).strip()
    if not url:
        return False, ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "4LE-Mirror"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("disabled") is True:
            return True, str(data.get("message") or "4LE Mirror ko admin ne band kar diya hai.")
    except Exception as exc:  # no internet / bad file / timeout — app works normally
        log.debug("kill switch check failed (app stays on): %s", exc)
    return False, ""
