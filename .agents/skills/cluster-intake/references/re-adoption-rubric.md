# Re-adoption rubric

Meta-policy that supports the `cluster-intake` skill's Step 2 (historical-state lookup). This is **policy**, not a decision — it does not get an ADR number and it is mutable.

Anton has gone through three major cleanups:
- **ADR 0001 (April 2026 reset)** — initial reset to a structured baseline.
- **ADR 0040 (2026-10-21)** — retired the lakehouse (Airflow, Spark, Trino, Iceberg) and Temporal learning workloads (see [lakehouse-retirement.md](../../../../docs/docs/records/lakehouse-retirement.md)).
- **ADR 0046 (2026-12-29)** — reset Anton in place to the minimal stateless platform baseline (3 Talos nodes, 11 namespaces, 0 PVCs, Cilium exclusive CNI, single-domain `${SECRET_DOMAIN}` ingress) and moved the four public static websites off-cluster to Cloudflare Workers Static Assets.

Re-adopting any component retired by ADR 0001, ADR 0040, or ADR 0046 requires a **new ADR** through `cluster-intake` → `adr` with declared intent. There is one narrow component-specific defer (**ADR 0002** — Rook-Ceph); every other retired category is eligible when an actual consumer or honest timeboxed learning goal justifies it.

## Storage: zero-PVC baseline (ADR 0046)

Anton currently runs with **no persistent CSI storage layer (0 PVCs)**. Under ADR 0046, Longhorn, SeaweedFS, `snapshot-controller`, Multus, Whereabouts, and `storage-vxlan` were retired, and the six secondary NVMe data disks across `k8s-1/2/3` were wiped and unmounted from Talos machine configs.

Storage re-adoption is triggered only when a concrete stateful workload (or declared timeboxed learning experiment) actually needs persistent volumes. Keep **ADR 0002** in mind (Rook-Ceph remains deferred for 3-node consumer hardware).

| Layer | Candidates worth evaluating when needed | Notes |
|---|---|---|
| **Block** (RWO PVCs) | Local-path / OpenEBS LVM-LocalPV, Longhorn, Piraeus | Decide first whether single-node local storage + external backup is enough before reintroducing distributed block replication or a secondary storage network. |
| **File** (RWX shared filesystems) | In-cluster NFS server + CSI, JuiceFS, SeaweedFS filer | Ask first which specific workload needs RWX; the answer is often "none." |
| **Object** (S3-compatible) | Garage, SeaweedFS object mode, external S3/R2 | Prefer off-cluster object storage (Cloudflare R2 / S3) unless local throughput or learning explicitly requires in-cluster S3. |

## Categories retired under ADR 0001, ADR 0040, and ADR 0046

Every retired category goes through standard `cluster-intake` with declared intent and a new ADR. The core lesson from ADR 0046 is **avoid self-hosting platform layers solely to support other platform layers**: wait for a concrete consumer or declare an explicit timeboxed learning experiment.

| Category | Retired components | Standard re-adoption path |
|---|---|---|
| **Storage & secondary CNI** | Longhorn, SeaweedFS, `snapshot-controller`, Multus, Whereabouts, `storage-vxlan` (ADR 0046); Rook-Ceph (ADR 0002) | Concrete need: name the active stateful workload needing PVCs or S3 and check whether local-path or off-cluster S3 suffices. Or declared learning intake with timebox + exit plan. |
| **Observability** | kube-prometheus-stack (Prometheus, Alertmanager, Grafana, node-exporter), Loki, OpenTelemetry Collector, ClickStack/HyperDX, ntfy, `smartctl-exporter`, NVMe power collector (ADR 0046); earlier LGTM stack (ADR 0001) | Concrete need: name the specific operational question or alert target that `kubectl` / `talosctl` / `metrics-server` cannot answer. Note `observability/prometheus-operator-crds` stays installed. Or learning intake with timebox. |
| **Databases** | CloudNativePG, Dragonfly (ADR 0046); TiDB, Scylla, Redpanda (ADR 0001) | Concrete need: a specific app already running on Anton requiring that database (plus a storage decision first). Or learning intake with timebox + exit plan + throwaway data. |
| **Container registries** | Harbor + Harbor-Postgres + Harbor-Redis (ADR 0046) | Concrete need: a case where Spegel + public OCI registries (GHCR, Docker Hub) are insufficient. Or learning intake. |
| **Policy, scheduling & automation** | Kyverno, `pod-gc`, `priority-classes`, Flux Image Automation (`image-reflector-controller`, `image-automation-controller`), `playground` (ADR 0046) | Concrete need: name the exact policy violation, eviction issue, or image-delivery workflow that built-in PSA / `system-cluster-critical` / Renovate cannot cover. |
| **Data & workflow platforms** | Lakehouse (Airflow, Spark, Trino, Iceberg), Temporal (ADR 0040) | Concrete need or declared learning intake with explicit scope, resource ceiling, storage prerequisite, and exit plan. |
| **Stateless public static websites** | Moved off-cluster to Cloudflare Workers Static Assets (ADR 0046) | Keep pure static sites on Workers Static Assets; only bring a web app onto Anton when it requires server-side cluster workloads or private cluster access. |

## What "standard intake" means here

Run `cluster-intake` end-to-end: declare intent (concrete need / honest learning), pass containment gates 1–5, and — for concrete need — pass gates 6–7, the soft score, and the do-nothing tiebreaker. Record the verdict as a new ADR via the `adr` skill.

## Filed-away lessons that survived the resets

These are observations worth keeping handy for future intake conversations:

- **Self-hosting tax (ADR 0046)** — when every PVC in the cluster belongs to platform self-hosting (monitoring, logging, registries, storage backing each other), Renovate churn and upgrade risk compound with zero user-facing value.
- **Operational tail (`42822fc3`)** — every component has a tail of operational fixes, even Tier-0 ones (`cloudflared` QUIC → HTTP/2). Budget for the tail, not just the install.
- **Awkward CRD management (`adc2ef8e`)** — charts that manage their own CRDs awkwardly are a yellow flag on `Maintenance burden`.
- **The completionism trap** — "every real cluster has X" is not concrete need. Either declare honest learning intake with a timebox, or wait until the consumer arrives.
- **Compound intakes** — Harbor was app + Postgres + Dragonfly + S3 = four intakes in a trench coat. Always count the full dependency surface.
- **Second-order integration debris** — when one component leaves, every other component, skill, doc, and script that referenced it generates cleanup. Grep across the full tree before adopting tightly coupled subsystems.
