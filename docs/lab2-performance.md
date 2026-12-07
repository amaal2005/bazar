# Lab 2 Performance Results

The Bash launcher started five Flask processes on Linux. Each cache mode
was measured over three fresh deployments, alternating the mode order
between trials. Requests ran sequentially over loopback. Each run measured
100 book lookups, 30 purchases, and 30 first reads after purchases.
Invalidation remained enabled in both modes.

| Operation | Samples per run | Cache on (ms) | Cache off (ms) |
|---|---:|---:|---:|
| Lookup | 100 | 1.205 ± 0.203 | 2.581 ± 0.183 |
| Purchase | 30 | 12.534 ± 0.417 | 12.599 ± 1.534 |
| First read after purchase | 30 | 2.933 ± 0.237 | 3.088 ± 0.522 |

Values are mean ± sample standard deviation across the three run means. With only three runs per mode,
the standard deviation is a rough estimate of run-to-run variability.
Warm lookups were about 53% faster with caching. Purchase times varied
across trials, with no clear difference between modes. The first read
following a purchase was a verified cache miss in cache-on runs.

A separate WSL experiment measured invalidation across 30 successful
updates with the cache warmed before each update. The mean notification
times were 2.232 ms for begin, 1.472 ms for end, and 3.703 ms combined.
The combined result uses paired times before rounding.

![Repeated latency measurements](lab2-performance.svg)

[Per-run latency data](lab2-repeated-benchmarks.csv) ·
[Invalidation timing](lab2-invalidation-timing.txt) ·
[Concurrent purchase output](lab2-concurrency.txt)
