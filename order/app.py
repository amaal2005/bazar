"""Order Service for Bazar.com."""

import hmac
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import requests
from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

from database import get_connection, init_db


app = Flask(__name__)

CATALOG_URL = os.environ.get(
    "CATALOG_URL",
    "http://localhost:5001"
).rstrip("/")

ORDER_PRIMARY_URL = os.environ.get("ORDER_PRIMARY_URL", "").rstrip("/")
ORDER_PEER_URL = os.environ.get("ORDER_PEER_URL", "").rstrip("/")
ORDER_REPLICATION_TOKEN = os.environ.get("ORDER_REPLICATION_TOKEN", "")

if ORDER_PEER_URL and (ORDER_PRIMARY_URL or not ORDER_REPLICATION_TOKEN):
    raise RuntimeError("Order peer requires a token and a primary role.")


class OrderReplicationError(Exception):
    """The order peer did not confirm the record."""


TIMEOUT = 5

init_db()


def error_response(code, message, status):
    return jsonify({
        "error": {
            "code": code,
            "message": message
        }
    }), status


def validate_item_id(item_id):
    if not re.fullmatch(r"[0-9]+", item_id):
        return None

    if len(item_id) > 19:
        return None

    number = int(item_id)

    if number <= 0 or number > 9223372036854775807:
        return None

    return number


def upstream_error(response):
    """Preserve a valid business error returned by Catalog."""

    try:
        body = response.json()
    except ValueError:
        return None

    allowed_errors = {
        400: {"INVALID_REQUEST"},
        404: {"BOOK_NOT_FOUND"},
        409: {"OUT_OF_STOCK"},
        415: {"UNSUPPORTED_MEDIA_TYPE"},
        500: {"INTERNAL_ERROR"},
        503: {"SERVICE_UNAVAILABLE"},
    }

    if (
        isinstance(body, dict)
        and isinstance(body.get("error"), dict)
        and isinstance(body["error"].get("code"), str)
        and body["error"]["code"] in allowed_errors.get(
            response.status_code, set()
        )
        and isinstance(body["error"].get("message"), str)
    ):
        return jsonify(body), response.status_code

    return None


def call_catalog(method, path, **kwargs):
    """Call Catalog and translate network errors into API errors."""

    try:
        response = requests.request(
            method,
            f"{CATALOG_URL}{path}",
            timeout=TIMEOUT,
            **kwargs
        )
        return response, None

    except requests.Timeout:
        return None, error_response(
            "UPSTREAM_TIMEOUT",
            "Catalog service timed out.",
            504
        )

    except requests.RequestException:
        return None, error_response(
            "SERVICE_UNAVAILABLE",
            "Catalog service is unavailable.",
            503
        )


def valid_book(data, expected_id):
    """Check that Catalog returned the expected book information."""

    if not isinstance(data, dict):
        return False

    if type(data.get("id")) is not int or data["id"] != expected_id:
        return False

    if not isinstance(data.get("title"), str) or not data["title"]:
        return False

    if not isinstance(data.get("topic"), str):
        return False

    if type(data.get("quantity")) is not int or data["quantity"] < 0:
        return False

    price = data.get("price")

    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return False

    try:
        decimal_price = Decimal(str(price))
    except InvalidOperation:
        return False

    if not decimal_price.is_finite() or decimal_price < 0:
        return False

    cents = decimal_price * 100

    if cents != cents.to_integral_value():
        return False

    return True


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "service": "order"
    })


def forward_purchase(book_id):
    """Route purchases received by the second instance to the primary."""
    try:
        response = requests.post(
            f"{ORDER_PRIMARY_URL}/purchase/{book_id}",
            timeout=10,
            allow_redirects=False,
        )
    except requests.Timeout:
        return error_response("UPSTREAM_TIMEOUT", "Order primary timed out.", 504)
    except requests.RequestException:
        return error_response(
            "SERVICE_UNAVAILABLE", "Order primary is unavailable.", 503
        )

    return Response(
        response.content, status=response.status_code, mimetype="application/json"
    )


