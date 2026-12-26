from datetime import datetime, timedelta
from flask import Blueprint, request, jsonify, g
from cloud_storage import upload_image

import models
from database import SessionLocal
from auth import require_auth
from serializers import listing_to_dict
from geolocation import get_client_country, currency_for_country
from cache import cache_get, cache_set
from sqlalchemy import func
from smart_search import rank

listings_bp = Blueprint("listings", __name__, url_prefix="/api/listings")

ROLE_FOR_KIND = {"gig": "freelancer", "product": "vendor", "request": "buyer", "hiring": "buyer"}
EDITABLE_KINDS = {"product", "request", "gig", "hiring"}


SEARCH_KINDS = ("gig", "product", "request")


def _live_listings(db, kind, category, viewer_country):
    """The query for listings a visitor may see in one tab."""
    cutoff = datetime.utcnow() - timedelta(days=6)
    # Requests tab shows both plain requests and recruiter hiring posts,
    # mixed together (hiring posts are visually tagged on the frontend).
    kind_filter = models.Listing.kind.in_(["request", "hiring"]) if kind == "request" else models.Listing.kind == kind
    query = db.query(models.Listing).filter(
        kind_filter, models.Listing.status == "active"
    )
    query = query.filter(
        (models.Listing.sold_at.is_(None)) | (models.Listing.sold_at > cutoff)
    )
    if category:
        query = query.filter(models.Listing.category == category)

    # Country filtering applies only to Products. Gigs (freelancers) and
    # Requests (buyers) stay fully global regardless of viewer location.
    if kind == "product" and viewer_country:
        query = query.join(models.User, models.User.id == models.Listing.seller_id).filter(
            models.User.country == viewer_country
        )
    return query


def _search_index(db, kind, category, viewer_country):
    """The searchable text of the newest listings in a tab, kept for a short while."""
    key = f"searchindex:{kind}:{category}:{viewer_country or ''}"
    index = cache_get(key)
    if index is not None:
        return index
    rows = (
        _live_listings(db, kind, category, viewer_country)
        .with_entities(
            models.Listing.id, models.Listing.seller_id, models.Listing.title,
            models.Listing.description, models.Listing.category, models.Listing.price,
        )
        .order_by(models.Listing.created_at.desc())
        .limit(800)
        .all()
    )
    seller_ids = {r.seller_id for r in rows}
    names = {}
    if seller_ids:
        for u in db.query(models.User.id, models.User.full_name, models.User.username).filter(models.User.id.in_(seller_ids)).all():
            names[u.id] = f"{u.full_name or ''} {u.username or ''}"
    index = [
        {
            "id": r.id, "title": r.title, "category": r.category, "price": float(r.price or 0),
            "description": (r.description or "")[:600], "seller": names.get(r.seller_id, ""),
        }
        for r in rows
    ]
    cache_set(key, index, ttl_seconds=45)
    return index


@listings_bp.get("")
def get_listings():
    kind = request.args.get("type", "gig")
    search = request.args.get("search", "").strip()[:80]
    category = request.args.get("category", "")
    limit = int(request.args.get("limit", 40))
    offset = int(request.args.get("offset", 0))

    viewer_country = get_client_country()

    cache_key = f"listings:{kind}:{search.lower()}:{category}:{limit}:{offset}:{viewer_country or ''}"
    cached = cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    db = SessionLocal()
    try:
        elsewhere = {}
        if search:
            ids = rank(_search_index(db, kind, category, viewer_country), search)
            total = len(ids)
            page = ids[offset:offset + limit]
            found = {r.id: r for r in db.query(models.Listing).filter(models.Listing.id.in_(page), models.Listing.status == "active").all()} if page else {}
            rows = [found[i] for i in page if i in found]
            if not ids:
                # Nothing in this tab: say where else there are matches.
                for other in SEARCH_KINDS:
                    if other != kind:
                        count = len(rank(_search_index(db, other, "", viewer_country), search))
                        if count:
                            elsewhere[other] = count
        else:
            query = _live_listings(db, kind, category, viewer_country)
            total = query.count()
            rows = query.order_by(models.Listing.created_at.desc()).offset(offset).limit(limit).all()

        seller_ids = {r.seller_id for r in rows}
        sellers = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(seller_ids)).all()} if seller_ids else {}
        results = []
        for row in rows:
            seller = sellers.get(row.seller_id)
            if seller:
                results.append(listing_to_dict(row, seller, viewer_country=viewer_country))

        payload = {"listings": results, "total": total, "elsewhere": elsewhere}
        cache_set(cache_key, payload, ttl_seconds=45)
        return jsonify(payload)
    finally:
        db.close()


