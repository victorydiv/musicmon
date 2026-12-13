"""Ask Navidrome to rescan its library, through its Subsonic API.

API keys need Navidrome 0.65 or later, and starting a scan needs a key that
belongs to an admin user.
"""
import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request

from app import config

log = logging.getLogger("musicmon.navidrome")


class NavidromeError(Exception):
    pass


def enabled() -> bool:
    return bool(config.NAVIDROME_URL and config.NAVIDROME_API_KEY)


def _call(method: str) -> dict:
    # Sent as a form, not in the URL, so the key stays out of access logs.
    form = urllib.parse.urlencode({
        "apiKey": config.NAVIDROME_API_KEY, "v": "1.16.1", "c": "musicmon", "f": "json"}).encode()
    try:
        with urllib.request.urlopen(f"{config.NAVIDROME_URL}/rest/{method}", data=form, timeout=30) as resp:
            reply = json.loads(resp.read())["subsonic-response"]
    except urllib.error.HTTPError as exc:
        raise NavidromeError(f"Navidrome returned an error (HTTP {exc.code}). Check NAVIDROME_URL.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise NavidromeError(f"{config.NAVIDROME_URL} didn't answer like Navidrome. Check NAVIDROME_URL.") from exc
    except OSError as exc:  # includes URLError and timeouts
        reason = getattr(exc, "reason", exc)
        hint = ("Check whether NAVIDROME_URL should start with http:// or https://."
                if isinstance(reason, ssl.SSLError) else "Are both containers on the same Docker network?")
        raise NavidromeError(f"Couldn't reach Navidrome at {config.NAVIDROME_URL} ({reason}). {hint}") from exc

    if reply.get("status") != "ok":
        error = reply.get("error") or {}
        code = error.get("code")
        if code == 44:
            raise NavidromeError("Navidrome rejected the API key. Check NAVIDROME_API_KEY.")
        if code == 50:
            raise NavidromeError("Navidrome only lets admins start a scan. Use an API key from an admin user.")
        if code == 10:
            raise NavidromeError("This Navidrome doesn't accept API keys. They need version 0.65 or later.")
        raise NavidromeError(f"Navidrome said: {error.get('message') or 'unknown error'}")
    return reply.get("scanStatus") or {}


def _summary(status: dict) -> dict:
    return {"scanning": bool(status.get("scanning")), "count": status.get("count", 0),
            "error": status.get("error") or None}


def start_scan() -> dict:
    status = _summary(_call("startScan"))
    log.info("Asked Navidrome to rescan its library")
    return status


def scan_status() -> dict:
    return _summary(_call("getScanStatus"))
