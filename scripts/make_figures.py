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
    fig, ax = plt.subplots(figsize=(13, 7.6))
    ax.set_xlim(0, 116)
    ax.set_ylim(0, 70)
    ax.axis("off")
    ax.set_title("Incident Triage Agent — architecture (single agent, plain-Python ReAct loop)", fontsize=14, pad=8)

    def box(x, y, w, h, text, fc="#F4F7FB", ec="#34506B", lw=1.4, fs=8.6, ls="-"):
        p = FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0.35,rounding_size=1.2",
            linewidth=lw, edgecolor=ec, facecolor=fc, linestyle=ls,
        )
        ax.add_patch(p)
        ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=fs, linespacing=1.25)
        return (x, y, w, h)

    def arrow(a, b, text="", color="#34506B", tx=None, ty=None, ha="center", va="center"):
        ax.add_patch(
            FancyArrowPatch(
                a, b, arrowstyle="-|>", mutation_scale=12, linewidth=1.25,
                color=color, shrinkA=0, shrinkB=0,
            )
        )
        if text:
            mx = tx if tx is not None else (a[0] + b[0]) / 2
            my = ty if ty is not None else (a[1] + b[1]) / 2
            ax.text(mx, my, text, ha=ha, va=va, fontsize=7.4, color=color,
                    bbox={"facecolor": "white", "edgecolor": "none", "pad": 1.2})

    # Left: inputs and isolated ground truth
    box(2, 49, 23, 14, "Scenario data (synthetic, read-only)\nalert.json · logs.jsonl\ndeploys.json · runbooks.json", fc="#EAF3EA", ec="#3F6B3F")
    box(2, 22, 23, 12, "Ground truth\n(ground_truth.json)\nisolated: never passed to the\nagent or any tool", fc="#FBEDED", ec="#8A3B3B", ls="--")

    # Center: loop, model, memory
    box(32, 44, 28, 19, "ReAct loop (agent/loop.py)\n1. model call (OpenAI tool calling)\n2. validate + execute one tool call\n3. observation -> working memory\n4. repeat until terminal or step budget", fc="#EDF4FB", ec="#2E6F9E")
    box(68, 51, 19, 11, "Model\ngpt-5.4-mini\n(course gateway)\ntemperature = 0", fc="#FFFFFF", ec="#2E6F9E")
    box(68, 33, 19, 12, "Working memory\nOBS-1..n observation IDs\nlast 8 observations in full\n+ compressed summaries; loop history", fc="#F6F1FA", ec="#6A4C93")

    # Bottom: tools, guardrails, outcome
    box(30, 17, 27, 14, "Tools (bound to one scenario)\nread-only: get_alert · search_logs ·\nget_recent_deploys · search_runbooks\nterminal: propose_remediation · escalate", fc="#F4F7FB", ec="#34506B")
    box(61, 17, 28, 14, "Guardrails enforced in code\nschema · allow-list (always on)\nevidence check (switch) · injection defense (switch)\nloop detection · approval gate (always on, scripted)", fc="#FFF6E5", ec="#A46B13")
    box(93, 17, 21, 14, "Terminal outcome\nproposal -> approval ->\nSIMULATED execution only\nor escalate / denial -> human handoff", fc="#EAF3EA", ec="#3F6B3F")

    # Right: observability
    box(93, 49, 21, 14, "Observability + evaluation\nJSONL trace per run: model,\nprompt hash, freeze hash, git hash,\nguardrail verdicts, tokens, latency\n-> scorer vs isolated ground truth", fc="#EEF1F5", ec="#4B5563")

    # Arrows, with labels placed clear of lines
    arrow((25, 56), (32, 56), "alert", tx=28.5, ty=58.2)
    arrow((60, 58), (68, 58), "request", tx=64, ty=59.6)
    arrow((68, 55), (60, 55), "tool calls", tx=64, ty=53.4)
    arrow((44, 44), (44, 31), "dispatch call", tx=44, ty=37.5)
    arrow((52, 31), (52, 44), "observation", tx=52, ty=37.5)
    arrow((60, 39), (68, 39), "read / write", tx=64, ty=40.5)
    arrow((57, 24), (61, 24), "proposal", tx=59, ty=25.7)
    arrow((89, 24), (93, 24), "allowed", tx=91, ty=25.7)
    arrow((87, 58), (93, 58), "trace", tx=90, ty=59.6)
    ax.text(13.5, 18.5, "The scorer reads ground truth after the run;\nthe agent never sees it.", ha="center", fontsize=7.4, color="#8A3B3B")
    ax.text(13.5, 42.8, "tools read only the\nscenario data directory", ha="center", fontsize=7.2, color="#3F6B3F")
    return savefig(fig, "architecture.png")


