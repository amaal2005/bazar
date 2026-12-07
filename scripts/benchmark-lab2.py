"""Measure three fresh Lab 2 runs per cache mode and print per-run means."""
import csv
import os
import subprocess
import sys
from pathlib import Path
from statistics import mean
from time import perf_counter, sleep

import requests

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = "http://127.0.0.1:5100"
CATALOG = "http://127.0.0.1:5101"


def call(method, url, expected=200, **kwargs):
    start = perf_counter()
    response = requests.request(method, url, timeout=15, **kwargs)
    elapsed = (perf_counter() - start) * 1000
    if response.status_code != expected:
        raise RuntimeError(f"{method} {url}: {response.status_code} {response.text}")
    return response, elapsed


def measure(mode):
    env = dict(os.environ, CACHE_ENABLED=str(mode), PYTHON_BIN=sys.executable)
    with subprocess.Popen(
        ["bash", "scripts/run-lab2.sh"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as launcher:
        try:
            for line in launcher.stdout:
                if line.startswith("Frontend:"):
                    break
            else:
                raise RuntimeError("Lab 2 launcher failed to start")

            url = f"{FRONTEND}/info/5"
            call("PATCH", f"{CATALOG}/update/5", json={"quantity_delta": 20})
            call("GET", url)
            lookups = []
            purchases = []
            first_reads = []
            for _ in range(100):
                response, elapsed = call("GET", url)
                assert response.headers.get("X-Cache") == ("HIT" if mode else None)
                lookups.append(elapsed)
            for _ in range(30):
                _, elapsed = call("POST", f"{FRONTEND}/purchase/5", expected=201)
                purchases.append(elapsed)
                response, elapsed = call("GET", url)
                assert response.headers.get("X-Cache") == ("MISS" if mode else None)
                first_reads.append(elapsed)
            return tuple(mean(values) for values in (lookups, purchases, first_reads))
        finally:
            launcher.terminate()
            launcher.wait(timeout=10)


if __name__ == "__main__":
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("trial", "cache", "lookup_ms", "purchase_ms", "first_read_ms"))
    for trial in range(1, 4):
        for mode in ((1, 0) if trial % 2 else (0, 1)):
            writer.writerow((trial, "on" if mode else "off", *(
                f"{value:.3f}" for value in measure(mode)
            )))
            sys.stdout.flush()
            sleep(0.25)
