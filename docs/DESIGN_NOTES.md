# Design notes

How the mini NIC works, the rules it follows, what bring-up found, and what it
leaves out. Everything here was verified in simulation (Verilator + cocotb, with
the cocotbext-pcie root complex and UltraScale+ PCIe block models and a
behavioural PHY). It has not been run on a board.

## Clocks and crossings

| clock | rate | logic |
|---|---|---|
| `user_clk` | 250 MHz (from the PCIe block) | CQ/CC completer, DMA, registers, TX and RX engines, MDIO |
| `gmii_clk` | 125 MHz | MAC TX and RX |

Every crossing is one of three structures in `rtl/nic_cdc.sv`:

- **Async FIFO** (Gray pointers, two-flop pointer synchronizers, registered read so it maps to block RAM).
  TX: 1 K x 9 bits (`{last, byte}`), user clock to GMII clock. RX: 2 K x 10 bits (`{kind, byte or status}`),
  the other way.
- **Toggle pulse synchronizer** for `frame_sent` and `underrun` events (frames are microseconds apart).
- **Reset synchronizer** (asynchronous assert, synchronous release) for the GMII side.

`tx_en` and `rx_en` are quasi-static levels and use plain two-flop synchronizers.

## PCIe completer (BAR0)

- BAR0 is 4 KB, 32-bit, non-prefetchable. Only single-dword memory requests are supported, which is what a
  driver's `readl`/`writel` produce.
- A write changes a register only if all four byte enables are set. A partial write is accepted on the link
  (posted writes cannot be refused) and ignored.
- Sub-dword reads work: the completion carries the correct byte count and lower address (bits [1:0] from the
  first byte enable), which the root complex model checks.
- A multi-dword read is answered with Unsupported Request (status 1, no data). A multi-dword write is dropped.
  Both increment `BAR_UR` (0x078).

## DMA (requester)

- **Request size.** Reads and writes are at most 128 bytes and never cross a 128-byte boundary, so they also
  never cross 4 KB (PCIe rule) and never exceed a 128-byte max payload or max read request size. The checkers
  `a_read_size`, `a_read_4k`, `a_write_size` and `a_write_4k` enforce this.
- **Tags.** Client tags 0-7, so up to 8 reads (1 KB) in flight. A tag is freed when the completion that
  finishes its request arrives (`Request Completed` in the RC descriptor), not on the first completion. A root
  complex may split a read at every 64-byte read completion boundary. The test environment turns that on, and
  the random loopback test asserts that split completions really occurred (about 200 per run).
- **Placement.** Each completion's data goes to `tag base + (lower address - request address)`, so split or
  reordered completions land in the right place.
- **Errors.** A completion with a non-zero status or error code, or with an unknown tag, is counted (`CPL_ERR`)
  and sets `STATUS[4]` (last H2C failed). If it ends its request it frees the tag, so the transfer still
  finishes instead of hanging. The next H2C clears the flag.
- **Arbitration.** One RQ interface carries both read requests (H2C) and multi-beat writes (C2H). Reads go
  first because their latency is the one to hide. The grant is held for a whole packet, and while a beat waits
  for TREADY nothing on the bus may change (`a_valid_held`, `a_beat_held`).
- **Buffers.** Two 2 KB buffers, each made of 8 dword banks (bank = dword index mod 8). A 256-bit beat holds 8
  consecutive dwords, so it touches each bank once: every bank is a simple one-write-port RAM. The first
  version used one flat array per buffer. It simulated identically but synthesized to about 120 k LUTs of
  multiplexers. Banking brought it to about 4 k (`results/synthesis.json`).

## Ethernet MAC (GMII, 1 Gb/s)

- TX: 7 x 0x55 + SFD, payload, zero padding to 60 bytes, FCS (CRC-32 sent least significant byte first),
  then 12+ idle byte times (`a_ifg` checks at least 12). If the FIFO runs dry mid-frame the frame ends with
  TX_ER and counts as an underrun. The TX engine fills the FIFO at 2x the line rate, so this does not happen
  in normal operation.
- RX: after SFD, the CRC runs over payload + FCS, and a good frame leaves the residue 0xDEBB20E3. Each frame
  is followed in the FIFO by a status word: FCS ok, RX_ER seen, runt (< 64 bytes), oversize (> 1518 bytes),
  truncated (FIFO overflow).
- The RX engine claims the host buffer at a frame's first byte, but only if the host has released the
  previous frame. A good frame that arrives while the buffer is still owned is dropped and counted
  (`RX_DROP`). Bad frames are counted by class and never reach the host.

