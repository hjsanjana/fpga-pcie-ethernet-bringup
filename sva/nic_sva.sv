// Protocol and design-rule checkers, bound into the design for simulation.
//
//   AXI-Stream (RQ, CC)  TVALID and the beat (TDATA/TKEEP/TLAST/TUSER) hold until TREADY
//   PCIe requests        a read asks for <= 128 B and never crosses 4 KB; a write carries
//                        <= 128 B (max payload) and never crosses 4 KB; a new read takes a
//                        free tag; no request is issued unless bus mastering could be on
//   Completions          one data dword for Successful Completion, none for UR
//   GMII                 at least 12 idle byte times between frames; TX_ER only with TX_EN

module axis_hold_checker #(
    parameter int    UW   = 62,
    parameter string NAME = "axis"
) (
    input logic          clk,
    input logic          rst,              // the link's reset: the stream restarts
    input logic          srst,             // the design's own soft reset: must fall between packets
    input logic          tvalid,
    input logic          tready,
    input logic          tlast,
    input logic [255:0]  tdata,
    input logic [7:0]    tkeep,
    input logic [UW-1:0] tuser
);
    a_valid_held: assert property (@(posedge clk) disable iff (rst) tvalid && !tready |=> tvalid)
        else $error("%s: TVALID dropped before TREADY", NAME);
    a_beat_held: assert property (@(posedge clk) disable iff (rst)
                                  tvalid && !tready |=> $stable({tdata, tkeep, tlast, tuser}))
        else $error("%s: beat changed while waiting for TREADY", NAME);
    logic in_pkt;                          // a non-last beat has been accepted
    always_ff @(posedge clk) begin
        if (rst) in_pkt <= 1'b0;
        else if (tvalid && tready) in_pkt <= !tlast;
    end
    a_reset_between_packets: assert property (@(posedge clk) disable iff (rst) srst |-> !in_pkt && !tvalid)
        else $error("%s: soft reset with a packet in progress (in_pkt=%0d tvalid=%0d)", NAME, in_pkt, tvalid);
    c_backpressure: cover property (@(posedge clk) disable iff (rst) tvalid && !tready);
    c_multibeat: cover property (@(posedge clk) disable iff (rst) in_pkt && tvalid && !tready);
endmodule


