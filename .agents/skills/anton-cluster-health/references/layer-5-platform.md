# Layer 5 — Platform components

This is the silent-killer layer. Flux will report everything as healthy while one of these silently breaks an entire class of apps. Always probe each explicitly — `flux get` will not tell you.

## cert-manager

```sh
mise exec -- kubectl -n cert-manager get pods
mise exec -- kubectl get clusterissuers
mise exec -- kubectl get issuers -A
```

**Healthy**: `cert-manager`, `cert-manager-webhook`, `cert-manager-cainjector` all Running; `ClusterIssuer` resources show `Ready=True`.

**Check for stuck Certificates**:

```sh
mise exec -- kubectl get certificate -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status,AGE:.metadata.creationTimestamp'
```

Any `Ready=False` row is a stuck issuance. cert-manager will retry on its own; if a Certificate has been `False` for more than an hour, drill into its `CertificateRequest`/`Order`/`Challenge` chain.

## External Secrets + 1Password SDK

If the store is not Ready, ExternalSecrets keep their last values. New values cannot materialize.

The store name is `onepassword-connect`. The provider uses the 1Password SDK (vault `anton`), not a Connect server.

```sh
mise exec -- kubectl -n external-secrets get pods
mise exec -- kubectl get clustersecretstore onepassword-connect \
  -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{"\n"}'
```

If it is not `True`:

```sh
mise exec -- kubectl describe clustersecretstore onepassword-connect
mise exec -- kubectl -n external-secrets logs -l app.kubernetes.io/name=external-secrets --tail=50
```

Common causes:
- 1Password service-account token expired or rotated without updating the referenced Secret → hand off to `rotate-credential`
- The shared account daily quota has no remaining requests.
- Network reachability to the 1Password API is broken.
- The `onepassword-sdk-token` Secret is missing.
- Controller restarts cleared the in-memory SDK cache.

**Check frozen ExternalSecrets** (those whose store is broken):

```sh
mise exec -- kubectl get externalsecret -A \
  -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status' | rg -v True
```

Check the shared counter without revealing the token:

```sh
mise exec -- op service-account ratelimit <service-account-name-or-id> --format json
```

Token rotation does not reset the shared account daily counter.

## Envoy Gateway — the `Programmed` condition

**Silent killer.** An Envoy Gateway can be `Accepted=True` but `Programmed=False` — meaning the config was parsed but never actually configured on the data plane. HTTPRoutes attach to it, look healthy, and serve no traffic. Both the Envoy Gateway controller (`app.kubernetes.io/name=gateway-helm`) and the EnvoyProxy data-plane pods run in namespace `network`, scoped strictly to `${SECRET_DOMAIN}`.

```sh
mise exec -- kubectl get gateway -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,ACCEPTED:.status.conditions[?(@.type=="Accepted")].status,PROGRAMMED:.status.conditions[?(@.type=="Programmed")].status'
```

Any `Programmed=False` row is a silent outage.

```sh
# Inspect Gateway conditions and Envoy Gateway pods in namespace network
mise exec -- kubectl -n network describe gateway envoy-internal envoy-external
mise exec -- kubectl -n network get pods -l app.kubernetes.io/instance=envoy-gateway
```

Common causes:
- Listener port conflict with another Gateway
- TLS Secret (`${SECRET_DOMAIN/./-}-production-tls`) referenced by the listener is missing or expired
- Envoy Gateway controller pod is crash-looping — check `mise exec -- kubectl -n network logs -l app.kubernetes.io/name=gateway-helm --tail=50`

## Cloudflare tunnel and ExternalDNS

**Silent killer.** The `cloudflare-tunnel` pod runs fine and the Deployment is Ready, but the tunnel never registered with Cloudflare. Anton forces HTTP/2 over TCP/7844 (`TUNNEL_TRANSPORT_PROTOCOL=http2`) because UDP/7844 QUIC egress is blocked.

```sh
# Pod health
mise exec -- kubectl -n network get deploy cloudflare-tunnel cloudflare-dns
mise exec -- kubectl -n network get pods -l app.kubernetes.io/name=cloudflare-tunnel

# Registration and transport signals in retained logs
mise exec -- kubectl -n network logs deploy/cloudflare-tunnel --tail=100 | \
  grep -Ei 'Registered tunnel connection|ERR|connection refused|QUIC|http2'

# Current error pulse
mise exec -- kubectl -n network logs deploy/cloudflare-tunnel --since=6h | \
  grep -Ei 'ERR|connection refused'
```

**Healthy**: Deployment Ready, retained logs show `Registered tunnel connection` after pod start or reconnect, and the current error pulse is empty. `cloudflare-dns` reconciles `DNSEndpoint` CRs for `${SECRET_DOMAIN}` only (`sources: ["crd"]`).

**If only `ERR` lines**: Cloudflare token may be expired → `rotate-credential`. Or the tunnel transport regressed from HTTP/2 to QUIC — check `kubernetes/apps/network/cloudflare-tunnel/app/helmrelease.yaml`.

## k8s-gateway (split-horizon DNS)

Handles `*.${SECRET_DOMAIN}` lookups from the LAN via Cilium LB IP `192.168.1.102`. If it is down, LAN clients get no answer for internal HTTPRoute hostnames.

```sh
mise exec -- kubectl -n network get pods -l app.kubernetes.io/name=k8s-gateway
mise exec -- kubectl -n network get svc k8s-gateway
```

If LAN resolution is suspected and the operator explicitly approves an ad hoc probe pod, test against the Service ClusterIP:

```sh
mise exec -- kubectl run -n default dnscheck --rm -it --restart=Never \
  --image=busybox:1.36 -- nslookup internal.${SECRET_DOMAIN} "$(mise exec -- kubectl -n network get svc k8s-gateway -o jsonpath='{.spec.clusterIP}')"
```

## Tailscale Operator

Provides the off-LAN Kubernetes API proxy (`tailscale-operator.<tailnet-name>.ts.net`) and tailnet workload exposure (`Ingress` / annotated `Service`).

```sh
mise exec -- kubectl -n tailscale get pods,svc,statefulset
```

**Healthy**: `operator` Deployment Ready, plus any active proxy StatefulSets Ready.

## One-shot platform pulse

Paste this to get every silent-killer signal in one go:

```sh
echo "=== cert-manager ===" && mise exec -- kubectl -n cert-manager get pods
echo "=== ESO store ===" && mise exec -- kubectl get clustersecretstore onepassword-connect -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{"\n"}'
echo "=== gateways ===" && mise exec -- kubectl get gateway -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,PROGRAMMED:.status.conditions[?(@.type=="Programmed")].status'
echo "=== cloudflare-tunnel ===" && mise exec -- kubectl -n network get deploy cloudflare-tunnel && mise exec -- kubectl -n network logs deploy/cloudflare-tunnel --tail=20 | grep -Ei 'Registered|ERR|http2|QUIC' | tail -5
echo "=== tailscale ===" && mise exec -- kubectl -n tailscale get pods
```
