"""Small in-memory cache. The server runs one worker, so reading it costs no network trip."""
import json
import threading
import time

MAX_ITEMS = 2000
_items = {}  # key -> (expires_at, json text)
_lock = threading.Lock()


def cache_get(key):
    item = _items.get(key)
    if not item or item[0] < time.time():
        return None
    return json.loads(item[1])


def cache_set(key, value, ttl_seconds=60):
    try:
        raw = json.dumps(value)
    except (TypeError, ValueError):
        return
    with _lock:
        if len(_items) >= MAX_ITEMS:
            _items.clear()
        _items[key] = (time.time() + ttl_seconds, raw)


def cache_delete(key):
    with _lock:
        _items.pop(key, None)
