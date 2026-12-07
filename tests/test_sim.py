"""pytest entry point: build the NIC with Verilator (SVA enabled) and run the cocotb
bring-up suite. NIC_SEED / NIC_FRAMES pick the seed and frames per test."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sim  # noqa: E402


def test_bringup_suite():
    runner, build_dir = sim.build(quiet=True)
    res = sim.run(runner, build_dir, seed=int(os.environ.get("NIC_SEED", "1")),
                  frames=int(os.environ.get("NIC_FRAMES", "20")), results=build_dir / "results", quiet=True)
    assert not res["failed"], f"failed: {res['failed']} (log: {build_dir})"
    assert len(res["passed"]) >= 11
