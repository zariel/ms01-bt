"""Checks the MT7922 driver's firmware chunking against Linux btmtk."""

from __future__ import annotations

import pytest

from ms01_bt.mediatek import PacketFlag, chunk_flags


@pytest.mark.parametrize(
    ('size', 'expected'),
    [
        (1, [(0, 1, PacketFlag.START)]),
        (250, [(0, 250, PacketFlag.START)]),
        (251, [(0, 250, PacketFlag.START), (250, 1, PacketFlag.END)]),
        (500, [(0, 250, PacketFlag.START), (250, 250, PacketFlag.END)]),
        (
            700,
            [(0, 250, PacketFlag.START), (250, 250, PacketFlag.CONTINUE), (500, 200, PacketFlag.END)],
        ),
    ],
)
def test_chunk_flags(size: int, expected: list) -> None:
    assert chunk_flags(size) == expected
