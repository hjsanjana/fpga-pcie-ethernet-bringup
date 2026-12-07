#!/usr/bin/env python3
"""Seeded-bug campaign: apply each mutation in bugs/mutations.json to a copy of
rtl/, build it, run the bring-up suite, and record what caught it.

A mutant is KILLED if any test fails. The detector is taken from the log: an SVA
property (sva/nic_sva.sv), an RTL assertion, the PCIe or PHY model, or the test
check that raised. The unmutated design must pass first.

  scripts/mutation_test.py [--only id1,id2] [--merge] [--frames 20] [--seed 1]

--merge updates the given mutants inside an existing results/mutations.json instead of
replacing the file.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sim  # noqa: E402


def detector(log: str) -> str:
    m = re.search(r"Assertion failed in [\w.]*\.(a_\w+)", log)
    if m:
        return f"SVA {m.group(1)}"
    m = re.search(r"%Error: \S+: (nic_\w+: [^\n]+)", log)
    if m:
        return f"RTL assertion ({m.group(1).strip()[:60]})"
    for pat, name in (
        (r"MDIO contention", "PHY model contention check"),
        (r"phy_id", "PHY ID check"),
        (r"never came back|frame lost|wrongly accepted", "loopback check (frame lost or accepted wrongly)"),
        (r"corrupted|!= padded|== padded", "data compare"),
        (r"SimTimeoutError|TimeoutError|never (cleared|arrived|reached|recovered)", "hang (timeout)"),
        (r"Lower address mismatch|Invalid tag|Mismatched fields|crossed 4k", "PCIe model"),
        (r"RX_CRC|RX_ER|RX_RUNT|RX_BIG|RX_GOOD|RX_DROP|TX_FRAMES|BAR_UR|CPL_ERR", "counter check"),
        (r"SCRATCH|0x11223344|2-dword", "BAR0 register check"),
        (r"inter-frame gap", "IFG check"),
        (r"AssertionError", "test assertion"),
    ):
        if re.search(pat, log):
            return name
    return "test failure"


def first_failure(log: str) -> str:
    m = re.search(r"(AssertionError[^\n]*|%Error[^\n]*|SimTimeoutError[^\n]*|TimeoutError[^\n]*)", log)
    return m.group(1)[:160] if m else ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--frames", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--merge", action="store_true")
    a = ap.parse_args()
    muts = json.loads((ROOT / "bugs" / "mutations.json").read_text())
    if a.only:
        keep = set(a.only.split(","))
        muts = [m for m in muts if m["id"] in keep]
    work = ROOT / "sim_build" / "mutants"
    work.mkdir(parents=True, exist_ok=True)
    results = []

    t0 = time.time()
    r, b = sim.build(build_dir=work / "golden", quiet=True)
    base = sim.run(r, b, seed=a.seed, frames=a.frames, results=work / "golden_results", quiet=True)
    print(f"{'unmutated':26s} {'PASS' if not base['failed'] else 'FAIL'} {base['failed']}", flush=True)
    if base["failed"]:
        return 1

    for m in muts:
        rtl = work / m["id"] / "rtl"
        if rtl.exists():
            shutil.rmtree(rtl)
        shutil.copytree(ROOT / "rtl", rtl)
        src = (rtl / m["file"]).read_text()
        if src.count(m["find"]) != 1:
            print(f"{m['id']:26s} PATCH DOES NOT APPLY", flush=True)
            results.append({**m, "verdict": "NOT APPLIED"})
            continue
        (rtl / m["file"]).write_text(src.replace(m["find"], m["replace"]))
        bdir = work / m["id"] / "build"
        try:
            r, b = sim.build(rtl_dir=rtl, build_dir=bdir, quiet=True)
        except Exception as e:  # noqa: BLE001
            results.append({"id": m["id"], "verdict": "BUILD FAILED", "detail": str(e)[:200]})
            print(f"{m['id']:26s} BUILD FAILED", flush=True)
            continue
        res = sim.run(r, b, seed=a.seed, frames=a.frames, results=work / m["id"] / "results", quiet=True)
        logf = b / f"sim_{a.seed}.log"
        log = logf.read_text(errors="replace") if logf.exists() else ""
        killed = bool(res["failed"])
        det = detector(log) if killed else "-"
        results.append({"id": m["id"], "file": m["file"], "bug": m["bug"], "expect": m["expect"],
                        "verdict": "KILLED" if killed else "SURVIVED", "detected_by": det,
                        "failing_tests": res["failed"], "first_failure": first_failure(log) if killed else ""})
        print(f"{m['id']:26s} {'KILLED' if killed else 'SURVIVED':9s} {det:32s} {len(res['failed'])} tests failed",
              flush=True)
        shutil.rmtree(bdir, ignore_errors=True)       # builds are ~100 MB each
    out = ROOT / "results" / "mutations.json"
    out.parent.mkdir(exist_ok=True)
    if a.merge and out.exists():
        order = [m["id"] for m in json.loads((ROOT / "bugs" / "mutations.json").read_text())]
        by_id = {r["id"]: r for r in json.loads(out.read_text())}
        by_id.update({r["id"]: r for r in results})
        results = [by_id[i] for i in order if i in by_id]
    out.write_text(json.dumps(results, indent=1))
    k = sum(x["verdict"] == "KILLED" for x in results)
    print(f"{k}/{len(results)} killed in {time.time() - t0:.0f} s -> {out}")
    return 0 if k == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