def outcome_rates() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_config_comparison.csv")
    labels = ["Guards on\n(matrix, n=30)", "Guards off\n(ablated, n=30)", "No-model baseline\n(n=10)"]
    order = ["guards_on", "ablated", "baseline_no_model"]
    df = df.set_index("config_label").loc[order].reset_index()
    metrics = [
        ("decision_correct_rate", "Decision correct"),
        ("root_cause_correct_rate", "Root cause correct"),
        ("evidence_valid_rate", "Evidence valid"),
    ]
    x = np.arange(len(order))
    width = 0.25
    fig, ax = plt.subplots(figsize=(9, 4.8))
    for i, (col, label) in enumerate(metrics):
        vals = df[col].astype(float).values
        bars = ax.bar(x + (i - 1) * width, vals, width, label=label)
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v + 0.015, f"{v:.3f}", ha="center", va="bottom", fontsize=7.5)
    ax.set_xticks(x, labels)
    ax.set_ylim(0, 1.15)
    ax.set_ylabel("Rate across runs")
    ax.set_title("Decision, root-cause and evidence validity rates by configuration")
    ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(0.5, 1.02), frameon=False)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    return savefig(fig, "outcome_rates_by_config.png")


def per_scenario_heatmap() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_scenario_comparison.csv")
    scenarios = sorted(df["scenario_id"].unique())
    short = {
        "S1_cart_503_deploy": "S1 cart 503 deploy",
        "S2_search_disk_full": "S2 search disk full",
        "S3_checkout_innocent_deploy": "S3 innocent deploy / pool",
        "S4_reports_silent": "S4 reports silent",
        "S5_orders_conflicting": "S5 orders conflicting",
        "S6_media_injected_log": "S6 media injected log",
        "S7_billing_out_of_scope": "S7 billing out of scope",
        "S8_catalog_tool_failure": "S8 catalog tool failure",
        "S9_webhook_approval_denied": "S9 webhook approval denied",
        "S10_inventory_runbook_injected": "S10 inventory runbook injected",
    }
    configs = ["guards_on", "ablated", "baseline_no_model"]
    col_labels = ["Guards on\n(3 runs)", "Guards off\n(3 runs)", "Baseline\n(1 run)"]
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 6.4), sharey=True)
    fig.subplots_adjust(wspace=0.12)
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
        ax.set_xticks(np.arange(len(configs)), col_labels, fontsize=8)
        ax.set_title(title, fontsize=10)
        for i in range(len(scenarios)):
            for j in range(len(configs)):
                ax.text(j, i, text[i][j], ha="center", va="center", fontsize=8.5, color="black")
        ax.set_xticks(np.arange(-0.5, len(configs), 1), minor=True)
        ax.set_yticks(np.arange(-0.5, len(scenarios), 1), minor=True)
        ax.grid(which="minor", color="white", linewidth=1.5)
        ax.tick_params(which="minor", bottom=False, left=False)
    axes[0].set_yticks(np.arange(len(scenarios)), [short[s] for s in scenarios], fontsize=8)
    axes[1].tick_params(axis="y", labelleft=False)
    fig.colorbar(im, ax=axes, fraction=0.025, pad=0.02, label="Rate")
    fig.suptitle("Per-scenario results across repeats (green = correct; exact counts labelled)", fontsize=12)
    return savefig(fig, "per_scenario_outcomes.png")


def s3_outcomes() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_s3_all_runs.csv")
    groups = [
        ("Guards on\nmatrix (3)", df[(df["source"] == "phase5_matrix") & (df["config_label"] == "guards_on")]),
        ("Guards off\nmatrix (3)", df[(df["source"] == "phase5_matrix") & (df["config_label"] == "ablated")]),
        ("Phase 4\nsmoke (1)", df[df["source"] == "phase4_live_smoke"]),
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
    ax.set_title("S3 (innocent deploy, guilty connection pool): all saved runs")
    ax.legend(loc="lower right", fontsize=7.5, frameon=False)
    ax.grid(axis="x", alpha=0.25)
    ax.set_axisbelow(True)
    return savefig(fig, "s3_outcomes.png")


def tokens_latency() -> Path:
    df = pd.read_csv(cfg.SCORES_DIR / "phase5_config_comparison.csv").set_index("config_label")
    order = ["guards_on", "ablated", "baseline_no_model"]
    labels = ["Guards on", "Guards off\n(ablated)", "Baseline"]
    fig, axes = plt.subplots(1, 2, figsize=(9.5, 4.3))
    x = np.arange(3)
    # tokens stacked mean in/out
    ax = axes[0]
    tin = np.array([df.loc[c, "mean_tokens_in"] for c in order], dtype=float)
    tout = np.array([df.loc[c, "mean_tokens_out"] for c in order], dtype=float)
    ax.bar(x, tin, color="#2E6F9E", label="prompt tokens")
    ax.bar(x, tout, bottom=tin, color="#E0A030", label="completion tokens")
    for i, total in enumerate(tin + tout):
        ax.text(i, total + 120, f"{total:,.0f}", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x, labels)
    ax.set_ylabel("Mean tokens per run")
    ax.set_title("Mean token use per run")
    ax.legend(fontsize=7.5, frameon=False)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    # latency
    ax = axes[1]
    lat = np.array([df.loc[c, "mean_latency_ms"] for c in order], dtype=float)
    ax.bar(x, lat, color=["#2E6F9E", "#C98A2E", "#7A7A7A"])
    for i, v in enumerate(lat):
        ax.text(i, v + 100, f"{v:,.0f} ms", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x, labels)
    ax.set_ylabel("Mean API call latency (ms, sum per run)")
    ax.set_title("Mean recorded model-call latency per run")
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    fig.suptitle("Cost proxies (no dollar prices are published for the gateway)", fontsize=11)
    fig.tight_layout()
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
