# Limitations

What this project does not do, does not prove, or gets wrong. Every item is
something observed on the running system, not a hypothetical. The measurements
behind them are in `docs/BENCHMARKS.md`.

## The headline: fairness holds, the latency SLO does not

Across two runs, tenant c — the noisy neighbour — absorbed **141 of 142** shed
requests, and tenant a was never shed once. That part works.

In the same runs, **tenant a exceeded its 2 s p99 TTFT bound in 4 of the 5
windows that completed any requests**, despite never being shed. Fair
queueing decides *whose* requests are refused when capacity runs out. It
cannot create capacity. On this machine there is not enough of it, so under
contention every tenant misses the latency target, the well-behaved ones
included.

**Under contention** is the operative qualifier, and the benchmark windows
are nearly all contended, because c spikes every two minutes. While the pool
is *not* contended the victims meet the SLO comfortably — 736 ms and 984 ms
p99 TTFT, both reading MET, in a window caught while filming the demo. So
this is not a system that is always slow. It is a pool that cannot absorb c's
spike and keep three tenants inside 2 s at the same time, on this hardware.

If you take one thing from this repository, it should be the first result, not
the second. The second is a property of a laptop, and it is stated here so
nobody has to discover it by running the thing.

## The pool is deliberately larger than the hardware

The committed config runs 4 replicas, each requesting **2 CPUs**, on a machine
with **6 physical cores** (12 logical). Kubernetes schedules against logical
CPUs so the pods start; llama.cpp throughput tracks physical cores, so they
do not all get what they asked for. `docker stats` attributes **804%** CPU to
the kind node during a run: the pool saturates the host by itself.

Scaling an unrelated 12-pod namespace to zero changed throughput by **+6.5%**.
The contention is not with other projects, it is internal.

To fit the hardware, lower `pool.capacityReplicas` or the replicas' CPU
requests in `deploy/k8s/15-config.yaml` and `deploy/kind/10-model-pool.yaml`.
Nothing in the system detects the oversubscription for you.

## The capacity constant drifts, and nothing checks it

`controller.replicaCapacityTokensPerSec` is the number the controller divides
demand by to turn a token rate into a replica count. It was measured at
**60.4** per replica on 2026-11-05 and at **38.0** on 2026-12-02 — same
machine, same config, 63% of the earlier figure, five weeks apart.

If it is too high the controller under-sizes the pool and every tenant queues.
Nothing validates it at startup, and nothing re-measures it. On a new machine
run `python scripts/measure-capacity.py --levels 1,2,4 --window 90` before
trusting any latency number.

Replicas also scale sub-linearly: measured 100.7 weighted tokens/s at 1
replica, 82.9 each at 2, 60.4 each at 4. Four replicas deliver about 2.4x one
replica, not 4x. On bare metal with CPU-pinned replicas the same ratio was
0.86 rather than 0.60, so this is a property of sharing a laptop, not of the
design — but it is the regime the committed config runs in.

## Host port bindings can fail silently

Observed on 2026-12-02: another project's `LoadBalancer` Service in Docker
Desktop's own Kubernetes held `127.0.0.1:8080`. That kind of binding appears
in neither `netstat` nor `Get-NetTCPConnection`. Docker establishes a
container's port bindings only when the container is **created**, so it
dropped the mapping, `kind create cluster` still succeeded, every later step
passed, and `up.ps1` reported a working stack over a URL that answered the
other project's 404. Restarting the node did not fix it. Recreating the node
did not fix it either, because the port was still held.

Mitigated, not eliminated: the dashboard moved off 8080 to **18080**, and
`up.ps1` now binds each host port before creating the cluster and stops with
the port's name instead of reporting success. A port taken *after* the
cluster is created will still break quietly.

## The dashboard against a cluster

The dashboard was built for the host-side A/B demo, where it runs both stacks
itself. The Kubernetes deployment runs it in **observe mode** instead
(`demo -observe-gateway -observe-controller`), where it only reads the
cluster.

Until 2026-12-02 most of it was blank in that mode: the per-tenant table read
"no completions" for every tenant while the gateway was reporting them, the
p99 TTFT chart drew nothing, and the scenario line claimed the SLO was
"TTFT ≤ 0 s … for 0% of requests". One cause, in three places. A scenario
names its tenants `A`, `B` and `C`; a cluster's tenants come from
`TenantScaler` resources, and Kubernetes names are lower case. The SLO lookup
in `describeScenario`, the chart's per-sample lookup and the table's lookup
all matched exactly, so each found nothing — and because the TTFT chart
scales its y axis to 1.25 × the SLO, a zero SLO collapsed the scale as well.
All three now match without regard to case, and a test covers the first.

What is still true in observe mode, by design rather than by defect:

- The **baseline panel says "Not run"** and takes half the width. There is no
  baseline stack to compare against when the dashboard is only watching.
- The **"Side by side" section stays empty** for the same reason.

So the page shows live TTFT per tenant against the SLO line, the replica
count, the per-tenant table and the decision log — but half the layout is
built for a comparison that observe mode does not perform.

## Things the design does not do

- **Requests are never preempted.** Slot reservation stops a borrower taking
  more than its share of the dispatch window, but a request already running
  on a replica runs to completion. A guaranteed tenant can still wait behind
  one.
- **Demand estimation is reactive.** The controller reads a token rate over a
  10 s window. A spike that starts and ends inside one cycle is absorbed by
  the gateway's queue, never by scaling. The Holt-Winters forecast helps only
  for load that is actually periodic.
- **The first control cycle is lost.** The controller and gateway restart
  together, so the first cycle cannot read gateway stats and fails static —
  it scales nothing rather than guessing. Correct, but it means roughly the
  first 10 s after a restart is unmanaged.
- **Tenants share a replica.** `slotsPerReplica` is 2 and llama.cpp runs 4
  slots per pod, so two tenants can occupy one replica. One tenant's long
  prompt still affects the other's time to first token. Fairness is enforced
  at the queue, not inside the engine.
- **API keys identify tenants; they are not an isolation boundary.** A key
  decides which tenant a request belongs to and caps its priority class, so a
  client cannot claim to be another tenant. It cannot stop a tenant consuming
  the whole share it was legitimately granted.

## What was never tested

- **GPUs.** Everything is CPU-only (`-ngl 0`). No GPU path was run or measured.
- **More than one node.** One kind node, so no cross-node scheduling and no
  real network between pods.
- **Models above 0.5B.** Qwen2.5-0.5B-Instruct Q4_K_M only. Token rates and
  TTFT for a 7B model would be different in kind, not just in degree.
- **Long runs.** The longest measurement here is 6 minutes. Nothing is known
  about drift, leaks or cache behaviour over hours.
- **More than three tenants**, or tenants with different SLOs.

## Measurement pitfalls found the hard way

- The gateway's `admittedWeightedTokensPerSec` is **not throughput**. It is
  arrivals minus shed, counted at admission, so it is bounded by the arrival
  rate and the shedding policy. Reading it as capacity gives a *higher*
  per-replica figure at 1 replica than at 4 — which is the tell that it is
  measuring the wrong thing. Throughput must come from the engines' own
  `llamacpp:prompt_tokens_total` and `llamacpp:tokens_predicted_total`.
- A p99 over a 10 s window with a handful of completions is mostly noise. The
  same tenant ranged from 1.0 s to 9.6 s inside one 6-minute run.
- `p99TtftSeconds: 0.0` in the controller's observation means **no completions
  in that window**, not a fast response. Averaging those zeros in would
  flatter the results substantially.
