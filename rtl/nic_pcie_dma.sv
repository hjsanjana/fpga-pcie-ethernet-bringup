// Requester side of the PCIe application: a two-channel bus-master DMA on the
// UltraScale+ RQ/RC interfaces (256-bit, dword-aligned).
//
//   H2C: host memory -> TX buffer. Memory Read requests of at most 128 bytes,
//        never crossing a 128-byte (hence never a 4 KB) boundary, up to 8 in
//        flight (tags 0-7). Completions may arrive split; each one is placed
//        by (tag base + lower address - request address), so split or
//        reordered completions land correctly.
//   C2H: RX buffer -> host memory. Memory Write requests of at most 128 bytes
//        (the max payload size), same alignment rule.
//
// Addresses and lengths are dword aligned. Each buffer is 2 KB, enough for a
// maximum-size Ethernet frame, organised as 8 dword banks (bank = dword index
// mod 8): a 256-bit beat touches every bank at most once, so each bank is a
// plain one-write-port RAM and no wide multiplexer trees are needed.
module nic_pcie_dma #(
    parameter int BUF_DW = 512
) (
    input  logic         clk,
    input  logic         rst,
    input  logic         quiesce,          // finish the RQ packet in progress, start no new one
    output logic         rq_hold,          // an RQ packet is in progress or a beat is waiting
    // RQ: requester request (user -> core)
    output logic [255:0] s_axis_rq_tdata,
    output logic [7:0]   s_axis_rq_tkeep,
    output logic         s_axis_rq_tlast,
    output logic [61:0]  s_axis_rq_tuser,
    output logic         s_axis_rq_tvalid,
    input  logic         s_axis_rq_tready,
    // RC: requester completion (core -> user)
    input  logic [255:0] m_axis_rc_tdata,
    input  logic [7:0]   m_axis_rc_tkeep,
    input  logic         m_axis_rc_tlast,
    input  logic [74:0]  m_axis_rc_tuser,
    input  logic         m_axis_rc_tvalid,
    output logic         m_axis_rc_tready,
    // control
    input  logic         h2c_start,
    input  logic [63:0]  h2c_addr,
    input  logic [11:0]  h2c_len,          // bytes, multiple of 4, <= 2048 (0 = 2048 not supported)
    output logic         h2c_busy,
    output logic         h2c_done,
    input  logic         c2h_start,
    input  logic [63:0]  c2h_addr,
    input  logic [11:0]  c2h_len,
    output logic         c2h_busy,
    output logic         c2h_done,
    output logic         cpl_error,        // pulse: a completion with error status or unknown tag
    output logic         h2c_failed,       // the last H2C transfer saw a completion error
    // TX side reads the H2C buffer one byte at a time
    input  logic [10:0]  h2c_rd_byte,
    output logic [7:0]   h2c_rd_data,
    // RX side writes the C2H buffer one byte at a time
    input  logic         c2h_wr,
    input  logic [10:0]  c2h_wr_byte,
    input  logic [7:0]   c2h_wr_data
);
    localparam int IW = $clog2(BUF_DW);       // dword index width
    localparam int BW = IW - 3;               // address width inside a bank

    // ======================= H2C read requests =======================
    logic [63:0] h_addr;
    logic [12:0] h_rem;                  // bytes not yet requested
    logic [12:0] h_got, h_total;         // bytes received / expected
    logic [IW-1:0] h_off;                // buffer dword index of the next request
    logic [7:0]  tag_valid;
    logic [IW-1:0] tag_base [0:7];
    logic [11:0] tag_lo [0:7];
    logic [2:0]  free_tag;               // lowest free tag (changes as completions free tags)
    logic [2:0]  req_tag, tag_q;         // tag of the request on RQ: frozen while its beat waits
    logic        have_tag;
    logic [12:0] h_to_bnd, h_chunk;
    logic        h_req;

    always_comb begin
        have_tag = 1'b0; free_tag = '0;
        for (int i = 7; i >= 0; i--) if (!tag_valid[i]) begin have_tag = 1'b1; free_tag = 3'(i); end
    end
    assign h_to_bnd = 13'd128 - {6'd0, h_addr[6:0]};
    assign h_chunk  = (h_rem < h_to_bnd) ? h_rem : h_to_bnd;
    assign h_req    = h2c_busy && h_rem != 0 && have_tag && (!quiesce || (hold && !owner_c2h));

    // ======================= C2H write requests =======================
    logic [63:0] w_addr;
    logic [12:0] w_rem;
    logic [IW-1:0] w_off;
    logic [12:0] w_to_bnd, w_chunk;
    logic [5:0]  w_dw;                   // dwords in the current packet (1..32)
    logic [2:0]  w_beat;                 // beat within the packet
    logic        w_req;
    assign w_to_bnd = 13'd128 - {6'd0, w_addr[6:0]};
    assign w_chunk  = (w_rem < w_to_bnd) ? w_rem : w_to_bnd;
    assign w_dw     = 6'(w_chunk >> 2);
    assign w_req    = c2h_busy && w_rem != 0 && (!quiesce || (hold && owner_c2h));

    // ======================= RQ arbitration (packet granularity) =======================
    // The grant is held while a beat waits for TREADY or a multi-beat C2H packet is in progress,
    // so TVALID and TDATA never change under a pending beat (AXI-Stream rule).
    logic owner_c2h, hold;
    logic sel_c2h;
    assign sel_c2h = hold ? owner_c2h : (w_req && !h_req);         // H2C first: reads have latency to hide
    wire rq_fire = s_axis_rq_tvalid && s_axis_rq_tready;
    assign rq_hold = hold;
    // A read request waiting for TREADY must not change (AXI-Stream), but a completion arriving
    // meanwhile can free a lower tag and move free_tag. Keep the tag the beat was presented with.
    assign req_tag = (hold && !owner_c2h) ? tag_q : free_tag;

    // descriptor
    function automatic logic [127:0] rq_desc(input logic [63:0] a, input logic [10:0] dw, input logic [3:0] typ, input logic [7:0] tag);
        rq_desc = {1'b0, 3'b000, 3'b000, 1'b0, 16'd0, tag,          // DW3: ecrc, attr, tc, req_id_en, cpl_id, tag
                16'd0, 1'b0, typ, dw,                              // DW2: req_id, poisoned, type, dwords
                a[63:32],                                          // DW1
                a[31:2], 2'b00};                                   // DW0: address, AT
    endfunction

    // C2H beat assembly
    logic [255:0] w_data;
    logic [7:0]   w_keep;
    logic         w_last;
    logic [5:0]   w_first_dw, w_n;       // first payload dword of this beat, payload dwords in it
    logic [IW-1:0] w_start;              // buffer dword index of the beat's first payload dword
    logic [255:0]  c2h_seq;              // 8 consecutive buffer dwords from w_start (from the banks)
    assign w_first_dw = (w_beat == 0) ? 6'd0 : 6'd4 + 6'(w_beat - 3'd1) * 6'd8;
    assign w_n        = (w_beat == 0) ? ((w_dw < 6'd4) ? w_dw : 6'd4)
                                      : (((w_dw - w_first_dw) < 6'd8) ? (w_dw - w_first_dw) : 6'd8);
    assign w_start    = w_off + IW'(w_first_dw);
    always_comb begin
        w_data = '0; w_keep = '0;
        if (w_beat == 0) begin
            w_data[127:0] = rq_desc(w_addr, {5'd0, w_dw}, 4'b0001, 8'd0);
            w_keep[3:0] = 4'hF;
            for (int l = 0; l < 4; l++)
                if (6'(l) < w_n) begin
                    w_data[128 + l*32 +: 32] = c2h_seq[l*32 +: 32];
                    w_keep[4 + l] = 1'b1;
                end
        end else begin
            for (int l = 0; l < 8; l++)
                if (6'(l) < w_n) begin
                    w_data[l*32 +: 32] = c2h_seq[l*32 +: 32];
                    w_keep[l] = 1'b1;
                end
        end
        w_last = (w_first_dw + w_n) == w_dw;
    end

    assign s_axis_rq_tvalid = sel_c2h ? w_req : h_req;
    assign s_axis_rq_tdata  = sel_c2h ? w_data : {128'd0, rq_desc(h_addr, 11'(h_chunk >> 2), 4'b0000, {5'd0, req_tag})};
    assign s_axis_rq_tkeep  = sel_c2h ? w_keep : 8'h0F;
    assign s_axis_rq_tlast  = sel_c2h ? w_last : 1'b1;
    // tuser: [3:0] first BE, [7:4] last BE (0 for single-dword requests)
    assign s_axis_rq_tuser  = {54'd0, ((sel_c2h ? w_dw : 6'(h_chunk >> 2)) > 6'd1) ? 4'hF : 4'h0, 4'hF};

    // ======================= RC completions =======================
    logic          rc_sop;
    logic [11:0]   rc_lo;
    logic [3:0]    rc_err;
    logic          rc_req_done;
    logic [2:0]    rc_status;
    logic [7:0]    rc_tag;
    logic [IW-1:0] rc_idx, rc_first_idx;
    logic          rc_done_q;            // request-completed flag of the TLP in progress
    logic [2:0]    rc_tag_q;
    assign rc_sop      = m_axis_rc_tuser[32];
    assign rc_lo       = m_axis_rc_tdata[11:0];
    assign rc_err      = m_axis_rc_tdata[15:12];
    assign rc_req_done = m_axis_rc_tdata[30];
    assign rc_status   = m_axis_rc_tdata[45:43];
    assign rc_tag      = m_axis_rc_tdata[71:64];
    assign rc_first_idx = tag_base[rc_tag[2:0]] + IW'(12'(rc_lo - tag_lo[rc_tag[2:0]]) >> 2);
    assign m_axis_rc_tready = 1'b1;
    wire rc_fire = m_axis_rc_tvalid && m_axis_rc_tready;
    wire rc_bad  = rc_sop && (rc_err != 0 || rc_status != 0 || rc_tag > 8'd7 || !tag_valid[rc_tag[2:0]]);

    always_ff @(posedge clk) begin
        if (rst) begin
            h2c_busy <= 1'b0; c2h_busy <= 1'b0; h2c_done <= 1'b0; c2h_done <= 1'b0; cpl_error <= 1'b0;
            h2c_failed <= 1'b0;
            tag_valid <= '0; h_rem <= '0; h_got <= '0; h_total <= '0; h_addr <= '0; h_off <= '0;
            w_addr <= '0; w_rem <= '0; w_off <= '0; w_beat <= '0;
            owner_c2h <= 1'b0; hold <= 1'b0;
            rc_idx <= '0; rc_done_q <= 1'b0; rc_tag_q <= '0; tag_q <= '0;
        end else begin
            h2c_done <= 1'b0; c2h_done <= 1'b0; cpl_error <= 1'b0;

            // ---- start commands ----
            if (h2c_start && !h2c_busy && h2c_len != 0) begin
                h2c_busy <= 1'b1; h_addr <= h2c_addr; h_rem <= {1'b0, h2c_len}; h_total <= {1'b0, h2c_len};
                h_got <= '0; h_off <= '0; h2c_failed <= 1'b0;
            end
            if (c2h_start && !c2h_busy && c2h_len != 0) begin
                c2h_busy <= 1'b1; w_addr <= c2h_addr; w_rem <= {1'b0, c2h_len}; w_off <= '0; w_beat <= '0;
            end

            // ---- RQ ----
            owner_c2h <= sel_c2h;
            tag_q     <= req_tag;
            hold      <= s_axis_rq_tvalid && !(rq_fire && s_axis_rq_tlast);
            if (rq_fire) begin
                if (sel_c2h) begin
                    if (w_last) begin
                        w_beat <= '0;
                        w_addr <= w_addr + 64'(w_chunk);
                        w_rem  <= w_rem - w_chunk;
                        w_off  <= w_off + IW'(w_dw);
                        if (w_rem == w_chunk) begin c2h_busy <= 1'b0; c2h_done <= 1'b1; end
                    end else begin
                        w_beat <= w_beat + 3'd1;
                    end
                end else begin
                    tag_valid[req_tag] <= 1'b1;
                    tag_base[req_tag]  <= h_off;
                    tag_lo[req_tag]    <= h_addr[11:0];
                    h_addr <= h_addr + 64'(h_chunk);
                    h_rem  <= h_rem - h_chunk;
                    h_off  <= h_off + IW'(h_chunk >> 2);
                end
            end

            // ---- RC: place completion data ----
            if (rc_fire) begin
                if (rc_sop) begin
                    if (rc_bad) begin
                        cpl_error <= 1'b1;
                        h2c_failed <= 1'b1;
                        if (rc_tag <= 8'd7 && rc_req_done) tag_valid[rc_tag[2:0]] <= 1'b0;
                        rc_done_q <= 1'b0;
                    end else begin
                        rc_idx    <= rc_first_idx + IW'(5);
                        rc_done_q <= rc_req_done;
                        rc_tag_q  <= rc_tag[2:0];
                        h_got     <= h_got + 13'($countones(m_axis_rc_tkeep[7:3]) * 4);
                        if (m_axis_rc_tlast && rc_req_done) tag_valid[rc_tag[2:0]] <= 1'b0;
                    end
                end else begin
                    rc_idx <= rc_idx + IW'(8);
                    h_got  <= h_got + 13'($countones(m_axis_rc_tkeep) * 4);
                    if (m_axis_rc_tlast && rc_done_q) tag_valid[rc_tag_q] <= 1'b0;
                end
            end

            // ---- H2C finished: everything requested and received ----
            if (h2c_busy && h_rem == 0 && tag_valid == 0 && !(rq_fire && !sel_c2h)) begin
                h2c_busy <= 1'b0; h2c_done <= 1'b1;
            end

        end
    end

    // ======================= buffers: 8 dword banks each =======================
    // H2C: completion data (a beat's dwords are consecutive, so each lands in a different bank)
    wire           rc_wr   = rc_fire && !rst && (rc_sop ? !rc_bad : 1'b1);
    wire [IW-1:0]  rc_base = rc_sop ? rc_first_idx : rc_idx;     // buffer index of the beat's first dword
    logic [255:0]  h2c_rd_all;                                     // one dword per bank, for the TX reader
    // C2H: byte writes from the RX engine; beat reads for the write requests
    wire [IW-1:0]  c2h_wr_idx = c2h_wr_byte[10:2];
    logic [255:0]  c2h_rd_all;                                     // bank b's dword at [b*32 +: 32]

    for (genvar b = 0; b < 8; b++) begin : g_bank
        // ---- H2C bank b ----
        logic [31:0] h_mem [0:(1 << BW) - 1];
        logic [2:0]  j;                  // which dword of the beat goes to this bank
        logic [3:0]  lane;               // where that dword sits on the 256-bit bus
        logic [IW-1:0] idx;
        assign j    = 3'(b) - rc_base[2:0];
        assign lane = rc_sop ? {1'b0, j} + 4'd3 : {1'b0, j};
        assign idx  = rc_base + IW'(j);
        always_ff @(posedge clk)
            if (rc_wr && !lane[3] && m_axis_rc_tkeep[lane[2:0]])
                h_mem[idx[IW-1:3]] <= m_axis_rc_tdata[lane[2:0]*32 +: 32];
        assign h2c_rd_all[b*32 +: 32] = h_mem[h2c_rd_byte[10:5]];

        // ---- C2H bank b: four byte-wide RAMs (byte writes without read-modify-write) ----
        logic [2:0]    k;                // which dword of the beat this bank supplies
        logic [IW-1:0] ridx;
        assign k    = 3'(b) - w_start[2:0];
        assign ridx = w_start + IW'(k);
        for (genvar y = 0; y < 4; y++) begin : g_byte
            logic [7:0] c_mem [0:(1 << BW) - 1];
            always_ff @(posedge clk)
                if (c2h_wr && !rst && c2h_wr_idx[2:0] == 3'(b) && c2h_wr_byte[1:0] == 2'(y))
                    c_mem[c2h_wr_idx[IW-1:3]] <= c2h_wr_data;
            assign c2h_rd_all[b*32 + y*8 +: 8] = c_mem[ridx[IW-1:3]];
        end
    end
    // rotate the banks so dword n of the beat comes from bank (w_start + n) mod 8
    always_comb
        for (int n = 0; n < 8; n++) c2h_seq[n*32 +: 32] = c2h_rd_all[3'(w_start[2:0] + 3'(n))*32 +: 32];

    // TX side reads the H2C buffer bytewise
    logic [31:0] h2c_word;
    assign h2c_word    = h2c_rd_all[h2c_rd_byte[4:2]*32 +: 32];
    assign h2c_rd_data = h2c_word[h2c_rd_byte[1:0]*8 +: 8];

`ifndef SYNTHESIS
    always_ff @(posedge clk) if (!rst) begin
        assert (!(h2c_busy && h_rem == 0 && tag_valid == 0 && h_got != h_total && !rc_fire && !h2c_failed))
            else $error("nic_pcie_dma: H2C finished with %0d of %0d bytes", h_got, h_total);
    end
`endif
endmodule
