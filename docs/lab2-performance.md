# Lab 2 Performance Results

The client ran sequential HTTP requests from Ubuntu on WSL 2. All five
Flask processes ran on the same machine and communicated over loopback.
Both runs used the same two Catalog replicas, two Order replicas, and one
Frontend. Cache invalidation remained enabled in both runs. Only storage
of Frontend lookup results was toggled.

| Operation | Samples per mode | Cache enabled (ms) | Cache disabled (ms) |
|---|---:|---:|---:|
| Repeated book lookup | 100 | 1.778 | 4.303 |
| Successful purchase | 30 | 72.845 | 69.712 |
| First lookup after purchase | 30 | 4.858 (MISS) | 4.487 |

Warm lookup latency fell by 58.7% with caching. The first lookup after a
purchase fetched fresh data from Catalog. Purchases bypass the cache.
The observed 3.133 ms purchase difference is a comparison of two runs,
with invalidation enabled in both.

| Cache notification | Samples | Mean (ms) |
|---|---:|---:|
| Begin and evict | 30 | 2.232 |
| End and reopen reads | 30 | 1.472 |
| Combined per update | 30 | 3.703 |

Catalog measured each notification around the HTTP call using a monotonic
clock. Each update began with a warm cache, and its first subsequent read
was verified as a MISS with the expected quantity. The combined mean uses
the paired samples before rounding.

![Lookup, purchase, and invalidation timing](lab2-performance.svg)

Raw outputs: [cache enabled](lab2-cache-on.txt),
[cache disabled](lab2-cache-off.txt),
[invalidation timing](lab2-invalidation-timing.txt), and
[concurrent purchase](lab2-concurrency.txt).

## Follow-up reproducibility check

A separate Linux review environment ran three fresh deployments per cache mode
using the Bash launcher. Each run measured 100 lookup requests, 30 purchases,
and 30 first reads after purchases. The order of the cache modes alternated
by trial. The table reports the mean and sample standard deviation of three
run means. The original measurements and figure above describe the WSL run.

| Metric | Cache on (ms) | Cache off (ms) |
|---|---:|---:|
| Lookup | 1.205 ± 0.203 | 2.581 ± 0.183 |
| Purchase | 12.534 ± 0.417 | 12.599 ± 1.534 |
| First read after purchase | 2.933 ± 0.237 | 3.088 ± 0.522 |

Warm lookups were faster in all three paired trials. Purchase timings overlap
and vary across runs, so the original 3.133 ms difference does not establish a
cache effect on purchases. [Per-run data](lab2-repeated-benchmarks.csv).
