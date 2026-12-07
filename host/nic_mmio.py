#!/usr/bin/env python3
"""Board bring-up tool for the mini NIC: BAR0 register access from Linux user space
through sysfs (no kernel driver needed for MMIO).

NOT RUN ON HARDWARE. This repository is verified in simulation only; this tool is
the procedure the simulation tests follow, written for a real board. It needs root,
the FPGA enumerated (lspci -d 10ee:9038) and memory decoding enabled (bringup.sh
does that). DMA needs a kernel driver that owns DMA-able host memory, so the data
path (H2C/C2H, transmit, receive) is not covered by this tool.

  sudo host/nic_mmio.py 0000:01:00.0 info        ID, scratch test, status, counters
  sudo host/nic_mmio.py 0000:01:00.0 phy         MDIO: PHY ID, reset, autonegotiation, link
  sudo host/nic_mmio.py 0000:01:00.0 counters    all counters (add --clear to zero them)
  sudo host/nic_mmio.py 0000:01:00.0 rd 0x00C    one register
  sudo host/nic_mmio.py 0000:01:00.0 wr 0x004 0xdeadbeef
"""
from __future__ import annotations

import argparse
import mmap
import os
import struct
import sys
import time

# Must match rtl/nic_top.sv (tests/test_regmap.py checks it does).
REGS = {
    "ID": 0x000, "SCRATCH": 0x004, "CTRL": 0x008, "STATUS": 0x00C,
    "H2C_LO": 0x010, "H2C_HI": 0x014, "H2C_LEN": 0x018, "H2C_GO": 0x01C,
    "C2H_LO": 0x020, "C2H_HI": 0x024, "C2H_LEN": 0x028, "C2H_GO": 0x02C,
    "TX_LEN": 0x030, "TX_GO": 0x034, "RX_LEN": 0x038, "RX_RELEASE": 0x03C,
    "MDIO_CMD": 0x040, "MDIO_STATUS": 0x044, "MDIO_DIV": 0x048,
    "TX_FRAMES": 0x050, "TX_UNDERRUN": 0x054, "RX_GOOD": 0x058, "RX_CRC": 0x05C, "RX_RUNT": 0x060,
    "RX_BIG": 0x064, "RX_ER": 0x068, "RX_DROP": 0x06C, "RX_TRUNC": 0x070, "CPL_ERR": 0x074, "BAR_UR": 0x078,
    "CLEAR": 0x07C,
}
COUNTERS = ["TX_FRAMES", "TX_UNDERRUN", "RX_GOOD", "RX_CRC", "RX_RUNT", "RX_BIG", "RX_ER", "RX_DROP",
            "RX_TRUNC", "CPL_ERR", "BAR_UR"]
NIC_ID = 0x4E494301
PHY_ADDR = 1


class Bar0:
    def __init__(self, bdf: str):
        path = f"/sys/bus/pci/devices/{bdf}/resource0"
        self.fd = os.open(path, os.O_RDWR | os.O_SYNC)
        self.mm = mmap.mmap(self.fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)

    def rd(self, reg) -> int:
        off = REGS[reg] if isinstance(reg, str) else reg
        return struct.unpack_from("<I", self.mm, off)[0]          # one 32-bit load: one 1-DW MRd

    def wr(self, reg, val: int):
        off = REGS[reg] if isinstance(reg, str) else reg
        struct.pack_into("<I", self.mm, off, val & 0xFFFFFFFF)    # one 32-bit store: one 1-DW MWr

    def wait_clear(self, reg, mask, timeout_s=1.0):
        t = time.monotonic()
        while self.rd(reg) & mask:
            if time.monotonic() - t > timeout_s:
                raise TimeoutError(f"{reg} & {mask:#x} stuck")

    # ---- MDIO (Clause 22) ----
    def mdio_read(self, reg: int) -> int:
        self.wr("MDIO_CMD", (1 << 31) | (1 << 26) | (PHY_ADDR << 21) | (reg << 16))
        self.wait_clear("MDIO_STATUS", 1 << 16)
        return self.rd("MDIO_STATUS") & 0xFFFF

    def mdio_write(self, reg: int, val: int):
        self.wr("MDIO_CMD", (1 << 31) | (PHY_ADDR << 21) | (reg << 16) | (val & 0xFFFF))
        self.wait_clear("MDIO_STATUS", 1 << 16)


def info(b: Bar0) -> int:
    ident = b.rd("ID")
    print(f"ID        {ident:#010x} {'ok' if ident == NIC_ID else 'UNEXPECTED (bitstream? BAR mapping?)'}")
    if ident == 0xFFFFFFFF:
        print("all-ones: the read was not completed (link down, memory decoding off, or the device fell off the bus)")
        return 1
    bad = 0
    for v in (0x00000000, 0xFFFFFFFF, 0xA5A5A5A5, 0x5A5A5A5A, 0x12345678):
        b.wr("SCRATCH", v)
        if b.rd("SCRATCH") != v:
            bad += 1
    print(f"SCRATCH   {'ok' if not bad else f'{bad} patterns failed'}")
    st = b.rd("STATUS")
    print(f"STATUS    {st:#x} (h2c {st & 1}, c2h {st >> 1 & 1}, tx {st >> 2 & 1}, rx waiting {st >> 3 & 1}, "
          f"last H2C failed {st >> 4 & 1})")
    print(f"CTRL      {b.rd('CTRL'):#x}")
    return 1 if bad or ident != NIC_ID else 0


def phy(b: Bar0) -> int:
    b.wr("MDIO_DIV", 50)                       # 250 MHz / 100 = 2.5 MHz MDC (802.3 maximum)
    ids = b.mdio_read(2), b.mdio_read(3)
    print(f"PHY ID    {ids[0]:#06x} {ids[1]:#06x}" + ("  (no PHY answering: check address/MDIO pins)"
                                                     if ids == (0xFFFF, 0xFFFF) else ""))
    b.mdio_write(0, 0x8000)
    t = time.monotonic()
    while b.mdio_read(0) & 0x8000:
        if time.monotonic() - t > 1:
            print("PHY reset did not self-clear")
            return 1
    b.mdio_write(0, 0x1200)                    # autonegotiation enable + restart
    b.mdio_read(1)                             # BMSR link status is latched low: read once to clear
    t = time.monotonic()
    while not b.mdio_read(1) & 0x4:
        if time.monotonic() - t > 5:
            print("no link after 5 s (cable? link partner? strap options?)")
            return 1
        time.sleep(0.05)
    print(f"link up after {time.monotonic() - t:.2f} s, partner ability {b.mdio_read(5):#06x}")
    b.wr("CTRL", 0b11)
    return 0


def counters(b: Bar0, clear: bool) -> int:
    for k in COUNTERS:
        print(f"{k:12s} {b.rd(k)}")
    if clear:
        b.wr("CLEAR", 1)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bdf", help="PCI address, e.g. 0000:01:00.0")
    ap.add_argument("cmd", choices=["info", "phy", "counters", "rd", "wr"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--clear", action="store_true")
    a = ap.parse_args()
    b = Bar0(a.bdf)
    if a.cmd == "info":
        return info(b)
    if a.cmd == "phy":
        return phy(b)
    if a.cmd == "counters":
        return counters(b, a.clear)
    if a.cmd == "rd":
        print(f"{b.rd(int(a.args[0], 0)):#010x}")
        return 0
    b.wr(int(a.args[0], 0), int(a.args[1], 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
