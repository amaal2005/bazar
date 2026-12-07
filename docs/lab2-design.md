# Bazar.com — Lab 2 Design Report

## Architecture and operation

Lab 2 extends the three-service Flask bookstore with three new books,
replicated backends, load balancing, and an in-memory lookup cache.
One Frontend receives client traffic. Two Catalog instances and two
Order instances communicate over HTTP REST. Each backend instance has
its own SQLite file. The Catalog initializer inserts missing book IDs
while preserving existing stock and prices.

Frontend uses an independent round-robin selector for each backend
service. Search requests and uncached book lookups alternate between
Catalog instances. Purchase requests alternate between Order instances.
A cache hit is served in Frontend and does not advance the Catalog
selector. The X-Backend-Replica header identifies the selected instance.

Each backend pair has a primary writer. Catalog writes received by the
second instance are forwarded to the primary. The primary serializes stock
and price changes, checks quantity inside a SQLite transaction, and sends
the resulting absolute values to the peer. Order purchases received by the
second instance are also forwarded to its primary. Order obtains stock
and price information from Catalog, requests a decrement, and saves the
purchase. The peer receives the same order ID and record fields. Identical
replays of an order record are accepted.

This design balances read traffic and distributes incoming purchase
requests while centralizing the execution of writes. A single writer
simplifies ordering and prevents two concurrent requests from both buying
the last copy. Synchronous replication adds network latency and makes
successful writes dependent on the peer.

<!-- pagebreak -->

## Cache consistency and evaluation

Frontend caches up to 128 successful book lookup responses in memory,
using least recently used eviction. The cache targets recent item lookups
by ID (stock and price). Search lists go straight to Catalog because they
have a different topic-based key. Purchases and failed lookups also bypass
cache storage. CACHE_ENABLED=0 disables lookup storage
while leaving update coordination enabled.

Before changing a book, the primary Catalog sends a begin notification.
Frontend evicts the cached book and temporarily rejects reads for that
book. A generation counter prevents an in-flight lookup begun before
invalidation from refilling the cache with stale data. After both
Catalog writes complete, the primary sends an end notification and
Frontend reopens reads. The next request fetches the current data.
The coordination routes use shared tokens for the local experiment.

In the concurrent checkout experiment, two requests for the last copy
reached different Order instances. One returned HTTP 201 and one returned
HTTP 409 OUT_OF_STOCK. Both Catalog databases showed zero stock and both
Order databases contained the same new order. The first lookup afterward
was a cache miss and returned zero. The separate clean-start check and
the 48-test suite also passed.

A separate WSL experiment measured mean invalidation times of 2.232 ms
for begin, 1.472 ms for end, and 3.703 ms combined across 30 updates.
The latency benchmark used three fresh local Linux runs per cache mode and
gave lookup means of 1.205 ± 0.203 ms with caching and
2.581 ± 0.183 ms without. Purchase times were
12.534 ± 0.417 ms and 12.599 ± 1.534 ms,
respectively. The reported spread is the sample standard deviation
of run means. Three runs per mode give only a rough estimate of
run-to-run variability. Lookup latency fell in every pair. The purchase results
do not establish a stable effect. See lab2-performance.md for raw data.

<!-- pagebreak -->

## Running the application and known limits

Use Bash, Python 3, and curl on Linux or Ubuntu on WSL. From the
repository root, create a virtual environment and install dependencies.
Then run the five-process launcher. It prints the Frontend URL and the
directory containing the SQLite files and logs. Keep the launcher open.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install \
  -r catalog/requirements.txt -r order/requirements.txt \
  -r frontend/requirements.txt pytest
bash scripts/run-lab2.sh
```

From another terminal, issue two reads, a purchase, and a follow-up read.
The verbose response headers show MISS, HIT, and then MISS. The purchase
response includes the new order ID.

```bash
curl -si http://127.0.0.1:5100/info/5
curl -si http://127.0.0.1:5100/info/5
curl -si -X POST http://127.0.0.1:5100/purchase/5
curl -si http://127.0.0.1:5100/info/5
```

Run the tests with CATALOG_URL=http://127.0.0.1:5101 followed by
.venv/bin/python -m pytest tests -q. Stop the launcher with Ctrl+C.
Each launcher run creates fresh databases. To disable lookup caching,
launch with CACHE_ENABLED=0 bash scripts/run-lab2.sh. Alternatively, run
docker compose -f compose.lab2.yaml up --build --wait. It publishes the
same Frontend port and uses persistent, separate SQLite volumes. The Docker smoke test reached healthy status for all five services and verified MISS, HIT, HTTP 201, then MISS. Both Catalog copies reported stock 7 after the purchase reduced it from 8. See lab2-docker-output.txt.

### Known limits under failure

The primary and peer commits are separate. A crash or lost response
between them can leave the replicas out of sync. If the end notification is lost after commit, the Frontend can keep
returning HTTP 503 for that book. There is no automatic release or
failover. A Frontend restart clears its in-memory state, so operators
should verify replica agreement before reopening traffic. Catalog decrements and Order
inserts are separate transactions, so an interrupted purchase may
leave reduced stock without a confirmed order. Automatic failover and
reconciliation are outside this implementation. Future work could use
durable operation IDs, an ordered replication log with replay, and a
purchase recovery workflow that completes or compensates interrupted
operations.
