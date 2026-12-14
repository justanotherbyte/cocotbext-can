from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction

import cocotb
from cocotb.handle import LogicObject
from cocotb.triggers import FallingEdge, First, Timer
from cocotb.utils import get_sim_steps, get_sim_time

from .codec import Bit, CanError, Frame, Reception, _receive, encode


@dataclass(frozen=True, slots=True)
class BitTiming:
    bitrate: int
    sample_point: float = 0.8
    sjw: float = 0.0
    sample_spacing: float = 0.0

    def __post_init__(self) -> None:
        if self.bitrate <= 0 or not 0 < self.sample_point < 1:
            raise ValueError("Invalid bitrate or sample point")

        if not 0 <= 2 * self.sample_spacing < self.sample_point:
            raise ValueError("Three samples must fit before the sample point")
        limit = min(self.sample_point, round(1 - self.sample_point, 12))
        if not 0 <= self.sjw <= limit:
            raise ValueError("SJW must fit in both phases")

    @classmethod
    def from_clock(
        cls,
        clock: int,
        prescaler: int,
        prop: int,
        phase1: int,
        phase2: int,
        sjw: int = 0,
        triple_sampling: bool = False,
    ) -> "BitTiming":
        if (
            min(clock, prescaler, phase1, phase2) <= 0
            or prop < 0
            or not 0 <= sjw <= min(phase1, phase2)
        ):
            raise ValueError("Invalid clock or bit segments")
        quanta = 1 + prop + phase1 + phase2
        return cls(
            round(clock / (prescaler * quanta)),
            (quanta - phase2) / quanta,
            sjw / quanta,
            1 / quanta if triple_sampling else 0,
        )

    def steps(self, fraction: float) -> int:
        return get_sim_steps(
            Fraction(str(fraction)) / self.bitrate, unit="sec", round_mode="round"
        )

    def delay(self, before_sample: bool) -> Timer:
        fraction = self.sample_point if before_sample else 1 - self.sample_point
        return Timer(self.steps(fraction))


class State(str, Enum):
    __str__ = str.__str__

    ACTIVE = "error-active"
    PASSIVE = "error-passive"
    BUS_OFF = "bus-off"


@dataclass(slots=True)
class Counters:
    tec: int = 0
    rec: int = 0

    @property
    def state(self) -> State:
        if self.tec >= 256:
            return State.BUS_OFF
        if max(self.tec, self.rec) >= 128:
            return State.PASSIVE
        return State.ACTIVE


class CanBus:
    def __init__(self, tx: LogicObject, rx: LogicObject) -> None:
        self.tx = tx
        self.rx = rx
        self._dominant: set[CanNode] = set()
        self.last_fall = -1
        self.last_end = -1
        self._edges = cocotb.start_soon(self._track_edges())
        self._task = cocotb.start_soon(self._feedback())

    async def _track_edges(self) -> None:
        while True:
            await FallingEdge(self.rx)
            self.last_fall = get_sim_time()

    def _resolve(self) -> None:
        self.rx.value = 0 if self._dominant else self.tx.value

    async def _feedback(self) -> None:
        while True:
            self._resolve()
            await self.tx.value_change

    def drive(self, node: "CanNode", bit: int) -> None:
        if bit:
            self._dominant.discard(node)
        else:
            self._dominant.add(node)
        self._resolve()

    def close(self) -> None:
        self._task.cancel()
        self._edges.cancel()
        self._dominant.clear()
        self._resolve()


