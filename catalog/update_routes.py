"""Atomic catalog updates."""

import hmac
import json
import os
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from threading import Lock
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from flask import Response, jsonify, request

from database import get_connection


class ReplicationError(Exception):
    """The peer did not confirm the catalog update."""


class CacheNotificationError(Exception):
    """The Frontend did not confirm the cache notification."""


def register_update_routes(app):
    """Register the inventory and price update endpoint."""

    def fail(code, message, status):
        return jsonify({
            "error": {"code": code, "message": message}
        }), status

    primary_url = os.environ.get("CATALOG_PRIMARY_URL", "").rstrip("/")

    def forward_update(book_id, data):
        """Send follower writes to the primary for serialization."""
        upstream = Request(
            f"{primary_url}/update/{book_id}",
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PATCH",
        )
        try:
            with urlopen(upstream, timeout=10) as response:
                return Response(
                    response.read(), status=response.status, mimetype="application/json"
                )
        except HTTPError as error:
            with error:
                return Response(
                    error.read(), status=error.code, mimetype="application/json"
                )
        except (URLError, TimeoutError):
            return fail("SERVICE_UNAVAILABLE", "Catalog primary did not respond.", 503)

    replication_token = os.environ.get("CATALOG_REPLICATION_TOKEN", "")

    peer_url = os.environ.get("CATALOG_PEER_URL", "").rstrip("/")
    if peer_url and (primary_url or not replication_token):
        raise RuntimeError("Catalog peer requires a token and a primary role.")

    cache_url = os.environ.get("CACHE_FRONTEND_URL", "").rstrip("/")
    cache_token = os.environ.get("CACHE_UPDATE_TOKEN", "")
    if cache_url and (primary_url or not cache_token):
        raise RuntimeError("Cache notifications require a token and a primary role.")

    write_lock = Lock()

    def notify_cache(book_id, phase, operation):
        """Send a begin or end notification for one catalog write."""
        upstream = Request(
            f"{cache_url}/internal/cache/books/{book_id}/{phase}",
            data=json.dumps({"operation": operation}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Cache-Token": cache_token,
            },
            method="PUT",
        )
        try:
            with urlopen(upstream, timeout=2) as response:
                if response.status != 204:
                    raise CacheNotificationError("Unexpected cache response.")
        except HTTPError as error:
            with error:
                raise CacheNotificationError(f"Cache returned HTTP {error.code}.") from error
        except (URLError, TimeoutError) as error:
            raise CacheNotificationError("Cache did not respond.") from error

    def replicate_book(book_id, quantity, price_cents):
        """Send the new absolute values while the primary serializes writes."""
        payload = {"quantity": quantity, "price_cents": price_cents}
        upstream = Request(
            f"{peer_url}/internal/replication/books/{book_id}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Replication-Token": replication_token,
            },
            method="PUT",
        )

        try:
            with urlopen(upstream, timeout=3) as response:
                if response.status != 204:
                    raise ReplicationError("Replica did not confirm the update.")
        except HTTPError as error:
            with error:
                raise ReplicationError(f"Replica returned HTTP {error.code}.") from error
        except (URLError, TimeoutError) as error:
            raise ReplicationError("Replica did not respond.") from error

    @app.put("/internal/replication/books/<int:book_id>")
    def apply_replica_update(book_id):
        """Apply the primary's inventory and price to this replica."""
        if not primary_url:
            return fail("ROUTE_NOT_FOUND", "Replica route is unavailable.", 404)

        provided_token = request.headers.get("X-Replication-Token", "")
        if not replication_token or not hmac.compare_digest(
            provided_token.encode("utf-8"), replication_token.encode("utf-8")
        ):
            return fail("FORBIDDEN", "Invalid replication credentials.", 403)

        data = request.get_json(silent=True)
        if (
            not isinstance(data, dict)
            or set(data) != {"quantity", "price_cents"}
            or not 1 <= book_id <= 9223372036854775807
            or any(
                type(value) is not int or not 0 <= value <= 9223372036854775807
                for value in data.values()
            )
        ):
            return fail("INVALID_REQUEST", "Invalid replica update.", 400)

        try:
            with closing(get_connection()) as connection:
                with connection:
                    result = connection.execute(
                        """
                        UPDATE books
                        SET quantity = ?, price_cents = ?
                        WHERE id = ?
                        """,
                        (data["quantity"], data["price_cents"], book_id),
                    )
                    if result.rowcount == 0:
                        return fail("BOOK_NOT_FOUND", "Book does not exist.", 404)
        except sqlite3.DatabaseError:
            app.logger.exception("Replica update failed")
            return fail("SERVICE_UNAVAILABLE", "Replica update failed.", 503)

        return "", 204

    @app.patch("/update/<item_id>")
    def update(item_id):
        """Validate and apply all requested changes atomically."""
        if (
            not item_id.isascii()
            or not item_id.isdecimal()
            or len(item_id) > 19
            or int(item_id) <= 0
        ):
            return fail("INVALID_REQUEST", "Invalid item id.", 400)

        book_id = int(item_id)
        if book_id > 9223372036854775807:
            return fail("BOOK_NOT_FOUND", "Book does not exist.", 404)

        if not request.is_json:
            return fail(
                "UNSUPPORTED_MEDIA_TYPE",
                "Content-Type must be application/json.",
                415,
            )

        data = request.get_json()

        if (
            not isinstance(data, dict)
            or not data
            or set(data) - {"quantity_delta", "price"}
        ):
            return fail("INVALID_REQUEST", "Invalid update fields.", 400)

        delta = data.get("quantity_delta", 0)
        if "quantity_delta" in data:
            if (
                type(delta) is not int
                or delta == 0
                or abs(delta) > 9223372036854775807
            ):
                return fail(
                    "INVALID_REQUEST",
                    "quantity_delta must be a nonzero supported integer.",
                    400,
                )

        price_cents = None
        if "price" in data:
            if type(data["price"]) not in (int, float):
                return fail("INVALID_REQUEST", "Invalid price.", 400)

            try:
                price = Decimal(str(data["price"]))
                cents = price * 100
                if (
                    not price.is_finite()
                    or price < 0
                    or cents != cents.to_integral_value()
                    or cents > 9223372036854775807
                ):
                    raise ValueError
                price_cents = int(cents)
            except (InvalidOperation, ValueError, OverflowError):
                return fail("INVALID_REQUEST", "Invalid price.", 400)

        if primary_url:
            return forward_update(book_id, data)

        operation = uuid4().hex
        with write_lock:
            try:
                with closing(get_connection()) as connection:
                    # The context commits on success and rolls back on failure.
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")

                        current = connection.execute(
                            "SELECT * FROM books WHERE id = ?",
                            (book_id,),
                        ).fetchone()

                        if current is None:
                            return fail(
                                "BOOK_NOT_FOUND", "Book does not exist.", 404
                            )

                        quantity = current["quantity"] + delta

                        if quantity < 0:
                            return fail(
                                "OUT_OF_STOCK", "Book is out of stock.", 409
                            )

                        if quantity > 9223372036854775807:
                            return fail(
                                "INVALID_REQUEST", "Quantity is too large.", 400
                            )

                        new_price = (
                            current["price_cents"]
                            if price_cents is None
                            else price_cents
                        )

                        if cache_url:
                            started = perf_counter()
                            notify_cache(book_id, "begin", operation)
                            begin_ms = (perf_counter() - started) * 1000

                        connection.execute(
                            """
                            UPDATE books
                            SET quantity = ?, price_cents = ?
                            WHERE id = ?
                            """,
                            (quantity, new_price, book_id),
                        )

                        # Read the purchase price before committing.
                        updated = connection.execute(
                            "SELECT * FROM books WHERE id = ?",
                            (book_id,),
                        ).fetchone()
                        book = dict(updated)
                        book["price"] = book.pop("price_cents") / 100

                        if peer_url:
                            replicate_book(book_id, quantity, new_price)

                    response = jsonify(book)
                    if cache_url:
                        started = perf_counter()
                        notify_cache(book_id, "end", operation)
                        end_ms = (perf_counter() - started) * 1000
                        response.headers["Server-Timing"] = (
                            f"cache-begin;dur={begin_ms:.3f}, cache-end;dur={end_ms:.3f}"
                        )

                    # Only return success after COMMIT completes.
                    return response

            except CacheNotificationError:
                app.logger.exception("Catalog cache notification failed")
                return fail(
                    "SERVICE_UNAVAILABLE", "Cache did not confirm the notification.", 503
                )

            except ReplicationError:
                app.logger.exception("Catalog replication failed")
                return fail(
                    "SERVICE_UNAVAILABLE", "Catalog replica did not confirm the update.", 503
                )

            except sqlite3.OperationalError as error:
                app.logger.exception("Catalog update failed")
                if getattr(error, "sqlite_errorcode", None) in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    return fail(
                        "SERVICE_UNAVAILABLE", "Database is busy.", 503
                    )
                return fail("INTERNAL_ERROR", "Catalog update failed.", 500)

            except sqlite3.DatabaseError:
                app.logger.exception("Catalog database failure")
                return fail("INTERNAL_ERROR", "Catalog update failed.", 500)
