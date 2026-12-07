// FPGA "mini NIC": PCIe endpoint application (Xilinx UltraScale+ PCIe block,
// Gen3, 256-bit AXI-Stream at 250 MHz) + bus-master DMA + 1G Ethernet MAC on
// GMII + MDIO PHY management.
//
//            BAR0 (CQ/CC)                         RQ/RC (bus master)
//   host ──► registers, MDIO, counters      host memory ◄──► DMA ◄──► H2C / C2H buffers (2 KB)
//                                                                 │            ▲
//                                                    TX engine ───┘            └─── RX engine
//                                                       │ async FIFO (250 -> 125 MHz)    ▲ async FIFO
//                                                       ▼                                 │
//                                                   MAC TX ──GMII──► PHY ──GMII──► MAC RX
//
// Bring-up flow the tests follow: enumerate, size and assign BAR0, enable
// bus mastering; read ID and scratch; reset the PHY over MDIO, read its ID,
// enable autonegotiation, wait for link; then DMA a frame from host memory,
// transmit it, receive it (PHY loopback), DMA it back and compare.
//
// BAR0 register map (32-bit):
//   0x000 ID (0x4E494301)   0x004 SCRATCH   0x008 CTRL [0] tx_en [1] rx_en [2] soft reset [3] PHY reset
//   0x00C STATUS [0] h2c busy [1] c2h busy [2] tx busy [3] rx frame waiting [4] last H2C hit a completion error
//   0x010/0x014 H2C address lo/hi  0x018 H2C length  0x01C H2C start
//   0x020/0x024 C2H address lo/hi  0x028 C2H length  0x02C C2H start
//   0x030 TX length  0x034 TX start   0x038 RX length (of the waiting frame)  0x03C RX release
//   0x040 MDIO command [31] start [26] read [25:21] PHY [20:16] register [15:0] data
//   0x044 MDIO status [16] busy [15:0] read data   0x048 MDC half period (clk cycles)
//   0x050 TX frames  0x054 TX underruns  0x058 RX good  0x05C RX FCS errors  0x060 RX runts
//   0x064 RX oversize  0x068 RX GMII errors  0x06C RX dropped (buffer busy)  0x070 RX truncated
//   0x074 DMA completion errors  0x078 unsupported BAR requests  0x07C write: clear counters
module nic_top (
    input  logic         user_clk,
    input  logic         user_reset,
    input  logic         user_lnk_up,
    // PCIe CQ / CC
    input  logic [255:0] m_axis_cq_tdata,
    input  logic [7:0]   m_axis_cq_tkeep,
    input  logic         m_axis_cq_tlast,
    input  logic [87:0]  m_axis_cq_tuser,
    input  logic         m_axis_cq_tvalid,
    output logic         m_axis_cq_tready,
    output logic [255:0] s_axis_cc_tdata,
    output logic [7:0]   s_axis_cc_tkeep,
    output logic         s_axis_cc_tlast,
    output logic [32:0]  s_axis_cc_tuser,
    output logic         s_axis_cc_tvalid,
    input  logic         s_axis_cc_tready,
    // PCIe RQ / RC
    output logic [255:0] s_axis_rq_tdata,
    output logic [7:0]   s_axis_rq_tkeep,
    output logic         s_axis_rq_tlast,
    output logic [61:0]  s_axis_rq_tuser,
    output logic         s_axis_rq_tvalid,
    input  logic         s_axis_rq_tready,
    input  logic [255:0] m_axis_rc_tdata,
    input  logic [7:0]   m_axis_rc_tkeep,
    input  logic         m_axis_rc_tlast,
    input  logic [74:0]  m_axis_rc_tuser,
    input  logic         m_axis_rc_tvalid,
    output logic         m_axis_rc_tready,
    // GMII
    input  logic         gmii_clk,
    output logic [7:0]   gmii_txd,
    output logic         gmii_tx_en,
    output logic         gmii_tx_er,
    input  logic [7:0]   gmii_rxd,
    input  logic         gmii_rx_dv,
    input  logic         gmii_rx_er,
    // PHY management
    output logic         phy_reset_n,
    output logic         mdc,
    output logic         mdio_o,
    output logic         mdio_t,
    input  logic         mdio_i
);
    // ======================= resets =======================
    // A soft reset is requested through CTRL[2] and applied only between RQ packets: resetting
    // the DMA in the middle of a multi-beat write would leave the PCIe core with a cut TLP.
    logic soft_req, soft_rst, rst, g_rst, rq_hold;
    assign rst = user_reset || !user_lnk_up || soft_rst;
    nic_reset_sync u_grst (.clk(gmii_clk), .arst(rst), .rst(g_rst));

    // ======================= BAR0 =======================
    logic        reg_wr, reg_rd, bar_unsupported;
    logic [11:0] reg_addr;
    logic [31:0] reg_wdata, reg_rdata;
    logic [3:0]  reg_be;
    nic_pcie_cq u_cq (
        .clk(user_clk), .rst(user_reset),
        .m_axis_cq_tdata, .m_axis_cq_tkeep, .m_axis_cq_tlast, .m_axis_cq_tuser, .m_axis_cq_tvalid, .m_axis_cq_tready,
        .s_axis_cc_tdata, .s_axis_cc_tkeep, .s_axis_cc_tlast, .s_axis_cc_tuser, .s_axis_cc_tvalid, .s_axis_cc_tready,
        .reg_wr, .reg_rd, .reg_addr, .reg_wdata, .reg_be, .reg_rdata, .unsupported(bar_unsupported)
    );

    // ======================= DMA =======================
    logic        h2c_start, c2h_start, h2c_busy, c2h_busy, h2c_done, c2h_done, cpl_error, h2c_failed;
    logic [63:0] h2c_addr, c2h_addr;
    logic [11:0] h2c_len, c2h_len;
    logic [10:0] tx_rd_byte, rx_wr_byte;
    logic [7:0]  tx_rd_data, rx_wr_data;
    logic        rx_wr;
    nic_pcie_dma u_dma (
        .clk(user_clk), .rst, .quiesce(soft_req || soft_rst), .rq_hold,
        .s_axis_rq_tdata, .s_axis_rq_tkeep, .s_axis_rq_tlast, .s_axis_rq_tuser, .s_axis_rq_tvalid, .s_axis_rq_tready,
        .m_axis_rc_tdata, .m_axis_rc_tkeep, .m_axis_rc_tlast, .m_axis_rc_tuser, .m_axis_rc_tvalid, .m_axis_rc_tready,
        .h2c_start, .h2c_addr, .h2c_len, .h2c_busy, .h2c_done,
        .c2h_start, .c2h_addr, .c2h_len, .c2h_busy, .c2h_done, .cpl_error, .h2c_failed,
        .h2c_rd_byte(tx_rd_byte), .h2c_rd_data(tx_rd_data),
        .c2h_wr(rx_wr), .c2h_wr_byte(rx_wr_byte), .c2h_wr_data(rx_wr_data)
    );

    // ======================= TX path =======================
    logic        tx_en, rx_en;
    logic [10:0] tx_len, tx_pos;
    logic        tx_busy, tx_start;
    logic        txf_wr, txf_full, txf_rd, txf_empty;
    logic [8:0]  txf_rdata;
    assign tx_rd_byte = tx_pos;
    assign txf_wr     = tx_busy && !txf_full;
    nic_async_fifo #(.W(9), .AW(10)) u_txf (
        .wclk(user_clk), .wrst(rst), .wr_en(txf_wr), .wdata({tx_pos == tx_len - 11'd1, tx_rd_data}), .full(txf_full),
        .rclk(gmii_clk), .rrst(g_rst), .rd_en(txf_rd), .rdata(txf_rdata), .empty(txf_empty)
    );
    logic g_tx_en, g_rx_en, g_sent, g_underrun, sent_p, underrun_p;
    logic [1:0] en_s1, en_s2;
    always_ff @(posedge gmii_clk) {en_s2, en_s1} <= {en_s1, {rx_en, tx_en}};
    assign {g_rx_en, g_tx_en} = en_s2;
    nic_eth_tx u_mac_tx (
        .clk(gmii_clk), .rst(g_rst), .en(g_tx_en), .fifo_data(txf_rdata), .fifo_empty(txf_empty), .fifo_rd(txf_rd),
        .gmii_txd, .gmii_tx_en, .gmii_tx_er, .frame_sent(g_sent), .underrun(g_underrun)
    );
    nic_pulse_sync u_ps_sent (.src_clk(gmii_clk), .src_rst(g_rst), .pulse_in(g_sent),
                              .dst_clk(user_clk), .dst_rst(rst), .pulse_out(sent_p));
    nic_pulse_sync u_ps_ur (.src_clk(gmii_clk), .src_rst(g_rst), .pulse_in(g_underrun),
                            .dst_clk(user_clk), .dst_rst(rst), .pulse_out(underrun_p));

    // ======================= RX path =======================
    logic       rxf_wr, rxf_full, rxf_rd, rxf_empty;
    logic [9:0] rxf_wdata, rxf_rdata;
    nic_eth_rx u_mac_rx (
        .clk(gmii_clk), .rst(g_rst), .en(g_rx_en), .gmii_rxd, .gmii_rx_dv, .gmii_rx_er,
        .fifo_wr(rxf_wr), .fifo_data(rxf_wdata), .fifo_full(rxf_full)
    );
    nic_async_fifo #(.W(10), .AW(11)) u_rxf (
        .wclk(gmii_clk), .wrst(g_rst), .wr_en(rxf_wr), .wdata(rxf_wdata), .full(rxf_full),
        .rclk(user_clk), .rrst(rst), .rd_en(rxf_rd), .rdata(rxf_rdata), .empty(rxf_empty)
    );
    // RX engine: always drains the FIFO; keeps a frame only if the buffer is free and it is good
    logic        rx_valid, rx_accept, rx_in_frame, rx_accept_now;
    logic [11:0] rx_len, rx_cnt, rx_idx;
    logic        st_fcs_ok, st_er, st_runt, st_big, st_trunc, rx_good_frame;
    // at the first byte of a frame the buffer is claimed if it is free
    assign rx_accept_now = rx_in_frame ? rx_accept : !rx_valid;
    assign rx_idx     = rx_in_frame ? rx_cnt : 12'd0;
    assign rxf_rd     = !rxf_empty;
    assign rx_wr      = rxf_rd && !rxf_rdata[9] && rx_accept_now && rx_idx < 12'd2048;
    assign rx_wr_byte = rx_idx[10:0];
    assign rx_wr_data = rxf_rdata[7:0];
    assign {st_trunc, st_big, st_runt, st_er, st_fcs_ok} = rxf_rdata[4:0];
    assign rx_good_frame = st_fcs_ok && !st_er && !st_runt && !st_big && !st_trunc;

    // ======================= registers, MDIO, counters =======================
    logic [31:0] scratch;
    logic [7:0]  mdio_div;
    logic [15:0] mdio_rdata;
    logic        mdio_busy, mdio_start, phy_rst;
    logic [31:0] c_tx, c_ur, c_good, c_crc, c_runt, c_big, c_er, c_drop, c_trunc, c_cpl, c_bar;
    logic        clear;

    nic_mdio u_mdio (
        // the master latches the command in the cycle `start` is high, so it takes the
        // write data directly (a register here would hand it the previous command)
        .clk(user_clk), .rst(user_reset), .half_period(mdio_div), .start(mdio_start), .read(reg_wdata[26]),
        .phy(reg_wdata[25:21]), .regad(reg_wdata[20:16]), .wdata(reg_wdata[15:0]), .busy(mdio_busy), .rdata(mdio_rdata),
        .mdc, .mdio_o, .mdio_t, .mdio_i
    );
    assign phy_reset_n = !phy_rst;

    wire wr = reg_wr && reg_be == 4'hF;
    assign h2c_start  = wr && reg_addr == 12'h01C;
    assign c2h_start  = wr && reg_addr == 12'h02C;
    assign mdio_start = wr && reg_addr == 12'h040 && reg_wdata[31] && !mdio_busy;
    assign tx_start   = wr && reg_addr == 12'h034 && !tx_busy && tx_len != 0;
    assign clear      = wr && reg_addr == 12'h07C;

    always_comb begin
        case (reg_addr)
            12'h000: reg_rdata = 32'h4E49_4301;
            12'h004: reg_rdata = scratch;
            12'h008: reg_rdata = {28'd0, phy_rst, soft_req, rx_en, tx_en};
            12'h00C: reg_rdata = {27'd0, h2c_failed, rx_valid, tx_busy, c2h_busy, h2c_busy};
            12'h010: reg_rdata = h2c_addr[31:0];
            12'h014: reg_rdata = h2c_addr[63:32];
            12'h018: reg_rdata = {20'd0, h2c_len};
            12'h020: reg_rdata = c2h_addr[31:0];
            12'h024: reg_rdata = c2h_addr[63:32];
            12'h028: reg_rdata = {20'd0, c2h_len};
            12'h030: reg_rdata = {21'd0, tx_len};
            12'h038: reg_rdata = {20'd0, rx_len};
            12'h044: reg_rdata = {15'd0, mdio_busy, mdio_rdata};
            12'h048: reg_rdata = {24'd0, mdio_div};
            12'h050: reg_rdata = c_tx;
            12'h054: reg_rdata = c_ur;
            12'h058: reg_rdata = c_good;
            12'h05C: reg_rdata = c_crc;
            12'h060: reg_rdata = c_runt;
            12'h064: reg_rdata = c_big;
            12'h068: reg_rdata = c_er;
            12'h06C: reg_rdata = c_drop;
            12'h070: reg_rdata = c_trunc;
            12'h074: reg_rdata = c_cpl;
            12'h078: reg_rdata = c_bar;
            default: reg_rdata = 32'd0;
        endcase
    end

    always_ff @(posedge user_clk) begin
        if (user_reset) begin
            scratch <= '0; tx_en <= 1'b0; rx_en <= 1'b0; soft_req <= 1'b0; soft_rst <= 1'b0; phy_rst <= 1'b0;
            h2c_addr <= '0; h2c_len <= '0; c2h_addr <= '0; c2h_len <= '0; tx_len <= '0;
            mdio_div <= 8'd50;
            {c_tx, c_ur, c_good, c_crc, c_runt, c_big, c_er, c_drop, c_trunc, c_cpl, c_bar} <= '0;
        end else begin
            soft_rst <= soft_req && !rq_hold;
            if (soft_req && !rq_hold) soft_req <= 1'b0;
            if (wr) case (reg_addr)
                12'h004: scratch <= reg_wdata;
                12'h008: begin tx_en <= reg_wdata[0]; rx_en <= reg_wdata[1]; if (reg_wdata[2]) soft_req <= 1'b1;
                               phy_rst <= reg_wdata[3]; end
                12'h010: h2c_addr[31:0]  <= reg_wdata;
                12'h014: h2c_addr[63:32] <= reg_wdata;
                12'h018: h2c_len <= reg_wdata[11:0];
                12'h020: c2h_addr[31:0]  <= reg_wdata;
                12'h024: c2h_addr[63:32] <= reg_wdata;
                12'h028: c2h_len <= reg_wdata[11:0];
                12'h030: tx_len <= reg_wdata[10:0];
                12'h048: mdio_div <= (reg_wdata[7:0] < 8'd2) ? 8'd2 : reg_wdata[7:0];
                default: ;
            endcase
            if (clear) {c_tx, c_ur, c_good, c_crc, c_runt, c_big, c_er, c_drop, c_trunc, c_cpl, c_bar} <= '0;
            else begin
                if (sent_p)          c_tx  <= c_tx + 32'd1;
                if (underrun_p)      c_ur  <= c_ur + 32'd1;
                if (cpl_error)       c_cpl <= c_cpl + 32'd1;
                if (bar_unsupported) c_bar <= c_bar + 32'd1;
                if (rxf_rd && rxf_rdata[9]) begin
                    if (rx_good_frame && rx_accept) c_good <= c_good + 32'd1;
                    if (!st_fcs_ok) c_crc   <= c_crc + 32'd1;
                    if (st_runt)    c_runt  <= c_runt + 32'd1;
                    if (st_big)     c_big   <= c_big + 32'd1;
                    if (st_er)      c_er    <= c_er + 32'd1;
                    if (st_trunc)   c_trunc <= c_trunc + 32'd1;
                    if (rx_good_frame && !rx_accept) c_drop <= c_drop + 32'd1;
                end
            end
        end
    end

    // TX engine and RX engine state
    always_ff @(posedge user_clk) begin
        if (rst) begin
            tx_busy <= 1'b0; tx_pos <= '0;
            rx_valid <= 1'b0; rx_accept <= 1'b0; rx_in_frame <= 1'b0; rx_len <= '0; rx_cnt <= '0;
        end else begin
            // TX: copy tx_len bytes of the H2C buffer into the TX FIFO, one per cycle
            if (tx_start) begin tx_busy <= 1'b1; tx_pos <= '0; end
            else if (txf_wr) begin
                if (tx_pos == tx_len - 11'd1) tx_busy <= 1'b0;
                tx_pos <= tx_pos + 11'd1;
            end
            // RX: the buffer is claimed at the first byte of a frame if it is free
            if (wr && reg_addr == 12'h03C) rx_valid <= 1'b0;
            if (rxf_rd) begin
                if (!rxf_rdata[9]) begin
                    if (!rx_in_frame) begin rx_in_frame <= 1'b1; rx_accept <= !rx_valid; rx_cnt <= 12'd1; end
                    else rx_cnt <= rx_cnt + 12'd1;
                end else begin
                    rx_in_frame <= 1'b0;
                    if (rx_accept && rx_good_frame) begin rx_valid <= 1'b1; rx_len <= rx_cnt - 12'd4; end
                    rx_accept <= 1'b0;
                end
            end
        end
    end
endmodule
