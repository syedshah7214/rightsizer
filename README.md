<div align="center">

# ⬡ RightSizer

**Kubernetes CPU & memory requests/limits from real usage** — catch pods about to be OOMKilled, CPU-throttled
services and money spent on idle reservations, then apply a ready-made patch.

`VPA-style weighted percentiles` · `OOM / throttling / leak detection` · `QoS classes` · `cost per month` · `patch YAML` · `CLI + API + dashboard`

![Dashboard](docs/screenshots/dashboard.png)

</div>

## The problem

Requests are usually a guess made on day one. Over-requested pods waste node capacity you pay for; under-requested
ones get evicted or OOMKilled; CPU limits silently throttle latency-sensitive services. RightSizer measures instead of guessing.

## How recommendations are made

Samples are weighted by recency (exponential decay, half-life 24 h by default — the same idea as the Vertical Pod Autoscaler recommender):

| Setting | Formula | Why |
|---|---|---|
| `cpu.request` | weighted **P90** × (1 + margin) — bursty workloads (P99 > 5 × P90) keep at least P99 / 3 | CPU is compressible: a burst just runs slower |
| `memory.request` | weighted **P99** × (1 + margin) | memory is not: running out means OOMKilled |
| `memory.limit` | request × 1.25 | headroom for spikes without letting a leak take the node |
| `cpu.limit` | not set by default (optional P99 × 1.5) | CFS throttling hurts latency |

Findings per container: `OOM_RISK`, `CPU_THROTTLING`, `MEM_UNDER_REQUEST`, `NO_REQUESTS` (BestEffort),
`MEMORY_GROWTH` (least-squares trend → possible leak), `BURSTY_CPU`, `CPU_OVERPROVISIONED`, `MEM_OVERPROVISIONED`.
Cost = requests × replicas × 730 h × your per-vCPU and per-GiB prices (defaults are assumptions — edit them).

## Result on the bundled sample (synthetic, 12 containers, 7 days)

- Requests **33.3 → 16.4 vCPU** and **73.7 → 45.6 GiB** · about **$994 → $517 per month** at the default prices.
- `recommendations` (JVM) peaks at 99 % of its memory limit → **OOM risk**; `catalog-api` is pinned at its CPU limit → **throttled**.
- `prometheus` memory grows every day → **possible leak**; `image-resizer` has **no requests** at all.

Regenerate with `python scripts/make_samples.py`.

## Quick start

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn rightsizer.api:app --port 8403                # dashboard: http://localhost:8403
```

### CLI

```bash
python -m rightsizer analyze rightsizer/samples/shop-cluster-7d.csv
python -m rightsizer analyze usage.csv --margin 0.2 --half-life 48 --patches out/
python -m rightsizer analyze usage.csv --fail-on-risk      # exit 1 if OOM/throttling risk
```

### Input CSV

```csv
timestamp,namespace,workload,container,cpu_m,mem_mib,req_cpu_m,req_mem_mib,lim_cpu_m,lim_mem_mib,replicas
2026-11-23T00:00:00Z,shop,checkout-api,app,212.4,903.1,2000,4096,4000,4096,4
```

Export it from Prometheus, e.g. `rate(container_cpu_usage_seconds_total[5m])*1000` and
`container_memory_working_set_bytes/1048576`, joined with `kube_pod_container_resource_requests/limits`.

### API

`POST /api/analyze` with `{csv?, policy: {margin, half_life_h, set_cpu_limit, price_vcpu_hour, price_gib_hour}}` (no csv = bundled sample).

## Quality

pytest (weighted percentiles, waste, OOM, throttling, BestEffort, bursty, recency effect, sample cluster, input validation, CLI, API) — 96 % coverage. ruff, pip-audit, Dependabot.

## Honest limits

- When a container is throttled, measured CPU is capped by the limit; the real demand is unknown until the limit is raised.
- JVM and other runtimes with a fixed heap need the heap flag changed together with the memory request.
- Default prices are assumptions; the sample data is synthetic.

## Author

**Masum Ali** — Cloud & DevOps · [github.com/syedshah7214](https://github.com/syedshah7214) · MIT License