@listings_bp.get("/feed")
@require_auth
def get_personalized_feed():
    """
    Category-matched feed: scores listings higher when their category matches
    the viewer's own categories, and higher still when they also come from a
    connection. Click/view-based personalization is a future addition — this
    is the category-match v1.
    """
    kind = request.args.get("type", "request")
    limit = min(int(request.args.get("limit", 20)), 50)

    db = g.db
    me = g.current_user
    viewer_categories = set(me.categories or [])

    accepted = (
        db.query(models.Connection)
        .filter(
            models.Connection.status == "accepted",
            (models.Connection.requester_id == me.id) | (models.Connection.recipient_id == me.id),
        )
        .all()
    )
    connection_ids = {
        (c.recipient_id if c.requester_id == me.id else c.requester_id) for c in accepted
    }

    cutoff = datetime.utcnow() - timedelta(days=6)
    feed_kind_filter = models.Listing.kind.in_(["request", "hiring"]) if kind == "request" else models.Listing.kind == kind
    candidates = (
        db.query(models.Listing)
        .filter(feed_kind_filter, models.Listing.status == "active")
        .filter((models.Listing.sold_at.is_(None)) | (models.Listing.sold_at > cutoff))
        .order_by(models.Listing.created_at.desc())
        .limit(150)
        .all()
    )

    if not candidates:
        return jsonify({"listings": []})

    listing_ids = [c.id for c in candidates]
    comment_counts = dict(
        db.query(models.Comment.listing_id, func.count(models.Comment.id))
        .filter(models.Comment.listing_id.in_(listing_ids))
        .group_by(models.Comment.listing_id)
        .all()
    )

    interest_weights = me.interest_weights or {}

    def score(listing):
        category_match = listing.category in viewer_categories
        interest_score = interest_weights.get(listing.category, 0)
        from_connection = listing.seller_id in connection_ids

        total = 0
        if category_match:
            total += 2
        total += min(interest_score, 10)  # cap so one heavily-viewed category can't fully dominate
        if from_connection and (category_match or interest_score > 0):
            total += 3
        return total

    scored = sorted(candidates, key=lambda l: (score(l), l.created_at), reverse=True)
    top = scored[:limit]

    seller_ids = {r.seller_id for r in top}
    sellers = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(seller_ids)).all()} if seller_ids else {}
    results = []
    for row in top:
        seller = sellers.get(row.seller_id)
        if not seller:
            continue
        d = listing_to_dict(row, seller)
        d["comment_count"] = comment_counts.get(row.id, 0)
        results.append(d)

    return jsonify({"listings": results})


@listings_bp.get("/mine")
@require_auth
def get_my_listings():
    db = SessionLocal()
    try:
        rows = (
            db.query(models.Listing)
            .filter(models.Listing.seller_id == g.current_user.id)
            .order_by(models.Listing.created_at.desc())
            .all()
        )
        results = [listing_to_dict(row, g.current_user) for row in rows]
        return jsonify({"listings": results, "total": len(results)})
    finally:
        db.close()


def _bump_interest(user, category, weight):
    if not category:
        return
    weights = dict(user.interest_weights or {})
    weights[category] = weights.get(category, 0) + weight
    user.interest_weights = weights


@listings_bp.post("/<int:listing_id>/track-view")
@require_auth
def track_listing_view(listing_id):
    db = g.db
    listing = db.query(models.Listing).filter(models.Listing.id == listing_id).first()
    if not listing:
        return jsonify({"success": True})  # silently no-op, this is a fire-and-forget signal
    _bump_interest(g.current_user, listing.category, 1)
    db.commit()
    return jsonify({"success": True})


@listings_bp.get("/<int:listing_id>")
def get_listing(listing_id):
    viewer_country = get_client_country()
    db = SessionLocal()
    try:
        row = db.query(models.Listing).filter(models.Listing.id == listing_id).first()
        if not row:
            return jsonify({"detail": "This listing doesn't exist"}), 404
        seller = db.query(models.User).filter(models.User.id == row.seller_id).first()
        if not seller:
            return jsonify({"detail": "This listing doesn't exist"}), 404
        return jsonify(listing_to_dict(row, seller, viewer_country=viewer_country))
    finally:
        db.close()


def _create_listing(kind, required_fields):
    db = SessionLocal()
    try:
        expected_role = ROLE_FOR_KIND[kind]
        if g.current_user.role != expected_role:
            return jsonify({"detail": f"Only {expected_role}s can post this"}), 403

        if kind == "hiring":
            is_recruiter = (g.current_user.onboarding_extra or {}).get("buyer_freelancer_type") == "Recruiter — hiring for a company"
            if not is_recruiter:
                return jsonify({"detail": "Only recruiters can post hiring listings"}), 403

        data = request.get_json(force=True) or {}
        for field in required_fields:
            if field not in data or data[field] in (None, ""):
                return jsonify({"detail": f"{field} is required"}), 422

        images = data.get("images", [])
        if not isinstance(images, list):
            images = []
        images = [str(u) for u in images if isinstance(u, str)][:6]

        seller_country = g.current_user.country
        local_currency = currency_for_country(seller_country) if seller_country else "NGN"
        requested_currency = (data.get("currency") or "").upper().strip()
        currency = requested_currency if requested_currency in (local_currency, "USD") else local_currency

        listing = models.Listing(
            seller_id=g.current_user.id,
            kind=kind,
            title=data["title"],
            description=data["description"],
            category=data["category"],
            price=data.get("price", 0),
            currency=currency,
            images=images,
        )
        if kind == "gig":
            listing.delivery_days = data.get("delivery_days", 1)
        elif kind == "product":
            listing.condition_status = data.get("condition", "new")
            listing.stock = data.get("stock", 0)
        elif kind == "request":
            deadline_str = data.get("deadline")
            if deadline_str:
                try:
                    listing.deadline = datetime.fromisoformat(deadline_str)
                except ValueError:
                    pass

        db.add(listing)
        db.commit()
        db.refresh(listing)
        return jsonify({"success": True, "id": listing.id})
    finally:
        db.close()


