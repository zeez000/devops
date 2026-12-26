"""Send incidents to a webhook (Discord, Slack, ntfy or your own endpoint)."""
import json
import threading
import urllib.request


def _body(url: str, incident: dict) -> tuple[bytes, str]:
    text = f"[{incident['severity'].upper()}] {incident['type']}: {incident['message']}"
    if "discord.com/" in url or "discordapp.com/" in url:
        return json.dumps({"content": text[:1900]}).encode(), "application/json"
    if "hooks.slack.com/" in url:
        return json.dumps({"text": text}).encode(), "application/json"
    if "ntfy" in url:
        return text.encode(), "text/plain; charset=utf-8"
    return json.dumps({"text": text, "incident": incident}).encode(), "application/json"


def _post(url: str, incident: dict) -> None:
    data, content_type = _body(url, incident)
    request = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": content_type, "User-Agent": "linux-digital-detective"},
    )
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except Exception as exc:  # an alert problem must never stop monitoring
        print(f"[alert] could not send: {type(exc).__name__}")


def send(url: str, incident: dict) -> None:
    if url:
        threading.Thread(target=_post, args=(url, incident), daemon=True).start()