def replicate_order(order_id, book_id, title, price_cents, created_at):
    """Send the exact stored order to the second instance."""
    try:
        response = requests.put(
            f"{ORDER_PEER_URL}/internal/replication/orders/{order_id}",
            headers={"X-Replication-Token": ORDER_REPLICATION_TOKEN},
            json={
                "item_id": book_id,
                "title": title,
                "price_cents": price_cents,
                "created_at": created_at,
            },
            timeout=3,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        raise OrderReplicationError("Order peer did not respond.") from error

    if response.status_code != 204:
        raise OrderReplicationError(f"Order peer returned HTTP {response.status_code}.")


@app.put("/internal/replication/orders/<int:order_id>")
def apply_replica_order(order_id):
    """Save the same order ID, accepting identical replays."""
    if not ORDER_PRIMARY_URL:
        return error_response("ROUTE_NOT_FOUND", "Replica route is unavailable.", 404)

    token = request.headers.get("X-Replication-Token", "")
    if not ORDER_REPLICATION_TOKEN or not hmac.compare_digest(
        token.encode("utf-8"), ORDER_REPLICATION_TOKEN.encode("utf-8")
    ):
        return error_response("FORBIDDEN", "Invalid replication credentials.", 403)

    data = request.get_json(silent=True)
    limit = 9223372036854775807
    if (
        not 1 <= order_id <= limit
        or not isinstance(data, dict)
        or set(data) != {"item_id", "title", "price_cents", "created_at"}
        or type(data["item_id"]) is not int
        or not 1 <= data["item_id"] <= limit
        or type(data["price_cents"]) is not int
        or not 0 <= data["price_cents"] <= limit
        or not isinstance(data["title"], str)
        or not data["title"]
        or not isinstance(data["created_at"], str)
        or not data["created_at"]
    ):
        return error_response("INVALID_REQUEST", "Invalid order record.", 400)

    values = (data["item_id"], data["title"], 1, data["price_cents"], data["created_at"])
    try:
        with closing(get_connection()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO orders
                        (order_id, item_id, title, quantity, price_cents, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(order_id) DO NOTHING
                    """,
                    (order_id, *values),
                )
                stored = connection.execute(
                    """
                    SELECT item_id, title, quantity, price_cents, created_at
                    FROM orders WHERE order_id = ?
                    """,
                    (order_id,),
                ).fetchone()
                if tuple(stored) != values:
                    return error_response(
                        "ORDER_CONFLICT", "Order ID already has different data.", 409
                    )
    except sqlite3.DatabaseError:
        app.logger.exception("Order replica database error.")
        return error_response("SERVICE_UNAVAILABLE", "Could not replicate order.", 503)

    return "", 204


@app.post("/purchase/<item_id>")
def purchase(item_id):

    book_id = validate_item_id(item_id)

    if book_id is None:
        return error_response(
            "INVALID_REQUEST",
            "Item id must be a positive integer.",
            400
        )

    if ORDER_PRIMARY_URL:
        return forward_purchase(book_id)

    # Step 1: Get book information from Catalog.
    response, error = call_catalog(
        "GET",
        f"/info/{book_id}"
    )

    if error:
        return error

    if response.status_code != 200:
        return upstream_error(response) or error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned an invalid response.",
            502
        )

    try:
        book = response.json()
    except ValueError:
        return error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned invalid JSON.",
            502
        )

    if not valid_book(book, book_id):
        return error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned invalid book information.",
            502
        )

    # Step 2: Check the available stock.
    if book["quantity"] == 0:
        return error_response(
            "OUT_OF_STOCK",
            "This book is out of stock.",
            409
        )

    # Step 3: Ask Catalog to decrease stock by one.
    response, error = call_catalog(
        "PATCH",
        f"/update/{book_id}",
        json={"quantity_delta": -1}
    )

    if error:
        return error

    if response.status_code != 200:
        return upstream_error(response) or error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned an invalid update response.",
            502
        )

    try:
        updated_book = response.json()
    except ValueError:
        return error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned invalid JSON.",
            502
        )

    if not valid_book(updated_book, book_id):
        return error_response(
            "INVALID_UPSTREAM_RESPONSE",
            "Catalog returned invalid updated book information.",
            502
        )

    # Step 4: Use the price returned by the successful update.
    price_cents = int(
        Decimal(str(updated_book["price"])) * 100
    )

    created_at = (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )

    # Step 5: Save the order only after Catalog confirms the update.
    try:
        with closing(get_connection()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    INSERT INTO orders
                        (item_id, title, quantity, price_cents, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        updated_book["title"],
                        1,
                        price_cents,
                        created_at
                    )
                )

                order_id = cursor.lastrowid

                if ORDER_PEER_URL:
                    replicate_order(
                        order_id, book_id, updated_book["title"], price_cents, created_at
                    )

    except OrderReplicationError:
        app.logger.exception("Order replication failed after Catalog update.")
        return error_response(
            "SERVICE_UNAVAILABLE", "Order replica did not confirm the record.", 503
        )

    except sqlite3.OperationalError as error:
        app.logger.exception("Database operation failed.")
        sqlite_code = getattr(error, "sqlite_errorcode", None)
        primary_code = (
            sqlite_code & 0xFF if sqlite_code is not None else None
        )

        if primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return error_response(
                "SERVICE_UNAVAILABLE",
                "Order database is temporarily unavailable.",
                503
            )

        return error_response(
            "INTERNAL_ERROR",
            "Could not save the order.",
            500
        )

    except sqlite3.DatabaseError:
        app.logger.exception("Order database error.")
        return error_response(
            "INTERNAL_ERROR",
            "Could not save the order.",
            500
        )

    # Step 6: Print only after the database transaction has committed.
    print(
        f"bought book {updated_book['title']}",
        flush=True
    )

    return jsonify({
        "message": f"bought book {updated_book['title']}",
        "order": {
            "order_id": order_id,
            "item_id": book_id,
            "title": updated_book["title"],
            "quantity": 1,
            "price": price_cents / 100,
            "created_at": created_at
        }
    }), 201


@app.errorhandler(HTTPException)
def handle_http_error(error):
    codes = {
        400: "INVALID_REQUEST",
        404: "ROUTE_NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        415: "UNSUPPORTED_MEDIA_TYPE"
    }

    return error_response(
        codes.get(error.code, "INTERNAL_ERROR"),
        error.description,
        error.code
    )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("ORDER_PORT", "5002")),
        threaded=True
    )
