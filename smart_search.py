"""Forgiving listing search: several words, plurals, similar words, typos and price limits.

Scoring is done in memory on a small cached index, so typing does not hit the database on every key.
"""
import re
from difflib import SequenceMatcher

STOP = {"a", "an", "the", "i", "me", "my", "for", "of", "to", "in", "on", "and", "or", "with", "want",
        "need", "looking", "look", "find", "get", "buy", "someone", "who", "can", "please", "some"}

GROUPS = [
    {"phone", "mobile", "smartphone", "iphone", "android"},
    {"laptop", "computer", "pc", "notebook", "macbook"},
    {"website", "web", "site", "webpage"},
    {"app", "application"},
    {"developer", "programmer", "coder", "development", "programming", "coding"},
    {"design", "designer", "graphic", "graphics"},
    {"logo", "brand", "branding"},
    {"writer", "writing", "content", "copywriting", "copywriter"},
    {"video", "editor", "editing"},
    {"cloth", "clothes", "clothing", "wear", "fashion", "dress"},
    {"shoe", "sneaker", "footwear"},
    {"bag", "handbag", "backpack"},
    {"headphone", "earphone", "earpod", "airpod", "earbud", "headset"},
    {"tailor", "tailoring", "sewing", "seamstress"},
    {"marketing", "marketer", "advert", "advertising", "ads", "promotion"},
    {"sofa", "couch", "chair", "furniture"},
    {"fix", "repair", "bug", "maintenance"},
]

PRICE_RE = re.compile(
    r"\b(under|below|less than|max|over|above|more than|from)\s*(?:ngn|n|₦|\$)?\s*(\d[\d,]*(?:\.\d+)?)\s*(k|m)?\b")


def words(text):
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def stem(word):
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ses", "xes", "ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def parse_query(text):
    """Returns (words to match, lowest price, highest price)."""
    text = (text or "").lower()
    low = high = None
    for match in PRICE_RE.finditer(text):
        value = float(match.group(2).replace(",", "")) * {"k": 1000, "m": 1000000}.get(match.group(3), 1)
        if match.group(1) in ("under", "below", "less than", "max"):
            high = value
        else:
            low = value
    text = PRICE_RE.sub(" ", text)
    found = words(text)
    kept = [w for w in found if w not in STOP] or found
    return kept[:8], low, high


def _similar_words(word):
    base = stem(word)
    out = set()
    for group in GROUPS:
        if base in group or word in group:
            out |= group
    out.discard(base)
    out.discard(word)
    return out


def _word_score(word, field_words):
    """How well one typed word matches one field. 0 means not at all."""
    base = stem(word)
    best = 0.0
    for other in field_words:
        other_base = stem(other)
        if other_base == base:
            return 1.0
        if len(base) >= 3 and other.startswith(base):
            best = max(best, 0.8)
        elif len(base) >= 5 and base in other:
            best = max(best, 0.6)
        elif best < 0.55 and len(base) >= 4 and abs(len(other_base) - len(base)) <= 2 and other_base[0] == base[0]:
            if SequenceMatcher(None, base, other_base).ratio() >= 0.72:
                best = 0.55
    return best


FIELDS = (("title", 10), ("category", 5), ("seller", 6), ("description", 3))


def score_item(item_words, query_words):
    """(number of typed words matched, score)."""
    matched, total = 0, 0.0
    for word in query_words:
        best = 0.0
        similar = {stem(w) for w in _similar_words(word)}
        for field, weight in FIELDS:
            best = max(best, weight * _word_score(word, item_words[field]))
            if similar and any(stem(w) in similar for w in item_words[field]):
                best = max(best, weight * 0.45)
        if best:
            matched += 1
            total += best
    return matched, total


def rank(index, query, prices=True):
    """index: list of dicts with id, price, title, category, seller, description (newest first).
    Returns matching ids, best first."""
    if prices:
        query_words, low, high = parse_query(query)
    else:
        low = high = None
        found = words(query)
        query_words = ([w for w in found if w not in STOP] or found)[:8]
    pool = [i for i in index
            if (low is None or i.get("price", 0) >= low) and (high is None or i.get("price", 0) <= high)]
    if not query_words:
        return [i["id"] for i in pool]
    scored = []
    for position, item in enumerate(pool):
        item_words = {field: words(item.get(field)) for field, _ in FIELDS}
        matched, total = score_item(item_words, query_words)
        if matched:
            scored.append((-matched, -total, position, item["id"]))
    if not scored:
        return []
    scored.sort()
    # When some listings match every word, leave out the ones that only match a few.
    most = -scored[0][0]
    return [entry[3] for entry in scored if -entry[0] == most]
