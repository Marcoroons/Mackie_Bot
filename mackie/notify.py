"""Phone alerts through ntfy (https://ntfy.sh): free, no account, an app for iPhone and Android.

Set NTFY_TOPIC on Railway to a long random name and subscribe to the same name in the ntfy app. Anyone who knows the
topic name can read its alerts, so the alerts only say that something is waiting and link to the app, never the details.
APP_URL (your Vercel address) makes tapping an alert open the right page.
"""
import os
import urllib.request


def notify(title, message, page="claude"):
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
