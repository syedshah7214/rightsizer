"""RightSizer command line.

    python -m rightsizer analyze usage.csv
    python -m rightsizer analyze usage.csv --margin 0.2 --format json
    python -m rightsizer analyze usage.csv --patches out/      # one YAML patch per workload

Exit codes: 0 = ok, 1 = high risks found with --fail-on-risk, 2 = invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import InputError, Policy, analyze


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="rightsizer", description="Kubernetes requests/limits recommendations from real usage"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze", help="analyse a usage CSV")
    a.add_argument("file")
    a.add_argument("--margin", type=float, default=0.15)
    a.add_argument("--half-life", type=float, default=24.0, help="recency half-life in hours")
    a.add_argument("--cpu-limit", action="store_true", help="also recommend CPU limits")
    a.add_argument("--price-vcpu", type=float, default=0.0316, help="price per vCPU-hour")
    a.add_argument("--price-gib", type=float, default=0.0042, help="price per GiB-hour")
    a.add_argument("--format", choices=["text", "json"], default="text")
    a.add_argument("--patches", help="write one Deployment patch YAML per workload into this folder")
    a.add_argument("--fail-on-risk", action="store_true")
    args = p.parse_args(argv)
    try:
        pol = Policy(
            margin=args.margin,
            half_life_h=args.half_life,
            set_cpu_limit=args.cpu_limit,
            price_vcpu_hour=args.price_vcpu,
            price_gib_hour=args.price_gib,
        )
        r = analyze(Path(args.file).read_text(encoding="utf-8"), pol)
    except (OSError, InputError, ValueError) as exc:
        print(f"rightsizer: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(r, indent=2))
    else:
        s = r["summary"]
        print(
            f"RightSizer: {r['containers']} containers · CPU {s['cpu_requested_cores']} → {s['cpu_recommended_cores']} cores · "
            f"memory {s['mem_requested_gib']} → {s['mem_recommended_gib']} GiB · ${s['cost_month_now']:.0f} → ${s['cost_month_new']:.0f}/month"
        )
        for w in r["workloads"]:
            cur, rec = w["current"], w["recommended"]
            print(
                f"  {w['key']:<42} cpu {cur['req_cpu_m'] or '-':>6} → {rec['req_cpu_m']:>5}m   mem {cur['req_mem_mib'] or '-':>6} → {rec['req_mem_mib']:>5}Mi"
                f"   ${w['savings_month']:>8.2f}/mo  {' '.join(x['kind'] for x in w['risks'])}"
            )
    if args.patches:
        out = Path(args.patches)
        out.mkdir(parents=True, exist_ok=True)
        for w in r["workloads"]:
            (out / f"{w['namespace']}-{w['workload']}-{w['container']}.yaml").write_text(w["patch"], encoding="utf-8")
        print(f"rightsizer: wrote {len(r['workloads'])} patches to {out}", file=sys.stderr)
    return 1 if args.fail_on_risk and r["summary"]["high_risks"] else 0
