"""Bring-up and stress tests for the mini NIC, in the order a board bring-up goes:
PCIe enumeration and BAR access, PHY management, then the data path, then the
error paths and recovery.

Every test talks to the design only the way a host driver would (config space,
BAR0, host memory), with the PCIe link and the PHY modelled. Seed: NIC_SEED.
"""
from __future__ import annotations

import json
import os
import random
from pathlib import Path

import cocotb
from cocotb.triggers import Timer
from cocotb.utils import get_sim_time

from nic_env import COUNTERS, DEVICE, VENDOR, Nic

SEED = int(os.environ.get("NIC_SEED", "1"))
RESULTS = Path(os.environ.get("NIC_RESULTS", "."))


def frame(rng: random.Random, size: int) -> bytes:
    """An Ethernet frame without FCS: broadcast dst, a local src, a type, random payload."""
    hdr = b"\xff" * 6 + bytes([0x02, 0x00, 0x5E, 0x10, 0x00, rng.randrange(256)]) + b"\x88\xb5"
    return (hdr + bytes(rng.getrandbits(8) for _ in range(max(0, size - 14))))[:size]


def padded(payload: bytes) -> bytes:
    return payload + bytes(max(0, 60 - len(payload)))


async def settle(nic: Nic, tx_before: int):
    """Wait until the DUT has transmitted one more frame, the PHY has finished looping it back,
    and the receive path has had time to finish with it."""
    t = 0
    while len(nic.phy.tx_frames) <= tx_before:
        await Timer(500, "ns")
        t += 500
        assert t < 200_000, "the frame never reached the wire"
    while not nic.phy.source.idle():
        await Timer(200, "ns")
    await Timer(1500, "ns")


async def loopback(nic: Nic, payload: bytes, tx_off=0x1000, rx_off=0x8000):
    await nic.send(payload, tx_off)
    got = await nic.receive(rx_off)
    assert got is not None, f"frame of {len(payload)} B never came back"
    assert got == padded(payload), f"frame of {len(payload)} B came back corrupted"


def watch(cond, period_ns: int = 8) -> dict:
    """Sample a condition in the background; box["hit"] becomes True the first time it holds."""
    box = {"hit": False}

    async def run():
        while not box["hit"]:
            await Timer(period_ns, "ns")
            if cond():
                box["hit"] = True
    cocotb.start_soon(run())
    return box


def save_json(name: str, data: dict):
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / name
    old = json.loads(path.read_text()) if path.exists() else {}
    old.update(data)
    path.write_text(json.dumps(old, indent=1))


# ============================ PCIe ============================
@cocotb.test(timeout_time=2, timeout_unit="ms")
async def test_enumeration_and_config_space(dut):
    """Enumerate, then walk config space as lspci -vv would."""
    nic = await Nic(dut, SEED).start()
    ids = await nic.cfg_read(0x00)
    assert ids == (DEVICE << 16) | VENDOR, f"vendor/device {ids:#010x}"
    cmd = await nic.cfg_read(0x04, 2)
    assert cmd & 0x6 == 0x6, "memory space and bus master must be enabled after enable_device/set_master"
    assert nic.pdev.bar_size[0] == 4096, nic.pdev.bar_size[0]
    bar0 = await nic.cfg_read(0x10)
    assert bar0 & 0xFFFFF000 == nic.pdev.bar_addr[0] and bar0 & 1 == 0
    # walk the capability list
    caps, ptr = [], (await nic.cfg_read(0x34, 1)) & 0xFC
    while ptr and len(caps) < 16:
        hdr = await nic.cfg_read(ptr, 2)
        caps.append(hdr & 0xFF)
        ptr = (hdr >> 8) & 0xFC
    assert 0x10 in caps, f"no PCI Express capability in {caps}"
    nic.cov.hit("config space walk")
    dut._log.info("config: %04x:%04x BAR0 %#x (4 KB), capabilities %s", VENDOR, DEVICE, nic.pdev.bar_addr[0],
                  [hex(c) for c in caps])
    nic.cov.save()


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def test_bar0_registers(dut):
    """ID, scratch, sub-dword reads (byte enables and lower address in the completion),
    partial writes ignored, multi-dword requests rejected and counted."""
    nic = await Nic(dut, SEED).start()
    rng = random.Random(SEED)
    assert await nic.rd("ID") == 0x4E494301
    for v in [0, 0xFFFFFFFF, 0xA5A5A5A5, 0x5A5A5A5A] + [rng.getrandbits(32) for _ in range(8)]:
        await nic.wr("SCRATCH", v)
        assert await nic.rd("SCRATCH") == v
    nic.cov.hit("BAR0 scratch")
    # sub-dword reads of the ID register: 0x4E494301
    assert await nic.bar.read(0x1, 1) == b"\x43"
    assert await nic.bar.read(0x3, 1) == b"\x4e"
    assert await nic.bar.read(0x2, 2) == b"\x49\x4e"
    assert await nic.bar.read(0x1, 2) == b"\x43\x49"
    assert await nic.bar.read(0x1, 3) == b"\x43\x49\x4e"
    # a byte write is not a full-dword write: the register keeps its value
    await nic.wr("SCRATCH", 0x11223344)
    await nic.bar.write(0x4, b"\xaa")
    assert await nic.rd("SCRATCH") == 0x11223344
    # multi-dword read and write: UR completion / dropped, both counted
    before = await nic.rd("BAR_UR")
    try:
        data = await nic.bar.read(0x0, 8, timeout=2000, timeout_unit="ns")
        dut._log.info("2-dword read returned %r (UR)", data)
    except Exception as e:                  # the root complex model may raise on a UR completion
        dut._log.info("2-dword read: %s", e)
    await nic.bar.write(0x4, b"\xde\xad\xbe\xef" * 2)
    assert await nic.rd("SCRATCH") == 0x11223344, "a 2-dword write must not reach the registers"
    assert await nic.rd("BAR_UR") - before == 2
    nic.cov.hit("unsupported BAR request")
    # the device is still healthy
    assert await nic.rd("ID") == 0x4E494301
    nic.cov.save()


