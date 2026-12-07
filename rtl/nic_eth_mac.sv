// 1000BASE-X style Ethernet MAC on GMII (8 bits at 125 MHz).
//
// TX: preamble + SFD, payload, zero padding to the 60-byte minimum, FCS
//     (CRC-32, sent least significant byte first), 12-byte inter-frame gap.
//     If the payload FIFO runs dry mid-frame the frame is ended with TX_ER
//     and counted as an underrun.
// RX: waits for SFD, collects bytes, and checks the FCS by running the CRC
//     over payload + FCS: a good frame leaves the residue 0xDEBB20E3. Each
//     frame is followed in the RX FIFO by a status word: FCS ok, RX_ER seen,
//     runt (< 64 bytes with FCS), oversize (> 1518 bytes with FCS).

package nic_eth_pkg;
    function automatic logic [31:0] crc32_byte(input logic [31:0] c, input logic [7:0] b);
        c = c ^ {24'd0, b};
        for (int i = 0; i < 8; i++) c = (c >> 1) ^ (c[0] ? 32'hEDB8_8320 : 32'd0);
        crc32_byte = c;
    endfunction
    localparam logic [31:0] CRC_RESIDUE = 32'hDEBB_20E3;
endpackage


module nic_eth_tx (
    input  logic       clk,              // GMII TX clock, 125 MHz
    input  logic       rst,
    input  logic       en,
    // payload FIFO: {last, byte}
    input  logic [8:0] fifo_data,
    input  logic       fifo_empty,
    output logic       fifo_rd,
    output logic [7:0] gmii_txd,
    output logic       gmii_tx_en,
    output logic       gmii_tx_er,
    output logic       frame_sent,       // pulse
    output logic       underrun          // pulse
);
    typedef enum logic [2:0] {T_IDLE, T_PRE, T_DATA, T_PAD, T_FCS, T_IFG} st_e;
    st_e         st;
    logic [3:0]  cnt;
    logic [10:0] len;
    logic [31:0] crc;
    logic [7:0]  fcs_byte;

    assign fcs_byte = ~crc[cnt[1:0]*8 +: 8];
    assign fifo_rd  = (st == T_DATA) && !fifo_empty;

    always_ff @(posedge clk) begin
        if (rst) begin
            st <= T_IDLE; cnt <= '0; len <= '0; crc <= '1;
            gmii_txd <= '0; gmii_tx_en <= 1'b0; gmii_tx_er <= 1'b0; frame_sent <= 1'b0; underrun <= 1'b0;
        end else begin
            frame_sent <= 1'b0; underrun <= 1'b0; gmii_tx_er <= 1'b0;
            unique case (st)
                T_IDLE: begin
                    gmii_tx_en <= 1'b0;
                    if (en && !fifo_empty) begin st <= T_PRE; cnt <= '0; end
                end
                T_PRE: begin
                    gmii_tx_en <= 1'b1;
                    gmii_txd   <= (cnt == 4'd7) ? 8'hD5 : 8'h55;
                    cnt <= cnt + 4'd1;
                    if (cnt == 4'd7) begin st <= T_DATA; len <= '0; crc <= '1; end
                end
                T_DATA: begin
                    if (fifo_empty) begin                        // ran dry: abort the frame
                        gmii_tx_er <= 1'b1; gmii_txd <= 8'h00;
                        underrun <= 1'b1; st <= T_IFG; cnt <= '0;
                    end else begin
                        gmii_txd <= fifo_data[7:0];
                        crc <= nic_eth_pkg::crc32_byte(crc, fifo_data[7:0]);
                        len <= len + 11'd1;
                        if (fifo_data[8]) begin
                            cnt <= '0;
                            st  <= (len + 11'd1 < 11'd60) ? T_PAD : T_FCS;
                        end
                    end
                end
                T_PAD: begin
                    gmii_txd <= 8'h00;
                    crc <= nic_eth_pkg::crc32_byte(crc, 8'h00);
                    len <= len + 11'd1;
                    if (len + 11'd1 == 11'd60) begin st <= T_FCS; cnt <= '0; end
                end
                T_FCS: begin
                    gmii_txd <= fcs_byte;
                    cnt <= cnt + 4'd1;
                    if (cnt == 4'd3) begin st <= T_IFG; cnt <= '0; frame_sent <= 1'b1; end
                end
                T_IFG: begin
                    gmii_tx_en <= 1'b0; gmii_txd <= 8'h00;
                    cnt <= cnt + 4'd1;
                    if (cnt == 4'd11) st <= T_IDLE;
                end
                default: st <= T_IDLE;
            endcase
        end
    end
endmodule


module nic_eth_rx (
    input  logic       clk,              // GMII RX clock
    input  logic       rst,
    input  logic       en,
    input  logic [7:0] gmii_rxd,
    input  logic       gmii_rx_dv,
    input  logic       gmii_rx_er,
    // RX FIFO words: {2'b00, byte} data, {2'b01, byte} last data byte,
    // {2'b10, status} status: {3'b0, truncated, oversize, runt, rx_er, fcs_ok}
    output logic       fifo_wr,
    output logic [9:0] fifo_data,
    input  logic       fifo_full
);
    typedef enum logic [2:0] {R_IDLE, R_PRE, R_DATA, R_STATUS, R_DROP} st_e;
    st_e         st;
    logic [31:0] crc;
    logic [11:0] len;                    // bytes after SFD, FCS included
    logic        er, trunc;
    logic [7:0]  d_q;

    task automatic push(input logic [9:0] w);
        if (fifo_full) trunc <= 1'b1;
        else begin fifo_wr <= 1'b1; fifo_data <= w; end
    endtask

    always_ff @(posedge clk) begin
        if (rst) begin
            st <= R_IDLE; crc <= '1; len <= '0; er <= 1'b0; trunc <= 1'b0; d_q <= '0;
            fifo_wr <= 1'b0; fifo_data <= '0;
        end else begin
            fifo_wr <= 1'b0;
            d_q <= gmii_rxd;
            unique case (st)
                R_IDLE: if (gmii_rx_dv && en) begin
                    st <= (gmii_rxd == 8'hD5) ? R_DATA : (gmii_rxd == 8'h55) ? R_PRE : R_DROP;
                    crc <= '1; len <= '0; er <= gmii_rx_er; trunc <= 1'b0;
                end
                R_PRE: begin
                    if (!gmii_rx_dv) st <= R_IDLE;
                    else if (gmii_rxd == 8'hD5) st <= R_DATA;
                    else if (gmii_rxd != 8'h55) st <= R_DROP;          // malformed preamble
                    if (gmii_rx_er) er <= 1'b1;
                end
                R_DATA: begin
                    if (gmii_rx_dv) begin
                        if (gmii_rx_er) er <= 1'b1;
                        crc <= nic_eth_pkg::crc32_byte(crc, gmii_rxd);
                        len <= len + 12'd1;
                        // one byte behind, so the final byte can be marked 'last'
                        if (len != 0) push({2'b00, d_q});
                    end else begin
                        if (len != 0) push({2'b01, d_q});
                        st <= (len != 0) ? R_STATUS : R_IDLE;
                    end
                end
                R_STATUS: begin
                    push({2'b10, 3'd0, trunc, len > 12'd1518, len < 12'd64, er, crc == nic_eth_pkg::CRC_RESIDUE});
                    st <= R_IDLE;
                end
                R_DROP: if (!gmii_rx_dv) st <= R_IDLE;
                default: st <= R_IDLE;
            endcase
        end
    end
endmodule
