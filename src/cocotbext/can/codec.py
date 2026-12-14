from collections.abc import Generator, Iterable
from dataclasses import dataclass
from typing import NamedTuple

FD_LENGTHS = (*range(9), 12, 16, 20, 24, 32, 48, 64)


@dataclass(frozen=True, slots=True)
class Frame:
    identifier: int
    data: bytes = b""
    extended: bool = False
    remote: bool = False
    fd: bool = False
    brs: bool = False
    esi: bool = False
    dlc: int | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.identifier < 1 << (29 if self.extended else 11):
            raise ValueError("Identifier out of range")
        if not isinstance(self.data, bytes):
            raise TypeError("Payload must be bytes")
        if self.remote and (self.fd or self.data):
            raise ValueError("Remote frames require Classical CAN and no payload")
        if not self.fd and (self.brs or self.esi):
            raise ValueError("BRS and ESI require CAN FD")

        size = len(self.data)
        code = self.dlc
        if code is None:
            code = FD_LENGTHS.index(size) if self.fd else size
            object.__setattr__(self, "dlc", code)
        if not 0 <= code <= 15:
            raise ValueError("DLC out of range")
        if not self.remote and size != (FD_LENGTHS[code] if self.fd else min(code, 8)):
            raise ValueError("Payload length does not match DLC")


class Bit(NamedTuple):
    field: str
    value: int


class Reception(NamedTuple):
    frame: Frame
    acknowledged: bool


class CanError(ValueError):
    pass


def _bits(field: str, value: int, width: int) -> list[Bit]:
    return [Bit(field, value >> i & 1) for i in reversed(range(width))]


def _crc(bits: list[Bit], width: int, iso: bool = False) -> list[Bit]:
    polynomial = {15: 0x4599, 17: 0x1685B, 21: 0x102899}[width]
    top = 1 << (width - 1)
    register = top if iso else 0
    for _, value in bits:
        feedback = bool(register & top) ^ bool(value)
        register = (register << 1) & (2 * top - 1)
        if feedback:
            register ^= polynomial
    return _bits("crc", register, width)


def _stuff(bits: list[Bit], fd: bool) -> list[Bit]:
    wire: list[Bit] = []
    last, run = -1, 0
    for index, bit in enumerate(bits):
        wire.append(bit)
        run = run + 1 if bit.value == last else 1
        last = bit.value
        if run == 5 and (not fd or index + 1 < len(bits)):
            last, run = 1 - last, 1
            wire.append(Bit("stuff", last))
    return wire


def encode(frame: Frame, *, iso: bool = True) -> list[Bit]:
    base = frame.identifier >> 18 if frame.extended else frame.identifier
    bits = [Bit("sof", 0), *_bits("id", base, 11)]
    if frame.extended:
        bits += [Bit("srr", 1), Bit("ide", 1), *_bits("id", frame.identifier, 18)]
    bits.append(Bit("rrs" if frame.fd else "rtr", int(frame.remote)))
    if not frame.extended:
        bits.append(Bit("ide", 0))
    bits.append(Bit("fdf", int(frame.fd)))
    if frame.extended or frame.fd:
        bits.append(Bit("reserved", 0))
    if frame.fd:
        bits += [Bit("brs", int(frame.brs)), Bit("esi", int(frame.esi))]
    bits += _bits("dlc", frame.dlc or 0, 4)
    for byte in frame.data:
        bits += _bits("data", byte, 8)

    if frame.fd:
        wire = _stuff(bits, True)
        count = (len(wire) - len(bits)) % 8
        gray = count ^ (count >> 1)
        check = (
            _bits("count", gray, 3) + [Bit("parity", gray.bit_count() % 2)]
            if iso
            else []
        )
        check += _crc(wire + check, 17 if len(frame.data) <= 16 else 21, iso)
        for index, bit in enumerate(check):
            if index % 4 == 0:
                wire.append(Bit("fixed", 1 - wire[-1].value))
            wire.append(bit)
    else:
        wire = _stuff(bits + _crc(bits, 15), False)

    return (
        wire
        + [Bit("crc_delimiter", 1), Bit("ack", 1), Bit("ack_delimiter", 1)]
        + [Bit("eof", 1)] * 7
    )


class _Header:
    last, run, length = -1, 0, 0

    def read(self, field: str, width: int = 1) -> Generator[str, int, int]:
        result = 0
        for _ in range(width):
            if self.run == 5:
                if (yield "stuff") == self.last:
                    raise CanError("Stuff error")
                self.last, self.run = 1 - self.last, 1
                self.length += 1
            value = yield field
            self.run = self.run + 1 if value == self.last else 1
            self.last = value
            self.length += 1
            result = result * 2 + value
        return result


def _receive(iso: bool) -> Generator[str, int, Reception]:
    header = _Header()
    read = header.read
    if (yield from read("sof")):
        raise CanError("Expected dominant SOF")
    identifier = yield from read("id", 11)
    remote = yield from read("rtr")
    extended = yield from read("ide")
    if extended:
        if not remote:
            raise CanError("Invalid SRR")
        identifier = identifier << 18 | (yield from read("id", 18))
        remote = yield from read("rtr")

    fd = yield from read("fdf")
    if fd and remote:
        raise CanError("Invalid RRS")
    if (extended or fd) and (yield from read("reserved")):
        raise CanError("Invalid reserved bit")
    brs = esi = 0
    if fd:
        brs = yield from read("brs")
        esi = yield from read("esi")
    dlc = yield from read("dlc", 4)
    data = bytearray()
    if not remote:
        for _ in range(FD_LENGTHS[dlc] if fd else min(dlc, 8)):
            data.append((yield from read("data", 8)))

    frame = Frame(
        identifier,
        bytes(data),
        bool(extended),
        bool(remote),
        bool(fd),
        bool(brs),
        bool(esi),
        dlc,
    )
    ack = False
    crc_error = False
    for field, expected in encode(frame, iso=iso)[header.length :]:
        value = yield "skip_ack" if crc_error and field == "ack" else field
        if field == "ack_delimiter" and crc_error:
            raise CanError("Invalid CRC")
        if field == "crc" and value != expected:
            crc_error = True
        elif field == "ack":
            ack = not value
        elif value != expected:
            raise CanError(f"Invalid {field} bit")
    return Reception(frame, ack)


def decode(values: Iterable[int], *, iso: bool = True) -> Reception:
    reader = _receive(iso)
    field = next(reader)
    result: Reception | None = None
    for value in values:
        if result is not None:
            raise CanError("Trailing bits after EOF")
        if value not in (0, 1):
            raise CanError("Expected a binary sample")
        try:
            field = reader.send(value)
        except StopIteration as end:
            result = end.value
    if result is None:
        raise CanError(f"Truncated frame at {field}")
    return result
