# cocotbext-can

Drive and monitor Classical CAN and CAN FD frames in cocotb through a controller’s TX and RX pins. Simulate multiple nodes on one bus to test arbitration, acknowledgments and error handling.

## Installation

```sh
uv add cocotbext-can
```

Requires Python 3.10+ and cocotb 2.x. Tested with CPython 3.10–3.14. cocotb 2.1.0 does not support Python 3.15.

## Getting started

Configure the controller to acknowledge Classical CAN frames at 500 kbit/s. After reset, connect its TX and RX pins to `CanBus`. The bus feeds TX back to RX and should be the only driver of RX.

```python
import cocotb
from cocotb.triggers import with_timeout
from cocotbext.can import CanBus, CanNode, Frame


@cocotb.test()
async def controller_acknowledges(dut):
    bus = CanBus(dut.can_tx, dut.can_rx)
    try:
        peer = CanNode(bus)
        frame = Frame(0x123, b"\xDE\xAD")
        result = await with_timeout(peer.send(frame), 2, "ms")
        assert result.acknowledged
    finally:
        bus.close()
```

To test the other direction, start `peer.recv()` before triggering the controller’s transmission. Each call receives and acknowledges one frame.

## Advanced usage

### CAN FD and passive monitoring

Use a separate listen-only node to verify the frame on the wire without supplying an ACK. Run this example inside the test above with the controller configured for ISO CAN FD.

```python
from cocotbext.can import BitTiming

peer = CanNode(bus, nominal=BitTiming(500_000), data=BitTiming(2_000_000))
monitor = CanNode(bus, listen_only=True, nominal=peer.nominal, data=peer.data)
frame = Frame(0x18FF50E5, bytes(range(12)), extended=True, fd=True, brs=True)

capture = cocotb.start_soon(monitor.recv())
await peer.send(frame)
observed = await with_timeout(capture, 2, "ms")
assert observed.frame == frame
assert observed.acknowledged
```

`brs=True` switches to the data bitrate. The payload length determines the DLC. For legacy non-ISO CAN FD, set `iso=False` on every node.

### Fault injection

Flip a data bit on the first transmission attempt and check the transmitter’s error counter. Use a fresh node on an idle bus.

```python
from cocotbext.can import CanError, encode

peer = CanNode(bus)
frame = Frame(0x123, b"\x01")
index = next(i for i, bit in enumerate(encode(frame)) if bit.field == "data")

try:
    await peer.send(frame, flip_bit=index)
except CanError:
    assert peer.counters.tec == 8
else:
    raise AssertionError("Expected a bit error")
```

See the [simulation tests](tests/simulation.py) for arbitration, custom bit timing, raw CRC corruption and bus-off recovery.
