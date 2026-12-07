"""Test environment: a PCIe root complex and the UltraScale+ PCIe block model
(cocotbext-pcie) around the design, host memory, the PHY model, and the
host-side driver logic the tests use (register access, MDIO, DMA, frames).

The `Nic` class is written like a bring-up script would drive real hardware:
it only touches BAR0 registers and host memory.
"""
from __future__ import annotations

import json
import logging
import os
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer
from cocotbext.axi import AxiStreamBus
from cocotbext.pcie.core import RootComplex
from cocotbext.pcie.core.tlp import TlpType
from cocotbext.pcie.xilinx.us import UltraScalePlusPcieDevice

from phy_model import PhyModel

R = dict(ID=0x000, SCRATCH=0x004, CTRL=0x008, STATUS=0x00C, H2C_LO=0x010, H2C_HI=0x014, H2C_LEN=0x018,
         H2C_GO=0x01C, C2H_LO=0x020, C2H_HI=0x024, C2H_LEN=0x028, C2H_GO=0x02C, TX_LEN=0x030, TX_GO=0x034,
         RX_LEN=0x038, RX_RELEASE=0x03C, MDIO_CMD=0x040, MDIO_STATUS=0x044, MDIO_DIV=0x048,
         TX_FRAMES=0x050, TX_UNDERRUN=0x054, RX_GOOD=0x058, RX_CRC=0x05C, RX_RUNT=0x060, RX_BIG=0x064,
         RX_ER=0x068, RX_DROP=0x06C, RX_TRUNC=0x070, CPL_ERR=0x074, BAR_UR=0x078, CLEAR=0x07C)
COUNTERS = ["TX_FRAMES", "TX_UNDERRUN", "RX_GOOD", "RX_CRC", "RX_RUNT", "RX_BIG", "RX_ER", "RX_DROP",
            "RX_TRUNC", "CPL_ERR", "BAR_UR"]
VENDOR, DEVICE = 0x10EE, 0x9038
PHY_ADDR = 1


class Coverage:
    BINS = ["enumeration", "config space walk", "BAR0 scratch", "unsupported BAR request", "MDIO read",
            "MDIO write", "PHY reset", "link up", "link flap recovered", "H2C split across 128 B",
            "H2C crossing 4 KB", "frame < 60 B (padded)", "frame 1514 B", "FCS error counted",
            "RX_ER counted", "runt counted", "oversize counted", "RX dropped (buffer busy)",
            "DMA completion error", "soft reset mid-frame", "soft reset mid-C2H", "H2C and C2H concurrent",
            "PCIe back-pressure", "TX FIFO full", "split read completions", "throughput run"]

    def __init__(self):
        self.hits = {b: 0 for b in self.BINS}

    def hit(self, b):
        assert b in self.hits, b
        self.hits[b] += 1

    def save(self):
        path = Path(os.environ.get("NIC_RESULTS", ".")) / "coverage.json"
        old = json.loads(path.read_text()) if path.exists() else {}
        for b, n in self.hits.items():
            old[b] = old.get(b, 0) + n
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(old, indent=1))


