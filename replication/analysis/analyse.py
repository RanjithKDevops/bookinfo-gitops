#!/usr/bin/env python3
"""
Analysis for the Istio / GitOps latency experiment.

Reads the results/ tree produced by run_experiment.sh, recomputes percentiles
from the UNROUNDED per-request samples, excludes the ramp-up window, and
produces:

  results/summary_per_run.csv   one row per run
  results/summary_per_cell.csv  one row per (mesh, users) cell
  results/stats_tests.txt       Welch and paired t-tests, Mann-Whitney, CIs
  results/fig_p99_vs_load.png   P99 against concurrency, mesh off vs on
  results/fig_p99_vs_load.svg   vector version for the report
  results/fig_throughput.png    throughput against concurrency
  results/fig_cdf_<n>users.png  latency CDF per load level

Usage:
    python3 analyse.py                 # defaults to ./results
    python3 analyse.py --ramp-pad 30   # seconds discarded from run start
"""

from __future__ import annotations

import argparse
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

DIR_RE = re.compile(r"mesh-(?P<mesh>off|on)_users-(?P<users>\d+)_run-(?P<run>\d+)")

# Colour-blind-safe pair, printable in greyscale.
COLOUR = {"off": "#0b7285", "on": "#c0392b"}
LABEL = {"off": "Baseline (no sidecar)", "on": "Istio enabled (sidecar)"}


def load_runs(root: Path, ramp_pad: float) -> pd.DataFrame:
    """One row per run, with percentiles recomputed from raw samples."""
    rows = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        m = DIR_RE.fullmatch(d.name)
        if not m:
            continue
        raw = d / "raw_response_times.csv"
        if not raw.exists():
            print(f"[skip] no raw samples in {d.name}")
            continue

        df = pd.read_csv(raw)
        if df.empty:
            print(f"[skip] empty raw samples in {d.name}")
            continue

        t0 = df["epoch"].min()
        steady = df[df["epoch"] >= t0 + ramp_pad].copy()
        if steady.empty:
            print(f"[skip] no steady-state samples in {d.name}")
            continue

        rt = steady["response_time_ms"].to_numpy(dtype=float)
        window = steady["epoch"].max() - steady["epoch"].min()
        ok = steady["failed"] == 0

        rows.append({
            "mesh": m["mesh"],
            "users": int(m["users"]),
            "run": int(m["run"]),
            "n_samples": len(rt),
            "window_s": round(window, 1),
            "throughput_rps": round(len(rt) / window, 2) if window > 0 else np.nan,
            "failure_pct": round(100.0 * (~ok).mean(), 3),
            "mean_ms": round(float(rt.mean()), 1),
            "median_ms": round(float(np.percentile(rt, 50)), 1),
            "p95_ms": round(float(np.percentile(rt, 95)), 1),
            "p99_ms": round(float(np.percentile(rt, 99)), 1),
            "p999_ms": round(float(np.percentile(rt, 99.9)), 1),
            "max_ms": round(float(rt.max()), 1),
        })
    return pd.DataFrame(rows).sort_values(["users", "mesh", "run"]).reset_index(drop=True)


def per_cell(runs: pd.DataFrame) -> pd.DataFrame:
    """Mean and standard deviation across repeats for each (mesh, users) cell."""
    agg = (runs.groupby(["mesh", "users"])
                .agg(runs_n=("run", "count"),
                     p99_mean=("p99_ms", "mean"),
                     p99_sd=("p99_ms", "std"),
                     mean_mean=("mean_ms", "mean"),
                     mean_sd=("mean_ms", "std"),
                     tp_mean=("throughput_rps", "mean"),
                     tp_sd=("throughput_rps", "std"),
                     fail_mean=("failure_pct", "mean"))
                .reset_index())
    return agg.round(2)


def ci95(x: np.ndarray) -> tuple[float, float]:
    n = len(x)
    if n < 2:
        return (math.nan, math.nan)
    se = x.std(ddof=1) / math.sqrt(n)
    tc = stats.t.ppf(0.975, n - 1)
    return (x.mean() - tc * se, x.mean() + tc * se)


