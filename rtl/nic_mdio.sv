// IEEE 802.3 Clause 22 MDIO master.
//   frame: 32 x '1' preamble, ST=01, OP (01 write, 10 read), PHYAD[4:0], REGAD[4:0],
//          TA (write: 10; read: Z then PHY drives 0), DATA[15:0]
// MDIO is open-drain: mdio_t = 1 releases the line. Data changes on the
// falling edge of MDC and the PHY samples on the rising edge; read data is
// sampled just before MDC rises.
module nic_mdio (
    input  logic        clk,
    input  logic        rst,
    input  logic [7:0]  half_period,      // MDC half period in clk cycles (>= 2)
    input  logic        start,
    input  logic        read,
    input  logic [4:0]  phy,
    input  logic [4:0]  regad,
    input  logic [15:0] wdata,
    output logic        busy,
    output logic [15:0] rdata,
    output logic        mdc,
    output logic        mdio_o,
    output logic        mdio_t,
    input  logic        mdio_i
);
    logic [63:0] shreg;                  // bits still to send, MSB first
    logic [6:0]  bitno;                  // 0..63
    logic [7:0]  div;
    logic        rd_q;

    always_ff @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0; mdc <= 1'b0; mdio_o <= 1'b1; mdio_t <= 1'b1;
            shreg <= '0; bitno <= '0; div <= '0; rdata <= '0; rd_q <= 1'b0;
        end else if (!busy) begin
            mdc <= 1'b0; mdio_t <= 1'b1; mdio_o <= 1'b1;
            if (start) begin
                busy  <= 1'b1;
                rd_q  <= read;
                shreg <= {32'hFFFF_FFFF, 2'b01, read ? 2'b10 : 2'b01, phy, regad,
                          read ? 2'b11 : 2'b10, read ? 16'hFFFF : wdata};
                bitno <= '0;
                div   <= '0;
            end
        end else begin
            div <= div + 8'd1;
            if (div == half_period - 8'd1) begin
                div <= '0;
                if (!mdc) begin
                    // rising edge: the PHY samples what we drive; we sample read data
                    mdc <= 1'b1;
                    if (rd_q && bitno >= 7'd49) rdata <= {rdata[14:0], mdio_i};   // frame bits 48-63
                end else begin
                    // falling edge: present the next bit
                    mdc <= 1'b0;
                    if (bitno == 7'd64) begin
                        busy <= 1'b0; mdio_t <= 1'b1;
                    end else begin
                        mdio_o <= shreg[63];
                        // release the line for turnaround and data on a read
                        mdio_t <= rd_q && bitno >= 7'd46;
                        shreg  <= {shreg[62:0], 1'b1};
                        bitno  <= bitno + 7'd1;
                    end
                end
            end
        end
    end
endmodule