class Nic:
    def __init__(self, dut, seed: int = 1):
        self.dut = dut
        self.log = logging.getLogger("cocotb.tb")
        self.cov = Coverage()
        cocotb.start_soon(Clock(dut.user_clk, 4, unit="ns").start())        # 250 MHz PCIe user clock
        cocotb.start_soon(Clock(dut.gmii_clk, 8, unit="ns").start())        # 125 MHz GMII clock
        self.rc = RootComplex()
        self.dev = UltraScalePlusPcieDevice(
            pcie_generation=3, pcie_link_width=8, user_clk_frequency=250e6, alignment="dword",
            cq_straddle=False, cc_straddle=False, rq_straddle=False, rc_straddle=False, rc_4tlp_straddle=False,
            pf_count=1, max_payload_size=128, enable_client_tag=True, enable_extended_tag=False,
            enable_parity=False, enable_rx_msg_interface=False, enable_sriov=False,
            enable_extended_configuration=False, pf0_msi_enable=False,
            user_clk=dut.user_clk, user_reset=dut.user_reset, user_lnk_up=dut.user_lnk_up,
            rq_bus=AxiStreamBus.from_prefix(dut, "s_axis_rq"), rc_bus=AxiStreamBus.from_prefix(dut, "m_axis_rc"),
            cq_bus=AxiStreamBus.from_prefix(dut, "m_axis_cq"), cc_bus=AxiStreamBus.from_prefix(dut, "s_axis_cc"),
        )
        self.dev.log.setLevel(logging.WARNING)
        self.rc.log.setLevel(logging.ERROR)          # enumeration probes empty slots; that is normal
        for name in ("m_axis_cq", "s_axis_cc", "s_axis_rq", "m_axis_rc", "gmii_txd", "gmii_rxd"):
            logging.getLogger(f"cocotb.{dut._name}.{name}").setLevel(logging.WARNING)
        logging.getLogger("cocotb.pcie").setLevel(logging.WARNING)
        for f in self.dev.functions:
            f.log.setLevel(logging.WARNING)
        f = self.dev.functions[0]
        f.vendor_id, f.device_id = VENDOR, DEVICE
        f.configure_bar(0, 4096)
        self.rc.make_port().connect(self.dev)
        # Host memory read latency. The PCIe model answers reads almost at once; a real root
        # complex takes several hundred ns. Reads are delayed in a pipelined way (each request
        # on its own), so the DMA's outstanding-tag limit shows up the way it does on hardware.
        self.read_latency_ns = 0
        orig = self.rc.handle_mem_read_tlp

        async def mem_read(tlp):
            if not self.read_latency_ns:
                await orig(tlp)
                return

            async def later():
                await Timer(self.read_latency_ns, "ns")
                await orig(tlp)
            cocotb.start_soon(later())
        for t in (TlpType.MEM_READ, TlpType.MEM_READ_64):
            self.rc.register_rx_tlp_handler(t, mem_read)
        # Split read completions at every 64-byte read completion boundary, as many root complexes
        # do: a 128-byte read then comes back as two or three completions sharing one tag.
        self.rc.split_on_all_rcb = True
        self.split_cpls = 0
        orig_send = self.rc.send

        async def send(tlp):
            if tlp.fmt_type == TlpType.CPL_DATA and tlp.byte_count > tlp.length * 4:
                self.split_cpls += 1                  # not the last completion of its request
            await orig_send(tlp)
        self.rc.send = send
        self.mem = self.rc.mem_pool.alloc_region(1 << 20)
        self.mem_base = self.mem.get_absolute_address(0)
        self.phy = PhyModel(dut, PHY_ADDR, seed=seed)
        self.bar = None
        self.pdev = None

    def backpressure(self, prob: float, seed: int = 0, ports=("rq", "cc", "cq", "rc")):
        """Random stalls on all four PCIe streams: the core deasserts TREADY on RQ/CC and
        leaves bubbles in CQ/RC, the way a busy link or a full credit pool would.
        The generators are installed once and read the current probability every cycle
        (restarting them could leave a port stuck in pause)."""
        self._bp_prob = {p: (prob if p in ports else 0.0) for p in ("rq", "cc", "cq", "rc")}
        self._bp_rng = random.Random(seed)
        if not getattr(self, "_bp_installed", False):
            def gen(name):
                while True:
                    pr = self._bp_prob[name]
                    yield pr > 0 and self._bp_rng.random() < pr
            for name, port in (("rq", self.dev.rq_sink), ("cc", self.dev.cc_sink), ("cq", self.dev.cq_source),
                               ("rc", self.dev.rc_source)):
                port.set_pause_generator(gen(name))
            self._bp_installed = True
        if prob:
            self.cov.hit("PCIe back-pressure")

    # ---------------- PCIe bring-up ----------------
    async def enumerate(self):
        await self.rc.enumerate()
        self.pdev = self.rc.find_device(self.dev.functions[0].pcie_id)
        await self.pdev.enable_device()
        await self.pdev.set_master()
        self.bar = self.pdev.bar_window[0]
        self.cov.hit("enumeration")

    async def cfg_read(self, off: int, n: int = 4) -> int:
        return int.from_bytes(await self.rc.config_read(self.pdev.pcie_id, off, n), "little")

    # ---------------- registers ----------------
    async def rd(self, reg: str) -> int:
        return await self.bar.read_dword(R[reg])

    async def wr(self, reg: str, v: int):
        await self.bar.write_dword(R[reg], v & 0xFFFFFFFF)

    async def counters(self) -> dict:
        return {k: await self.rd(k) for k in COUNTERS}

    async def wait_clear(self, reg: str, mask: int, timeout_ns: int = 2_000_000):
        t = 0
        while await self.rd(reg) & mask:
            await Timer(200, "ns")
            t += 200
            if t > timeout_ns:
                raise TimeoutError(f"{reg} & {mask:#x} never cleared")

    # ---------------- MDIO ----------------
    async def mdio_read(self, reg: int) -> int:
        await self.wr("MDIO_CMD", (1 << 31) | (1 << 26) | (PHY_ADDR << 21) | (reg << 16))
        await self.wait_clear("MDIO_STATUS", 1 << 16)
        self.cov.hit("MDIO read")
        return await self.rd("MDIO_STATUS") & 0xFFFF

    async def mdio_write(self, reg: int, val: int):
        await self.wr("MDIO_CMD", (1 << 31) | (PHY_ADDR << 21) | (reg << 16) | (val & 0xFFFF))
        await self.wait_clear("MDIO_STATUS", 1 << 16)
        self.cov.hit("MDIO write")

    async def phy_init(self, timeout_ns: int = 200_000) -> dict:
        """What a driver does at probe: reset the PHY, check its ID, autonegotiate, wait for link."""
        ids = (await self.mdio_read(2), await self.mdio_read(3))
        await self.mdio_write(0, 0x8000)                         # software reset
        while await self.mdio_read(0) & 0x8000:
            pass
        self.cov.hit("PHY reset")
        await self.mdio_write(0, 0x1000 | 0x0200)               # AN enable + restart
        t = 0
        await self.mdio_read(1)                                  # clear the latched-low link bit
        while not (await self.mdio_read(1)) & 0x0004:
            await Timer(1000, "ns")
            t += 1000
            if t > timeout_ns:
                raise TimeoutError("link never came up")
        self.cov.hit("link up")
        return {"phy_id": ids, "anlpar": await self.mdio_read(5)}

    # ---------------- data path ----------------
    async def h2c(self, host_off: int, length: int):
        a = self.mem_base + host_off
        await self.wr("H2C_LO", a & 0xFFFFFFFF)
        await self.wr("H2C_HI", a >> 32)
        await self.wr("H2C_LEN", length)
        await self.wr("H2C_GO", 1)
        await self.wait_clear("STATUS", 1)
        if (host_off % 128) + length > 128:
            self.cov.hit("H2C split across 128 B")
        if (host_off // 4096) != ((host_off + length - 1) // 4096):
            self.cov.hit("H2C crossing 4 KB")

    async def c2h(self, host_off: int, length: int):
        a = self.mem_base + host_off
        await self.wr("C2H_LO", a & 0xFFFFFFFF)
        await self.wr("C2H_HI", a >> 32)
        await self.wr("C2H_LEN", length)
        await self.wr("C2H_GO", 1)
        await self.wait_clear("STATUS", 2)

    async def send(self, payload: bytes, host_off: int = 0x1000):
        """Copy a frame into host memory, DMA it to the NIC and transmit it."""
        padded = payload + bytes(-len(payload) % 4)
        self.mem[host_off:host_off + len(padded)] = padded
        await self.h2c(host_off, len(padded))
        await self.wr("TX_LEN", len(payload))
        await self.wr("TX_GO", 1)
        await self.wait_clear("STATUS", 4)
        if len(payload) < 60:
            self.cov.hit("frame < 60 B (padded)")
        if len(payload) == 1514:
            self.cov.hit("frame 1514 B")

    async def receive(self, host_off: int = 0x8000, timeout_ns: int = 100_000) -> bytes | None:
        """Wait for a received frame, DMA it into host memory, release the buffer."""
        t = 0
        while not (await self.rd("STATUS")) & 8:
            await Timer(500, "ns")
            t += 500
            if t > timeout_ns:
                return None
        n = await self.rd("RX_LEN")
        await self.c2h(host_off, (n + 3) & ~3)
        data = bytes(self.mem[host_off:host_off + n])
        await self.wr("RX_RELEASE", 1)
        return data

    async def start(self):
        await RisingEdge(self.dut.user_clk)
        await self.enumerate()
        await self.wr("MDIO_DIV", 4)            # MDC = 250 MHz / 8 = 31 MHz in simulation (2.5 MHz on hardware)
        await self.wr("CTRL", 0b11)
        return self
