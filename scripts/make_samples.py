"""Generate a synthetic 7-day, 15-minute usage CSV for a small cluster (seeded)."""

import csv
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "backend" / "rightsizer" / "samples" / "shop-cluster-7d.csv"
START = datetime(2026, 11, 23, tzinfo=UTC)
r = random.Random(7)

# namespace, workload, container, replicas, req_cpu, req_mem, lim_cpu, lim_mem, cpu_model, mem_model
W = [
    ("shop", "web-frontend", "nginx", 6, 1000, 1024, 2000, 2048, ("diurnal", 120, 90), ("flat", 180, 10)),
    ("shop", "checkout-api", "app", 4, 2000, 4096, 4000, 4096, ("diurnal", 260, 200), ("flat", 900, 40)),
    ("shop", "catalog-api", "app", 3, 500, 512, 500, 768, ("diurnal", 380, 260), ("flat", 410, 25)),
    ("shop", "orders-worker", "worker", 2, 1000, 2048, None, 2048, ("bursty", 60, 900), ("flat", 650, 60)),
    ("shop", "search", "elasticsearch", 3, 2000, 8192, None, 8192, ("diurnal", 700, 300), ("flat", 6900, 120)),
    ("shop", "recommendations", "jvm", 2, 1000, 2048, None, 2048, ("diurnal", 300, 150), ("leak", 1200, 70)),
    ("shop", "session-cache", "redis", 2, 500, 1024, None, 1024, ("flat", 40, 10), ("flat", 300, 8)),
    ("platform", "ingress-nginx", "controller", 2, 100, 90, None, None, ("diurnal", 150, 120), ("flat", 160, 12)),
    ("platform", "fluent-bit", "fluent-bit", 8, 200, 512, None, 512, ("flat", 25, 8), ("flat", 48, 5)),
    ("platform", "prometheus", "prometheus", 1, 1000, 4096, None, 6144, ("flat", 450, 80), ("growth", 2800, 60)),
    ("batch", "report-generator", "job", 1, 4000, 8192, None, 8192, ("bursty", 30, 2600), ("flat", 700, 90)),
    ("shop", "image-resizer", "app", 2, None, None, None, None, ("bursty", 50, 700), ("flat", 260, 30)),
]

rows = []
for ns, wl, ct, rep, rc, rm, lc, lm, (cm, cb, cv), (mm, mb, mv) in W:
    for i in range(7 * 96):
        t = START + timedelta(minutes=15 * i)
        hour = t.hour + t.minute / 60
        day = 0.55 + 0.45 * math.sin((hour - 8) / 24 * 2 * math.pi) ** 2 if 7 <= hour <= 23 else 0.35
        if cm == "diurnal":
            cpu = cb + cv * day * 2 + r.gauss(0, cv * 0.15)
        elif cm == "bursty":
            cpu = cb + (cv * r.uniform(0.6, 1.0) if r.random() < 0.06 else r.gauss(0, cb * 0.2))
        else:
            cpu = cb + r.gauss(0, cv)
        if mm == "leak":
            mem = mb + (i % (96 * 3)) * 2.6 + r.gauss(0, mv * 0.2)  # restarts every 3 days
        elif mm == "growth":
            mem = mb + i * 1.4 + r.gauss(0, mv * 0.3)
        else:
            mem = mb + r.gauss(0, mv)
        if lc:
            cpu = min(cpu, lc * r.uniform(0.97, 1.0))  # the kernel throttles at the CPU limit
        if lm:
            mem = min(mem, lm * 0.995)
        rows.append([t.isoformat().replace("+00:00", "Z"), ns, wl, ct, round(max(1, cpu), 1), round(max(8, mem), 1),
                     rc or "", rm or "", lc or "", lm or "", rep])

with OUT.open("w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(["timestamp", "namespace", "workload", "container", "cpu_m", "mem_mib", "req_cpu_m", "req_mem_mib", "lim_cpu_m", "lim_mem_mib", "replicas"])
    w.writerows(rows)
print(OUT.name, len(rows), "rows")
