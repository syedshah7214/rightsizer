from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from rightsizer.api import app
from rightsizer.cli import main
from rightsizer.engine import InputError, Policy, analyze, parse_csv, weighted_percentile

SAMPLE = Path(__file__).resolve().parents[1] / "rightsizer" / "samples" / "shop-cluster-7d.csv"
HEAD = "timestamp,namespace,workload,container,cpu_m,mem_mib,req_cpu_m,req_mem_mib,lim_cpu_m,lim_mem_mib,replicas\n"


def synth(cpu, mem, req=("1000", "1024", "", "2048", "2")):
    rows = [
        f"2026-11-23T{h:02d}:{m:02d}:00Z,ns,app,c,{cpu(i)},{mem(i)},{','.join(req)}"
        for i, (h, m) in enumerate((h, m) for h in range(24) for m in (0, 30))
    ]
    return HEAD + "\n".join(rows)


def test_weighted_percentile():
    assert weighted_percentile([1, 2, 3, 4], [1, 1, 1, 1], 50) == 2
    assert weighted_percentile([1, 2, 3, 4], [0, 0, 0, 1], 10) == 4
    with pytest.raises(InputError):
        weighted_percentile([1], [0], 50)


def test_overprovisioned_container_saves_money():
    r = analyze(synth(lambda i: 100 + i % 5, lambda i: 200 + i % 7))
    w = r["workloads"][0]
    assert w["recommended"]["req_cpu_m"] < 200 and w["recommended"]["req_mem_mib"] < 300
    assert w["savings_month"] > 0 and {"CPU_OVERPROVISIONED", "MEM_OVERPROVISIONED"} <= {x["kind"] for x in w["risks"]}
    assert w["recommended"]["lim_mem_mib"] >= w["recommended"]["req_mem_mib"]


def test_oom_and_throttle_risks():
    oom = analyze(synth(lambda i: 50, lambda i: 1900 + i, ("100", "1024", "", "2048", "1")))["workloads"][0]
    assert "OOM_RISK" in {x["kind"] for x in oom["risks"]}
    thr = analyze(synth(lambda i: 480 + i % 30, lambda i: 100, ("200", "256", "500", "512", "1")))["workloads"][0]
    assert "CPU_THROTTLING" in {x["kind"] for x in thr["risks"]}
    none = analyze(synth(lambda i: 10, lambda i: 50, ("", "", "", "", "1")))["workloads"][0]
    assert none["current"]["qos"] == "BestEffort" and "NO_REQUESTS" in {x["kind"] for x in none["risks"]}


def test_bursty_keeps_a_share_of_p99():
    w = analyze(synth(lambda i: 2000 if i % 10 == 0 else 20, lambda i: 100))["workloads"][0]
    assert w["recommended"]["req_cpu_m"] >= 600 and "BURSTY_CPU" in {x["kind"] for x in w["risks"]}


def test_recency_weighting_changes_result():
    text = synth(lambda i: 1000 if i < 24 else 100, lambda i: 100)
    short = analyze(text, Policy(half_life_h=1))["workloads"][0]["recommended"]["req_cpu_m"]
    long = analyze(text, Policy(half_life_h=720))["workloads"][0]["recommended"]["req_cpu_m"]
    assert short < long


def test_sample_cluster():
    r = analyze(SAMPLE.read_text())
    s = r["summary"]
    assert r["containers"] == 12 and s["savings_month"] > 300 and s["high_risks"] == 2
    kinds = {w["workload"]: {x["kind"] for x in w["risks"]} for w in r["workloads"]}
    assert "OOM_RISK" in kinds["recommendations"] and "CPU_THROTTLING" in kinds["catalog-api"]
    assert "MEMORY_GROWTH" in kinds["prometheus"] and "NO_REQUESTS" in kinds["image-resizer"]
    patch = yaml.safe_load(r["workloads"][0]["patch"])
    assert patch["kind"] == "Deployment" and "resources" in patch["spec"]["template"]["spec"]["containers"][0]


@pytest.mark.parametrize(
    "text,msg",
    [
        ("a,b\n1,2\n", "columns"),
        (HEAD + "bad,ns,a,c,1,1,,,,,1\n", "timestamp"),
        (HEAD + "2026-11-23T00:00:00Z,ns,a,c,x,1,,,,,1\n", "number"),
        (HEAD + "2026-11-23T00:00:00Z,ns,a,c,-1,1,,,,,1\n", ">= 0"),
        (HEAD, "no data"),
        (HEAD + "2026-11-23T00:00:00Z,ns,a,c,1,1,,,,,1\n", "12 samples"),
    ],
)
def test_input_errors(text, msg):
    with pytest.raises(InputError, match=msg):
        analyze(text)


def test_policy_validation_and_parse():
    with pytest.raises(InputError):
        Policy(margin=5).validate()
    with pytest.raises(InputError):
        Policy(cpu_percentile=10).validate()
    assert parse_csv(SAMPLE.read_text())[0].spec["replicas"] == 6


def test_cli(tmp_path, capsys):
    assert main(["analyze", str(SAMPLE), "--patches", str(tmp_path / "p")]) == 0
    assert "RightSizer" in capsys.readouterr().out and len(list((tmp_path / "p").glob("*.yaml"))) == 12
    assert main(["analyze", str(SAMPLE), "--fail-on-risk", "--format", "json", "--cpu-limit"]) == 1
    assert main(["analyze", str(tmp_path / "missing.csv")]) == 2


def test_api():
    c = TestClient(app)
    assert c.get("/health").json()["status"] == "ok"
    r = c.post("/api/analyze", json={})
    assert r.status_code == 200 and r.json()["containers"] == 12 and "synthetic" in r.json()["source"]
    up = c.post("/api/analyze", json={"csv": synth(lambda i: 50, lambda i: 60), "policy": {"margin": 0.3}})
    assert up.status_code == 200 and up.json()["source"] == "upload"
    assert c.post("/api/analyze", json={"csv": "a,b\n"}).status_code == 422
    assert c.post("/api/analyze", json={"policy": {"margin": 9}}).status_code == 422
    assert c.get("/api/sample.csv").status_code == 200
    assert "RightSizer" in c.get("/").text
