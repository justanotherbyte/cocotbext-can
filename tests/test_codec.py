from itertools import product

import pytest

from cocotbext.can import (
    FD_LENGTHS,
    BitTiming,
    CanError,
    Frame,
    Reception,
    decode,
    encode,
)


@pytest.mark.parametrize(
    ("frame", "iso", "wire"),
    [
        (Frame(0x123), True, "000100100011000001001101000010110001111111111"),
        (
            Frame(0x1234567, extended=True, remote=True, dlc=8),
            True,
            "00000110010001111010001010110011110010000101100110010001111111111",
        ),
        (
            Frame(0x123, fd=True, brs=True),
            True,
            "00010010001100101000001000011111001101100011001001111111111",
        ),
        (
            Frame(0x1234567, extended=True, fd=True, brs=True),
            False,
            "00000110010001111010001010110011101010000011101000101100010010111111111111",
        ),
        (
            Frame(0x123, bytes(range(24)), fd=True, brs=True),
            True,
            (
                "000100100011001010110000010000010000010010000010100000100110000011"
                "000001001010000011100000101110000100000100100100001010000011011000011"
                "000001011010000111000001111100001000001001000100010010000100110001010"
                "00001101010001011000010111000001001100001010001000010001011111111111"
            ),
        ),
    ],
)
def test_reference(frame: Frame, iso: bool, wire: str) -> None:
    assert [bit.value for bit in encode(frame, iso=iso)] == list(map(int, wire))
    assert decode(map(int, wire), iso=iso) == Reception(frame, False)


@pytest.mark.parametrize("code", range(16))
def test_dlc(code: int) -> None:
    for extended, iso, brs, esi in product((False, True), repeat=4):
        identifier = 0x1FFFFFFF if extended else 0
        frame = Frame(
            identifier,
            b"\xff" * FD_LENGTHS[code],
            extended=extended,
            fd=True,
            brs=brs,
            esi=esi,
        )
        assert frame.dlc == code
        bits = [bit.value for bit in encode(frame, iso=iso)]
        bits[-9] = 0
        assert decode(bits, iso=iso) == Reception(frame, True)
    for remote in (False, True):
        frame = Frame(0, bytes(0 if remote else min(code, 8)), remote=remote, dlc=code)
        assert decode(bit.value for bit in encode(frame)).frame == frame


@pytest.mark.parametrize(
    "field",
    [
        "sof",
        "stuff",
        "fixed",
        "parity",
        "count",
        "crc",
        "crc_delimiter",
        "ack_delimiter",
        "eof",
        "data",
    ],
)
def test_corruption(field: str) -> None:
    bits = encode(Frame(0, bytes(12), fd=True))
    values = [bit.value for bit in bits]
    values[next(i for i, b in enumerate(bits) if b.field == field)] ^= 1
    with pytest.raises(CanError):
        decode(values)


def test_invalid() -> None:
    for make in (
        lambda: Frame(-1),
        lambda: Frame(2048),
        lambda: Frame(1 << 29, extended=True),
        lambda: Frame(0, bytes(9)),
        lambda: Frame(0, bytes(11), fd=True),
        lambda: Frame(0, remote=True, fd=True),
        lambda: Frame(0, b"a", remote=True),
        lambda: Frame(0, brs=True),
        lambda: Frame(0, esi=True),
        lambda: Frame(0, dlc=1),
        lambda: Frame(0, dlc=16),
        lambda: BitTiming(0),
        lambda: BitTiming(1, 1),
    ):
        with pytest.raises(ValueError):
            make()
    bits = [b.value for b in encode(Frame(0))]
    for bad in (bits[:-1], bits + [1], [2]):
        with pytest.raises(CanError):
            decode(bad)
