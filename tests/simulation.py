import cocotb
import pytest
from cocotb.handle import HierarchyObject, LogicObject
from cocotb.triggers import Timer

from cocotbext.can import (
    BitTiming,
    CanBus,
    CanError,
    CanNode,
    Counters,
    Frame,
    Reception,
    State,
    encode,
)


class Controller(HierarchyObject):
    tx: LogicObject
    rx: LogicObject
    ack: LogicObject
    drive: LogicObject


def connect(dut: Controller) -> CanBus:
    dut.drive.value = 1
    dut.ack.value = 0
    return CanBus(dut.tx, dut.rx)


async def expect_rx_error(node: CanNode, message: str) -> None:
    with pytest.raises(CanError, match=message):
        await node.recv()


@cocotb.test(timeout_time=15, timeout_unit="ms")
async def frames(dut: Controller) -> None:
    bus = connect(dut)
    await Timer(1, unit="ns")
    a, b = CanNode(bus), CanNode(bus)
    monitor = CanNode(bus, listen_only=True)
    for frame in (
        Frame(0),
        Frame(0x123, remote=True, dlc=8),
        Frame(0xABCDEF, bytes(64), extended=True, fd=True, brs=True),
        Frame(23, bytes(12), fd=True),
    ):
        rx = cocotb.start_soon(b.recv())
        passive = cocotb.start_soon(monitor.recv())
        expected = Reception(frame, True)
        assert await a.send(frame) == expected
        assert await rx == await passive == expected

    low, high = Frame(0x500), Frame(0x100)

    async def winner() -> Reception:
        assert (await b.send(high)).acknowledged
        return await b.recv()

    task = cocotb.start_soon(winner())
    assert (await a.send(low, retries=1)).acknowledged
    assert await task == Reception(low, True)
    assert a.arbitration_losses == 1 and a.last_received == Reception(high, True)

    failed = cocotb.start_soon(expect_rx_error(monitor, "ack_delimiter"))
    with pytest.raises(CanError, match="ACK"):
        await a.send(low)
    assert a.counters.tec == 8
    await failed

    a.counters.tec = 248
    with pytest.raises(CanError, match="Injected bit error"):
        await a.send(low, flip_bit=len(encode(low)) - 10)
    assert a.counters.state == State.BUS_OFF
    await a.recover()
    assert a.counters == Counters()
    assert str(a.counters.state) == "error-active"
    bus.close()


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def controller_pins(dut: Controller) -> None:
    bus = connect(dut)
    node = CanNode(
        bus,
        nominal=BitTiming.from_clock(40_000_000, 4, 6, 9, 4),
        data=BitTiming(2_000_000, 0.7),
        iso=False,
    )
    frame = Frame(0x123, bytes(range(20)), fd=True, brs=True)
    rx = cocotb.start_soon(node.recv())
    await Timer(10, unit="us")
    fast = False
    for field, bit in encode(frame, iso=False):
        dut.drive.value = bit
        await Timer(350 if fast else 1600, unit="ns")
        assert int(dut.rx.value) == (0 if field == "ack" else bit)
        if field == "brs":
            fast = True
        if field == "crc_delimiter":
            fast = False
        await Timer(150 if fast else 400, unit="ns")
    assert await rx == Reception(frame, True)

    tx = cocotb.start_soon(node.send(Frame(0x123)))
    await dut.rx.falling_edge
    for field, bit in encode(Frame(0x123)):
        dut.ack.value = int(field == "ack")
        await Timer(1, unit="us")
        assert int(dut.rx.value) == (0 if field == "ack" else bit)
        await Timer(1, unit="us")
    assert (await tx).acknowledged
    bus.close()


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def synchronization(dut: Controller) -> None:
    bus = connect(dut)
    await Timer(1, unit="ns")
    frame = Frame(0x5AB, bytes(range(8)))
    for duration in (1980, 2020):
        receiver = CanNode(
            bus,
            nominal=BitTiming.from_clock(40_000_000, 4, 6, 9, 4, sjw=2),
            listen_only=True,
        )
        task = cocotb.start_soon(receiver.recv())
        await Timer(10, unit="us")
        for bit in encode(frame):
            dut.drive.value = bit.value
            await Timer(duration, unit="ns")
        assert await task == Reception(frame, False)

    a, b, c = CanNode(bus), CanNode(bus), CanNode(bus)
    await Timer(10, unit="us")
    first = cocotb.start_soon(a.send(frame))
    rx = cocotb.start_soon(b.recv())
    await Timer(60, unit="us")
    second = cocotb.start_soon(c.send(Frame(0)))
    assert await first == await rx == Reception(frame, True)
    assert await b.recv() == await second == Reception(Frame(0), True)
    bus.close()


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def corrupt_crc(dut: Controller) -> None:
    bus = connect(dut)
    sender, receiver = CanNode(bus), CanNode(bus)
    bits = encode(Frame(0x123, bytes(16), fd=True, brs=True))
    index = max(i for i, bit in enumerate(bits) if bit.field == "crc")
    bits[index] = bits[index]._replace(value=1 - bits[index].value)

    task = cocotb.start_soon(expect_rx_error(receiver, "CRC"))
    await Timer(10, unit="us")
    samples = await sender.send_raw(bits)
    assert samples[-9:] == [1, 1, 0, 0, 0, 0, 0, 0, 1]
    await task
    assert receiver.counters.rec == 1
    bus.close()


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def triple_sampling(dut: Controller) -> None:
    bus = connect(dut)
    timing = BitTiming.from_clock(40_000_000, 4, 6, 9, 4, triple_sampling=True)
    node = CanNode(bus, nominal=timing, listen_only=True)
    frame = Frame(0x123)
    task = cocotb.start_soon(node.recv())
    await Timer(10, unit="us")
    for index, bit in enumerate(encode(frame)):
        dut.drive.value = bit.value
        if index == 3:
            await Timer(1550, unit="ns")
            dut.drive.value = 1 - bit.value
            await Timer(100, unit="ns")
            dut.drive.value = bit.value
            await Timer(350, unit="ns")
        else:
            await Timer(2, unit="us")
    assert await task == Reception(frame, False)
    bus.close()
