"""A free Render server sleeps after 15 idle minutes. Calling our own public address stops that."""
import os
import threading
import time

import requests


def _loop(url):
    while True:
        time.sleep(600)
        try:
            requests.get(url, timeout=30)
        except requests.RequestException as e:
            print(f"[KEEP AWAKE] {e}")


def start_keep_awake():
    base = os.environ.get("RENDER_EXTERNAL_URL")  # set by Render itself
    if base:
        threading.Thread(target=_loop, args=(base.rstrip("/") + "/api/health",), daemon=True).start()
