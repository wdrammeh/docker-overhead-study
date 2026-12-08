#!/usr/bin/env python3
"""Analyze results/load.csv and results/startup.csv.

Usage:  python3 analyze.py [results_dir]
Needs:  pip install pandas numpy scipy matplotlib

Outputs (in the results dir):
  summary_load.csv, summary_startup.csv        mean / sd / 95% CI (t-distribution) per condition
  overhead_load.csv, overhead_startup.csv      % difference vs native with 95% bootstrap CI,
                                               Welch t-test p-value, Bonferroni-adjusted p-value,
                                               equivalent_within_5pct (95% CI entirely within +/-5%)
  fig_throughput.png, fig_latency_p50.png, fig_latency_p99.png, fig_cpu.png, fig_startup.png
"""
import sys
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd
from scipy import stats

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

RES = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "results"
MODES = ["native", "docker-bridge", "docker-host"]
LABELS = ["native", "bridge", "host"]
COLORS = {"native": "#4C72B0", "docker-bridge": "#DD8452", "docker-host": "#55A868"}
EQUIV_MARGIN_PCT = 5.0  # pre-specified practical-equivalence margin (see proposal, Section 3.8)
rng = np.random.default_rng(0)
pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 50)


def ci95(x):
    x = np.asarray(x, float)
    if len(x) < 2:
        return np.nan
    return stats.t.ppf(0.975, len(x) - 1) * x.std(ddof=1) / np.sqrt(len(x))


def boot_pct_diff(treat, base, n=10000):
    """95% bootstrap CI for 100 * (mean(treat) / mean(base) - 1)."""
    t, b = np.asarray(treat, float), np.asarray(base, float)
    it = rng.integers(0, len(t), (n, len(t)))
    ib = rng.integers(0, len(b), (n, len(b)))
    d = 100.0 * (t[it].mean(axis=1) / b[ib].mean(axis=1) - 1.0)
    return np.percentile(d, [2.5, 97.5])


def as_tuple(k):
    return k if isinstance(k, tuple) else (k,)


def summarize(df, keys, metrics):
    rows = []
    for k, g in df.groupby(keys):
        row = dict(zip(keys, as_tuple(k)))
        row["n"] = len(g)
        for m in metrics:
            row[m + "_mean"] = g[m].mean()
            row[m + "_sd"] = g[m].std(ddof=1)
            row[m + "_ci95"] = ci95(g[m])
        rows.append(row)
    return pd.DataFrame(rows)


def overhead(df, keys, metrics):
    """keys = grouping columns EXCLUDING mode. Compares each Docker mode to native."""
    rows = []
    for k, g in df.groupby(keys):
        base = g[g["mode"] == "native"]
        for mode in ("docker-bridge", "docker-host"):
            t = g[g["mode"] == mode]
            if len(base) < 2 or len(t) < 2:
                continue
            for m in metrics:
                lo, hi = boot_pct_diff(t[m], base[m])
                p = stats.ttest_ind(t[m], base[m], equal_var=False).pvalue
                row = dict(zip(keys, as_tuple(k)))
                row.update(mode=mode, metric=m, native_mean=base[m].mean(), mode_mean=t[m].mean(),
                           pct_diff=100.0 * (t[m].mean() / base[m].mean() - 1.0),
                           ci95_lo=lo, ci95_hi=hi,
                           equivalent_within_5pct=bool(lo >= -EQUIV_MARGIN_PCT and hi <= EQUIV_MARGIN_PCT),
                           p_welch=p)
                rows.append(row)
    out = pd.DataFrame(rows)
    if len(out):
        out["p_bonferroni"] = (out["p_welch"] * len(out)).clip(upper=1.0)
    return out


def panel_plot(summ, metric, ylabel, fname):
    combos = summ[["endpoint", "conn"]].drop_duplicates().values.tolist()
    fig, axes = plt.subplots(1, len(combos), figsize=(3.0 * len(combos), 3.8))
    axes = np.atleast_1d(axes)
    for ax, (ep, cn) in zip(axes, combos):
        s = summ[(summ.endpoint == ep) & (summ.conn == cn)].set_index("mode").reindex(MODES)
        ax.bar(range(3), s[metric + "_mean"], yerr=s[metric + "_ci95"], capsize=4,
               color=[COLORS[m] for m in MODES])
        ax.set_xticks(range(3))
        ax.set_xticklabels(LABELS)
        ax.set_title("%s\n%s" % (ep, cn), fontsize=10)
    axes[0].set_ylabel(ylabel)
    fig.tight_layout()
    fig.savefig(RES / fname, dpi=200)
    plt.close(fig)


