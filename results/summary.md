# Results

All numbers below come from simulation (Verilator + cocotb) with a PCIe root complex and UltraScale+ PCIe block model (cocotbext-pcie) and a behavioural PHY. Nothing here was measured on a board.

## Regression: 33/33 passed (11 tests x 3 seeds)

| test | seed1 | seed2 | seed3 |
|---|---|---|---|
| test_bar0_registers | pass | pass | pass |
| test_dma_completion_error | pass | pass | pass |
| test_enumeration_and_config_space | pass | pass | pass |
| test_fault_soak | pass | pass | pass |
| test_full_duplex_dma_backpressure | pass | pass | pass |
| test_link_flap | pass | pass | pass |
| test_loopback_random | pass | pass | pass |
| test_mdio_phy_bringup | pass | pass | pass |
| test_rx_error_classes | pass | pass | pass |
| test_soft_reset_recovery | pass | pass | pass |
| test_throughput | pass | pass | pass |

## Functional coverage: 26/26 bins

| bin | hits |
|---|---|
| enumeration | 33 |
| config space walk | 3 |
| BAR0 scratch | 3 |
| unsupported BAR request | 3 |
| MDIO read | 252 |
| MDIO write | 69 |
| PHY reset | 30 |
| link up | 30 |
| link flap recovered | 3 |
| H2C split across 128 B | 359 |
| H2C crossing 4 KB | 39 |
| frame < 60 B (padded) | 13 |
| frame 1514 B | 30 |
| FCS error counted | 6 |
| RX_ER counted | 6 |
| runt counted | 3 |
| oversize counted | 3 |
| RX dropped (buffer busy) | 6 |
| DMA completion error | 3 |
| soft reset mid-frame | 3 |
| soft reset mid-C2H | 3 |
| H2C and C2H concurrent | 3 |
| PCIe back-pressure | 18 |
| TX FIFO full | 3 |
| split read completions | 3 |
| throughput run | 3 |

## Performance (simulation)

- MMIO read round trip: 40.0 ns (the PCIe model adds no link latency)
- Back-to-back 1514-byte transmit burst: wire utilisation 99.87 %, 984.3 Mb/s of frame data, inter-frame gap 104.0-104.0 ns (96 ns minimum)
- H2C ceiling 4.785 GB/s at zero latency; with latency L the 8-tag window gives 1024 B / (L + 149.2 ns), so above ~65 ns the tags are the limit
- C2H tops out at 6.4 GB/s: a 128-byte write is 4 data beats plus a header beat, 80 % of the 8 GB/s interface (a 256-byte max payload would give 89 %)

![H2C vs latency](figures/h2c_vs_latency.png)

![DMA by size](figures/dma_sizes.png)

| host read latency (ns) | H2C 2 KB (ns) | GB/s |
|---|---|---|
| 0 | 428 | 4.785 |
| 125 | 552 | 3.71 |
| 250 | 796 | 2.573 |
| 500 | 1300 | 1.575 |
| 750 | 1796 | 1.14 |
| 1000 | 2300 | 0.89 |
| 1500 | 3300 | 0.621 |

## Fault soak (PHY corrupts 15 %, RX_ER 10 %, drops 5 % of frames)

| seed | sent | delivered intact | FCS errors | RX_ER | lost on wire | DUT counters agree |
|---|---|---|---|---|---|---|
| 1 | 40 | 27 | 7 | 4 | 2 | yes |
| 2 | 40 | 31 | 4 | 3 | 2 | yes |
| 3 | 40 | 24 | 10 | 3 | 3 | yes |

## Synthesis estimate (Yosys, UltraScale+, out of context)

4156 LUTs, 1323 flip-flops, 106 LUTRAM cells (DMA buffers), 1.5 BRAM36 (async FIFOs). Tool: Yosys 0.33 (git sha1 2584903a060). The PCIe hard block, transceivers and PHY are not included; Vivado numbers will differ.

## Seeded bugs: 25/25 caught

| bug | caught by | tests failed |
|---|---|---|
| MDIO read data shifted in LSB first (MDIO is MSB first) | PHY ID check (bit-reversed ID) | 2 |
| MDIO master never releases the line for the PHY's read data | PHY model: MDIO bus contention | 9 |
| short frames sent without padding to 60 bytes | loopback: short frames lost as runts | 1 |
| FCS sent most significant byte first | loopback: every frame dropped with an FCS error | 8 |
| inter-frame gap of 8 byte times instead of 12 | SVA `a_ifg` | 1 |
| runt threshold ignores the 4 FCS bytes (60 instead of 64) | error-class test: a runt reached the host | 1 |
| a legal 1518-byte frame (1514 + FCS) flagged oversize | loopback: legal 1514-byte frame dropped | 4 |
| RX_ER during the frame body not recorded | fault soak: frame with RX_ER accepted | 2 |
| async FIFO full flag uses the binary-pointer compare on Gray pointers | loopback: frame lost when the TX FIFO filled | 7 |
| event crossing outputs the synchronized level instead of its edge | counter check (TX_FRAMES counts cycles, not frames) | 2 |
| BAR0 writes with partial byte enables modify registers | BAR0 check: byte write changed SCRATCH | 1 |
| multi-dword writes to BAR0 dropped silently, not counted | BAR0 check: `BAR_UR` count | 1 |
| completion lower address ignores the first byte enable | BAR0 check: byte read returned the wrong byte | 1 |
| completion byte count always 4 | BAR0 check: byte read never completes (root complex waits for more data) | 1 |
| read requests of 128 B from unaligned addresses (can cross 4 KB) | SVA `a_read_4k` | 1 |
| posted writes of 128 B from unaligned addresses (can cross 4 KB) | SVA `a_write_4k` | 7 |
| tag freed after the first of several split completions | RTL assertion: H2C finished with bytes missing | 7 |
| split completions placed at the start of the request's buffer slot | loopback byte compare | 8 |
| an error completion does not free its tag | completion-error test: H2C never finishes | 1 |
| H2C reports done when the last request is sent, before its data returns | SVA `a_h2c_complete` | 9 |
| RQ arbiter can switch to a read request in the middle of a multi-beat write | PCIe model: malformed TLP (write cut by a read request) | 2 |
| tag of a stalled read request changes when a completion frees a lower tag (bug found in bring-up) | SVA `a_beat_held` | 2 |
| soft reset applied in the middle of an RQ packet | SVA `a_reset_between_packets` | 3 |
| frames with FCS/RX_ER/size errors handed to the host | fault soak: bad frame accepted | 3 |
| a new frame is written into the buffer the host still owns | error-class test: held frame overwritten | 1 |