module dma_rules_checker (
    input logic        clk,
    input logic        rst,
    input logic        rq_fire,
    input logic        sel_c2h,
    input logic        h_req,
    input logic [63:0] h_addr,
    input logic [12:0] h_chunk,
    input logic        w_req,
    input logic [63:0] w_addr,
    input logic [12:0] w_chunk,
    input logic [2:0]  w_beat,
    input logic [7:0]  tag_valid,
    input logic [2:0]  free_tag,
    input logic        h2c_busy,
    input logic        h2c_failed,
    input logic [12:0] h_got,
    input logic [12:0] h_total
);
    wire rd_issue = rq_fire && !sel_c2h;
    wire wr_issue = rq_fire && sel_c2h && w_beat == 0;
    a_read_size:  assert property (@(posedge clk) disable iff (rst) rd_issue |-> h_chunk != 0 && h_chunk <= 128)
        else $error("dma: read request of %0d bytes", h_chunk);
    a_read_4k:    assert property (@(posedge clk) disable iff (rst) rd_issue |-> {1'b0, h_addr[11:0]} + h_chunk <= 13'd4096)
        else $error("dma: read request at %h crosses 4 KB", h_addr);
    a_write_size: assert property (@(posedge clk) disable iff (rst) wr_issue |-> w_chunk != 0 && w_chunk <= 128)
        else $error("dma: write of %0d bytes exceeds max payload", w_chunk);
    a_write_4k:   assert property (@(posedge clk) disable iff (rst) wr_issue |-> {1'b0, w_addr[11:0]} + w_chunk <= 13'd4096)
        else $error("dma: write at %h crosses 4 KB", w_addr);
    a_free_tag:   assert property (@(posedge clk) disable iff (rst) rd_issue |-> !tag_valid[free_tag])
        else $error("dma: tag %0d reused while in flight", free_tag);
    // H2C may report done only once every requested byte has arrived
    a_h2c_complete: assert property (@(posedge clk) disable iff (rst) $fell(h2c_busy) && !h2c_failed |-> h_got == h_total)
        else $error("dma: H2C done with %0d of %0d bytes received", h_got, h_total);
    c_all_tags:   cover property (@(posedge clk) disable iff (rst) tag_valid == 8'hFF);
    c_concurrent: cover property (@(posedge clk) disable iff (rst) h_req && w_req);
endmodule


module cc_rules_checker (
    input logic         clk,
    input logic         rst,
    input logic         tvalid,
    input logic [255:0] tdata,
    input logic [7:0]   tkeep
);
    wire [2:0]  status = tdata[45:43];
    wire [10:0] dwords = tdata[42:32];
    a_cpl_payload: assert property (@(posedge clk) disable iff (rst)
                                    tvalid |-> (status == 3'b000) ? (dwords == 1 && tkeep == 8'h0F)
                                                                  : (dwords == 0 && tkeep == 8'h07))
        else $error("cc: completion status %0d with %0d dwords, keep %h", status, dwords, tkeep);
    c_ur: cover property (@(posedge clk) disable iff (rst) tvalid && status == 3'b001);
endmodule


module gmii_tx_checker (
    input logic clk,
    input logic rst,
    input logic tx_en,
    input logic tx_er
);
    logic [4:0] idle;                    // idle byte times since the last frame (saturating)
    logic       seen;                    // a frame has ended since reset
    always_ff @(posedge clk) begin
        if (rst) begin idle <= 5'd31; seen <= 1'b0; end
        else if (tx_en) idle <= '0;
        else begin
            if (idle != 5'd31) idle <= idle + 5'd1;
            if (idle == 0) seen <= 1'b1;
        end
    end
    a_ifg: assert property (@(posedge clk) disable iff (rst) $rose(tx_en) && seen |-> idle >= 5'd12)
        else $error("gmii: inter-frame gap of %0d byte times", idle);
    a_er_in_frame: assert property (@(posedge clk) disable iff (rst) tx_er |-> tx_en)
        else $error("gmii: TX_ER outside a frame");
endmodule


bind nic_top axis_hold_checker #(.UW(62), .NAME("RQ")) u_rq_chk (
    .clk(user_clk), .rst(user_reset || !user_lnk_up), .srst(soft_rst), .tvalid(s_axis_rq_tvalid), .tready(s_axis_rq_tready), .tlast(s_axis_rq_tlast),
    .tdata(s_axis_rq_tdata), .tkeep(s_axis_rq_tkeep), .tuser(s_axis_rq_tuser));
bind nic_top axis_hold_checker #(.UW(33), .NAME("CC")) u_cc_chk (
    .clk(user_clk), .rst(user_reset), .srst(1'b0), .tvalid(s_axis_cc_tvalid), .tready(s_axis_cc_tready), .tlast(s_axis_cc_tlast),
    .tdata(s_axis_cc_tdata), .tkeep(s_axis_cc_tkeep), .tuser(s_axis_cc_tuser));
bind nic_top cc_rules_checker u_cpl_chk (
    .clk(user_clk), .rst(user_reset), .tvalid(s_axis_cc_tvalid), .tdata(s_axis_cc_tdata), .tkeep(s_axis_cc_tkeep));
bind nic_top gmii_tx_checker u_gmii_chk (.clk(gmii_clk), .rst(g_rst), .tx_en(gmii_tx_en), .tx_er(gmii_tx_er));
bind nic_pcie_dma dma_rules_checker u_dma_chk (
    .clk(clk), .rst(rst), .rq_fire(rq_fire), .sel_c2h(sel_c2h), .h_req(h_req), .h_addr(h_addr), .h_chunk(h_chunk),
    .w_req(w_req), .w_addr(w_addr), .w_chunk(w_chunk), .w_beat(w_beat), .tag_valid(tag_valid), .free_tag(req_tag),
    .h2c_busy(h2c_busy), .h2c_failed(h2c_failed), .h_got(h_got), .h_total(h_total));
