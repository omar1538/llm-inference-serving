"""Plot an autoscaling run from the recorder CSV (in-flight requests and replicas).

    pip install matplotlib
    python loadtest/plot_replicas.py docs/results/k8s/run4-replicas.csv docs/images/autoscaling.png

The x axis is the sample number, not the time: on the test laptop the VM clock
jumped back and forth during the runs, so the recorded timestamps are not
reliable, but the samples are in order (one every 5-7 s).
"""

import csv
import sys

import matplotlib.pyplot as plt

BLUE, ORANGE = "#257de0", "#f47230"
TEXT, MUTED, GRID = "#191919", "#666666", "#e6e6e6"


def num(value):
    return float(value) if value.strip() else None


def main(src, dst):
    with open(src, newline="") as f:
        rows = list(csv.DictReader(f))
    x = list(range(1, len(rows) + 1))
    inflight = [num(r["inflight"]) for r in rows]
    keda = [num(r["keda_input_30s_avg"]) for r in rows]
    # A llama pod counts once it is Ready (1/1). The pod column is complete in
    # every sample, unlike ready_replicas, which kubectl sometimes left empty.
    ready = [r["llama_pods"].count(":1/1:Running") for r in rows]

    plt.rcParams.update(
        {
            "font.size": 10,
            "text.color": TEXT,
            "axes.labelcolor": MUTED,
            "xtick.color": MUTED,
            "ytick.color": MUTED,
        }
    )
    fig, (top, bottom) = plt.subplots(
        2, 1, sharex=True, figsize=(9, 5.2), height_ratios=[2, 1], constrained_layout=True
    )

    top.plot(x, inflight, color=BLUE, lw=2, label="in flight (gateway)")
    top.plot(x, keda, color=ORANGE, lw=2, ls="--", label="KEDA input (30 s average)")
    top.set_ylabel("requests")
    top.set_title("Requests in flight", loc="left", fontsize=11)
    top.legend(frameon=False, loc="upper left")

    bottom.step(x, ready, where="post", color=BLUE, lw=2)
    bottom.set_ylim(0, 2.6)
    bottom.set_yticks([0, 1, 2])
    bottom.set_ylabel("replicas")
    bottom.set_title("Ready llama replicas", loc="left", fontsize=11)
    bottom.set_xlabel("sample (one every 5-7 s)")

    up = next(i for i, n in enumerate(ready) if n == 2)
    down = next(i for i in range(up, len(ready)) if ready[i] == 1)
    for i, text in ((up, "scale-up"), (down, "scale-down")):
        bottom.annotate(
            text, (x[i], ready[i]), xytext=(6, 6), textcoords="offset points", ha="left", color=TEXT
        )

    for ax in (top, bottom):
        ax.grid(axis="y", color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)

    fig.savefig(dst, dpi=150, facecolor="white")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
