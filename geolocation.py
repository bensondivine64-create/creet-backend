import threading
import time

import requests
from flask import request

_ip_country_cache = {}
_failed_until = {}

COUNTRY_CURRENCY = {
    "Nigeria": "NGN",
    "United States": "USD",
    "United Kingdom": "GBP",
    "Ghana": "GHS",
    "Kenya": "KES",
    "South Africa": "ZAR",
    "Canada": "CAD",
    "Germany": "EUR",
    "France": "EUR",
    "India": "INR",
}


def get_client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr


def get_country_for_ip(ip):
    if not ip or ip.startswith("127.") or ip == "::1":
        return None
    if ip in _ip_country_cache:
        return _ip_country_cache[ip]
    # a failed lookup is not repeated for 10 minutes, so it cannot slow every page
    if time.time() < _failed_until.get(ip, 0):
        return None
    try:
        resp = requests.get(f"https://ipapi.co/{ip}/json/", timeout=1.5)
        data = resp.json()
        country = data.get("country_name")
        if country:
            _ip_country_cache[ip] = country
        else:
            _failed_until[ip] = time.time() + 600
        return country
    except Exception:
        _failed_until[ip] = time.time() + 600
        return None


# Render sits behind Cloudflare, which can tell us the country for free
COUNTRY_CODES = {
    "NG": "Nigeria", "US": "United States", "GB": "United Kingdom", "GH": "Ghana", "KE": "Kenya",
    "ZA": "South Africa", "CA": "Canada", "DE": "Germany", "FR": "France", "IN": "India",
}
_looking = {}  # ip -> thread already asking


def get_client_country():
    try:
        known = COUNTRY_CODES.get(request.headers.get("CF-IPCountry", ""))
        if known:
            return known
        ip = get_client_ip()
        if ip in _ip_country_cache:
            return _ip_country_cache[ip]
        thread = _looking.get(ip)
        if not thread or not thread.is_alive():
            thread = _looking[ip] = threading.Thread(target=get_country_for_ip, args=(ip,), daemon=True)
            thread.start()
        thread.join(0.3)  # wait a moment at most; the answer is kept for next time
        if len(_looking) > 500:
            _looking.clear()
        return _ip_country_cache.get(ip)
    except Exception:
        return None


def currency_for_country(country):
    return COUNTRY_CURRENCY.get(country, "USD")