def run_tests(runs: pd.DataFrame, out: Path) -> None:
    lines: list[str] = []
    w = lines.append

    w("Statistical comparison of P99 inter-service latency, mesh off vs mesh on")
    w("Percentiles recomputed from unrounded per-request samples, ramp-up excluded.")
    w("")

    for users in sorted(runs["users"].unique()):
        a = runs[(runs.users == users) & (runs.mesh == "off")]["p99_ms"].to_numpy(float)
        b = runs[(runs.users == users) & (runs.mesh == "on")]["p99_ms"].to_numpy(float)
        w(f"--- {users} concurrent users " + "-" * 44)
        w(f"baseline P99 (ms): {np.round(a, 1).tolist()}")
        w(f"Istio    P99 (ms): {np.round(b, 1).tolist()}")

        if len(a) == 0 or len(b) == 0:
            w("insufficient data for this load level")
            w("")
            continue

        w(f"baseline mean {a.mean():.1f} ms (sd {a.std(ddof=1) if len(a)>1 else float('nan'):.1f})")
        w(f"Istio    mean {b.mean():.1f} ms (sd {b.std(ddof=1) if len(b)>1 else float('nan'):.1f})")

        delta = b.mean() - a.mean()
        w(f"absolute overhead  {delta:+.1f} ms")
        if a.mean() > 0:
            w(f"relative overhead  {100.0 * delta / a.mean():+.1f} %")

        # Independent-samples tests. The runs are not naturally paired: run 1
        # with the mesh off shares nothing with run 1 with the mesh on beyond
        # its ordinal position, so an unpaired test is the defensible choice.
        if len(a) > 1 and len(b) > 1:
            t, p = stats.ttest_ind(b, a, equal_var=False)
            w(f"Welch t-test:      t = {t:.3f}, p = {p:.5f}")
            try:
                u, pu = stats.mannwhitneyu(b, a, alternative="two-sided")
                w(f"Mann-Whitney U:    U = {u:.1f}, p = {pu:.5f}")
            except ValueError as exc:
                w(f"Mann-Whitney U:    not computed ({exc})")

            pooled = math.sqrt((a.var(ddof=1) + b.var(ddof=1)) / 2)
            if pooled > 0:
                w(f"Cohen's d:         {delta / pooled:.2f}")

            # CI on the difference of means (Welch).
            se = math.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
            dof = (a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b)) ** 2 / (
                (a.var(ddof=1) / len(a)) ** 2 / (len(a) - 1)
                + (b.var(ddof=1) / len(b)) ** 2 / (len(b) - 1))
            tc = stats.t.ppf(0.975, dof)
            w(f"95% CI on overhead: [{delta - tc*se:.1f}, {delta + tc*se:.1f}] ms")
            w(f"exceeds 10 ms threshold: {'yes' if delta - tc*se > 10 else 'not demonstrated'}")
        else:
            w("fewer than two repeats per group: no inferential test attempted")
        w("")

    # Throughput, which is an outcome rather than a control in a closed-loop test.
    w("Throughput (requests/second, steady state)")
    for users in sorted(runs["users"].unique()):
        a = runs[(runs.users == users) & (runs.mesh == "off")]["throughput_rps"].to_numpy(float)
        b = runs[(runs.users == users) & (runs.mesh == "on")]["throughput_rps"].to_numpy(float)
        if len(a) and len(b):
            drop = 100.0 * (1 - b.mean() / a.mean()) if a.mean() else math.nan
            w(f"{users:>4} users: baseline {a.mean():7.1f}  Istio {b.mean():7.1f}  change {-drop:+.1f} %")
    w("")

    out.write_text("\n".join(lines))
    print("\n".join(lines))


def plot_p99(cell: pd.DataFrame, out_base: Path) -> None:
    fig, ax = plt.subplots(figsize=(7.0, 4.2))
    for mesh in ("off", "on"):
        sub = cell[cell.mesh == mesh].sort_values("users")
        if sub.empty:
            continue
        ax.errorbar(sub["users"], sub["p99_mean"],
                    yerr=sub["p99_sd"].fillna(0),
                    marker="o", capsize=4, linewidth=1.8,
                    color=COLOUR[mesh], label=LABEL[mesh])
    ax.set_xlabel("Concurrent users")
    ax.set_ylabel("P99 response time (ms)")
    ax.set_title("P99 inter-service latency against offered concurrency")
    ax.grid(alpha=0.25, linewidth=0.6)
    ax.legend(frameon=False)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_base.with_suffix(".png"), dpi=220)
    fig.savefig(out_base.with_suffix(".svg"))
    plt.close(fig)