## MDIO (Clause 22)

32-bit preamble, ST, OP, PHY address, register, turnaround, 16 data bits. The master drives on the falling
edge of MDC and samples read data at the rising edge. It releases the line for the turnaround and data of a
read. The PHY model checks that the line is released: if both ends drive it, the model fails the test.
`MDIO_DIV` sets the MDC half-period in `user_clk` cycles. The default is 50 (2.5 MHz, the 802.3 maximum);
the tests use 4 to save simulation time.

## Soft reset

`CTRL[2]` requests a reset of the DMA, TX/RX engines and MAC. Registers and counters are kept. The request is
applied only between RQ packets. The DMA stops starting new packets (`quiesce`), finishes the one in progress,
and only then is reset asserted. Resetting halfway through a multi-beat write would leave the PCIe core with
a cut TLP. `a_reset_between_packets` checks this, with the core stalling RQ at random.

Driver rule: read requests in flight at the reset still get completions. Those land on freed tags and are
counted as `CPL_ERR`. The driver waits a few microseconds before starting a new H2C. On hardware this is the
same reason a driver waits for outstanding requests (or a completion timeout) after a function-level reset.

## What bring-up found

| # | found by | problem | fix |
|---|---|---|---|
| 1 | first MDIO test (PHY ID read back as the previous register's value) | the MDIO master latches its command in the cycle `start` is high, but the top level fed it registers that update one cycle later, so every transaction used the previous command | connect the write data straight to the master |
| 2 | `a_beat_held`, once RQ back-pressure was turned on | a read request waiting for TREADY took its tag from "lowest free tag", which moves when a completion frees a lower tag, so the beat changed under TVALID | freeze the tag while the beat waits (`req_tag`/`tag_q`) |
| 3 | design review of the soft-reset test, then `a_reset_between_packets` | soft reset could cut a multi-beat write in half | quiesce the DMA and reset only between packets |
| 4 | Yosys synthesis | flat 2 KB buffers written one beat at a time mapped to ~120 k LUTs of multiplexers | 8 dword banks per buffer; registered-read FIFOs that map to block RAM |

Bugs 2 and 3 are seeded back as mutants (`pending-tag-unfrozen`, `soft-reset-ungated` in `bugs/mutations.json`), so the suite keeps proving it catches them. Bug 1's read path is covered by the two MDIO mutants, and bug 4 is structural: `make synth` reports the resources.

## H2C throughput and latency

With 8 tags x 128 bytes in flight, H2C can move at most 1 KB per round trip. In simulation the PCIe model
answers reads almost at once, so the testbench adds a pipelined host read latency (`Nic.read_latency_ns`) and
sweeps it. The measured times fit `T = (2048 / 1024) x (L + c)` with a fixed cost c of about 150 ns
(issuing the requests and streaming the split completions back over the 256-bit bus):

- L = 0: 4.8 GB/s (interface-limited)
- L = 500 ns: 1.6 GB/s
- L = 1000 ns: 0.9 GB/s

Above about 65 ns of read latency the 8 tags, not the interface, set the throughput
(`results/figures/h2c_vs_latency.png`).

For a host with about 1 microsecond read latency, keeping a Gen3 x8 link (about 7.9 GB/s) busy needs about
7.9 GB/s x 1 microsecond / 128 B, which is roughly 60 requests in flight. That means extended tags (up to 256)
and a larger reorder buffer. 1 Gb/s Ethernet needs about 125 MB/s, so 8 tags is far more than enough here.
The tag limit only matters if the DMA engine is reused for something faster.

## Scope and limits

- **Simulation only.** The PCIe block, link and host are cocotbext-pcie models; the PHY is a behavioural model
  in `tb/phy_model.py`. `host/` holds the scripts a board bring-up would use (lspci/setpci checks, BAR0 access
  through sysfs, MDIO PHY init); they have not been run on hardware.
- The host polls registers. There are no interrupts (MSI/MSI-X) and no descriptor rings.
- One RX buffer: the host must copy each frame out before the next can be accepted. At line rate with no host
  in the loop, frames after the first are dropped and counted, as the burst test shows.
- GMII at 1 Gb/s only. No RGMII (DDR) or SGMII, no 10/100 modes, no pause frames, VLAN or checksum offload.
- MDIO Clause 22 only (no Clause 45).
- Timing closure is not checked. The Yosys numbers are an out-of-context resource estimate, not a Vivado
  implementation.
