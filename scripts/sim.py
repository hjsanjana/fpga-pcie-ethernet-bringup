#!/usr/bin/env python3
"""Build the NIC with Verilator and run the cocotb bring-up tests.

  scripts/sim.py run [--tests a,b] [--seed S] [--frames N]
  scripts/sim.py regress [--seeds 3]      every test on several seeds; writes results/
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RTL = ["nic_cdc.sv", "nic_eth_mac.sv", "nic_mdio.sv", "nic_pcie_cq.sv", "nic_pcie_dma.sv", "nic_top.sv"]
RESULTS = ROOT / "results"
sys.path.insert(0, str(ROOT / "tb"))      # the runner passes sys.path to the simulator as PYTHONPATH


def build(rtl_dir: Path | None = None, build_dir: Path | None = None, quiet: bool = False):
    from cocotb_tools.runner import get_runner
    rtl_dir = rtl_dir or ROOT / "rtl"
    build_dir = build_dir or ROOT / "sim_build" / "nic"
    runner = get_runner("verilator")
    runner.build(
        sources=[rtl_dir / f for f in RTL] + [ROOT / "sva" / "nic_sva.sv"], hdl_toplevel="nic_top",
        build_args=["--assert", "--x-assign", "unique", "--x-initial", "unique", "-Wno-fatal",
                    "-Wno-UNUSEDSIGNAL", "-Wno-DECLFILENAME", "-O2", "--build-jobs", "4"],
        build_dir=build_dir, always=False, log_file=build_dir / "build.log" if quiet else None,
    )
    return runner, build_dir


def run(runner, build_dir: Path, tests: list[str] | None = None, seed: int = 1, frames: int = 40,
        results: Path = RESULTS, quiet: bool = False) -> dict:
    results.mkdir(parents=True, exist_ok=True)
    xml = build_dir / f"results_{seed}.xml"
    if xml.exists():
        xml.unlink()
    env = {"NIC_SEED": str(seed), "NIC_RESULTS": str(results), "NIC_FRAMES": str(frames)}
    try:
        runner.test(test_module="test_nic", hdl_toplevel="nic_top", testcase=tests, build_dir=build_dir,
                    test_dir=build_dir, extra_env=env, results_xml=str(xml), seed=seed,
                    log_file=build_dir / f"sim_{seed}.log" if quiet else None)
    except (SystemExit, RuntimeError):
        pass          # an assertion in the RTL stops the simulator; results.xml tells the story
    return parse(xml)


def parse(xml: Path) -> dict:
    out = {"passed": [], "failed": [], "sim_ns": {}}
    if not xml.exists():
        out["failed"].append("simulation crashed (no results.xml)")
        return out
    for tc in ET.parse(xml).getroot().iter("testcase"):
        bad = tc.find("failure") is not None or tc.find("error") is not None
        (out["failed"] if bad else out["passed"]).append(tc.get("name"))
        if tc.get("sim_time_ns"):
            out["sim_ns"][tc.get("name")] = round(float(tc.get("sim_time_ns")))
    return out


def regress(args) -> int:
    for f in ("coverage.json", "soak.json", "perf.json"):
        (RESULTS / f).unlink(missing_ok=True)
    r, b = build()
    summary = {}
    for s in range(args.seed, args.seed + args.seeds):
        summary[f"seed{s}"] = run(r, b, seed=s, frames=args.frames, quiet=True)
        print(f"seed {s}: {len(summary[f'seed{s}']['passed'])} passed, failed: {summary[f'seed{s}']['failed']}")
    (RESULTS / "regression.json").write_text(json.dumps(summary, indent=1))
    return 1 if any(v["failed"] for v in summary.values()) else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "regress"])
    ap.add_argument("--tests")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--frames", type=int, default=40)
    a = ap.parse_args()
    if a.cmd == "regress":
        return regress(a)
    r, b = build()
    res = run(r, b, a.tests.split(",") if a.tests else None, a.seed, a.frames)
    print(json.dumps(res, indent=1))
    return 1 if res["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
