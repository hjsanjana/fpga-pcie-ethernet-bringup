#!/usr/bin/env python3
"""Out-of-context synthesis of nic_top for UltraScale+ with Yosys (synth_xilinx -family xcup).

This is an open-source estimate of the application logic only: the PCIe hard block,
GT transceivers and the PHY are outside the design. Vivado will give different (usually
smaller) numbers; this is a sanity check that the design maps to sensible resources
(buffers in LUTRAM, FIFOs in block RAM, no accidental flip-flop memories).

  scripts/synth.py            writes results/synthesis.json
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RTL = ["nic_cdc.sv", "nic_eth_mac.sv", "nic_mdio.sv", "nic_pcie_cq.sv", "nic_pcie_dma.sv", "nic_top.sv"]


def main() -> int:
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    stat = ROOT / "sim_build" / "synth_stat.txt"
    stat.parent.mkdir(exist_ok=True)
    srcs = " ".join(str(ROOT / "rtl" / f) for f in RTL)
    script = (f"read_verilog -sv -DSYNTHESIS {srcs}; synth_xilinx -family xcup -top nic_top -flatten -noiopad; "
              f"tee -o {stat} stat")
    r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
    if r.returncode:
        print(r.stdout[-2000:], r.stderr[-2000:])
        return 1
    cells = {m.group(1): int(m.group(2)) for m in re.finditer(r"^\s+(\w+)\s+(\d+)$", stat.read_text(), re.M)}
    luts = sum(v for k, v in cells.items() if re.fullmatch(r"LUT\d", k))
    ffs = sum(v for k, v in cells.items() if re.fullmatch(r"FD\w+", k))
    lutram = sum(v for k, v in cells.items() if k.startswith("RAM") and "RAMB" not in k)
    bram36 = cells.get("RAMB36E2", 0) + cells.get("RAMB18E2", 0) / 2
    ver = subprocess.run(["yosys", "-V"], capture_output=True, text=True).stdout.strip()
    res = {"tool": ver, "target": "synth_xilinx -family xcup (out of context)", "LUT": luts, "FF": ffs,
           "LUTRAM_cells": lutram, "BRAM36_equiv": bram36, "CARRY": cells.get("CARRY4", 0) + cells.get("CARRY8", 0),
           "MUXF": sum(v for k, v in cells.items() if k.startswith("MUXF")), "cells": cells}
    (out / "synthesis.json").write_text(json.dumps(res, indent=1))
    print(json.dumps({k: v for k, v in res.items() if k != "cells"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
