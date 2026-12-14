# cocotbext-can

Drive and monitor Classical CAN and CAN FD at a controller's digital TX and RX pins with CPython 3.10+ and cocotb 2.x. One bus can host several simulated nodes. A dominant zero from the controller or any node drives RX low.

The package requires Python 3.10 or later. The tested range with cocotb 2.1.0 is CPython 3.10–3.14. Its installer rejects Python 3.15. Check [cocotb platform support](https://docs.cocotb.org/en/stable/platform_support.html) when choosing an interpreter.

## Connect a controller

Install from the checkout with `uv add /path/to/cocotbext-can` in your test project. Create the bus after reset, when TX is recessive. Give the bus exclusive control of RX.

```python
import cocotb
from cocotb.triggers import with_timeout
from cocotbext.can import BitTiming, CanBus, CanNode, Frame


@cocotb.test()
async def controller_receives(dut):
    bus = CanBus(dut.can_tx, dut.can_rx)
    peer = CanNode(bus, nominal=BitTiming(500_000), data=BitTiming(2_000_000))
    monitor = CanNode(bus, listen_only=True)
    frame = Frame(0x123, bytes(range(12)), fd=True, brs=True)

    try:
        observed = cocotb.start_soon(monitor.recv())
        sent = await with_timeout(peer.send(frame), 2, "ms")
        assert sent.acknowledged
        assert (await observed).frame == frame
    finally:
        bus.close()
```

Configure the DUT to receive and acknowledge this frame before sending. To test the other direction, start `peer.recv()` before triggering the DUT's transmission. It samples the next start edge, checks the frame, drives ACK and returns a `Reception(frame, acknowledged)`. Each call handles one frame. Use separate nodes for concurrent operations. Use timeouts when waiting for external activity or bus idle.

## Frame options

| Argument | Meaning |
| --- | --- |
| `identifier`, `extended` | 11 bits by default, 29 with `extended=True` |
| `data` | Bytes, up to 8 for Classical CAN. FD allows 0 through 8, 12, 16, 20, 24, 32, 48 or 64 bytes. |
| `dlc` | Inferred from length or supplied as a raw four-bit code. Classical codes 9 through 15 carry eight bytes. No implicit padding. |
| `remote` | Classical remote request with empty data and requested DLC |
| `fd`, `brs`, `esi` | FD format, bit rate switching and recessive error state indicator |

ISO FD is the default. For a legacy controller use `iso=False` on every node and in standalone codec calls. ISO adds a Gray-coded stuff count with parity and changes CRC initialization. Both variants share the same frame API. Classical CAN uses CRC-15. FD uses CRC-17 through 16 bytes and CRC-21 above that.

## Timing and behavior

- Set `nominal` and `data` independently. `BitTiming(500_000, sample_point=0.8, sjw=0.1)` expresses sample point and synchronization jump width as fractions of a bit. Zero SJW disables resynchronization. A positive `sample_spacing` enables three-sample voting with that fractional spacing.
- Alternatively use `BitTiming.from_clock(40_000_000, prescaler=4, prop=6, phase1=9, phase2=4, sjw=2, triple_sampling=True)`. Clock is in Hz. Segment lengths and SJW are in time quanta. Use actual counts, before any register encoding. The sync segment is one quantum. This example gives 500 kbit/s with an 80% sample point.
- BRS switches timing at its sample point and switches back at the CRC delimiter sample point. Choose simulator precision fine enough to represent the shortest timing segment.
- `listen_only=True` disables transmission, ACK and error signaling. Active nodes can independently disable `acknowledge` or `error_flags`.
- `send(frame, retries=2)` allows two further attempts. The default is one attempt. An arbitration loser receives and acknowledges the winning frame. Inspect `last_received` and `arbitration_losses`. Exhausted retries and protocol errors raise `CanError`.
- Inspect `node.counters.tec`, `.rec` and `.state`. Error-passive senders set ESI on FD frames. After bus-off, `await node.recover()` waits for 128 occurrences of 11 recessive bits.

## Fault injection

`encode(frame)` returns labeled bits from SOF through EOF with a recessive ACK slot. `decode(bit.value for bit in bits)` checks one exact frame. Neither includes intermission. For a transmitter-detected fault, `send(frame, flip_bit=i)` inverts one zero-based wire bit on the first attempt and signals an error.

Use `send_raw` to continue driving a malformed sequence and capture the bus response. It starts immediately and bypasses idle waiting, validation, arbitration, error handling and retries. Supply your own intermission. Preserve the BRS and CRC delimiter labels for rate switching.

```python
from cocotbext.can import encode

bits = encode(frame)
index = max(i for i, bit in enumerate(bits) if bit.field == "crc")
bits[index] = bits[index]._replace(value=1 - bits[index].value)
samples = await peer.send_raw(bits)
assert samples[-9] == 1
```

## Scope and validation

This is a digital, transaction-driven model. Nodes only participate during calls. Start receivers on an idle bus. Senders wait three recessive bits immediately after a known frame end and conservatively wait eleven on joining. The model assumes zero propagation delay and a single ACK slot. It does not implement transceiver delay compensation, overload frames, all overlapping error flag and error counter exceptions, or controller-specific acceptance filters and register behavior. Use a dedicated conformance suite for ISO certification.

Run `uv run pytest` with Icarus Verilog installed. Use `uv run --isolated --python 3.10 pytest` to check the minimum version without changing the development environment. The tests include wire vectors generated with [Pierre Molinaro's CAN and CAN FD generators](https://github.com/pierremolinaro/codes-can), codec checks and cocotb simulations using a small pin-level fixture. Run `uv run mypy src tests`, `uv run ruff check src tests` and `uv build` for type, lint and packaging checks.
