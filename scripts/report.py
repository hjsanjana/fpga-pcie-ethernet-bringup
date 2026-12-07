#!/usr/bin/env python3
"""Charts and a Markdown summary from results/*.json (regression, coverage, performance,
fault soak, synthesis, seeded bugs)."""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "results"
FIG = RES / "figures"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600"]
TEXT, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
plt.rcParams.update({"font.size": 9, "axes.edgecolor": "#bbbbbb", "axes.labelcolor": MUTED, "xtick.color": MUTED,
                     "ytick.color": MUTED, "axes.titlesize": 10, "axes.titlelocation": "left",
                     "axes.titlecolor": TEXT, "legend.frameon": False})
TAGS, CHUNK = 8, 128


def style(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.grid(color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def load(name):
    p = RES / name
    return json.loads(p.read_text()) if p.exists() else None


def fit_round_trip(sweep: dict) -> float:
    """Fixed cost per round trip c in GB/s = TAGS*CHUNK / (L + c), fitted to the latency-limited points."""
    pts = [(float(L), v["h2c_ns"]) for L, v in sweep.items() if float(L) >= 250]
    # T = waves * (L + c) with waves = 2048 / (TAGS*CHUNK)
    waves = 2048 / (TAGS * CHUNK)
    return float(np.mean([t / waves - L for L, t in pts]))


def fig_latency(perf: dict) -> dict:
    sweep = perf["h2c_vs_read_latency"]
    c = fit_round_trip(sweep)
    ceiling = sweep["0"]["GBps"]
    fig, ax = plt.subplots(figsize=(6.6, 3.3))
    lat = np.linspace(0, 1600, 200)
    ax.plot(lat, np.minimum(ceiling, TAGS * CHUNK / (lat + c)), color=SERIES[0], linewidth=2,
            label=f"model: min(interface, 8 tags x 128 B / (latency + {c:.0f} ns))")
    ax.plot(lat[lat > 60], TAGS * CHUNK / lat[lat > 60], color=MUTED, linewidth=1, linestyle="--",
            label="8 tags x 128 B / latency (Little's law, no fixed cost)")
    xs = [float(k) for k in sweep]
    ys = [v["GBps"] for v in sweep.values()]
    ax.scatter(xs, ys, s=42, color=SERIES[1], edgecolor="white", linewidth=1.5, zorder=3, label="measured (2 KB H2C)")
    ax.axvspan(400, 1000, color=SERIES[3], alpha=0.10, linewidth=0)
    ax.text(700, ceiling * 0.06, "typical host read latency", ha="center", va="bottom", fontsize=8, color=MUTED)
    knee = TAGS * CHUNK / ceiling - c
    ax.set_xlim(0, 1600)
    ax.set_ylim(0, ceiling * 1.12)
    ax.set_xlabel("host memory read latency (ns)")
    ax.set_ylabel("H2C throughput (GB/s)")
    ax.set_title(f"8 tags limit H2C once host read latency passes ~{knee:.0f} ns")
    ax.legend(fontsize=7.5, loc="upper right")
    style(ax)
    fig.savefig(FIG / "h2c_vs_latency.png", dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return {"round_trip_fixed_ns": round(c, 1), "ceiling_GBps": ceiling, "knee_ns": round(knee)}


def fig_sizes(perf: dict):
    d = perf["dma"]
    sizes = [int(k) for k in d]
    fig, ax = plt.subplots(figsize=(6.6, 3.0))
    ax.plot(sizes, [d[str(s)]["h2c_GBps"] for s in sizes], marker="o", color=SERIES[0], linewidth=2,
            markeredgecolor="white", markersize=7, label="H2C (reads, until the last completion)")
    ax.plot(sizes, [d[str(s)]["c2h_GBps"] for s in sizes], marker="o", color=SERIES[1], linewidth=2,
            markeredgecolor="white", markersize=7, label="C2H (posted writes, until the last beat leaves)")
    ax.axhline(8.0, color=MUTED, linewidth=1, linestyle="--")
    ax.text(sizes[0], 8.1, "256-bit x 250 MHz interface = 8 GB/s", fontsize=7.5, color=MUTED, va="bottom")
    ax.set_xscale("log", base=2)
    ax.set_xticks(sizes, [str(s) for s in sizes])
    ax.set_ylim(0, 9)
    ax.set_xlabel("transfer size (bytes)")
    ax.set_ylabel("GB/s")
    ax.set_title("DMA throughput by transfer size (zero host latency)")
    ax.legend(fontsize=7.5, loc="lower right")
    style(ax)
    fig.savefig(FIG / "dma_sizes.png", dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    FIG.mkdir(parents=True, exist_ok=True)
    reg, cov, perf = load("regression.json"), load("coverage.json"), load("perf.json")
    soak, syn, muts = load("soak.json"), load("synthesis.json"), load("mutations.json")
    md = ["# Results\n", "All numbers below come from simulation (Verilator + cocotb) with a PCIe root complex "
          "and UltraScale+ PCIe block model (cocotbext-pcie) and a behavioural PHY. Nothing here was measured on "
          "a board.\n"]
    if reg:
        tests = sorted({t for v in reg.values() for t in v["passed"] + v["failed"]})
        npass = sum(len(v["passed"]) for v in reg.values())
        nall = sum(len(v["passed"]) + len(v["failed"]) for v in reg.values())
        md += [f"## Regression: {npass}/{nall} passed ({len(tests)} tests x {len(reg)} seeds)\n",
               "| test | " + " | ".join(reg) + " |", "|---|" + "---|" * len(reg)]
        for t in tests:
            md.append(f"| {t} | " + " | ".join("pass" if t in v["passed"] else "**FAIL**" for v in reg.values()) + " |")
        md.append("")
    if cov:
        hit = sum(1 for v in cov.values() if v)
        md += [f"## Functional coverage: {hit}/{len(cov)} bins\n", "| bin | hits |", "|---|---|"]
        md += [f"| {k} | {v} |" for k, v in cov.items()] + [""]
    if perf:
        lat = fig_latency(perf)
        fig_sizes(perf)
        b = perf["tx_burst"]
        md += ["## Performance (simulation)\n",
               f"- MMIO read round trip: {perf['mmio_read_latency_ns']} ns (the PCIe model adds no link latency)",
               f"- Back-to-back 1514-byte transmit burst: wire utilisation {b['wire_utilisation'] * 100:.2f} %, "
               f"{b['payload_Mbps']} Mb/s of frame data, inter-frame gap {b['min_ifg_ns']}-{b['max_ifg_ns']} ns "
               "(96 ns minimum)",
               f"- H2C ceiling {lat['ceiling_GBps']} GB/s at zero latency; with latency L the 8-tag window gives "
               f"1024 B / (L + {lat['round_trip_fixed_ns']} ns), so above ~{lat['knee_ns']} ns the tags are the limit",
               "- C2H tops out at 6.4 GB/s: a 128-byte write is 4 data beats plus a header beat, 80 % of the 8 GB/s "
               "interface (a 256-byte max payload would give 89 %)", "",
               "![H2C vs latency](figures/h2c_vs_latency.png)", "", "![DMA by size](figures/dma_sizes.png)", "",
               "| host read latency (ns) | H2C 2 KB (ns) | GB/s |", "|---|---|---|"]
        md += [f"| {k} | {round(v['h2c_ns'])} | {v['GBps']} |" for k, v in perf["h2c_vs_read_latency"].items()]
        md.append("")
    if soak:
        md += ["## Fault soak (PHY corrupts 15 %, RX_ER 10 %, drops 5 % of frames)\n",
               "| seed | sent | delivered intact | FCS errors | RX_ER | lost on wire | DUT counters agree |",
               "|---|---|---|---|---|---|---|"]
        for s, v in soak.items():
            p, c = v["phy"], v["counters"]
            ok = c["RX_CRC"] == p["crc_flipped"] and c["RX_ER"] == p["rx_er"] and c["RX_GOOD"] == v["delivered"]
            md.append(f"| {s[4:]} | {v['sent']} | {v['delivered']} | {p['crc_flipped']} | {p['rx_er']} | "
                      f"{p['dropped_fault']} | {'yes' if ok else 'NO'} |")
        md.append("")
    if syn:
        md += ["## Synthesis estimate (Yosys, UltraScale+, out of context)\n",
               f"{syn['LUT']} LUTs, {syn['FF']} flip-flops, {syn['LUTRAM_cells']} LUTRAM cells (DMA buffers), "
               f"{syn['BRAM36_equiv']} BRAM36 (async FIFOs). Tool: {syn['tool']}. The PCIe hard block, transceivers "
               "and PHY are not included; Vivado numbers will differ.\n"]
    if muts:
        k = sum(m["verdict"] == "KILLED" for m in muts)
        md += [f"## Seeded bugs: {k}/{len(muts)} caught\n", "| bug | caught by | tests failed |", "|---|---|---|"]
        md += [f"| {m['bug']} | {m.get('detected_by', '-')} | {len(m.get('failing_tests', []))} |" for m in muts]
        md.append("")
    (RES / "summary.md").write_text("\n".join(md))
    print("\n".join(md))


if __name__ == "__main__":
    main()
