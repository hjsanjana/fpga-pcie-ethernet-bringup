// Clock-domain crossing helpers for the NIC: reset synchronizer and a
// Gray-pointer asynchronous FIFO (PCIe user clock <-> GMII clock).

module nic_reset_sync (
    input  logic clk,
    input  logic arst,            // active high, asynchronous
    output logic rst              // active high, released on a clock edge
);
    logic r1;
    always_ff @(posedge clk or posedge arst) begin
        if (arst) {rst, r1} <= 2'b11;
        else      {rst, r1} <= {r1, 1'b0};
    end
endmodule


module nic_async_fifo #(
    parameter int W  = 10,
    parameter int AW = 11                 // 2048 entries
) (
    input  logic         wclk,
    input  logic         wrst,
    input  logic         wr_en,
    input  logic [W-1:0] wdata,
    output logic         full,
    input  logic         rclk,
    input  logic         rrst,
    input  logic         rd_en,
    output logic [W-1:0] rdata,
    output logic         empty
);
    logic [W-1:0] mem [0:(1 << AW) - 1];
    logic [AW:0] wbin, wgray, rbin, rgray, wq1, wq2, rq1, rq2, wbin_n, rbin_n;

    function automatic logic [AW:0] g(input logic [AW:0] b);
        g = b ^ (b >> 1);
    endfunction

    assign wbin_n = wbin + (AW+1)'(wr_en && !full);
    always_ff @(posedge wclk or posedge wrst) begin
        if (wrst) begin wbin <= '0; wgray <= '0; {wq2, wq1} <= '0; end
        else begin wbin <= wbin_n; wgray <= g(wbin_n); {wq2, wq1} <= {wq1, rgray}; end
    end
    always_ff @(posedge wclk) if (wr_en && !full) mem[wbin[AW-1:0]] <= wdata;
    assign full = (wgray == {~wq2[AW:AW-1], wq2[AW-2:0]});

    assign rbin_n = rbin + (AW+1)'(rd_en && !empty);
    always_ff @(posedge rclk or posedge rrst) begin
        if (rrst) begin rbin <= '0; rgray <= '0; {rq2, rq1} <= '0; end
        else begin rbin <= rbin_n; rgray <= g(rbin_n); {rq2, rq1} <= {rq1, wgray}; end
    end
    assign empty = (rgray == rq2);
    // registered read of the next entry (first-word fall-through), so the memory maps to block RAM:
    // re-read every cycle, rdata is mem[rbin] by the time `empty` falls
    always_ff @(posedge rclk) rdata <= mem[rbin_n[AW-1:0]];
endmodule


// Single-cycle event crossing: toggle in the source domain, synchronize the
// level, detect the change. Events must be at least a few destination cycles
// apart (Ethernet frames are far apart).
module nic_pulse_sync (
    input  logic src_clk,
    input  logic src_rst,
    input  logic pulse_in,
    input  logic dst_clk,
    input  logic dst_rst,
    output logic pulse_out
);
    logic tog, s1, s2, s3;
    always_ff @(posedge src_clk or posedge src_rst) begin
        if (src_rst) tog <= 1'b0;
        else if (pulse_in) tog <= ~tog;
    end
    always_ff @(posedge dst_clk or posedge dst_rst) begin
        if (dst_rst) {s3, s2, s1} <= '0;
        else         {s3, s2, s1} <= {s2, s1, tog};
    end
    assign pulse_out = s3 ^ s2;
endmodule
