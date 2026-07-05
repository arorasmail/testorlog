# Orloj patches: dev/PoC-only local build

Two narrowly-scoped, env-var-gated patches applied to the Orloj main branch
(as of 2026-07-03) so it could run against local mocks and local Ollama
models during this PoC. Both are opt-in and change nothing when unset --
still secure/conservative by default. Both are real scorecard findings, not
workarounds for something the spec asked for.

## 1. No private-endpoint escape hatch for plain HTTP tools

Orloj's tool runtime (`http`/`external`/`grpc` types) unconditionally blocks
outbound calls to private/RFC1918/ULA/loopback addresses at dial time.
`ModelEndpoint` and `A2A` both have an explicit opt-in for this
(`allowPrivate` field / `--a2a-allow-private-endpoints`); plain HTTP tools do
not. That makes it impossible to point a Tool at any locally-hosted mock/dev
service -- including a sibling docker-compose container -- without either
exposing it publicly or patching the runtime.

Patch: `runtime/tool_runtime_http.go`'s `defaultToolHTTPClient` now honors
`ORLOJ_TOOL_ALLOW_PRIVATE_ENDPOINTS=true`.

## 2. Model gateway timeout hardcoded to 30s, no override

`ModelEndpoint` has no configurable request timeout field, so every
provider gateway is hardcoded to `DefaultModelGatewayConfig`'s 30s,
regardless of `Agent.limits.timeout`. That's too short for larger or
"thinking"-mode local models (e.g. Ollama's qwen3 family), and there's no
way to raise it short of patching.

Patch: `runtime/model_gateway_router.go`'s `gatewayForEndpoint` now honors
`ORLOJ_MODEL_GATEWAY_TIMEOUT_SECONDS=<n>`.

## Rebuilding

```bash
git clone https://github.com/OrlojHQ/orloj.git
cd orloj
git apply /path/to/orloj-local-dev-patches.patch
docker build --target orlojd -t poc-orlojd:patched .
docker build --target orlojworker -t poc-orlojworker:patched .
```

`poc/docker-compose.yml` references `poc-orlojd:patched` /
`poc-orlojworker:patched` (local image tags) and sets both env vars on
`orlojd` and `orlojworker-a`. If those local images are ever pruned, rebuild
with the commands above before running `docker compose up`.

Both should be reported upstream as real gaps, not carried as a permanent
fork.
