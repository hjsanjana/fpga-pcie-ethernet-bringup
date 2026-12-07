# FPGA PCIe + Ethernet bring-up: a mini NIC, verified in simulation

[![ci](https://github.com/hjsanjana/fpga-pcie-ethernet-bringup/actions/workflows/ci.yml/badge.svg)](https://github.com/hjsanjana/fpga-pcie-ethernet-bringup/actions/workflows/ci.yml)
![rtl](https://img.shields.io/badge/RTL-SystemVerilog-blue)
![sim](https://img.shields.io/badge/sim-Verilator%20%2B%20cocotb-6a4ce2)
![target](https://img.shields.io/badge/target-UltraScale%2B%20PCIe%20Gen3%20x8-informational)

A small network card for an FPGA: the application logic behind a Xilinx
UltraScale+ PCIe hard block (Gen3 x8, 256-bit AXI-Stream at 250 MHz) with
BAR0 registers, a bus-master DMA, a 1 Gb/s Ethernet MAC on GMII and MDIO PHY
management. The tests bring it up the way a board is brought up: enumerate,
check config space and BAR access, wake the PHY over MDIO, then push frames
from host memory through the MAC, a PHY loopback and back into host memory.
After that they break things on purpose: bad FCS, PHY errors, link drops,
completion errors, back-pressure and resets halfway through a transfer.

> **Simulation only.** The PCIe link, root complex and hard block are the
> [cocotbext-pcie](https://github.com/alexforencich/cocotbext-pcie) models
> and the PHY is a behavioural model, so every number here comes from
> simulation. `host/` holds the Linux scripts a real bring-up would use
> (lspci/setpci checks, BAR0 access through sysfs, MDIO PHY init). They have
> **not** been run on hardware.

```
 host (root complex model)                       nic_top (this repo)                          PHY model
 ┌────────────────────────┐  CQ/CC  ┌──────────────────────────────────────────────┐
 │ config space, BAR0     │◄───────►│ completer ─► registers, MDIO master, counters │── MDC/MDIO ──► regs, autoneg, link
 │ host memory (1 MB)     │  RQ/RC  │ DMA: H2C reads (8 tags), C2H writes           │
 │ read latency knob      │◄───────►│   │ 2 KB H2C buffer        ▲ 2 KB C2H buffer  │
 └────────────────────────┘         │   ▼                        │                  │
            250 MHz user_clk        │ TX engine ─► async FIFO ─► MAC TX ─────────────│── GMII ──► loopback with faults
            125 MHz gmii_clk        │ RX engine ◄─ async FIFO ◄─ MAC RX ◄────────────│◄─ GMII ──┘  (FCS flips, RX_ER, drops,
                                    └──────────────────────────────────────────────┘              link down)
```

## Results

| | |
|---|---|
| **Regression** | **33/33 pass**: 11 bring-up tests x 3 seeds, SVA on, over 400 frames compared byte for byte per regression |
| **Coverage** | **26/26 bins**: enumeration, config space walk, sub-dword and unsupported BAR accesses, MDIO read/write/reset, link up and flap, H2C across 128 B and 4 KB, split read completions, runt/oversize/FCS/RX_ER, buffer-busy drop, completion error, soft reset during a frame and during a C2H write, concurrent H2C + C2H, PCIe back-pressure, TX FIFO full |
| **Fault soak** | PHY corrupting 15 %, erroring 10 % and losing 5 % of frames: every frame either delivered intact or counted by exactly the right counter (3/3 seeds) |
| **Throughput** | back-to-back 1514-byte frames at **99.87 % of 1 Gb/s** (104 ns inter-frame gap); DMA up to 4.8 GB/s (reads) and 6.4 GB/s (writes) on the 8 GB/s interface |
| **Synthesis** | Yosys, UltraScale+, out of context: **4.2 k LUTs, 1.3 k flip-flops**, 1.5 BRAM36, buffers in LUTRAM |
| **Seeded bugs** | **25/25 caught** |
| **Bugs found during bring-up** | 4 (see below); the two DMA bugs are seeded back as mutants |

Full tables: [`results/summary.md`](results/summary.md). How it works and why:
[`docs/DESIGN_NOTES.md`](docs/DESIGN_NOTES.md).

## What bring-up found

| # | symptom | cause | fix |
|---|---|---|---|
| 1 | the PHY ID read back as the *previous* register's value | the MDIO master latches its command in the cycle `start` is high; the top level fed it registers that update a cycle later | wire the write data straight to the master |
| 2 | `a_beat_held` fired once RQ back-pressure was on | a stalled read request took "lowest free tag", which moves when a completion frees a lower tag, so the beat changed under TVALID | freeze the tag while the beat waits |
| 3 | a soft reset could land in the middle of a multi-beat write | resetting the DMA cuts the TLP the PCIe core is receiving | quiesce the DMA, reset only between packets (`a_reset_between_packets`) |
| 4 | first synthesis: ~120 k LUTs | flat 2 KB buffers written a 256-bit beat at a time became huge multiplexers | 8 dword banks per buffer (a beat touches each bank once); FIFOs with registered reads that map to block RAM |

Bug 2 passed every functional test until random back-pressure was put on
the PCIe streams (data was still correct, but the core could have latched a
different tag than the one recorded). Bug 4 was invisible to simulation
entirely.

## The bring-up tests (`tb/test_nic.py`)

| test | what it does |
|---|---|
| `test_enumeration_and_config_space` | enumerate, check IDs, command register, BAR0 size and address, walk the capability list |
| `test_bar0_registers` | ID, scratch patterns, byte and word reads (byte count / lower address in the completion), partial writes ignored, 2-dword read gets UR, 2-dword write dropped, both counted |
| `test_mdio_phy_bringup` | PHY ID, software reset, register write/readback, autonegotiation, link, an absent PHY address reads 0xFFFF, PHY reset pin |
| `test_loopback_random` | 40+ frames of corner and random sizes (14-1514 B) from random host offsets, including one that straddles a 4 KB page, through the whole path and back, byte for byte |
| `test_fault_soak` | random traffic while the PHY flips FCS bits, raises RX_ER and drops frames; each outcome must match exactly one counter |
| `test_rx_error_classes` | injected bad FCS, RX_ER, runt, oversize, the 64/1518-byte legal boundaries, a frame arriving while the host still owns the buffer |
| `test_link_flap` | cable pulled mid-traffic: frames lost on the wire, BMSR latches the drop, link recovers, traffic resumes |
| `test_soft_reset_recovery` | soft reset while a frame is on the wire, with reads in flight, and during a 2 KB C2H write under back-pressure |
| `test_dma_completion_error` | H2C from an address no memory answers: UR completions are counted, the DMA finishes and flags it, the next transfer clears it |
| `test_full_duplex_dma_backpressure` | the driver overlaps C2H of the received frame with H2C of the next, with random stalls on all four PCIe streams |
| `test_throughput` | MMIO latency, DMA throughput by size, H2C vs host read latency, and a 16-frame transmit burst measured on the wire |

Checkers bound into the design (`sva/nic_sva.sv`): AXI-Stream hold rules on
RQ and CC, soft reset only between RQ packets, read and write requests never
over 128 B or across 4 KB, no tag reused while in flight, completion payload
matches its status, at least 12 idle byte times between frames, TX_ER only
inside a frame. The PHY model adds an MDIO bus-contention check, and the
cocotbext-pcie model checks every TLP it receives.

## Performance (simulation)

With only 8 read tags (1 KB in flight), H2C throughput follows Little's law
once the host's read latency passes about 65 ns. The testbench adds a
pipelined read latency to the host model and sweeps it:

![H2C vs latency](results/figures/h2c_vs_latency.png)

At 1 Gb/s Ethernet (125 MB/s) 8 tags are plenty even at 1.5 us. Reusing
this DMA for something that needs the full Gen3 x8 link at about 1 us
latency would take around 60 tags (extended tags).

![DMA by size](results/figures/dma_sizes.png)

## Seeded bugs

`scripts/mutation_test.py` applies each bug in `bugs/mutations.json` to a copy
of the RTL, rebuilds it and runs the whole suite (seed 1, 20 frames per test).
An SVA failure stops the simulator, so for those rows the number of failed
tests is a lower bound.

| bug | file | caught by | tests failed |
|---|---|---|---|
| MDIO read data shifted in LSB first (MDIO is MSB first) | `nic_mdio.sv` | PHY ID check (bit-reversed ID) | 2 of 11 |
| MDIO master never releases the line for the PHY's read data | `nic_mdio.sv` | PHY model: MDIO bus contention | 9 of 11 |
| short frames sent without padding to 60 bytes | `nic_eth_mac.sv` | loopback: short frames lost as runts | 1 of 11 |
| FCS sent most significant byte first | `nic_eth_mac.sv` | loopback: every frame dropped with an FCS error | 8 of 11 |
| inter-frame gap of 8 byte times instead of 12 | `nic_eth_mac.sv` | SVA `a_ifg` | 1 of 11 |
| runt threshold ignores the 4 FCS bytes (60 instead of 64) | `nic_eth_mac.sv` | error-class test: a runt reached the host | 1 of 11 |
| a legal 1518-byte frame (1514 + FCS) flagged oversize | `nic_eth_mac.sv` | loopback: legal 1514-byte frame dropped | 4 of 11 |
| RX_ER during the frame body not recorded | `nic_eth_mac.sv` | fault soak: frame with RX_ER accepted | 2 of 11 |
| async FIFO full flag uses the binary-pointer compare on Gray pointers | `nic_cdc.sv` | loopback: frame lost when the TX FIFO filled | 7 of 11 |
| event crossing outputs the synchronized level instead of its edge | `nic_cdc.sv` | counter check (TX_FRAMES counts cycles, not frames) | 2 of 11 |
| BAR0 writes with partial byte enables modify registers | `nic_top.sv` | BAR0 check: byte write changed SCRATCH | 1 of 11 |
| multi-dword writes to BAR0 dropped silently, not counted | `nic_pcie_cq.sv` | BAR0 check: `BAR_UR` count | 1 of 11 |
| completion lower address ignores the first byte enable | `nic_pcie_cq.sv` | BAR0 check: byte read returned the wrong byte | 1 of 11 |
| completion byte count always 4 | `nic_pcie_cq.sv` | BAR0 check: byte read never completes (root complex waits for more data) | 1 of 11 |
| read requests of 128 B from unaligned addresses (can cross 4 KB) | `nic_pcie_dma.sv` | SVA `a_read_4k` | 1 of 11 |
| posted writes of 128 B from unaligned addresses (can cross 4 KB) | `nic_pcie_dma.sv` | SVA `a_write_4k` | 7 of 11 |
| tag freed after the first of several split completions | `nic_pcie_dma.sv` | RTL assertion: H2C finished with bytes missing | 7 of 11 |
| split completions placed at the start of the request's buffer slot | `nic_pcie_dma.sv` | loopback byte compare | 8 of 11 |
| an error completion does not free its tag | `nic_pcie_dma.sv` | completion-error test: H2C never finishes | 1 of 11 |
| H2C reports done when the last request is sent, before its data returns | `nic_pcie_dma.sv` | SVA `a_h2c_complete` | 9 of 11 |
| RQ arbiter can switch to a read request in the middle of a multi-beat write | `nic_pcie_dma.sv` | PCIe model: malformed TLP (write cut by a read request) | 2 of 11 |
| tag of a stalled read request changes when a completion frees a lower tag (bug found in bring-up) | `nic_pcie_dma.sv` | SVA `a_beat_held` | 2 of 11 |
| soft reset applied in the middle of an RQ packet | `nic_top.sv` | SVA `a_reset_between_packets` | 3 of 11 |
| frames with FCS/RX_ER/size errors handed to the host | `nic_top.sv` | fault soak: bad frame accepted | 3 of 11 |
| a new frame is written into the buffer the host still owns | `nic_top.sv` | error-class test: held frame overwritten | 1 of 11 |

## Running it

```bash
pip install -r requirements.txt          # cocotb 2, cocotbext-pcie/-eth/-axi
make lint                                # Verilator -Wall, RTL + SVA
make test                                # register-map check + the full suite
make regress SEEDS=3                     # -> results/regression.json, coverage, perf, soak
make synth                               # Yosys UltraScale+ estimate -> results/synthesis.json
make mutants                             # seeded-bug campaign -> results/mutations.json
make report                              # -> results/summary.md + figures
python3 scripts/sim.py run --tests test_link_flap --seed 7
```

Needs Verilator 5.036 or newer and Python 3.10 or newer. Yosys is only needed for `make synth`.

## On a real board (`host/`, not run on hardware)

`host/bringup.sh` finds the card (10ee:9038), compares the trained link
against the device's maximum, checks BAR0 and AER status, enables memory and
bus mastering, then runs `host/nic_mmio.py`. That tool maps BAR0 through sysfs
and repeats the simulation's first steps: ID, scratch patterns, status, MDIO
PHY reset/autonegotiation/link, and counters. The data path needs a kernel
driver for DMA-able memory, which is out of scope here.
`tests/test_regmap.py` keeps the RTL, the testbench and the host tool on the
same register map.

## Scope

Simulation only (see above). Polling, no interrupts or descriptor rings. One
receive buffer, so the host must copy each frame out before the next is
accepted. GMII at 1 Gb/s only. MDIO Clause 22 only. Timing closure not
checked. Full list in the design notes.

## License

MIT
