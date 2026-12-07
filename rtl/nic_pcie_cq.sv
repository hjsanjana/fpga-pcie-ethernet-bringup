// Completer side of the PCIe application (Xilinx UltraScale+ PCIe block,
// 256-bit AXI-Stream, dword-aligned, no straddling; PG213 descriptor formats).
//
// Turns memory requests to BAR0 into register reads and writes, and answers
// reads with a completion on CC. Only single-dword accesses are supported:
// anything else to BAR0 is answered with Unsupported Request (reads) or
// dropped (writes), and counted.
module nic_pcie_cq (
    input  logic         clk,
    input  logic         rst,
    // CQ: completer request (core -> user)
    input  logic [255:0] m_axis_cq_tdata,
    input  logic [7:0]   m_axis_cq_tkeep,
    input  logic         m_axis_cq_tlast,
    input  logic [87:0]  m_axis_cq_tuser,
    input  logic         m_axis_cq_tvalid,
    output logic         m_axis_cq_tready,
    // CC: completer completion (user -> core)
    output logic [255:0] s_axis_cc_tdata,
    output logic [7:0]   s_axis_cc_tkeep,
    output logic         s_axis_cc_tlast,
    output logic [32:0]  s_axis_cc_tuser,
    output logic         s_axis_cc_tvalid,
    input  logic         s_axis_cc_tready,
    // register bus
    output logic         reg_wr,
    output logic         reg_rd,
    output logic [11:0]  reg_addr,
    output logic [31:0]  reg_wdata,
    output logic [3:0]   reg_be,
    input  logic [31:0]  reg_rdata,
    output logic         unsupported         // pulse per unsupported request
);
    typedef enum logic [1:0] {S_IDLE, S_DRAIN, S_CPL} state_e;
    state_e state;
    logic   is_rd_q;                    // the request being drained was a read

    // ---- request descriptor fields (first beat) ----
    logic [63:0] d_addr;
    logic [10:0] d_dwords;
    logic [3:0]  d_type;
    logic [15:0] d_req_id;
    logic [7:0]  d_tag;
    logic [2:0]  d_tc, d_attr;
    logic [3:0]  d_first_be;
    logic        sop;
    assign d_addr     = {m_axis_cq_tdata[63:2], 2'b00};
    assign d_dwords   = m_axis_cq_tdata[74:64];
    assign d_type     = m_axis_cq_tdata[78:75];
    assign d_req_id   = m_axis_cq_tdata[95:80];
    assign d_tag      = m_axis_cq_tdata[103:96];
    assign d_tc       = m_axis_cq_tdata[123:121];
    assign d_attr     = m_axis_cq_tdata[126:124];
    assign d_first_be = m_axis_cq_tuser[3:0];
    assign sop        = m_axis_cq_tuser[40];

    localparam logic [3:0] MEM_READ = 4'b0000, MEM_WRITE = 4'b0001;

    // ---- completion being built ----
    logic [15:0] c_req_id;
    logic [7:0]  c_tag;
    logic [2:0]  c_tc, c_attr, c_status;
    logic [6:0]  c_lower_addr;
    logic [12:0] c_byte_count;
    logic [31:0] c_data;

    // PCIe byte count for a single-dword read, from its first byte enable
    function automatic logic [12:0] byte_count(input logic [3:0] be);
        casez (be)
            4'b1??1: byte_count = 13'd4;
            4'b01?1, 4'b1?10: byte_count = 13'd3;
            4'b0011, 4'b0110, 4'b1100: byte_count = 13'd2;
            default: byte_count = 13'd1;          // one byte enabled, or none
        endcase
    endfunction
    function automatic logic [1:0] first_byte(input logic [3:0] be);
        casez (be)
            4'b???1: first_byte = 2'd0;
            4'b??10: first_byte = 2'd1;
            4'b?100: first_byte = 2'd2;
            4'b1000: first_byte = 2'd3;
            default: first_byte = 2'd0;
        endcase
    endfunction

    wire cq_fire = m_axis_cq_tvalid && m_axis_cq_tready;
    wire is_rd   = d_type == MEM_READ;
    wire is_wr   = d_type == MEM_WRITE;
    wire ok_size = d_dwords == 11'd1;

    assign m_axis_cq_tready = (state == S_IDLE) || (state == S_DRAIN);
    assign reg_addr  = d_addr[11:0];
    assign reg_wdata = m_axis_cq_tdata[159:128];
    assign reg_be    = d_first_be;
    assign reg_wr    = cq_fire && state == S_IDLE && sop && is_wr && ok_size;
    assign reg_rd    = cq_fire && state == S_IDLE && sop && is_rd && ok_size;

    always_ff @(posedge clk) begin
        if (rst) begin
            state <= S_IDLE;
            unsupported <= 1'b0;
            c_req_id <= '0; c_tag <= '0; c_tc <= '0; c_attr <= '0; c_status <= '0;
            c_lower_addr <= '0; c_byte_count <= '0; c_data <= '0;
        end else begin
            unsupported <= 1'b0;
            unique case (state)
                S_IDLE: if (cq_fire && sop) begin
                    if (is_rd) begin
                        c_req_id <= d_req_id; c_tag <= d_tag; c_tc <= d_tc; c_attr <= d_attr;
                        c_lower_addr <= {d_addr[6:2], first_byte(d_first_be)};
                        c_byte_count <= ok_size ? byte_count(d_first_be) : 13'd0;
                        c_status     <= ok_size ? 3'b000 : 3'b001;      // SC or UR
                        c_data       <= reg_rdata;
                        unsupported  <= !ok_size;
                        state <= m_axis_cq_tlast ? S_CPL : S_DRAIN;
                    end else begin
                        unsupported <= !(is_wr && ok_size);
                        if (!m_axis_cq_tlast) state <= S_DRAIN;
                    end
                end
                S_DRAIN: if (cq_fire && m_axis_cq_tlast) state <= is_rd_q ? S_CPL : S_IDLE;
                S_CPL:   if (s_axis_cc_tvalid && s_axis_cc_tready) state <= S_IDLE;
                default: state <= S_IDLE;
            endcase
        end
    end

    always_ff @(posedge clk) if (cq_fire && state == S_IDLE && sop) is_rd_q <= is_rd;

    // ---- CC beat: 3 descriptor dwords + 1 data dword (none for UR) ----
    assign s_axis_cc_tvalid = (state == S_CPL);
    assign s_axis_cc_tlast  = 1'b1;
    assign s_axis_cc_tuser  = '0;
    assign s_axis_cc_tkeep  = (c_status == 3'b000) ? 8'h0F : 8'h07;
    assign s_axis_cc_tdata  = {128'd0,
                               c_data,                                                  // DW3
                               1'b0, c_attr, c_tc, 1'b0, 16'd0, c_tag,                  // DW2
                               c_req_id, 1'b0, 1'b0, c_status,                          // DW1 [31:11]
                               (c_status == 3'b000) ? 11'd1 : 11'd0,                     // DW1 [10:0]
                               2'b00, 1'b0, c_byte_count, 6'd0, 2'b00, 1'b0, c_lower_addr}; // DW0
endmodule
