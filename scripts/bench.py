"""Collect a steady-state benchmark from the running cluster.

    python scripts/bench.py [seconds] [out.json]

Records three independent views every 10 s so they can be checked against
each other:

  1. the controller's own observation (/status): per tenant, offered and
     admitted weighted token rate, queue, in-flight, shed count, p99 TTFT
  2. every replica's own llama-server token counters, read through the API
     server's pod proxy
  3. the pool size the controller actually applied

Throughput comes only from (2). The gateway's admittedWeightedTokensPerSec
looks like a throughput metric and is not one: it is arrivals minus shed,
counted at admission, so it is bounded by the arrival rate and the shedding
policy rather than by what the replicas got through. Reading it as capacity
gives a HIGHER per-replica figure at 1 replica than at 4, which is the tell.

Writes every raw sample to JSON, so each number in docs/BENCHMARKS.md can be
traced back to the sample it came from. This measures the cluster as it is
running; scripts/measure-capacity.py is the different job of driving the pool
through replica counts to calibrate replicaCapacityTokensPerSec.
"""
import json
import subprocess
import sys
import time
import urllib.request

NS = "tenantscaler"
WINDOW = int(sys.argv[1]) if len(sys.argv) > 1 else 600   # seconds
EVERY = 10
OUT = sys.argv[2] if len(sys.argv) > 2 else "bench.json"


def sh(args, timeout=60):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def kubectl(*args, timeout=60):
    rc, out, err = sh(["kubectl", "-n", NS] + list(args), timeout=timeout)
    if rc != 0:
        return None
    return out


def get_json(url, timeout=10):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"_error": str(e)}


def llama_pods():
    # Same selector the repo's own scripts/measure-capacity.py uses.
    out = kubectl("get", "pods", "-l", "app.kubernetes.io/name=model-pool",
                  "--field-selector=status.phase=Running",
                  "-o", "jsonpath={range .items[*]}{.metadata.name} {end}")
    return (out or "").split()


def engine_counters(pod):
    """prompt_tokens_total and tokens_predicted_total from llama-server.

    Read through the API server's pod proxy on the engine's own port 8000
    (llama-server serves /metrics on its API port, given --metrics). No exec,
    so it does not depend on a shell existing in the image.
    """
    rc, out, err = sh(["kubectl", "get", "--raw",
                       "/api/v1/namespaces/%s/pods/%s:8000/proxy/metrics" % (NS, pod)],
                      timeout=40)
    if rc != 0:
        return None
    pt = gt = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("llamacpp:prompt_tokens_total "):
            pt = float(s.split()[-1])
        elif s.startswith("llamacpp:tokens_predicted_total "):
            gt = float(s.split()[-1])
    if pt is None or gt is None:
        return None
    return (pt, gt)


def engine_total():
    """Summed counters over every ready replica, with the replica count."""
    pods = llama_pods()
    tot_in = tot_out = 0.0
    seen = 0
    for p in pods:
        c = engine_counters(p)
        if c:
            tot_in += c[0]
            tot_out += c[1]
            seen += 1
    return tot_in, tot_out, seen, len(pods)


print("collecting for %d s, sampling every %d s" % (WINDOW, EVERY), flush=True)

samples = []
t0 = time.time()
e_in0, e_out0, seen0, npods0 = engine_total()
print("engines at start: %d/%d reporting, in=%.0f out=%.0f" % (seen0, npods0, e_in0, e_out0), flush=True)

while time.time() - t0 < WINDOW:
    ts = time.time()
    st = get_json("http://127.0.0.1:18090/status")
    ts_rows = kubectl("get", "tenantscalers", "--no-headers")
    pool = kubectl("get", "deployment", "model-pool", "--no-headers",
                   "-o", "custom-columns=READY:.status.readyReplicas,DESIRED:.spec.replicas")
    samples.append({
        "t": round(ts - t0, 1),
        "status": st,
        "tenantscalers": (ts_rows or "").strip().splitlines(),
        "pool": (pool or "").strip().splitlines(),
    })
    done = len(samples)
    if done % 6 == 0:
        obs = (st or {}).get("observation", {}) or {}
        parts = []
        for t in obs.get("tenants", []) or []:
            parts.append("%s off=%.0f adm=%.0f shed=%d p99=%.1fs" % (
                t.get("tenant"), t.get("arrivalWeightedTokensPerSec", 0),
                t.get("admittedWeightedTokensPerSec", 0), t.get("shed", 0),
                t.get("p99TtftSeconds", 0)))
        print("  [%4.0fs] %s" % (ts - t0, " | ".join(parts)), flush=True)
    time.sleep(max(0.0, EVERY - (time.time() - ts)))

e_in1, e_out1, seen1, npods1 = engine_total()
elapsed = time.time() - t0

d_in, d_out = e_in1 - e_in0, e_out1 - e_out0
weighted = d_in + 2 * d_out

result = {
    "windowSeconds": round(elapsed, 1),
    "sampleEvery": EVERY,
    "engines": {
        "podsAtStart": npods0, "podsAtEnd": npods1,
        "reportingAtStart": seen0, "reportingAtEnd": seen1,
        "promptTokens": d_in, "generatedTokens": d_out,
        "weightedTokens": weighted,
        "weightedTokensPerSec": weighted / elapsed if elapsed else 0,
    },
    "samples": samples,
}
with open(OUT, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=1)

print("", flush=True)
print("=== engine-measured throughput over %.0f s ===" % elapsed)
print("  prompt tokens    %d" % d_in)
print("  generated tokens %d" % d_out)
print("  weighted (in + 2*out) %d  ->  %.1f weighted tokens/s" % (weighted, weighted / elapsed))
print("  replicas: %d at start, %d at end" % (npods0, npods1))
print("wrote %s (%d samples)" % (OUT, len(samples)))
