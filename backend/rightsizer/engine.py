"""Right-size Kubernetes container requests and limits from real usage.

Like the Vertical Pod Autoscaler recommender, samples are weighted by recency
(exponential decay, default half-life 24 h) and recommendations come from weighted
percentiles plus a safety margin:

  cpu.request    = P90(cpu)  × (1 + margin)       — CPU is compressible: brief bursts just slow down
                   (bursty workloads, P99 > 5 × P90: at least P99 / 3)
  memory.request = P99(mem)  × (1 + margin)       — memory is not: running out means OOMKilled
  memory.limit   = memory.request × limit_ratio   — headroom for spikes without letting a leak eat the node
  cpu.limit      = not set by default (CFS throttling hurts latency); optional P99 × 1.5

Risks are reported against the *current* settings: OOM risk when peak memory is close to
the memory limit, throttling risk when P99 CPU is above the CPU limit, and waste when the
request is far above what is used. Monthly cost uses configurable per-vCPU and per-GiB prices.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import datetime

HOURS_PER_MONTH = 730
REQUIRED = ["timestamp", "namespace", "workload", "container", "cpu_m", "mem_mib"]
SPEC_COLS = ["req_cpu_m", "req_mem_mib", "lim_cpu_m", "lim_mem_mib", "replicas"]
MAX_ROWS = 500_000


class InputError(ValueError):
    pass


@dataclass
class Policy:
    half_life_h: float = 24.0
    cpu_percentile: float = 90.0
    mem_percentile: float = 99.0
    margin: float = 0.15
    mem_limit_ratio: float = 1.25
    set_cpu_limit: bool = False
    min_cpu_m: int = 10
    min_mem_mib: int = 32
    price_vcpu_hour: float = 0.0316  # assumed on-demand price split, edit for your cloud
    price_gib_hour: float = 0.0042

    def validate(self) -> None:
        if not 0.5 <= self.half_life_h <= 24 * 30:
            raise InputError("half_life_h must be between 0.5 and 720")
        if not (50 <= self.cpu_percentile <= 100 and 50 <= self.mem_percentile <= 100):
            raise InputError("percentiles must be between 50 and 100")
        if not 0 <= self.margin <= 2 or not 1 <= self.mem_limit_ratio <= 4:
            raise InputError("margin must be 0-2 and mem_limit_ratio 1-4")


@dataclass
class Container:
    namespace: str
    workload: str
    container: str
    times: list[float] = field(default_factory=list)
    cpu: list[float] = field(default_factory=list)
    mem: list[float] = field(default_factory=list)
    spec: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.workload}/{self.container}"


def weighted_percentile(values: list[float], weights: list[float], q: float) -> float:
    pairs = sorted(zip(values, weights, strict=True))
    total = sum(w for _, w in pairs)
    if total <= 0:
        raise InputError("no weight")
    target = q / 100 * total
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= target - 1e-12:
            return v
    return pairs[-1][0]


def _num(row: dict, col: str, line: int, allow_empty: bool = False) -> float | None:
    raw = (row.get(col) or "").strip()
    if raw == "" and allow_empty:
        return None
    try:
        v = float(raw)
    except ValueError as exc:
        raise InputError(f"line {line}: '{col}' must be a number, got '{raw[:20]}'") from exc
    if not math.isfinite(v) or v < 0:
        raise InputError(f"line {line}: '{col}' must be a finite number >= 0")
    return v


def parse_csv(text: str) -> list[Container]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or any(c not in reader.fieldnames for c in REQUIRED):
        raise InputError(f"CSV must have columns: {', '.join(REQUIRED)} (+ optional {', '.join(SPEC_COLS)})")
    by_key: dict[str, Container] = {}
    for n, row in enumerate(reader, start=2):
        if n > MAX_ROWS:
            raise InputError(f"at most {MAX_ROWS:,} rows")
        try:
            ts = datetime.fromisoformat(row["timestamp"].strip().replace("Z", "+00:00")).timestamp()
        except ValueError as exc:
            raise InputError(f"line {n}: invalid timestamp") from exc
        c = by_key.setdefault(
            f"{row['namespace']}/{row['workload']}/{row['container']}",
            Container(row["namespace"].strip(), row["workload"].strip(), row["container"].strip()),
        )
        c.times.append(ts)
        c.cpu.append(_num(row, "cpu_m", n))
        c.mem.append(_num(row, "mem_mib", n))
        for col in SPEC_COLS:
            if col in row:
                v = _num(row, col, n, allow_empty=True)
                if v is not None:
                    c.spec[col] = v
    if not by_key:
        raise InputError("no data rows")
    return list(by_key.values())


def _round_cpu(m: float) -> int:
    return int(math.ceil(m / 5) * 5)


def _round_mem(mib: float) -> int:
    return int(math.ceil(mib / 16) * 16)


def _qos(req_cpu, req_mem, lim_cpu, lim_mem) -> str:
    if req_cpu and req_mem and lim_cpu and lim_mem and req_cpu == lim_cpu and req_mem == lim_mem:
        return "Guaranteed"
    if req_cpu or req_mem or lim_cpu or lim_mem:
        return "Burstable"
    return "BestEffort"


def recommend(c: Container, p: Policy) -> dict:
    if len(c.cpu) < 12:
        raise InputError(f"{c.key}: need at least 12 samples (got {len(c.cpu)})")
    t_end = max(c.times)
    w = [0.5 ** ((t_end - t) / 3600 / p.half_life_h) for t in c.times]
    cpu_p = weighted_percentile(c.cpu, w, p.cpu_percentile)
    cpu_p99 = weighted_percentile(c.cpu, w, 99)
    mem_p = weighted_percentile(c.mem, w, p.mem_percentile)
    bursty = cpu_p99 > 5 * max(cpu_p, 1)
    # bursty workloads: P90 alone would starve the bursts, so keep at least a third of P99 guaranteed
    rec_cpu = max(p.min_cpu_m, _round_cpu(max(cpu_p * (1 + p.margin), cpu_p99 / 3 if bursty else 0)))
    rec_mem = max(p.min_mem_mib, _round_mem(mem_p * (1 + p.margin)))
    rec_mem_lim = _round_mem(rec_mem * p.mem_limit_ratio)
    rec_cpu_lim = _round_cpu(max(cpu_p99 * 1.5, rec_cpu)) if p.set_cpu_limit else None
    s = c.spec
    replicas = int(s.get("replicas", 1)) or 1
    cur = {k: s.get(k) for k in ("req_cpu_m", "req_mem_mib", "lim_cpu_m", "lim_mem_mib")}
    peak_mem, peak_cpu = max(c.mem), max(c.cpu)

    # trend: memory growth per day from a least-squares fit (leak hint)
    n = len(c.times)
    mt = sum(c.times) / n
    mm = sum(c.mem) / n
    var = sum((t - mt) ** 2 for t in c.times)
    slope_day = (sum((t - mt) * (m - mm) for t, m in zip(c.times, c.mem, strict=True)) / var * 86400) if var else 0.0

    risks = []
    if cur["lim_mem_mib"] and peak_mem >= 0.9 * cur["lim_mem_mib"]:
        risks.append(
            {
                "kind": "OOM_RISK",
                "severity": "high",
                "detail": f"peak memory {peak_mem:.0f} MiB is {peak_mem / cur['lim_mem_mib']:.0%} of the {cur['lim_mem_mib']:.0f} MiB limit",
            }
        )
    if cur["lim_cpu_m"] and cpu_p99 > cur["lim_cpu_m"] * 0.95:
        risks.append(
            {
                "kind": "CPU_THROTTLING",
                "severity": "high",
                "detail": f"P99 CPU {cpu_p99:.0f}m is at the {cur['lim_cpu_m']:.0f}m limit — the container is being throttled and usage is capped, so real demand is higher. Remove or raise the CPU limit, then re-measure",
            }
        )
    if cur["req_mem_mib"] and mem_p > cur["req_mem_mib"]:
        risks.append(
            {
                "kind": "MEM_UNDER_REQUEST",
                "severity": "medium",
                "detail": f"P{p.mem_percentile:g} memory {mem_p:.0f} MiB exceeds the request — the pod is a likely eviction candidate under node pressure",
            }
        )
    if not cur["req_cpu_m"] and not cur["req_mem_mib"]:
        risks.append(
            {
                "kind": "NO_REQUESTS",
                "severity": "medium",
                "detail": "no requests set (BestEffort) — first to be evicted and invisible to the scheduler",
            }
        )
    if bursty:
        risks.append(
            {
                "kind": "BURSTY_CPU",
                "severity": "low",
                "detail": f"P99 CPU {cpu_p99:.0f}m is {cpu_p99 / max(cpu_p, 1):.0f}× P{p.cpu_percentile:g} — request keeps 1/3 of P99 guaranteed; consider a Job/queue with its own node pool",
            }
        )
    if slope_day > 0.03 * max(mm, 1) and slope_day > 8:
        risks.append(
            {
                "kind": "MEMORY_GROWTH",
                "severity": "medium",
                "detail": f"memory grows ~{slope_day:.0f} MiB/day — possible leak; the recommendation will not hold for long",
            }
        )
    if cur["req_cpu_m"] and cur["req_cpu_m"] > 2.5 * rec_cpu and cur["req_cpu_m"] - rec_cpu >= 100:
        risks.append(
            {
                "kind": "CPU_OVERPROVISIONED",
                "severity": "low",
                "detail": f"requests {cur['req_cpu_m']:.0f}m but P{p.cpu_percentile:g} is {cpu_p:.0f}m",
            }
        )
    if cur["req_mem_mib"] and cur["req_mem_mib"] > 2 * rec_mem and cur["req_mem_mib"] - rec_mem >= 128:
        risks.append(
            {
                "kind": "MEM_OVERPROVISIONED",
                "severity": "low",
                "detail": f"requests {cur['req_mem_mib']:.0f} MiB but P{p.mem_percentile:g} is {mem_p:.0f} MiB",
            }
        )

    def monthly(cpu_m, mem_mib):
        return (
            ((cpu_m or 0) / 1000 * p.price_vcpu_hour + (mem_mib or 0) / 1024 * p.price_gib_hour)
            * HOURS_PER_MONTH
            * replicas
        )

    cost_now = monthly(cur["req_cpu_m"], cur["req_mem_mib"])
    cost_new = monthly(rec_cpu, rec_mem)
    step = max(1, n // 200)
    return {
        "key": c.key,
        "namespace": c.namespace,
        "workload": c.workload,
        "container": c.container,
        "replicas": replicas,
        "samples": n,
        "usage": {
            "cpu_p50": round(weighted_percentile(c.cpu, w, 50), 1),
            "cpu_p90": round(cpu_p, 1),
            "cpu_p99": round(cpu_p99, 1),
            "cpu_max": round(peak_cpu, 1),
            "mem_p50": round(weighted_percentile(c.mem, w, 50), 1),
            "mem_p99": round(mem_p, 1),
            "mem_max": round(peak_mem, 1),
            "mem_growth_mib_per_day": round(slope_day, 1),
        },
        "current": {**cur, "qos": _qos(cur["req_cpu_m"], cur["req_mem_mib"], cur["lim_cpu_m"], cur["lim_mem_mib"])},
        "recommended": {
            "req_cpu_m": rec_cpu,
            "req_mem_mib": rec_mem,
            "lim_cpu_m": rec_cpu_lim,
            "lim_mem_mib": rec_mem_lim,
            "qos": _qos(rec_cpu, rec_mem, rec_cpu_lim, rec_mem_lim),
        },
        "risks": risks,
        "cost_month_now": round(cost_now, 2),
        "cost_month_new": round(cost_new, 2),
        "savings_month": round(cost_now - cost_new, 2),
        "series": {"t": c.times[::step], "cpu": c.cpu[::step], "mem": c.mem[::step]},
    }


def patch_yaml(r: dict) -> str:
    rec = r["recommended"]
    lines = [
        "apiVersion: apps/v1",
        "kind: Deployment",
        "metadata:",
        f"  name: {r['workload']}",
        f"  namespace: {r['namespace']}",
        "spec:",
        "  template:",
        "    spec:",
        "      containers:",
        f"        - name: {r['container']}",
        "          resources:",
        "            requests:",
        f"              cpu: {rec['req_cpu_m']}m",
        f"              memory: {rec['req_mem_mib']}Mi",
        "            limits:",
        f"              memory: {rec['lim_mem_mib']}Mi",
    ]
    if rec["lim_cpu_m"]:
        lines.append(f"              cpu: {rec['lim_cpu_m']}m")
    return "\n".join(lines) + "\n"


def analyze(text: str, policy: Policy | None = None) -> dict:
    p = policy or Policy()
    p.validate()
    if len(text) > 60_000_000:
        raise InputError("input is larger than 60 MB")
    containers = parse_csv(text)
    if len(containers) > 500:
        raise InputError("at most 500 containers")
    recs = [recommend(c, p) for c in containers]
    for r in recs:
        r["patch"] = patch_yaml(r)
    sev = {"high": 0, "medium": 1, "low": 2}
    recs.sort(key=lambda r: (min([sev[x["severity"]] for x in r["risks"]] or [3]), -abs(r["savings_month"])))

    def total(key, field):
        return sum((r[key][field] or 0) * r["replicas"] for r in recs)

    return {
        "containers": len(recs),
        "summary": {
            "cpu_requested_cores": round(total("current", "req_cpu_m") / 1000, 2),
            "cpu_recommended_cores": round(total("recommended", "req_cpu_m") / 1000, 2),
            "mem_requested_gib": round(total("current", "req_mem_mib") / 1024, 2),
            "mem_recommended_gib": round(total("recommended", "req_mem_mib") / 1024, 2),
            "cost_month_now": round(sum(r["cost_month_now"] for r in recs), 2),
            "cost_month_new": round(sum(r["cost_month_new"] for r in recs), 2),
            "savings_month": round(sum(r["savings_month"] for r in recs), 2),
            "high_risks": sum(1 for r in recs for x in r["risks"] if x["severity"] == "high"),
            "risks": sum(len(r["risks"]) for r in recs),
        },
        "policy": p.__dict__,
        "workloads": recs,
    }
