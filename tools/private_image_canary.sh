#!/usr/bin/env bash
# Exercise a cached, digest-pinned Hatun image in a disposable network namespace.
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "usage: bash tools/private_image_canary.sh sha256:<digest> <source-commit>" >&2
    exit 2
fi
digest=$1
source_sha=$2
if [[ ! $digest =~ ^sha256:[0-9a-f]{64}$ || ! $source_sha =~ ^[0-9a-f]{40}$ ]]; then
    echo "expected a lowercase SHA-256 digest and full Git commit" >&2
    exit 2
fi

image="ghcr.io/szl-holdings/hatun-mcp@${digest}"
# Create before starting so even a startup failure has a known cleanup target.
cid=$(docker create --pull=never --network=none --read-only --user=1000:1000 \
    --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=128 \
    --memory=512m --cpus=1 --tmpfs /tmp:rw,nosuid,nodev,size=32m,mode=1777 \
    --env HATUN_MCP_DISABLE_DYNAMIC=true "$image")
cleanup() {
    docker rm --force "$cid" >/dev/null
}
trap 'cleanup || exit 1' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker start "$cid" >/dev/null

# Probe within the container. No proxy, redirects, published ports or host mounts.
result=$(docker exec --interactive "$cid" python - "$digest" "$source_sha" <<'PY'
import http.client
import json
import sys
import time
from datetime import datetime, timezone

digest, source = sys.argv[1:]
body_limit = 65536


def read(method, path):
    conn = http.client.HTTPConnection("127.0.0.1", 7860, timeout=3)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        raw = response.read(body_limit + 1)
        if len(raw) > body_limit:
            raise SystemExit(f"{path}: response exceeded size limit")
        if method == "HEAD":
            return response.status, None
        if response.headers.get_content_type() != "application/json":
            raise SystemExit(f"{path}: expected JSON (HTTP {response.status})")
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise SystemExit(f"{path}: expected a JSON object")
        return response.status, document
    finally:
        conn.close()


def require(condition, message):
    if not condition:
        raise SystemExit(message)


deadline = time.monotonic() + 45
while True:
    try:
        health_status, health = read("GET", "/healthz")
        break
    except ConnectionRefusedError:
        if time.monotonic() >= deadline:
            raise SystemExit("Hatun did not start within 45 seconds")
        time.sleep(0.5)

require(health_status == 200 and health.get("service") == "hatun-mcp"
        and health.get("status") == "ok" and health.get("chain_verified") is True,
        "Hatun liveness or chain verification failed")
build_status, build = read("GET", "/api/build-info")
require(build_status == 200 and build.get("service") == "hatun-mcp"
        and build.get("build") == {"revision": source, "state": "OBSERVED"},
        "Hatun build identity differs from the expected source")
ready_status, ready = read("GET", "/readyz")
require(ready_status == 503 and ready.get("service") == "hatun-mcp"
        and ready.get("status") == "not_ready" and ready.get("ready") is False
        and ready.get("checks") == {"receipt_chain": "VERIFIED",
                                    "signer": "UNAVAILABLE",
                                    "authentication": "UNAVAILABLE"},
        "credential-free Hatun did not report the expected readiness hold")
mcp_status, _ = read("HEAD", "/mcp/")
require(mcp_status == 401, "Hatun did not require an operator key for anonymous MCP")

print(json.dumps({
    "observed_utc": datetime.now(timezone.utc).isoformat(),
    "image_digest": digest,
    "observed_source": build["build"]["revision"],
    "health_http": health_status,
    "build_http": build_status,
    "ready_http": ready_status,
    "ready_checks": ready["checks"],
    "anonymous_mcp_http": mcp_status,
    "isolated_image_contract_passed": True,
    "production_authorized": False,
}, sort_keys=True))
PY
)

# Emit a successful report only after the exact container has been removed.
cleanup
trap - EXIT
printf '%s\n' "$result"
