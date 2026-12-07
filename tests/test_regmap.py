"""The register map lives in three places: the RTL decoder, the testbench and the
host bring-up tool. This keeps them from drifting apart."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "host"))
sys.path.insert(0, str(ROOT / "tb"))


def rtl_addresses() -> set[int]:
    src = (ROOT / "rtl" / "nic_top.sv").read_text()
    return {int(m, 16) for m in re.findall(r"12'h([0-9A-Fa-f]{3})", src)} - {0x800}


def test_host_and_testbench_maps_match():
    import nic_mmio
    tb_map = _tb_map()
    assert nic_mmio.REGS == tb_map
    assert nic_mmio.COUNTERS == _tb_counters()


def test_every_register_is_decoded_by_the_rtl():
    import nic_mmio
    assert set(nic_mmio.REGS.values()) == rtl_addresses()


def test_identity_value():
    import nic_mmio
    assert "32'h4E49_4301" in (ROOT / "rtl" / "nic_top.sv").read_text()
    assert nic_mmio.NIC_ID == 0x4E494301


def _tb_source() -> str:
    return (ROOT / "tb" / "nic_env.py").read_text()


def _tb_map() -> dict:
    # nic_env imports cocotb; read the literal instead of importing it
    body = re.search(r"R = dict\((.*?)\)\n", _tb_source(), re.S).group(1)
    return {k: int(v, 16) for k, v in re.findall(r"(\w+)=(0x[0-9A-Fa-f]+)", body)}


def _tb_counters() -> list:
    body = re.search(r"COUNTERS = \[(.*?)\]", _tb_source(), re.S).group(1)
    return re.findall(r'"(\w+)"', body)
