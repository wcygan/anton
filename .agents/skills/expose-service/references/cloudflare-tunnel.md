# Cloudflare Tunnel in Anton

The public ingress path. `cloudflared` runs in-cluster, establishes an outbound tunnel to Cloudflare's edge, and proxies inbound requests to the `envoy-external` gateway. No inbound firewall holes, no public LB.

Upstream docs: https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/deployment-guides/kubernetes/

Manifests: `kubernetes/apps/network/cloudflare-tunnel/app/` — `helmrelease.yaml` is the source of truth.

## Traffic flow (public request)

```
browser
  → Cloudflare edge (DNS CNAME written by external-dns)
  → Cloudflare tunnel (outbound-initiated, HTTP/2 over TCP/7844)
  → cloudflared pod in cluster
  → https://envoy-external.network.svc.cluster.local:443  (HTTP/2 origin, TLS SNI = external.${SECRET_DOMAIN})
  → envoy-external Gateway (HTTPS listener on port 443)
  → HTTPRoute match by Host header
  → app Service
```

## Key config (from the HelmRelease)

- **Transport: HTTP/2 (TCP/7844).** `TUNNEL_TRANSPORT_PROTOCOL=http2`. QUIC (UDP/7844) is blocked on this network, so the tunnel falls back to HTTP/2 over TCP. This is load-bearing — do not flip back to `quic` without first confirming UDP/7844 egress works.
- **`TUNNEL_POST_QUANTUM: false`** — must be false when the transport is `http2`; post-quantum is QUIC-only.
- **Origin: `https://envoy-external.network.svc.cluster.local:443`** for every hostname in the config. `originRequest.http2Origin: true` keeps the connection HTTP/2 end-to-end; `originRequest.originServerName` is set to `external.${SECRET_DOMAIN}` so TLS SNI on the origin leg matches the gateway's cert.
- **Auth token**: `cloudflare-tunnel-secret` via SOPS (`kubernetes/apps/network/cloudflare-tunnel/app/secret.sops.yaml`).
- **Health & metrics**: `/ready` on `:8080` is the liveness/readiness probe; `:8080/metrics` exposes Prometheus metrics (chart `ServiceMonitor` parses against `prometheus-operator-crds`, though no in-cluster Prometheus currently scrapes it under ADR 0046).

## `config.yaml` ingress list

The tunnel's ingress routing is flat — scoped strictly to `${SECRET_DOMAIN}` under ADR 0046, with a `404` fallback at the end:

```yaml
- "${SECRET_DOMAIN}"             # apex
- "*.${SECRET_DOMAIN}"           # all primary-domain hosts
- service: http_status:404       # fallback
```

Every entry points to the same `envoy-external` service — the gateway does the per-app routing from there. Adding a new *app* on `${SECRET_DOMAIN}` does not require editing this list.

## What this is **not**

- **Not a reverse proxy you configure per-app.** Per-app routing happens inside Envoy via HTTPRoute. The tunnel just forwards everything on `${SECRET_DOMAIN}` to one service.
- **Not the only way in.** LAN traffic skips the tunnel entirely via `envoy-internal` + split-horizon DNS. The tunnel exists only for explicitly approved public access.
- **Not responsible for DNS.** `external-dns` (see `cloudflare-dns/`) creates the CNAME records at Cloudflare from explicit `DNSEndpoint` CRs (`sources: ["crd"]`, `domainFilters: ["${SECRET_DOMAIN}"]`). The tunnel connector only handles the data path once DNS has resolved.

## Common failures

| Symptom | Likely cause |
| --- | --- |
| `cloudflared` stuck in CrashLoopBackOff at startup | SOPS decryption failed or `TUNNEL_TOKEN` in `cloudflare-tunnel-secret` is invalid; check Kustomization status and pod logs |
| Tunnel up but public request returns 404 | Hostname outside `${SECRET_DOMAIN}` (not in `config.yaml`), missing HTTPRoute, or DNS points somewhere else |
| Tunnel up but public request returns 530 / 502 | Origin TLS mismatch (`originServerName` wrong), or `envoy-external` ClusterIP not reachable |
| Tunnel flapping | Check egress for TCP/7844 to Cloudflare — if that is also blocked, public ingress is simply not available on this network |