@listings_bp.post("/gigs")
@require_auth
def create_gig():
    return _create_listing("gig", ["title", "description", "category"])


@listings_bp.post("/products")
@require_auth
def create_product():
    return _create_listing("product", ["title", "description", "category"])


@listings_bp.post("/requests")
@require_auth
def create_request():
    return _create_listing("request", ["title", "description", "category"])


@listings_bp.post("/hiring")
@require_auth
def create_hiring():
    return _create_listing("hiring", ["title", "description", "category"])


def _get_owned_listing(db, listing_id):
    listing = db.query(models.Listing).filter(models.Listing.id == listing_id).first()
    if not listing:
        return None, jsonify({"detail": "This listing doesn't exist"}), 404
    if listing.kind not in EDITABLE_KINDS:
        return None, jsonify({"detail": "This listing type can't be edited here"}), 403
    if listing.seller_id != g.current_user.id:
        return None, jsonify({"detail": "You don't own this listing"}), 403
    return listing, None, None


@listings_bp.put("/<int:listing_id>")
@require_auth
def update_listing(listing_id):
    db = g.db
    listing, err_resp, err_code = _get_owned_listing(db, listing_id)
    if listing is None:
        return err_resp, err_code

    data = request.get_json(force=True) or {}

    if "title" in data and data["title"]:
        listing.title = data["title"][:255]
    if "description" in data and data["description"]:
        listing.description = data["description"]
    if "category" in data and data["category"]:
        listing.category = data["category"]
    if "price" in data:
        listing.price = data.get("price", 0)
    if "currency" in data:
        seller_country = g.current_user.country
        local_currency = currency_for_country(seller_country) if seller_country else "NGN"
        requested_currency = (data.get("currency") or "").upper().strip()
        if requested_currency in (local_currency, "USD"):
            listing.currency = requested_currency
    if "images" in data and isinstance(data["images"], list):
        listing.images = [str(u) for u in data["images"] if isinstance(u, str)][:6]

    if listing.kind == "gig":
        if "delivery_days" in data:
            listing.delivery_days = data.get("delivery_days", 1)
    elif listing.kind == "product":
        if "condition" in data:
            listing.condition_status = data["condition"]
        if "stock" in data:
            listing.stock = data.get("stock", 0)
    elif listing.kind == "request":
        if "deadline" in data:
            deadline_str = data.get("deadline")
            if deadline_str:
                try:
                    listing.deadline = datetime.fromisoformat(deadline_str)
                except ValueError:
                    pass
            else:
                listing.deadline = None

    db.commit()
    db.refresh(listing)
    return jsonify(listing_to_dict(listing, g.current_user))


@listings_bp.delete("/<int:listing_id>")
@require_auth
def delete_listing(listing_id):
    db = g.db
    listing, err_resp, err_code = _get_owned_listing(db, listing_id)
    if listing is None:
        return err_resp, err_code

    db.delete(listing)
    db.commit()
    return jsonify({"success": True})


@listings_bp.post("/<int:listing_id>/mark-sold")
@require_auth
def mark_sold(listing_id):
    db = g.db
    listing, err_resp, err_code = _get_owned_listing(db, listing_id)
    if listing is None:
        return err_resp, err_code
    if listing.kind != "product":
        return jsonify({"detail": "Only products can be marked as sold"}), 422

    listing.sold_at = datetime.utcnow()
    db.commit()
    db.refresh(listing)
    return jsonify(listing_to_dict(listing, g.current_user))


ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


def _allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS


@listings_bp.post("/upload-images")
@require_auth
def upload_images():
    files = request.files.getlist("images")
    if not files:
        return jsonify({"detail": "No images provided"}), 422

    urls = []
    for f in files[:6]:
        if not f or not f.filename or not _allowed_file(f.filename):
            continue
        urls.append(upload_image(f, folder="creet/listings"))

    if not urls:
        return jsonify({"detail": "No valid images (allowed: jpg, jpeg, png, webp)"}), 422

    return jsonify({"urls": urls})
