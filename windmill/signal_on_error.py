"""
Windmill workspace error handler: sends a Signal message via CallMeBot.

Required secret variables (shared read-only with g/error_handler):
  f/spotify_dna/callmebot_apikey
  f/spotify_dna/signal_phone  (phone number with country code, or the Signal
                               UUID CallMeBot linked your API key to)
"""

import html
import re
import urllib.parse
import urllib.request
from typing import Any, Optional

import wmill

APIKEY_VARIABLE = "f/spotify_dna/callmebot_apikey"
PHONE_VARIABLE = "f/spotify_dna/signal_phone"
BASE_URL = "https://app.windmill.dev"
MAX_ERROR_CHARS = 300


def short_error(error: Any) -> Optional[str]:
    if isinstance(error, dict):
        message = error.get("message") or error.get("name")
    else:
        message = error
    if not message:
        return None
    message = str(message).strip()
    return message[:MAX_ERROR_CHARS] + ("..." if len(message) > MAX_ERROR_CHARS else "")


def main(
    workspace_id: str,
    job_id: str,
    path: str,
    is_flow: bool = False,
    started_at: Optional[str] = None,
    email: Optional[str] = None,
    schedule_path: Optional[str] = None,
    error: Any = None,
):
    lines = [f"Windmill: {path} is mislukt"]
    if schedule_path:
        lines.append(f"Schedule: {schedule_path}")
    message = short_error(error)
    if message:
        lines.append(f"Fout: {message}")
    lines.append(f"{BASE_URL}/run/{job_id}?workspace={workspace_id}")
    text = "\n".join(lines)

    query = urllib.parse.urlencode({
        "phone": wmill.get_variable(PHONE_VARIABLE),
        "apikey": wmill.get_variable(APIKEY_VARIABLE),
        "text": text,
    })
    with urllib.request.urlopen(
        f"https://signal.callmebot.com/signal/send.php?{query}", timeout=30
    ) as response:
        body = response.read().decode(errors="replace")
    if "ERROR" in body:
        detail = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(body))).strip()
        raise RuntimeError(f"CallMeBot failed: {detail[:200]}")
    return {"sent": True, "text": text}
