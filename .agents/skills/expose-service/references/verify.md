# Post-deploy verification

Run these once the Deploy Gate has promoted `main` to `deploy` (`mise exec -- task deploy:status`) and Flux has reconciled (or after an approved `mise exec -- task reconcile`).

## 1. HTTPRoute accepted

```sh
mise exec -- kubectl get httproute -A | rg <app>

mise exec -- kubectl get httproute -n <ns> <app> \
  -o jsonpath='{.status.parents[*].conditions[?(@.type=="Accepted")].status}'
# expect: True
```

If `Accepted=False`, look at `.status.parents[*].conditions[*].message` — the usual causes are a typo in `parentRefs[0].name`, a missing `namespace: network`, or `sectionName` pointing at a listener the gateway does not expose.

## 2. DNS resolves

```sh
# Public URL (Cloudflare):
dig <app>.${SECRET_DOMAIN}

# Internal split-horizon (via k8s-gateway on the LAN, 192.168.1.102):
dig <app>.${SECRET_DOMAIN} @192.168.1.102
```

Public name doesn't resolve? Check `external-dns` (`cloudflare-dns`) logs:
```sh
mise exec -- kubectl logs -n network -l app.kubernetes.io/name=cloudflare-dns --tail=100
```
Common hits: missing `DNSEndpoint` CR (`cloudflare-dns` uses `sources: ["crd"]` only), or hostname outside `${SECRET_DOMAIN}` (`domainFilters`).

## 3. End-to-end request

```sh
curl -I https://<app>.${SECRET_DOMAIN}
```

Expected: `HTTP/2 200` (or whatever the app returns). Useful failure modes:

| `curl` outcome | Likely cause |
| --- | --- |
| DNS error / NXDOMAIN | See step 2 (missing `DNSEndpoint` for public host, or `k8s-gateway` down for LAN) |
| Connection refused | Gateway not attaching the listener — re-check `sectionName: https` and Gateway `Programmed=True` |
| TLS cert name mismatch | Hostname outside `${SECRET_DOMAIN}` or `${SECRET_DOMAIN/./-}-production-tls` not Ready |
| 404 from `cloudflared` (public path only) | Hostname outside `${SECRET_DOMAIN}` (not matched in `cloudflare-tunnel` `config.yaml`) |
| 404 from Envoy | `backendRefs[].name` points at a nonexistent Service, or port mismatch |
| 502 / 503 | Backend pod not ready — check the app's own pods/logs |

## 4. Spot checks for the common traps

```sh
# All HTTPRoutes attached to the external gateway (sanity check what's public):
mise exec -- kubectl get httproute -A \
  -o jsonpath='{range .items[?(@.spec.parentRefs[0].name=="envoy-external")]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}'

# Primary domain wildcard cert in namespace network:
mise exec -- kubectl get certificate -n network

# DNSEndpoint resources (required for every public hostname on ${SECRET_DOMAIN}):
mise exec -- kubectl get dnsendpoints.externaldns.k8s.io -A
```
