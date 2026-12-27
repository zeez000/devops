"""Tell someone. Supports Discord, Slack, ntfy, Telegram and any JSON webhook."""
import json
import threading
import urllib.request

from .config import Settings

WHAT = {"opened": "Container down", "looping": "Restarting over and over", "recovered": "Recovered"}


def message(case: dict, event: str, public_url: str = "") -> str:
    headline = WHAT[event]
    if event == "opened" and case["code"] in ("unhealthy", "health-check-broken", "process-out-of-memory"):
        headline = "Container in trouble"
    lines = [f"{headline}: {case['name']}"]
    if event != "recovered":
        lines.append(f"{case['title']} ({'best guess' if case['confidence'] == 'unsure' else case['confidence']})")
        fixes = case["evidence"]["verdict"]["fix"]
        if fixes:
            lines.append(f"Try: {fixes[0]}")
    if public_url:
        lines.append(f"{public_url}/#case-{case['id']}")
    return "\n".join(lines)


def _post(name: str, url: str, data: bytes, content_type: str) -> None:
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": content_type, "User-Agent": "docker-detective"})
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except Exception as exc:  # never print the URL: it contains the token
        print(f"[alert] {name} failed: {type(exc).__name__} {getattr(exc, 'code', '')}".rstrip())


def requests_for(settings: Settings, case: dict, event: str) -> list[tuple[str, str, bytes, str]]:
    text = message(case, event, settings.public_url)
    out = []
    url = settings.webhook
    if url:
        if "ntfy" in url:
            out.append(("webhook", url, text.encode(), "text/plain; charset=utf-8"))
        else:
            if "discord.com/" in url or "discordapp.com/" in url:
                body = {"content": text[:1900], "allowed_mentions": {"parse": []}}
            elif "hooks.slack.com/" in url:
                body = {"text": text}
            else:
                body = {"event": event, "text": text, "case": {k: v for k, v in case.items() if k != "evidence"}}
            out.append(("webhook", url, json.dumps(body).encode(), "application/json"))
    if settings.telegram_token and settings.telegram_chat:
        out.append(("telegram", f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
                    json.dumps({"chat_id": settings.telegram_chat, "text": text}).encode(), "application/json"))
    return out


def send(settings: Settings, case: dict, event: str) -> None:
    for request in requests_for(settings, case, event):
        threading.Thread(target=_post, args=request, daemon=True).start()
