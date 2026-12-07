"""Behavioural Ethernet PHY for the testbench: Clause 22 MDIO registers,
autonegotiation and link state, and a GMII loopback with fault injection.

Registers (IEEE 802.3 Clause 22 numbering):
  0 BMCR    [15] reset (self-clearing)  [14] loopback  [12] AN enable  [9] restart AN
  1 BMSR    [5] AN complete  [2] link status (latched low: a drop reads 0 once)
  2/3 PHY identifier (0x0141 / 0x0CC2)
  4 ANAR    5 ANLPAR (link partner, valid after AN)

Faults the tests can inject on the wire:
  crc_flip_prob   flip one payload bit (the MAC must report an FCS error)
  rx_er_prob      assert RX_ER on one byte
  drop_prob       lose the frame entirely
  link_down(t)    drop the link for t ns (frames are lost, BMSR latches the drop)
"""
from __future__ import annotations

import random

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotbext.eth import GmiiFrame, GmiiSink, GmiiSource

PHY_ID = (0x0141, 0x0CC2)


class PhyModel:
    def __init__(self, dut, phy_addr: int = 1, an_time_ns: int = 4000, seed: int = 0):
        self.dut = dut
        self.addr = phy_addr
        self.an_time_ns = an_time_ns
        self.rng = random.Random(seed)
        self.crc_flip_prob = 0.0
        self.rx_er_prob = 0.0
        self.drop_prob = 0.0
        self.stats = {"looped": 0, "crc_flipped": 0, "rx_er": 0, "dropped_fault": 0, "dropped_link": 0,
                      "tx_bad_fcs": 0, "tx_er": 0, "mdio_reads": 0, "mdio_writes": 0,
                      "mdio_contention": 0}
        self.tx_frames: list[bytes] = []         # payloads as transmitted by the DUT (FCS stripped)
        self.tx_log: list[tuple] = []            # (start_ps, end_ps, bytes on the wire incl. preamble)
        self._reset_regs()
        self.link = False
        self.link_latched_low = True
        self._an_gen = 0
        self.sink = GmiiSink(dut.gmii_txd, dut.gmii_tx_er, dut.gmii_tx_en, dut.gmii_clk)
        self.source = GmiiSource(dut.gmii_rxd, dut.gmii_rx_er, dut.gmii_rx_dv, dut.gmii_clk)
        dut.mdio_i.value = 1
        cocotb.start_soon(self._mdio())
        cocotb.start_soon(self._loop())
        cocotb.start_soon(self._reset_pin())

    # ---------------- registers and link ----------------
    def _reset_regs(self):
        self.regs = {0: 0x1140, 1: 0x7949, 2: PHY_ID[0], 3: PHY_ID[1], 4: 0x01E1, 5: 0x0000}

    def _set_link(self, up: bool):
        if not up:
            self.link_latched_low = True
        self.link = up
        self.regs[1] = (self.regs[1] & ~0x0024) | (0x0024 if up else 0)
        self.regs[5] = 0xC1E1 if up else 0

    async def _autoneg(self):
        self._an_gen += 1
        gen = self._an_gen
        self._set_link(False)
        await Timer(self.an_time_ns, "ns")
        if gen == self._an_gen and int(self.dut.phy_reset_n.value):
            self._set_link(True)

    async def link_down(self, ns: int):
        """Cable pulled for `ns`, then autonegotiation brings the link back."""
        self._an_gen += 1
        self._set_link(False)
        await Timer(ns, "ns")
        cocotb.start_soon(self._autoneg())

    def read_reg(self, r: int) -> int:
        if r == 1:
            v = self.regs[1]
            if self.link_latched_low:
                v &= ~0x0004
                self.link_latched_low = False
            return v
        return self.regs.get(r, 0)

    def write_reg(self, r: int, v: int):
        if r == 0:
            if v & 0x8000:                       # software reset
                self._reset_regs()
                self._set_link(False)
                cocotb.start_soon(self._finish_reset())
                return
            self.regs[0] = v & ~0x0200
            if v & 0x0200 or (v & 0x1000 and not self.link):
                cocotb.start_soon(self._autoneg())
        elif r in (4,):
            self.regs[r] = v

    async def _finish_reset(self):
        self.regs[0] |= 0x8000
        await Timer(1000, "ns")
        self.regs[0] &= ~0x8000
        if self.regs[0] & 0x1000:
            cocotb.start_soon(self._autoneg())

    async def _reset_pin(self):
        while True:
            await FallingEdge(self.dut.phy_reset_n)
            self._reset_regs()
            self._an_gen += 1
            self._set_link(False)
            await RisingEdge(self.dut.phy_reset_n)
            cocotb.start_soon(self._autoneg())

    # ---------------- MDIO slave (Clause 22) ----------------
    async def _mdio(self):
        d = self.dut
        ones, bits, frame_bits, drive = 0, [], -1, None
        while True:
            await RisingEdge(d.mdc)
            line = 1 if int(d.mdio_t.value) else int(d.mdio_o.value)
            if drive is not None:
                line &= drive
            if frame_bits < 0:                    # hunting for preamble + ST
                if line == 1:
                    ones += 1
                elif ones >= 32:
                    frame_bits, bits = 1, [0]      # first ST bit
                else:
                    ones = 0
                continue
            bits.append(line)
            frame_bits += 1
            if frame_bits == 14:                  # ST(2) OP(2) PHYAD(5) REGAD(5)
                st = bits[0:2]; op = bits[2:4]
                phy = int("".join(map(str, bits[4:9])), 2)
                reg = int("".join(map(str, bits[9:14])), 2)
                if st != [0, 1] or phy != self.addr:
                    frame_bits, ones = -1, 0
                    continue
                if op == [1, 0]:                  # read: drive TA(0) and 16 data bits after the next edges
                    self.stats["mdio_reads"] += 1
                    val = self.read_reg(reg)
                    seq = [None, 0] + [(val >> (15 - i)) & 1 for i in range(16)]
                    for i, b in enumerate(seq):
                        await FallingEdge(d.mdc)
                        d.mdio_i.value = 1 if b is None else b
                        await RisingEdge(d.mdc)
                        # open-drain bus: once the PHY drives (TA bit 2 and data) the MAC
                        # must have released the line, or both fight over it
                        if i >= 1 and not int(d.mdio_t.value):
                            self.stats["mdio_contention"] += 1
                            raise AssertionError(f"MDIO contention: MAC drives the line during read bit {i}")
                    await FallingEdge(d.mdc)
                    d.mdio_i.value = 1
                    frame_bits, ones = -1, 0
                elif op == [0, 1]:                # write: TA(2) + 16 data bits
                    data = []
                    for _ in range(18):
                        await RisingEdge(d.mdc)
                        data.append(1 if int(d.mdio_t.value) else int(d.mdio_o.value))
                    self.stats["mdio_writes"] += 1
                    self.write_reg(reg, int("".join(map(str, data[2:])), 2))
                    frame_bits, ones = -1, 0
                else:
                    frame_bits, ones = -1, 0

    # ---------------- GMII loopback with faults ----------------
    async def _loop(self):
        while True:
            frame = await self.sink.recv()
            data = bytearray(frame.data)
            # what the DUT put on the wire
            try:
                sfd = data.index(0xD5)
            except ValueError:
                sfd = -1
            if frame.error and any(frame.error):
                self.stats["tx_er"] += 1
            body = bytes(data[sfd + 1:]) if sfd >= 0 else b""
            fcs_ok = frame.check_fcs() if sfd >= 0 else False
            if not fcs_ok:
                self.stats["tx_bad_fcs"] += 1
            self.tx_frames.append(body[:-4] if len(body) >= 4 else body)
            self.tx_log.append((frame.sim_time_start, frame.sim_time_end, len(data)))
            if not self.link:
                self.stats["dropped_link"] += 1
                continue
            if self.rng.random() < self.drop_prob:
                self.stats["dropped_fault"] += 1
                continue
            error = [0] * len(data)
            if self.rng.random() < self.crc_flip_prob and sfd >= 0:
                pos = self.rng.randrange(sfd + 1, len(data))
                data[pos] ^= 1 << self.rng.randrange(8)
                self.stats["crc_flipped"] += 1
            elif self.rng.random() < self.rx_er_prob and sfd >= 0:
                error[self.rng.randrange(sfd + 1, len(data))] = 1
                self.stats["rx_er"] += 1
            self.stats["looped"] += 1
            await self.source.send(GmiiFrame(bytes(data), error))

    async def inject(self, payload: bytes, *, bad_fcs=False, rx_er=False, pad=True):
        """Send a frame straight into the DUT's receiver (not from its transmitter).
        pad=False sends a short payload as is, making a runt."""
        f = GmiiFrame.from_payload(payload, min_len=60 if pad else 0)
        data = bytearray(f.data)
        error = [0] * len(data)
        if bad_fcs:
            data[-1] ^= 0xFF
        if rx_er:
            error[len(data) // 2] = 1
        await self.source.send(GmiiFrame(bytes(data), error))
