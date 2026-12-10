# Load-test method

How the measurements were taken, and how to repeat them. The scripts live in
[`replication/load-testing/`](../replication/load-testing) and
[`replication/analysis/`](../replication/analysis).

## Experimental design

| Factor | Levels |
|---|---|
| Mesh state (independent variable) | `off` (`istio-injection=disabled`), `on` (`istio-injection=enabled`) |
| Concurrent users | 100, 250, 500 |
| Repetitions per cell | 3 |

That is 2 x 3 x 3 = 18 runs. The dependent variable is the P99 response time
of `GET /productpage`, which fans out to `details`, `reviews` and `ratings`
inside the cluster.

## Load profile

[`locustfile.py`](../replication/load-testing/locustfile.py) defines one user
type that requests `/productpage` with **no think time**
(`wait_time = constant(0)`). This is a closed-loop generator: concurrency is
what we control, and throughput is an observed outcome.

The same file adds a request listener that writes every **unrounded**
response time, with a wall-clock timestamp, to `raw_response_times.csv`.
Locust's own percentiles are bucketed (to the nearest 10 ms below 1 s and
the nearest 100 ms above), which is coarser than the effect being studied.

## What one run does

[`run_experiment.sh`](../replication/load-testing/run_experiment.sh):

1. Creates the `loadtest` namespace with injection disabled and publishes
   `locustfile.py` as a ConfigMap.
2. For each mesh state: relabels `default`, deletes the Bookinfo pods, waits
   for Ready, settles for 60 s, and records the pod list (`1/1` or `2/2`).
3. For each user count and repetition: starts a Locust pod
   (requests 800m CPU / 1 Gi, limit 1500m / 2 Gi) that ramps at 10 users/s,
   runs for `RAMP_PAD + STEADY` seconds, then copies its CSVs out with
   `kubectl exec ... cat`.
4. Records `generator_top.txt`, `app_top.txt` and `app_pods.txt`, deletes the
   Locust pod and cools down for 45 s.

Every setting can be overridden from the environment:

| Variable | Default | Meaning |
|---|---|---|
| `USERS_LIST` | `100 250 500` | Concurrency levels |
| `MESH_STATES` | `off on` | Order of mesh states |
| `REPEATS` | `3` | Runs per cell |
| `SPAWN_RATE` | `10` | Users started per second |
| `RAMP_PAD` | `30` | Seconds discarded as ramp-up |
| `STEADY` | `180` | Seconds of steady-state measurement |
| `LOCUST_IMAGE` | `locustio/locust:latest` | Generator image |
| `OUTDIR` | `results` | Output directory (relative to where you run it) |

The settings actually used for the committed results are recorded in
[`replication/results/environment.txt`](../replication/results/environment.txt).

## Running it

```bash
cd replication/load-testing
chmod +x run_experiment.sh

# Smoke test first: one short run
REPEATS=1 STEADY=60 USERS_LIST="100" ./run_experiment.sh

# Full matrix, 18 runs
./run_experiment.sh
```

Output goes to `results/mesh-<state>_users-<n>_run-<i>/` in the current
directory, one folder per run:

| File | Contents |
|---|---|
| `raw_response_times.csv` | Every request: epoch, method, name, unrounded ms, length, failed |
| `locust_stats.csv`, `locust_stats_history.csv`, `locust_failures.csv` | Locust's own summaries |
| `locust_stdout.log`, `locust_version.txt` | Generator log and version |
| `generator_top.txt` | Locust pod CPU and memory |
| `app_top.txt`, `app_pods.txt` | Bookinfo pod usage and READY state |

## Validity checks

- **Generator saturation.** If `generator_top.txt` shows the Locust pod at or
  near its 1500m CPU limit, the generator was the bottleneck and the run is
  invalid.
- **Mesh state.** `app_pods.txt` must show `2/2` for mesh-on runs and `1/1`
  for mesh-off runs.
- **No port-forward.** Never drive load through `kubectl port-forward`. A
  pilot that did so overstated the mesh's throughput cost (46% against 10%
  measured in-cluster).

## Analysis

```bash
pip install pandas numpy scipy matplotlib
python3 ../analysis/analyse.py --results results --ramp-pad 30
```

[`analyse.py`](../replication/analysis/analyse.py) recomputes the percentiles
from the raw samples, drops the first `--ramp-pad` seconds of each run, and
writes into the results directory:

- `summary_per_run.csv`: one row per run
- `summary_per_cell.csv`: mean and standard deviation per (mesh, users) cell
- `stats_tests.txt`: Welch t-test, Mann-Whitney U, Cohen's d and 95% CI on
  the P99 overhead per load level
- `fig_p99_vs_load`, `fig_throughput`, `fig_cdf_<n>users`: figures as PNG
  (and SVG for the P99 plot)