def plot_throughput(cell: pd.DataFrame, out_base: Path) -> None:
    fig, ax = plt.subplots(figsize=(7.0, 4.2))
    for mesh in ("off", "on"):
        sub = cell[cell.mesh == mesh].sort_values("users")
        if sub.empty:
            continue
        ax.errorbar(sub["users"], sub["tp_mean"], yerr=sub["tp_sd"].fillna(0),
                    marker="s", capsize=4, linewidth=1.8,
                    color=COLOUR[mesh], label=LABEL[mesh])
    ax.set_xlabel("Concurrent users")
    ax.set_ylabel("Sustained throughput (requests/second)")
    ax.set_title("Achieved throughput against offered concurrency")
    ax.grid(alpha=0.25, linewidth=0.6)
    ax.legend(frameon=False)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_base.with_suffix(".png"), dpi=220)
    fig.savefig(out_base.with_suffix(".svg"))
    plt.close(fig)


def plot_cdfs(root: Path, ramp_pad: float, outdir: Path) -> None:
    """Latency CDF per load level: shows the whole distribution, not just P99."""
    buckets: dict[tuple[int, str], list[np.ndarray]] = {}
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        m = DIR_RE.fullmatch(d.name)
        raw = d / "raw_response_times.csv"
        if not m or not raw.exists():
            continue
        df = pd.read_csv(raw)
        if df.empty:
            continue
        t0 = df["epoch"].min()
        rt = df[df["epoch"] >= t0 + ramp_pad]["response_time_ms"].to_numpy(float)
        if rt.size:
            buckets.setdefault((int(m["users"]), m["mesh"]), []).append(rt)

    for users in sorted({u for u, _ in buckets}):
        fig, ax = plt.subplots(figsize=(7.0, 4.2))
        for mesh in ("off", "on"):
            arrs = buckets.get((users, mesh))
            if not arrs:
                continue
            rt = np.sort(np.concatenate(arrs))
            y = np.arange(1, rt.size + 1) / rt.size
            ax.plot(rt, y, linewidth=1.8, color=COLOUR[mesh], label=LABEL[mesh])
        ax.axhline(0.99, linestyle="--", linewidth=0.9, color="#555555")
        ax.text(ax.get_xlim()[1], 0.99, " P99", va="center", fontsize=8, color="#555555")
        ax.set_xlabel("Response time (ms)")
        ax.set_ylabel("Cumulative proportion of requests")
        ax.set_title(f"Response-time distribution at {users} concurrent users")
        ax.set_ylim(0, 1.02)
        ax.grid(alpha=0.25, linewidth=0.6)
        ax.legend(frameon=False, loc="lower right")
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        fig.tight_layout()
        fig.savefig(outdir / f"fig_cdf_{users}users.png", dpi=220)
        fig.savefig(outdir / f"fig_cdf_{users}users.svg")
        plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results", type=Path)
    ap.add_argument("--ramp-pad", default=30.0, type=float,
                    help="seconds discarded from the start of each run")
    args = ap.parse_args()

    root: Path = args.results
    if not root.exists():
        raise SystemExit(f"{root} does not exist; run run_experiment.sh first")

    runs = load_runs(root, args.ramp_pad)
    if runs.empty:
        raise SystemExit("no usable runs found")

    runs.to_csv(root / "summary_per_run.csv", index=False)
    cell = per_cell(runs)
    cell.to_csv(root / "summary_per_cell.csv", index=False)

    print("\nPer-run summary\n" + runs.to_string(index=False))
    print("\nPer-cell summary\n" + cell.to_string(index=False))

    run_tests(runs, root / "stats_tests.txt")
    plot_p99(cell, root / "fig_p99_vs_load")
    plot_throughput(cell, root / "fig_throughput")
    plot_cdfs(root, args.ramp_pad, root)
    print(f"\nWrote summaries, stats_tests.txt and figures to {root}/")


if __name__ == "__main__":
    main()
