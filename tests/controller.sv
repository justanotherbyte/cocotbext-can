`timescale 1ns/1ps
module controller(input wire rx, input wire drive, input wire ack, output wire tx);
    assign tx = drive & ~ack;
endmodule