class CanNode:
    def __init__(
        self,
        bus: CanBus,
        *,
        nominal: BitTiming = BitTiming(500_000),
        data: BitTiming = BitTiming(2_000_000),
        iso: bool = True,
        listen_only: bool = False,
        acknowledge: bool = True,
        error_flags: bool = True,
    ) -> None:
        self.bus = bus
        self.nominal = nominal
        self.data = data
        self.iso = iso
        self.listen_only = listen_only
        self.acknowledge = acknowledge
        self.error_flags = error_flags
        self.counters = Counters()
        self.arbitration_losses = 0
        self.last_received: Reception | None = None
        self._busy = False

    async def _idle(self, count: int, *, transmitting: bool = False) -> None:
        remaining = count
        while remaining:
            start = get_sim_time()
            await self.nominal.delay(True)
            if int(self.bus.rx.value) and self.bus.last_fall < start:
                remaining -= 1
            else:
                remaining = 11 if transmitting else count
            await self.nominal.delay(False)

    async def recover(self) -> None:
        if self.counters.state != State.BUS_OFF:
            raise RuntimeError("Recovery requires bus-off")
        for _ in range(128):
            await self._idle(11)
        self.counters = Counters()

    async def _error(self, transmitting: bool, ack_error: bool) -> None:
        if self.listen_only:
            return
        active = self.counters.state == State.ACTIVE
        if transmitting:
            if active or not ack_error:
                self.counters.tec += 8
        else:
            self.counters.rec += 1
        if self.error_flags:
            self.bus.drive(self, int(not active))
            await Timer(self.nominal.steps(6))
            self.bus.drive(self, 1)
            await self._idle(8)
            self.bus.last_end = get_sim_time()

    async def send_raw(self, bits: Iterable[Bit]) -> list[int]:
        if self.listen_only or self.counters.state == State.BUS_OFF:
            raise RuntimeError("Node cannot transmit")
        if self._busy:
            raise RuntimeError("Node already in use")
        self._busy = True
        try:
            timing = self.nominal
            samples = []
            for field, value in bits:
                if value not in (0, 1):
                    raise ValueError("Expected a binary bit")
                self.bus.drive(self, value)
                sample, timing = await self._sample(timing, field)
                samples.append(sample)
            return samples
        finally:
            self.bus.drive(self, 1)
            self._busy = False

    async def recv(self) -> Reception:
        return await self._transaction(None, 0, None)

    async def send(
        self, frame: Frame, *, retries: int = 0, flip_bit: int | None = None
    ) -> Reception:
        if self.listen_only:
            raise RuntimeError("A listen-only node cannot transmit")
        if retries < 0:
            raise ValueError("Retries must be nonnegative")

        return await self._transaction(frame, retries, flip_bit)

    async def _transaction(
        self, frame: Frame | None, retries: int, flip_bit: int | None
    ) -> Reception:
        if self._busy:
            raise RuntimeError("Node already in use")
        self._busy = True
        try:
            while True:
                if self.counters.state == State.BUS_OFF:
                    raise CanError("Bus off")
                if frame is None:
                    await FallingEdge(self.bus.rx)
                else:
                    gap = 3 if self.bus.last_end == get_sim_time() else 11
                    await self._idle(
                        gap if self.counters.state == State.ACTIVE else gap + 8,
                        transmitting=True,
                    )
                    if self.counters.state == State.PASSIVE and frame.fd:
                        frame = replace(frame, esi=True)
                try:
                    return await self._transfer(frame, flip_bit)
                except CanError:
                    if not retries:
                        raise
                    retries -= 1
                    flip_bit = None
        finally:
            self.bus.drive(self, 1)
            self._busy = False

    async def _sample(self, timing: BitTiming, field: str) -> tuple[int, BitTiming]:
        start = get_sim_time()
        spacing = timing.steps(timing.sample_spacing)
        if spacing:
            await Timer(timing.steps(timing.sample_point) - 2 * spacing)
            votes = int(self.bus.rx.value)
            await Timer(spacing)
            votes += int(self.bus.rx.value)
            await Timer(spacing)
        else:
            await timing.delay(True)
        late = self.bus.last_fall - start
        if late > 0 and (correction := min(late, timing.steps(timing.sjw))):
            await Timer(correction)
        sample = int(self.bus.rx.value)
        if spacing:
            sample = int(votes + sample >= 2)
        if field == "brs" and sample:
            timing = self.data
        elif field == "crc_delimiter":
            timing = self.nominal

        end = timing.delay(False)
        if sample and timing.sjw:
            boundary = get_sim_time() + timing.steps(1 - timing.sample_point)
            if await First(end, FallingEdge(self.bus.rx)) is not end:
                remaining = boundary - get_sim_time() - timing.steps(timing.sjw)
                if remaining > 0:
                    await Timer(remaining)
        else:
            await end
        return sample, timing

    async def _transfer(self, frame: Frame | None, flip_bit: int | None) -> Reception:
        wire = encode(frame, iso=self.iso) if frame else []
        if flip_bit is not None and not 0 <= flip_bit < len(wire):
            raise ValueError("Fault index outside frame")
        transmitting = frame is not None
        reader = _receive(self.iso)
        field = next(reader)
        timing = self.nominal
        index = 0
        result: Reception | None = None
        while result is None:
            if transmitting:
                bit = wire[index]
                driven = bit.value ^ (index == flip_bit)
            else:
                driven = int(field != "ack" or self.listen_only or not self.acknowledge)
            self.bus.drive(self, driven)
            sample, timing = await self._sample(timing, field)

            try:
                if transmitting and field == "ack" and sample:
                    raise CanError("Missing ACK")
                if transmitting and field != "ack" and sample != driven:
                    if driven and field in {"id", "rtr", "ide"}:
                        transmitting = False
                        self.arbitration_losses += 1
                    else:
                        raise CanError(f"Bit error at {field}")
                if transmitting and index == flip_bit:
                    raise CanError(f"Injected bit error at {field}")
                field = reader.send(sample)
            except StopIteration as end:
                result = end.value
            except CanError:
                await self._error(transmitting, field == "ack")
                raise
            index += 1

        self.bus.last_end = get_sim_time()
        if transmitting:
            self.counters.tec = max(0, self.counters.tec - 1)
        else:
            self.last_received = result
            self.counters.rec = min(127, max(0, self.counters.rec - 1))
            if frame is not None:
                raise CanError("Lost arbitration")
        return result