def analyze_load():
    path = RES / "load.csv"
    if not path.exists():
        print("no load.csv, skipping")
        return
    df = pd.read_csv(path)
    bad = df[df["non2xx"] > 0]
    if len(bad):
        print("Dropping %d runs with non-2xx responses" % len(bad))
        df = df[df["non2xx"] == 0]
    errs = df[df["socket_errors"] > 0]
    if len(errs):
        print("WARNING: %d runs had socket errors (kept):" % len(errs))
        print(errs.groupby(["mode", "endpoint", "conn"]).size().to_string())
    print("Mean CPU steal on server core: %.2f%%  (high values = noisy neighbours)"
          % df["srv_core_steal_pct"].mean())

    metrics = ["rps", "p50_ms", "p90_ms", "p99_ms", "srv_proc_cpu_pct", "srv_core_busy_pct",
               "cli_core_busy_pct", "srv_rss_kb"]
    keys = ["endpoint", "conn", "mode"]
    summ = summarize(df, keys, metrics)
    summ.to_csv(RES / "summary_load.csv", index=False)
    ov = overhead(df, ["endpoint", "conn"], ["rps", "p50_ms", "p99_ms", "srv_proc_cpu_pct"])
    ov.to_csv(RES / "overhead_load.csv", index=False)

    print("\n=== LOAD: mean +/- 95% CI ===")
    show = summ[["endpoint", "conn", "mode", "n", "rps_mean", "rps_ci95", "p50_ms_mean", "p99_ms_mean",
                 "p99_ms_ci95", "srv_proc_cpu_pct_mean"]]
    print(show.round(3).to_string(index=False))
    print("\n=== LOAD: overhead vs native (%) ===")
    print(ov.round(3).to_string(index=False))

    panel_plot(summ, "rps", "requests / second", "fig_throughput.png")
    panel_plot(summ, "p50_ms", "p50 latency (ms)", "fig_latency_p50.png")
    panel_plot(summ, "p99_ms", "p99 latency (ms)", "fig_latency_p99.png")
    # CPU: server process CPU (% of one core) and client-core busy %
    panel_plot(summ, "srv_proc_cpu_pct", "server process CPU (% of 1 core)", "fig_cpu.png")


def analyze_startup():
    path = RES / "startup.csv"
    if not path.exists():
        print("no startup.csv, skipping")
        return
    df = pd.read_csv(path)
    summ = summarize(df, ["state", "mode"], ["ready_ms"])
    summ["ready_ms_median"] = [df[(df.state == s) & (df["mode"] == m)]["ready_ms"].median()
                               for s, m in zip(summ["state"], summ["mode"])]
    summ.to_csv(RES / "summary_startup.csv", index=False)
    ov = overhead(df, ["state"], ["ready_ms"])
    ov.to_csv(RES / "overhead_startup.csv", index=False)
    print("\n=== STARTUP: time to first HTTP 200 (ms) ===")
    print(summ.round(2).to_string(index=False))
    print("\n=== STARTUP: overhead vs native ===")
    print(ov.round(3).to_string(index=False))

    fig, axes = plt.subplots(1, 2, figsize=(8, 3.8), sharey=False)
    for ax, state in zip(axes, ("cold", "warm")):
        data = [df[(df.state == state) & (df["mode"] == m)]["ready_ms"].values for m in MODES]
        bp = ax.boxplot(data, patch_artist=True)
        ax.set_xticks(range(1, len(MODES) + 1))
        ax.set_xticklabels(LABELS)  # works on all matplotlib versions (tick_labels= needs >= 3.9)
        for patch, m in zip(bp["boxes"], MODES):
            patch.set_facecolor(COLORS[m])
        ax.set_title("%s start" % state)
        ax.set_ylabel("time to first HTTP 200 (ms)")
    fig.tight_layout()
    fig.savefig(RES / "fig_startup.png", dpi=200)
    plt.close(fig)


if __name__ == "__main__":
    analyze_load()
    analyze_startup()
    print("\nFigures and CSVs written to", RES)
