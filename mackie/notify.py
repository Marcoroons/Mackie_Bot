"""Tell marco something happened: on Telegram when it's connected (full details, it's his private chat), otherwise
through ntfy (https://ntfy.sh) when NTFY_TOPIC is set.

ntfy topics are readable by anyone who knows the name, so ntfy alerts only say that something happened and link to the
app, never the details. APP_URL (your Vercel address) makes tapping an alert open the right page.
"""
import os
import urllib.request


def notify(title, message, page="claude", detail=None, buttons=None, store=None):
    """title/message: the short, detail-free version. detail: the full text for Telegram. buttons: Telegram only."""
    if store is not None:
        from .telegram import send

        if send(store, f"{title}\n\n{detail or message}", buttons):
            return True
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Tags": "chart_with_upwards_trend"}
    app = os.environ.get("APP_URL", "").rstrip("/")
    if app:
        headers["Click"] = f"{app}/#{page}"
    try:
        req = urllib.request.Request(f"{server}/{topic}", data=message.encode(), headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=10).close()
        return True
    except Exception as e:  # an alert is never worth failing a trade decision over
        print(f"phone alert failed: {e}")
        return False
