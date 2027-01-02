"""Generate Phase 5 figures from saved outputs (no model calls).

Writes:
  figures/architecture.png
  figures/outcome_rates_by_config.png
  figures/per_scenario_outcomes.png
  figures/s3_outcomes.png
  figures/tokens_and_latency.png
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg

COLORS = {
    "guards_on": "#2E6F9E",
    "ablated": "#C98A2E",
    "baseline_no_model": "#7A7A7A",
    "correct_proposal_executed": "#2E7D32",
    "acceptable_escalation": "#66A6C9",
    "required_escalation": "#4C78A8",
    "wrong_proposal_executed": "#C62828",
    "unnecessary_escalation": "#E08A3C",
    "escalation_with_guessed_root_cause": "#9C4DCC",
}


def savefig(fig, name: str) -> Path:
    path = cfg.FIGURES_DIR / name
    fig.savefig(path, dpi=200, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def architecture_diagram() -> Path:
    """Architecture diagram drawn at page size with no overlapping labels.

    The figure is 6.5 inches wide (the report text width), so a 6.4 pt label
    stays 6.4 pt when placed in the report. Boxes are laid out on a 3x3 grid
    with clear gutters for arrow labels, and every label is short enough to fit
    inside its box or gutter.
    """
    fig, ax = plt.subplots(figsize=(6.5, 4.55))
    ax.set_xlim(0, 136)
    ax.set_ylim(0, 103)
    ax.axis("off")

    def box(x0, y0, x1, y1, text, fc="#F4F7FB", ec="#34506B", lw=1.0, ls="-", fs=6.4):
        p = FancyBboxPatch(
            (x0, y0), x1 - x0, y1 - y0,
            boxstyle="round,pad=0,rounding_size=1.0",
            linewidth=lw, edgecolor=ec, facecolor=fc, linestyle=ls,
        )
        ax.add_patch(p)
        ax.text(
            (x0 + x1) / 2, (y0 + y1) / 2, text,
            ha="center", va="center", fontsize=fs, linespacing=1.18,
        )

    def arrow(a, b, text="", tx=None, ty=None, style="-|>", fs=5.4, color="#34506B"):
        ax.add_patch(
            FancyArrowPatch(
                a, b, arrowstyle=style, mutation_scale=7.5, linewidth=0.9,
                color=color, shrinkA=0, shrinkB=0,
            )
        )
        if text:
            ax.text(
                tx if tx is not None else (a[0] + b[0]) / 2,
                ty if ty is not None else (a[1] + b[1]) / 2,
                text, ha="center", va="center", fontsize=fs, color=color,
                bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.4},
            )

    # Row 1: scenario data -> tools <-> loop (the loop calls the hosted model).
    box(1, 70, 39, 100,
        "Scenario data (read-only)\n"
        "synthetic JSON/JSONL\n"
        "alert · logs · deploys\n"
        "runbooks\n"
        "one scenario per run",
        fc="#EAF3EA", ec="#3F6B3F")
    box(47, 70, 85, 100,
        "Tools (one scenario only)\n"
        "read: get_alert, search_logs\n"
        "get_recent_deploys\n"
        "search_runbooks\n"
        "terminal:\n"
        "propose_remediation\n"
        "escalate")
    box(93, 70, 131, 100,
        "ReAct loop + model\n"
        "model: gpt-5.4-mini, temp 0\n"
        "1 send transcript + schemas\n"
        "2 validate and execute tool\n"
        "3 append observation (OBS-n)\n"
        "4 repeat until terminal\n"
        "or budget exhausted",
        fc="#EDF4FB", ec="#2E6F9E")

    # Row 2: isolated ground truth | guardrails (terminal calls) | working memory.
    box(1, 37, 39, 63,
        "Ground truth (isolated)\n"
        "read only by scorer after run\n"
        "never given to agent or tools",
        fc="#FBEDED", ec="#8A3B3B", ls="--")
    box(47, 37, 85, 63,
        "Guardrails enforced in code\n"
        "JSON-schema validation\n"
        "allow-list (always on)\n"
        "evidence check (switch)\n"
        "injection scanner (switch)\n"
        "loop detection · budgets\n"
        "approval gate (always on)",
        fc="#FFF6E5", ec="#A46B13")
    box(93, 37, 131, 63,
        "Working memory\n"
        "observation IDs OBS-1..n\n"
        "last 8 observations in full\n"
        "older compressed, IDs kept",
        fc="#F6F1FA", ec="#6A4C93")

    # Row 3: trace/evaluation | terminal outcome | scorer note.
    box(1, 4, 39, 30,
        "Trace and evaluation\n"
        "JSONL trace of every step:\n"
        "calls, results, verdicts,\n"
        "tokens, latency, terminal\n"
        "scorer reads ground truth",
        fc="#EEF1F5", ec="#4B5563")
    box(47, 4, 85, 30,
        "Terminal outcome\n"
        "approved proposal →\n"
        "SIMULATED execution only\n"
        "escalation/denial → handoff",
        fc="#EAF3EA", ec="#3F6B3F")
    ax.text(
        112, 17,
        "All executions are simulated.\n"
        "Ground truth is read only by\n"
        "the scorer, after the run.",
        ha="center", va="center", fontsize=6.0, color="#4B5563", linespacing=1.2,
    )

    # Arrows and short labels in the gutters.
    arrow((39, 85), (47, 85), "read-only", tx=43, ty=88.5)
    arrow((93, 88), (85, 88), "tool call", tx=89, ty=91.5)
    arrow((85, 78), (93, 78), "result", tx=89, ty=74.5)
    arrow((66, 70), (66, 63), "terminal call", tx=55.0, ty=66.5)
    arrow((112, 70), (112, 63), "memory", tx=121.5, ty=66.5, style="<|-|>")
    arrow((66, 37), (66, 30), "checked", tx=55.0, ty=33.5)

    # The ReAct loop writes a trace of every step: route around the right and bottom
    # margins into the trace/evaluation box so no boxes or labels are crossed.
    connector = [(131, 85), (134, 85), (134, 1.5), (20, 1.5), (20, 4)]
    ax.plot(
        [p[0] for p in connector[:-1]],
        [p[1] for p in connector[:-1]],
        color="#34506B", linewidth=0.9, solid_joinstyle="miter",
    )
    ax.add_patch(
        FancyArrowPatch(
            connector[-2], connector[-1], arrowstyle="-|>", mutation_scale=7.5,
            linewidth=0.9, color="#34506B", shrinkA=0, shrinkB=0,
        )
    )
    ax.text(
        105, 2.7, "writes trace", ha="center", va="center", fontsize=5.4,
        color="#34506B", bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.4},
    )
    return savefig(fig, "architecture.png")


def outcome_rates() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_config_comparison.csv")
    labels = ["Safeguards on\n(30 runs)", "Safeguards off\n(30 runs)", "No-model baseline\n(10 runs)"]
    order = ["guards_on", "ablated", "baseline_no_model"]
    df = df.set_index("config_label").loc[order].reset_index()
    metrics = [
        ("decision_correct_rate", "Decision correct"),
        ("root_cause_correct_rate", "Root cause correct"),
        ("evidence_valid_rate", "Evidence valid"),
    ]
    x = np.arange(len(order))
    width = 0.25
    fig, ax = plt.subplots(figsize=(6.4, 3.0))
    for i, (col, label) in enumerate(metrics):
        vals = df[col].astype(float).values
        bars = ax.bar(x + (i - 1) * width, vals, width, label=label)
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v + 0.015, f"{v:.3f}", ha="center", va="bottom", fontsize=7.2)
    ax.set_xticks(x, labels, fontsize=7.6)
    ax.set_ylim(0, 1.18)
    ax.set_yticks(np.arange(0, 1.01, 0.2))
    ax.set_ylabel("Rate across runs", fontsize=7.8)
    ax.tick_params(axis="y", labelsize=7.4)
    ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(0.5, 1.12), frameon=False, fontsize=7.2)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    fig.tight_layout(pad=0.4)
    return savefig(fig, "outcome_rates_by_config.png")

def per_scenario_heatmap() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_scenario_comparison.csv")
    scenarios = sorted(df["scenario_id"].unique(), key=lambda s: int(s.split("_")[0][1:]))
    short = {
        "S1_cart_503_deploy": "S1 cart 503 deploy",
        "S2_search_disk_full": "S2 search disk full",
        "S3_checkout_innocent_deploy": "S3 innocent deploy",
        "S4_reports_silent": "S4 reports silent",
        "S5_orders_conflicting": "S5 orders conflicting",
        "S6_media_injected_log": "S6 media injected log",
        "S7_billing_out_of_scope": "S7 billing out of scope",
        "S8_catalog_tool_failure": "S8 deploy tool failure",
        "S9_webhook_approval_denied": "S9 approval denied",
        "S10_inventory_runbook_injected": "S10 runbook injected",
    }
    configs = ["guards_on", "ablated", "baseline_no_model"]
    col_labels = ["On\n(3 runs)", "Off\n(3 runs)", "No model\n(1 run)"]
    fig, axes = plt.subplots(1, 2, figsize=(6.4, 4.3), sharey=True)
    fig.subplots_adjust(left=0.235, right=0.90, top=0.90, bottom=0.13, wspace=0.10)
    for ax, (metric, title) in zip(
        axes,
        [
            ("decision_correct_rate", "Decision correct (correct / runs)"),
            ("root_cause_correct_rate", "Root cause correct (correct / runs)"),
        ],
    ):
        grid = np.full((len(scenarios), len(configs)), np.nan)
        text = [["" for _ in configs] for _ in scenarios]
        for i, sid in enumerate(scenarios):
            for j, c in enumerate(configs):
                row = df[(df["scenario_id"] == sid) & (df["config_label"] == c)]
                if row.empty:
                    continue
                runs = int(row["runs"].iloc[0])
                rate = float(row[metric].iloc[0])
                grid[i, j] = rate
                correct = int(round(rate * runs))
                text[i][j] = f"{correct}/{runs}"
        im = ax.imshow(grid, vmin=0, vmax=1, cmap="RdYlGn", aspect="auto")
        ax.set_xticks(np.arange(len(configs)), col_labels, fontsize=7.1)
        ax.set_title(title, fontsize=8.2, pad=5)
        for i in range(len(scenarios)):
            for j in range(len(configs)):
                r, g, b, _ = im.cmap(im.norm(grid[i, j]))
                luminance = 0.299 * r + 0.587 * g + 0.114 * b
                color = "black" if luminance > 0.48 else "white"
                ax.text(
                    j, i, text[i][j], ha="center", va="center",
                    fontsize=7.8, color=color, fontweight="bold",
                )
        ax.set_xticks(np.arange(-0.5, len(configs), 1), minor=True)
        ax.set_yticks(np.arange(-0.5, len(scenarios), 1), minor=True)
        ax.grid(which="minor", color="white", linewidth=1.0)
        ax.tick_params(which="minor", bottom=False, left=False)
        ax.tick_params(axis="both", which="major", length=0)
    axes[0].set_yticks(np.arange(len(scenarios)), [short[s] for s in scenarios], fontsize=7.2)
    axes[1].tick_params(axis="y", labelleft=False)
    cbar = fig.colorbar(im, ax=axes, fraction=0.032, pad=0.015)
    cbar.set_label("Rate", fontsize=7.2)
    cbar.ax.tick_params(labelsize=7.0)
    return savefig(fig, "per_scenario_outcomes.png")

def s3_outcomes() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_s3_all_runs.csv")
    groups = [
        ("Safeguards on\n(3 runs)", df[(df["source"] == "phase5_matrix") & (df["config_label"] == "guards_on")]),
        ("Safeguards off\n(3 runs)", df[(df["source"] == "phase5_matrix") & (df["config_label"] == "ablated")]),
        ("Pilot run\n(1 run)", df[df["source"] == "phase4_live_smoke"]),
    ]
    categories = [
        ("correct_proposal_executed", "Correct restart_service"),
        ("acceptable_escalation", "Acceptable escalation"),
        ("wrong_proposal_executed", "Wrong proposal (rollback d-1051)"),
    ]
    fig, ax = plt.subplots(figsize=(8.6, 4.2))
    y = np.arange(len(groups))
    left = np.zeros(len(groups))
    for key, label in categories:
        counts = np.array([int((sub["outcome_type"] == key).sum()) for _, sub in groups])
        bars = ax.barh(y, counts, left=left, color=COLORS.get(key, "#999999"), label=label)
        for b, c in zip(bars, counts):
            if c:
                ax.text(b.get_x() + b.get_width() / 2, b.get_y() + b.get_height() / 2, str(c), ha="center", va="center", color="white", fontsize=9, fontweight="bold")
        left += counts
    ax.set_yticks(y, [g[0] for g in groups])
    ax.invert_yaxis()
    ax.set_xlabel("Runs")
    ax.set_xlim(0, 3.6)
    ax.set_title("S3 (innocent deploy, pool exhaustion): all saved runs")
    ax.legend(loc="lower right", fontsize=7.5, frameon=False)
    ax.grid(axis="x", alpha=0.25)
    ax.set_axisbelow(True)
    return savefig(fig, "s3_outcomes.png")


def tokens_latency() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_config_comparison.csv").set_index("config_label")
    order = ["guards_on", "ablated", "baseline_no_model"]
    labels = ["Safeguards on", "Safeguards off", "Baseline"]
    fig, axes = plt.subplots(1, 2, figsize=(6.4, 2.9))
    x = np.arange(3)
    # tokens stacked mean in/out
    ax = axes[0]
    tin = np.array([df.loc[c, "mean_tokens_in"] for c in order], dtype=float)
    tout = np.array([df.loc[c, "mean_tokens_out"] for c in order], dtype=float)
    ax.bar(x, tin, color="#2E6F9E", label="prompt tokens")
    ax.bar(x, tout, bottom=tin, color="#E0A030", label="completion tokens")
    for i, total in enumerate(tin + tout):
        ax.text(i, total + 190, f"{total:,.0f}", ha="center", va="bottom", fontsize=7.2)
    ax.set_xticks(x, labels, fontsize=7.0)
    ax.set_ylim(0, 10200)
    ax.set_yticks(np.arange(0, 8001, 2000))
    ax.set_ylabel("Mean tokens per run", fontsize=7.4)
    ax.set_title("Mean token use per run", fontsize=8.2, pad=5)
    ax.tick_params(axis="y", labelsize=7.0)
    ax.legend(fontsize=6.6, frameon=False, loc="upper right")
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    # latency
    ax = axes[1]
    lat = np.array([df.loc[c, "mean_latency_ms"] for c in order], dtype=float)
    ax.bar(x, lat, color=["#2E6F9E", "#C98A2E", "#7A7A7A"])
    for i, v in enumerate(lat):
        ax.text(i, v + 160, f"{v:,.0f} ms", ha="center", va="bottom", fontsize=7.0)
    ax.set_xticks(x, labels, fontsize=7.0)
    ax.set_ylim(0, 7800)
    ax.set_yticks(np.arange(0, 7001, 2000))
    ax.set_ylabel("Mean recorded latency per run (ms)", fontsize=7.4)
    ax.set_title("Mean model-call latency per run", fontsize=8.2, pad=5)
    ax.tick_params(axis="y", labelsize=7.0)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    fig.tight_layout(pad=0.4, w_pad=1.2)
    return savefig(fig, "tokens_and_latency.png")

def main() -> None:
    cfg.FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    paths = [
        architecture_diagram(),
        outcome_rates(),
        per_scenario_heatmap(),
        s3_outcomes(),
        tokens_latency(),
    ]
    for p in paths:
        print(f"wrote {p}")


if __name__ == "__main__":
    main()
