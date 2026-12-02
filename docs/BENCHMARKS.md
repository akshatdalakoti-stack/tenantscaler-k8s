# Benchmarks

Everything here was measured on one laptop on 2026-12-02, on the cluster
`./scripts/up.ps1` builds, with real llama.cpp replicas. Nothing is from the
simulator and nothing is projected. Where a number is unflattering it is still
here — the point of this file is that the claims can be checked, so
`docs/LIMITATIONS.md` says plainly what these numbers do **not** support.

Reproduce with:

```bash
python scripts/bench.py 360 .run/bench.json
```

## The machine

| | |
|---|---|
| CPU | AMD Ryzen 7 7445HS, **6 physical cores / 12 logical** |
| RAM | 15.2 GB total, 0.4 GB free at the start of the run |
| OS | Windows 11 Home 10.0.26300 |
| Docker | 29.9.3 (Docker Desktop, Linux containers in WSL2) |
| kind | v0.34.0-alpha |
| Model | Qwen2.5-0.5B-Instruct Q4_K_M, CPU only (`-ngl 0`) |
| Pool | 4 replicas, each requesting **2 CPUs** and 1 GiB, limits equal to requests |

Read that last row against the first: **the pool asks for 8 CPUs on a machine
with 6 physical cores.** Kubernetes schedules against logical CPUs, so the
pods fit and start; llama.cpp throughput tracks physical cores, so they do not
all get what they asked for. The host sat at 99–100% CPU for every run below,
and `docker stats` attributed **804%** of that to the kind node itself — the
pool saturates this machine on its own.

Two other projects' containers stayed running on purpose (6 `gopaycore-*`
containers and KEDA, together under 40% of one core). A third, a 12-pod
Kubernetes namespace, was scaled to zero between the two runs below, which is
the only difference between them.

## Method

Three independent views are recorded every 10 s, so they can be checked
against each other:

1. **The controller's own observation** (`/status`): per tenant, offered and
   admitted weighted token rate, queue length, in-flight, shed count, p99 TTFT.
2. **Each replica's own token counters** (`llamacpp:prompt_tokens_total`,
   `llamacpp:tokens_predicted_total`), read through the API server's pod proxy.
3. **The pool size** the controller actually applied.

Weighted tokens are `input + 2 x output`, the same accounting the controller
uses.

**Throughput is taken only from view 2.** The gateway's
`admittedWeightedTokensPerSec` looks like a throughput metric and is not one:
it is arrivals minus shed, counted at admission, so it is bounded by the
arrival rate and the shedding policy rather than by what the replicas got
through. Using it gives a *higher* per-replica figure at 1 replica than at 4,
which is the tell. An earlier version of this file was wrong for that reason.

## What the pool actually delivered

| Run | Window | Other 12-pod namespace | Engine-measured throughput |
|---|---|---|---|
| A | 303 s | running | **142.6** weighted tokens/s |
| B | 363 s | scaled to 0 | **151.9** weighted tokens/s |

Stopping a whole 12-pod namespace bought **+6.5%**. That is the useful part of
the comparison: on this machine the pool is not competing with other projects
in any meaningful way, it is competing with itself.

Against the calibration this cluster is configured with
(`replicaCapacityTokensPerSec: 60`, measured 2026-11-05):

| | Per replica | Aggregate at 4 |
|---|---|---|
| Calibrated 2026-11-05 | 60.4 | 241.5 |
| Measured 2026-12-02 (run B) | **38.0** | **151.9** |
| | | **63% of calibration** |

The same box, the same config, five weeks apart, 37% down. Nothing in
TenantScaler changed; what changed is what else the laptop was doing. That is
the honest headline: **on this hardware the capacity figure is not a constant,
and the controller divides demand by it to size the pool.**

## Who got shed

This is the result the project exists to produce. Tenants a and b are
well-behaved; c is the noisy neighbour (priority 50, a 40 s spike every 2 min).

Shed requests per 10 s sample, across both runs:

| Tenant | Run A | Run B | Total |
|---|---|---|---|
| a | 0, 0, 0, 0, 0 | 0, 0, 0, 0, 0, 0 | **0** |
| b | 0, 0, 0, 0, 0 | 0, 0, 1, 0, 0, 0 | **1** |
| c | 14, 0, 19, 0, 25 | 0, 39, 5, 18, 0, 21 | **141** |

**c absorbed 141 of 142 shed requests — 99.3%.** Tenant a was never shed once,
in any window, in either run, while offering up to 106 weighted tokens/s. At
its peak c offered **771** weighted tokens/s into a pool delivering about 152,
was granted its guarantee plus one borrowed replica, and had the rest refused
with 429.

That property held under every condition tested, including the runs where the
host was fully saturated. It is a property of the arbiter and the gateway's
queueing, not of having spare hardware.

## Latency, which is the part that fails

TTFT SLO: p99 ≤ 2 s at 0.99 attainment. Per-sample p99 TTFT, run B:

| Tenant | p99 TTFT per 10 s window (s) |
|---|---|
| a | 1.8, 6.3, —, 2.6, 2.1, 5.9 |
| b | 1.5, 1.0, 4.2, 2.0, 1.8, 9.6 |
| c | 1.4, 1.2, 8.2, 5.5, —, 1.7 |

(— means the window completed no requests, so there is no p99. The raw JSON
reports those as `0.0`, which is absence of data, not a fast response.)

**Tenant a exceeded its 2 s TTFT bound in 4 of the 5 windows that had
completions, despite never being shed.** So the system protected a's *share*
and refused c's excess traffic exactly as designed, and a still missed its
latency target — because the pool is too small for the offered load on this
hardware, which no amount of fair queueing fixes.

Two caveats that cut against reading too much into these figures:

- A p99 over a 10 s window with a handful of completions is a very noisy
  statistic. The spread here (1.0 s to 9.6 s for the same tenant within one
  6-minute run) is mostly that noise, not a change in behaviour.
- These windows are not independent samples of a steady state: c's spike
  profile means the pool alternates between contended and idle every 2 minutes.

## What these numbers support, and what they do not

Supported:

- The arbiter concentrates shedding on the tenant that caused the contention.
  141 of 142, with a never touched, is not a marginal effect.
- The controller sizes and resizes the pool without flapping, and fails static
  when it cannot read its inputs.
- The whole thing comes up from one command on one PC and stays up.

Not supported, and not claimed:

- Any latency SLO. It was missed, by well-behaved tenants, in most windows.
- Any absolute throughput number as a property of TenantScaler. 151.9
  weighted tokens/s describes this laptop running 4 CPU-only replicas of a
  0.5B model while oversubscribed, nothing more.
- Any extrapolation to GPUs, to larger models, or to more than one node. None
  of those were tested.

`docs/LIMITATIONS.md` has the full list.
