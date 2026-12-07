#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

python_bin=${PYTHON_BIN:-.venv/bin/python}
"$python_bin" -c 'import flask, requests'

run_dir=$(mktemp -d "${TMPDIR:-/tmp}/bazar-lab2.XXXXXX")
catalog_token=$("$python_bin" -c 'import secrets; print(secrets.token_hex(24))')
order_token=$("$python_bin" -c 'import secrets; print(secrets.token_hex(24))')
cache_token=$("$python_bin" -c 'import secrets; print(secrets.token_hex(24))')
pids=()

cleanup() {
    if ((${#pids[@]})); then
        kill "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
    printf 'Logs and databases: %s\n' "$run_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start() {
    local name=$1
    local health_url=$2
    shift 2
    env "$@" > "$run_dir/$name.log" 2>&1 &
    local pid=$!
    pids+=("$pid")

    for ((attempt = 1; attempt <= 25; attempt++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        if curl -fsS --max-time 1 "$health_url" >/dev/null 2>&1; then
            printf 'Ready: %s\n' "$name"
            return
        fi
        sleep 0.2
    done

    printf 'Startup failed: %s\n' "$name" >&2
    cat "$run_dir/$name.log" >&2
    return 1
}

start catalog-replica http://127.0.0.1:5103/health \
    CATALOG_DB_PATH="$run_dir/catalog-replica.db" CATALOG_PORT=5103 \
    CATALOG_PRIMARY_URL=http://127.0.0.1:5101 \
    CATALOG_REPLICATION_TOKEN="$catalog_token" "$python_bin" catalog/app.py

start catalog-primary http://127.0.0.1:5101/health \
    CATALOG_DB_PATH="$run_dir/catalog-primary.db" CATALOG_PORT=5101 \
    CATALOG_PEER_URL=http://127.0.0.1:5103 \
    CATALOG_REPLICATION_TOKEN="$catalog_token" \
    CACHE_FRONTEND_URL=http://127.0.0.1:5100 CACHE_UPDATE_TOKEN="$cache_token" \
    "$python_bin" catalog/app.py

start order-replica http://127.0.0.1:5104/health \
    ORDER_DB_PATH="$run_dir/order-replica.db" ORDER_PORT=5104 \
    ORDER_PRIMARY_URL=http://127.0.0.1:5102 \
    ORDER_REPLICATION_TOKEN="$order_token" "$python_bin" order/app.py

start order-primary http://127.0.0.1:5102/health \
    ORDER_DB_PATH="$run_dir/order-primary.db" ORDER_PORT=5102 \
    CATALOG_URL=http://127.0.0.1:5101 ORDER_PEER_URL=http://127.0.0.1:5104 \
    ORDER_REPLICATION_TOKEN="$order_token" "$python_bin" order/app.py

start frontend http://127.0.0.1:5100/health \
    CACHE_ENABLED="${CACHE_ENABLED:-1}" CACHE_UPDATE_TOKEN="$cache_token" \
    CATALOG_URLS=http://127.0.0.1:5101,http://127.0.0.1:5103 \
    ORDER_URLS=http://127.0.0.1:5102,http://127.0.0.1:5104 \
    "$python_bin" -m flask --app frontend/app.py run \
    --host 127.0.0.1 --port 5100

printf 'Frontend: http://127.0.0.1:5100\n'
printf 'Logs and databases: %s\n' "$run_dir"
wait -n "${pids[@]}"
