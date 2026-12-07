"""Frontend HTTP gateway for Bazar.com."""

import hmac
import os
from collections import OrderedDict
from itertools import cycle
from threading import Lock

import requests
from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException
from urllib.parse import quote

app = Flask(__name__)

CATALOG_URL = os.environ.get(
    "CATALOG_URL", "http://localhost:5001"
).rstrip("/")
ORDER_URL = os.environ.get(
    "ORDER_URL", "http://localhost:5002"
).rstrip("/")


def replica_urls(variable):
    """Read a comma-separated list of backend addresses."""
    return tuple(
        url.strip().rstrip("/")
        for url in os.environ.get(variable, "").split(",")
        if url.strip()
    )


catalog_replicas = cycle(enumerate(replica_urls("CATALOG_URLS"), start=1))
order_replicas = cycle(enumerate(replica_urls("ORDER_URLS"), start=1))
replica_lock = Lock()


CACHE_ENABLED = os.environ.get("CACHE_ENABLED", "0") == "1"
INFO_CACHE_LIMIT = 128
info_cache = OrderedDict()
info_cache_lock = Lock()
cache_update_token = os.environ.get("CACHE_UPDATE_TOKEN", "")
book_updates = {}
cache_generation = 0


def fail(code, message, status):
    """Return a consistent JSON error."""
    return jsonify({
        "error": {"code": code, "message": message}
    }), status


def forward(method, base_url, path, success_status):
    """Forward once, preserving valid JSON responses and errors."""
    try:
        response = requests.request(
            method,
            f"{base_url}{path}",
            timeout=12,
            allow_redirects=False,
        )
    except requests.Timeout:
        return fail("UPSTREAM_TIMEOUT", "Backend request timed out.", 504)
    except requests.RequestException:
        return fail(
            "SERVICE_UNAVAILABLE", "Backend service is unavailable.", 503
        )

    try:
        body = response.json()
    except ValueError:
        return fail(
            "INVALID_UPSTREAM_RESPONSE", "Backend returned invalid JSON.", 502
        )

    if response.status_code == success_status:
        valid = (
            isinstance(body, list)
            if path.startswith("/search/")
            else isinstance(body, dict) and "error" not in body
        )
        if valid:
            return jsonify(body), response.status_code
    else:
        allowed = {
            400: {"INVALID_REQUEST"},
            404: {"BOOK_NOT_FOUND", "ROUTE_NOT_FOUND"},
            405: {"METHOD_NOT_ALLOWED"},
            409: {"OUT_OF_STOCK"},
            415: {"UNSUPPORTED_MEDIA_TYPE"},
            500: {"INTERNAL_ERROR"},
            502: {"INVALID_UPSTREAM_RESPONSE"},
            503: {"SERVICE_UNAVAILABLE"},
            504: {"UPSTREAM_TIMEOUT"},
        }
        error = body.get("error") if isinstance(body, dict) else None
        if (
            isinstance(error, dict)
            and isinstance(error.get("code"), str)
            and error["code"] in allowed.get(response.status_code, set())
            and isinstance(error.get("message"), str)
        ):
            return jsonify(body), response.status_code

    return fail(
        "INVALID_UPSTREAM_RESPONSE", "Backend returned an invalid response.", 502
    )


def forward_to_replica(method, replicas, default_url, path, success_status):
    """Select one replica and send the request once."""
    with replica_lock:
        replica_number, url = next(replicas, (1, default_url))
    response, status = forward(method, url, path, success_status)
    response.headers["X-Backend-Replica"] = str(replica_number)
    return response, status


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "frontend"})


@app.get("/search/<topic>")
def search(topic):
    return forward_to_replica(
        "GET", catalog_replicas, CATALOG_URL, f"/search/{quote(topic, safe='')}", 200
    )


def update_in_progress():
    return fail("SERVICE_UNAVAILABLE", "Catalog data is being updated.", 503)


@app.put("/internal/cache/books/<int:book_id>/<phase>")
def cache_update(book_id, phase):
    """Prevent stale reads and cache fills during a catalog write."""
    global cache_generation

    token = request.headers.get("X-Cache-Token", "")
    if not cache_update_token or not hmac.compare_digest(
        token.encode("utf-8"), cache_update_token.encode("utf-8")
    ):
        return fail("FORBIDDEN", "Invalid cache credentials.", 403)

    data = request.get_json(silent=True)
    operation = data.get("operation") if isinstance(data, dict) else None
    if (
        phase not in {"begin", "end"}
        or not 1 <= book_id <= 9223372036854775807
        or not isinstance(operation, str)
        or not 1 <= len(operation) <= 64
    ):
        return fail("INVALID_REQUEST", "Invalid cache notification.", 400)

    with info_cache_lock:
        current = book_updates.get(book_id)
        if phase == "begin":
            if current is not None and current != operation:
                return update_in_progress()
            if current is None:
                book_updates[book_id] = operation
                info_cache.pop(book_id, None)
                cache_generation += 1
        elif current == operation:
            del book_updates[book_id]

    return "", 204


@app.get("/info/<item_id>")
def info(item_id):
    path = f"/info/{quote(item_id, safe='')}"
    if (
        not item_id.isascii()
        or not item_id.isdecimal()
        or len(item_id) > 19
        or not 1 <= int(item_id) <= 9223372036854775807
    ):
        return forward_to_replica(
            "GET", catalog_replicas, CATALOG_URL, path, 200
        )

    book_id = int(item_id)
    with info_cache_lock:
        if book_id in book_updates:
            return update_in_progress()
        generation = cache_generation
        cached = info_cache.get(book_id) if CACHE_ENABLED else None
        if cached is not None:
            info_cache.move_to_end(book_id)
            response = jsonify(cached)
            response.headers["X-Cache"] = "HIT"
            return response

    response, status = forward_to_replica(
        "GET", catalog_replicas, CATALOG_URL, path, 200
    )

    with info_cache_lock:
        if book_id in book_updates or generation != cache_generation:
            return update_in_progress()
        if CACHE_ENABLED:
            response.headers["X-Cache"] = "MISS"
            if status == 200:
                info_cache[book_id] = response.get_json()
                info_cache.move_to_end(book_id)
                if len(info_cache) > INFO_CACHE_LIMIT:
                    info_cache.popitem(last=False)

    return response, status


@app.post("/purchase/<item_id>")
def purchase(item_id):
    # Never retry purchases: a lost reply can hide a completed purchase.
    return forward_to_replica(
        "POST", order_replicas, ORDER_URL, f"/purchase/{quote(item_id, safe='')}", 201
    )


@app.errorhandler(HTTPException)
def handle_http_error(error):
    codes = {
        400: "INVALID_REQUEST",
        404: "ROUTE_NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        415: "UNSUPPORTED_MEDIA_TYPE",
    }
    return fail(
        codes.get(error.code, "INTERNAL_ERROR"),
        error.description,
        error.code,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True)
