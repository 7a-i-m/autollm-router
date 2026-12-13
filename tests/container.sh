# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

# Run from the checkout after building autollm-router:check.
set -euo pipefail
tmp=$(mktemp -d)
cleanup() {
  if [[ -n "${container:-}" ]]; then docker rm --force "$container" >/dev/null; fi
  rm -f "$tmp/autollm.yaml"
  rmdir "$tmp"
}
trap cleanup EXIT

cat >"$tmp/autollm.yaml" <<'YAML'
providers:
  remote: {base_url: https://api.openai.com/v1, api_key_env: TEST_PROVIDER}
decision_model: {provider: remote, model: gpt-6-luna}
models:
  simple: {provider: remote, model: gpt-6-luna, description: Short answers.}
fallback: [simple]
YAML
chmod 644 "$tmp/autollm.yaml"
container=$(docker run -d --read-only --network none --cap-drop ALL \
  -v "$tmp/autollm.yaml:/app/autollm.yaml:ro" \
  -e AUTOLLM_API_KEY=synthetic-test-key -e TEST_PROVIDER=unused autollm-router:check)
for _ in {1..30}; do
  state=$(docker inspect --format '{{.State.Health.Status}}' "$container")
  if [[ "$state" == healthy ]]; then break; fi
  sleep 1
done
[[ "$state" == healthy ]] || { docker logs "$container"; exit 1; }
docker exec -i "$container" python - <<'PY'
import os
import httpx

assert os.getuid() != 0
with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    assert client.get("/health").is_success
    assert client.get("/v1/models").status_code == 401
    client.headers["Authorization"] = "Bearer synthetic-test-key"
    assert [m["id"] for m in client.get("/v1/models").json()["data"]] == ["auto"]
    route = client.post("/v1/route", json={"model":"auto", "input":"Hello"})
    assert route.json()["configuration"] == "simple"
PY
