# kubernetes/apps/network/

Goal: Maintain Anton's ingress, DNS, and Cloudflare Tunnel layer without changing per-app routing or exposure semantics accidentally.

Success means:
- HTTPRoutes point at `envoy-internal` for private/LAN paths or `envoy-external` for Cloudflare-fronted public paths.
- Gateway-wide changes land only when they apply to every app behind that gateway.
- Gateways, TLS certificates, Cloudflare Tunnel rules, and `external-dns` domain filters stay scoped strictly to `${SECRET_DOMAIN}` (`*.${SECRET_DOMAIN}`).
- Cilium remains Anton's exclusive CNI (`/etc/cni/net.d` holds only `05-cilium.conflist`).

Stop when: the changed network resource matches the intended scope and read-only status checks confirm the relevant controllers or resources.

## Contents

- `envoy-gateway/`: Envoy Gateway controller, two shared Gateways (`envoy-internal` and `envoy-external`), and the primary-domain `${SECRET_DOMAIN}` wildcard Certificate.
- `cloudflare-tunnel/`: `cloudflared` tunnel to `envoy-external` (egress-restricted by `NetworkPolicy`); infrastructure token comes from SOPS.
- `cloudflare-dns/`: `external-dns` controller for Cloudflare records in CRD-only (`DNSEndpoint`) mode scoped to `${SECRET_DOMAIN}`.
- `k8s-gateway/`: split-horizon DNS for LAN clients resolving `${SECRET_DOMAIN}` HTTPRoutes and Services.

## Load-Bearing Rules

Cilium runs as Anton's exclusive CNI (`cni.exclusive: true` in `kubernetes/apps/kube-system/cilium/app/helmrelease.yaml`, with Hubble TLS auto-rotated by `cronJob`). `/etc/cni/net.d` on every node must hold only `05-cilium.conflist`; verify with `talosctl -n <node> ls /etc/cni/net.d`.

Cluster ingress is scoped strictly to `${SECRET_DOMAIN}` (ADR 0046). Every public hostname behind `envoy-external` requires an explicit tunnel-CNAME `DNSEndpoint`; `cloudflare-dns` watches `DNSEndpoint` CRDs only (`sources: ["crd"]`) so private gateway IPs are never published as proxied A records.

Read `docs/docs/guides/secrets-and-exposure.md` and `.agents/skills/expose-service/SKILL.md` before changing gateway exposure or adding routes. Re-introducing any secondary CNI or secondary public domain requires a new ADR through `cluster-intake`.

## Validation

```sh
mise exec -- flux get ks -n network
mise exec -- flux get hr -n network
mise exec -- kubectl -n network get httproute,gateway,dnsendpoint
```