@cocotb.test(timeout_time=4, timeout_unit="ms")
async def test_dma_completion_error(dut):
    """H2C from an address no memory answers: the root complex returns UR completions.
    The DMA must finish (not hang), flag the failure and count every bad completion;
    the next good transfer must clear the flag and work."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    bad = nic.mem_base + 0x4000_0000
    await nic.wr("H2C_LO", bad & 0xFFFFFFFF)
    await nic.wr("H2C_HI", bad >> 32)
    await nic.wr("H2C_LEN", 512)
    await nic.wr("H2C_GO", 1)
    await nic.wait_clear("STATUS", 1)
    st = await nic.rd("STATUS")
    assert st & 0x10, f"STATUS {st:#x}: completion error not flagged"
    assert await nic.rd("CPL_ERR") == 4, "one UR completion per 128 B read request"
    nic.cov.hit("DMA completion error")
    await loopback(nic, frame(random.Random(SEED), 200))
    assert not await nic.rd("STATUS") & 0x10, "a good transfer must clear the failure flag"
    nic.cov.save()


# ============================ PHY management ============================
@cocotb.test(timeout_time=4, timeout_unit="ms")
async def test_mdio_phy_bringup(dut):
    """Clause 22 MDIO: PHY ID, software reset, register write/readback, autonegotiation, link,
    an absent PHY address reads all-ones, and the PHY reset pin."""
    nic = await Nic(dut, SEED).start()
    info = await nic.phy_init()
    assert info["phy_id"] == (0x0141, 0x0CC2), info
    assert info["anlpar"] == 0xC1E1
    for v in (0x01E1, 0x0061, 0x0DE1):
        await nic.mdio_write(4, v)
        assert await nic.mdio_read(4) == v
    # nobody answers at PHY address 7: the bus floats high
    await nic.wr("MDIO_CMD", (1 << 31) | (1 << 26) | (7 << 21) | (2 << 16))
    await nic.wait_clear("MDIO_STATUS", 1 << 16)
    assert await nic.rd("MDIO_STATUS") & 0xFFFF == 0xFFFF
    # PHY reset pin: link drops, comes back after autonegotiation
    await nic.wr("CTRL", 0b1011)
    await Timer(1000, "ns")
    assert int(dut.phy_reset_n.value) == 0
    await nic.wr("CTRL", 0b0011)
    assert not (await nic.mdio_read(1)) & 0x4, "link must read down after a PHY reset"
    await nic.phy_init()
    await loopback(nic, frame(random.Random(SEED), 100))
    s = nic.phy.stats
    dut._log.info("MDIO: %d reads, %d writes", s["mdio_reads"], s["mdio_writes"])
    nic.cov.save()


# ============================ data path ============================
@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_loopback_random(dut):
    """Frames of random and corner-case sizes from random host buffer offsets, through H2C DMA,
    MAC TX, the PHY loopback, MAC RX and C2H DMA, compared byte for byte."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED)
    n = int(os.environ.get("NIC_FRAMES", "40"))
    sizes = [14, 59, 60, 61, 64, 124, 127, 128, 129, 1500, 1514]
    sizes += [rng.randint(14, 1514) for _ in range(max(0, n - len(sizes)))]
    rng.shuffle(sizes)
    sizes.append(1514)
    offs = [0x1F80 - 0x400]              # the last frame's buffer straddles a 4 KB page
    for i, size in enumerate(sizes):
        tx_off = offs[0] if i == len(sizes) - 1 else rng.randrange(0, 0x40000, 4)
        rx_off = 0x80000 + rng.randrange(0, 0x40000, 4)
        nic.read_latency_ns = rng.choice([0, 0, 120, 400, 900])     # host memory as slow as a real one
        await loopback(nic, frame(rng, size), tx_off, rx_off)
    nic.read_latency_ns = 0
    c = await nic.counters()
    assert c["TX_FRAMES"] == len(sizes) == c["RX_GOOD"], c
    assert all(v == 0 for k, v in c.items() if k not in ("TX_FRAMES", "RX_GOOD")), c
    assert nic.phy.stats["tx_bad_fcs"] == 0 and nic.phy.stats["tx_er"] == 0
    assert nic.split_cpls > 0, "no read was answered with split completions"
    nic.cov.hit("split read completions")
    dut._log.info("%d frames, %d bytes, all intact (%d split completions); counters %s", len(sizes), sum(sizes),
                  nic.split_cpls, c)
    nic.cov.save()


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_fault_soak(dut):
    """Random traffic with the PHY corrupting, erroring and losing frames. Every frame must either
    come back intact or be accounted for by exactly the right counter."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED + 100)
    nic.phy.crc_flip_prob, nic.phy.rx_er_prob, nic.phy.drop_prob = 0.15, 0.1, 0.05
    n = int(os.environ.get("NIC_FRAMES", "40"))
    delivered = 0
    for _ in range(n):
        payload = frame(rng, rng.randint(14, 1514))
        before = dict(nic.phy.stats)
        tx_before = len(nic.phy.tx_frames)
        await nic.send(payload, rng.randrange(0, 0x40000, 4))
        await settle(nic, tx_before)
        clean = all(nic.phy.stats[k] == before[k] for k in ("crc_flipped", "rx_er", "dropped_fault"))
        waiting = bool(await nic.rd("STATUS") & 8)
        assert waiting == clean, f"frame {'lost' if clean else 'wrongly accepted'} (phy stats {nic.phy.stats})"
        if clean:
            got = await nic.receive(0x80000)
            assert got == padded(payload)
            delivered += 1
    s, c = nic.phy.stats, await nic.counters()
    assert c["TX_FRAMES"] == n
    assert c["RX_GOOD"] == delivered == s["looped"] - s["crc_flipped"] - s["rx_er"], (c, s)
    assert c["RX_CRC"] == s["crc_flipped"], (c, s)
    assert c["RX_ER"] == s["rx_er"], (c, s)
    if s["crc_flipped"]:
        nic.cov.hit("FCS error counted")
    if s["rx_er"]:
        nic.cov.hit("RX_ER counted")
    dut._log.info("soak: %d sent, %d delivered, phy %s, counters %s", n, delivered, s, c)
    save_json("soak.json", {f"seed{SEED}": {"sent": n, "delivered": delivered, "phy": s, "counters": c}})
    nic.cov.save()


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def test_rx_error_classes(dut):
    """Frames injected straight into the receiver: bad FCS, RX_ER, runt, oversize, the 64 and
    1518 byte boundaries, and a good frame arriving while the buffer is still owned by the host."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED + 7)

    async def inject(payload, **kw):
        await nic.phy.inject(payload, **kw)
        while not nic.phy.source.idle():
            await Timer(200, "ns")
        await Timer(1500, "ns")

    await inject(frame(rng, 100), bad_fcs=True)
    await inject(frame(rng, 100), rx_er=True)
    await inject(frame(rng, 59), pad=False)          # 63 bytes with FCS: runt
    await inject(frame(rng, 1515))                    # 1519 bytes with FCS: oversize
    assert not await nic.rd("STATUS") & 8, "no bad frame may reach the host"
    c = await nic.counters()
    assert (c["RX_CRC"], c["RX_ER"], c["RX_RUNT"], c["RX_BIG"], c["RX_GOOD"]) == (1, 1, 1, 1, 0), c
    for b in ("FCS error counted", "RX_ER counted", "runt counted", "oversize counted"):
        nic.cov.hit(b)
    # boundaries: 64 and 1518 bytes with FCS are legal
    for size in (60, 1514):
        p = frame(rng, size)
        await inject(p, pad=False)
        got = await nic.receive(0x8000)
        assert got == p, f"{size}+4 byte frame rejected or corrupted"
    # buffer busy: the first frame is kept, the second is dropped and counted
    a, b = frame(rng, 300), frame(rng, 400)
    await inject(a)
    await inject(b)
    assert await nic.rd("RX_DROP") == 1
    assert await nic.receive(0x8000) == a
    nic.cov.hit("RX dropped (buffer busy)")
    await nic.wr("CLEAR", 1)
    assert all(v == 0 for v in (await nic.counters()).values())
    nic.cov.save()


# ============================ recovery ============================
@cocotb.test(timeout_time=10, timeout_unit="ms")
async def test_link_flap(dut):
    """Pull the cable mid-traffic: frames sent while the link is down are lost on the wire, BMSR
    latches the drop, the driver sees it, waits for the link and traffic resumes."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED + 3)
    await loopback(nic, frame(rng, 500))
    cocotb.start_soon(nic.phy.link_down(30_000))
    await Timer(500, "ns")
    tx_before = len(nic.phy.tx_frames)
    await nic.send(frame(rng, 500))
    await settle(nic, tx_before)
    assert not await nic.rd("STATUS") & 8
    assert nic.phy.stats["dropped_link"] == 1
    assert not (await nic.mdio_read(1)) & 0x4, "BMSR must latch the link drop"
    t0 = get_sim_time("ns")
    while not (await nic.mdio_read(1)) & 0x4:
        await Timer(1000, "ns")
        assert get_sim_time("ns") - t0 < 200_000, "link never recovered"
    for _ in range(3):
        await loopback(nic, frame(rng, rng.randint(60, 1514)))
    nic.cov.hit("link flap recovered")
    nic.cov.save()


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def test_soft_reset_recovery(dut):
    """Soft reset in the middle of a transmitted frame and in the middle of an H2C transfer:
    no corrupted frame may be delivered, nothing may hang, and the next transfers must be clean."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED + 5)
    # 1) reset while the MAC is on the wire with a 1514 byte frame (12 us at 1 Gb/s)
    good_before = await nic.rd("RX_GOOD")
    await nic.send(frame(rng, 1514))
    await Timer(3000, "ns")
    assert int(dut.gmii_tx_en.value) == 1, "the frame should still be on the wire"
    await nic.wr("CTRL", 0b111)                  # soft reset, keep tx/rx enabled
    await Timer(20_000, "ns")
    assert await nic.rd("STATUS") & 0xF == 0, "nothing may be busy or waiting after the reset"
    assert await nic.rd("RX_GOOD") == good_before, "the cut frame must not be accepted"
    assert nic.phy.stats["tx_bad_fcs"] >= 1, "the cut frame should have left with a bad FCS"
    nic.cov.hit("soft reset mid-frame")
    # 2) reset with read requests in flight; late completions hit freed tags and are counted
    host = 0x2000
    nic.mem[host:host + 2048] = bytes(rng.getrandbits(8) for _ in range(2048))
    a = nic.mem_base + host
    await nic.wr("H2C_LO", a & 0xFFFFFFFF)
    await nic.wr("H2C_HI", a >> 32)
    await nic.wr("H2C_LEN", 2048)
    await nic.wr("H2C_GO", 1)
    await nic.wr("CTRL", 0b111)
    await Timer(5000, "ns")                      # driver rule: let in-flight completions drain
    dut._log.info("completions that arrived after the reset: %d", await nic.rd("CPL_ERR"))
    for _ in range(3):
        await loopback(nic, frame(rng, rng.randint(60, 1514)))
    # 3) reset during a 2 KB C2H copy (16 multi-beat writes) with the core stalling RQ: the reset
    #    must wait for the packet in progress to finish (checked by a_reset_between_packets)
    for trial in range(4):
        nic.backpressure(0.6, SEED + trial)
        a = nic.mem_base + 0x30000
        await nic.wr("C2H_LO", a & 0xFFFFFFFF)
        await nic.wr("C2H_HI", a >> 32)
        await nic.wr("C2H_LEN", 2048)
        await nic.wr("C2H_GO", 1)
        await Timer(4 + 8 * trial, "ns")
        await nic.wr("CTRL", 0b111)
        await Timer(2000, "ns")
        assert await nic.rd("CTRL") & 0b100 == 0, "the soft reset request must have been applied"
        assert await nic.rd("STATUS") & 0xF == 0
    nic.cov.hit("soft reset mid-C2H")
    nic.backpressure(0)
    await loopback(nic, frame(rng, 1514))
    nic.cov.save()


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_full_duplex_dma_backpressure(dut):
    """The driver overlaps work: the received frame is copied to the host (C2H) while the next
    one is fetched (H2C), with random stalls on all four PCIe streams. This is what exercises
    the RQ arbiter between multi-beat writes and read requests."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    nic.backpressure(0.3, SEED)
    rng = random.Random(SEED + 21)
    n = int(os.environ.get("NIC_FRAMES", "40"))
    frames = [frame(rng, rng.randint(14, 1514)) for _ in range(n)]
    tx = [0x10000 + i * 0x700 + 4 * rng.randrange(64) for i in range(n)]
    rx = [0x80000 + i * 0x700 + 4 * rng.randrange(64) for i in range(n)]
    for i, f in enumerate(frames):
        nic.mem[tx[i]:tx[i] + len(f) + (-len(f) % 4)] = f + bytes(-len(f) % 4)
    both = watch(lambda: int(dut.u_dma.h2c_busy.value) and int(dut.u_dma.c2h_busy.value), 4)

    async def regs(prefix, addr, length):
        a = nic.mem_base + addr
        await nic.wr(f"{prefix}_LO", a & 0xFFFFFFFF)
        await nic.wr(f"{prefix}_HI", a >> 32)
        await nic.wr(f"{prefix}_LEN", length)

    async def transmit(i):
        await nic.wr("TX_LEN", len(frames[i]))
        await nic.wr("TX_GO", 1)
        await nic.wait_clear("STATUS", 4)

    await nic.h2c(tx[0], (len(frames[0]) + 3) & ~3)
    await transmit(0)
    for i in range(n):
        t0 = get_sim_time("ns")
        while not await nic.rd("STATUS") & 8:
            assert get_sim_time("ns") - t0 < 100_000, f"frame {i} never arrived"
        length = await nic.rd("RX_LEN")
        await regs("C2H", rx[i], (length + 3) & ~3)
        if i + 1 < n:
            await regs("H2C", tx[i + 1], (len(frames[i + 1]) + 3) & ~3)
        await nic.wr("C2H_GO", 1)
        if i + 1 < n:
            await nic.wr("H2C_GO", 1)
        await nic.wait_clear("STATUS", 3)
        assert bytes(nic.mem[rx[i]:rx[i] + length]) == padded(frames[i]), f"frame {i} corrupted"
        await nic.wr("RX_RELEASE", 1)
        if i + 1 < n:
            await transmit(i + 1)
    # Directed: the core stalls read requests for long stretches while earlier reads complete. A request
    # waiting for TREADY must keep its tag even when a completion frees a lower one (bring-up bug #2).
    nic.backpressure(0.85, SEED + 99, ports=("rq",))
    nic.read_latency_ns = 60
    for k in range(6):
        p = frame(rng, 1514)
        await loopback(nic, p, 0x40000 + 0x1000 * k + 4 * rng.randrange(32), 0xC0000)
    nic.read_latency_ns = 0
    nic.backpressure(0)
    c = await nic.counters()
    assert c["RX_GOOD"] == n + 6 and c["CPL_ERR"] == 0 and c["RX_DROP"] == 0, c
    assert both["hit"], "H2C and C2H never overlapped"
    nic.cov.hit("H2C and C2H concurrent")
    nic.cov.save()


# ============================ performance ============================
@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_throughput(dut):
    """Measured in simulation (PCIe and PHY are models, so these are design-limited numbers,
    not board numbers): MMIO read latency, DMA throughput by transfer size, and the wire
    utilisation of a back-to-back transmit burst."""
    nic = await Nic(dut, SEED).start()
    await nic.phy_init()
    rng = random.Random(SEED + 11)
    perf = {}

    t0 = get_sim_time("ns")
    for _ in range(20):
        await nic.rd("ID")
    perf["mmio_read_latency_ns"] = round((get_sim_time("ns") - t0) / 20, 1)

    # DMA, timed on the DUT's busy flags (not on host polling)
    async def busy_time(sig) -> float:
        while not int(sig.value):
            await Timer(4, "ns")
        t = get_sim_time("ns")
        while int(sig.value):
            await Timer(4, "ns")
        return get_sim_time("ns") - t

    dma = {}
    for size in (64, 256, 512, 1024, 2048):
        nic.mem[0x1000:0x1000 + size] = bytes(rng.getrandbits(8) for _ in range(size))
        timer = cocotb.start_soon(busy_time(dut.u_dma.h2c_busy))
        await nic.h2c(0x1000, size)
        th = await timer
        timer = cocotb.start_soon(busy_time(dut.u_dma.c2h_busy))
        await nic.c2h(0x9000, size)
        tc = await timer
        dma[size] = {"h2c_ns": th, "h2c_GBps": round(size / th, 3), "c2h_ns": tc, "c2h_GBps": round(size / tc, 3)}
    perf["dma"] = dma

    # H2C vs host read latency: 8 tags x 128 B in flight caps throughput at 1 KB per round trip
    lat_sweep = {}
    size = 2048
    for lat in (0, 125, 250, 500, 750, 1000, 1500):
        nic.read_latency_ns = lat
        timer = cocotb.start_soon(busy_time(dut.u_dma.h2c_busy))
        await nic.h2c(0x1000, size)
        th = await timer
        lat_sweep[lat] = {"h2c_ns": round(th, 1), "GBps": round(size / th, 3), "little_bound_GBps": round(1024 / lat, 3)
                          if lat else None}
    nic.read_latency_ns = 0
    perf["h2c_vs_read_latency"] = lat_sweep

    # transmit burst: the host keeps the transmitter fed; the receiver keeps only the first
    # frame (the host does not drain it), the rest are counted as dropped
    n = 16
    payloads = [frame(rng, 1514) for _ in range(n)]
    for i, p in enumerate(payloads):
        nic.mem[0x10000 + i * 2048:0x10000 + i * 2048 + 1516] = p + b"\0\0"
    log0 = len(nic.phy.tx_log)
    txf_full = watch(lambda: int(dut.u_txf.full.value), 4)
    for i in range(n):
        await nic.h2c(0x10000 + i * 2048, 1516)
        await nic.wr("TX_LEN", 1514)
        await nic.wr("TX_GO", 1)
        await nic.wait_clear("STATUS", 4)
    while len(nic.phy.tx_log) < log0 + n:
        await Timer(1000, "ns")
    while not nic.phy.source.idle():            # the last frame is still being looped back
        await Timer(200, "ns")
    await Timer(1500, "ns")
    log = nic.phy.tx_log[log0:]
    span_ns = (log[-1][1] - log[0][0]) / 1000
    bits = sum((b + 12) * 8 for _, _, b in log) - 12 * 8      # preamble+frame+FCS, IFG between frames
    gaps = [(log[i + 1][0] - log[i][1]) / 1000 for i in range(n - 1)]
    perf["tx_burst"] = {"frames": n, "frame_bytes": 1514, "wire_utilisation": round(bits / span_ns / 1.0, 4),
                        "payload_Mbps": round(n * 1514 * 8 / span_ns * 1000, 1),
                        "min_ifg_ns": round(min(gaps), 1), "max_ifg_ns": round(max(gaps), 1)}
    assert min(gaps) >= 96, f"inter-frame gap {min(gaps)} ns < 96 ns"
    assert nic.phy.tx_frames[-n:] == payloads, "burst frames corrupted on the wire"
    c = await nic.counters()
    assert c["RX_GOOD"] == 1 and c["RX_DROP"] == n - 1, c
    nic.cov.hit("RX dropped (buffer busy)")
    nic.cov.hit("throughput run")
    if txf_full["hit"]:
        nic.cov.hit("TX FIFO full")
    await nic.wr("RX_RELEASE", 1)
    dut._log.info("performance: %s", json.dumps(perf))
    save_json("perf.json", perf)
    nic.cov.save()
