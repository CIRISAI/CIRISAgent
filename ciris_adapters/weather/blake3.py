"""BLAKE3, the hash that names the blocks of the forecast on IPFS, with numpy.

Python has none of its own yet. Written after the paper (https://github.com/BLAKE3-team/BLAKE3-specs): the text is cut
into chunks of 1,024 bytes, which are hashed beside each other, and then joined two by two to one hash.
"""

from typing import Any, List

_IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
_PERMUTATION = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_CHUNK, _BLOCK = 1024, 64
_START, _END, _PARENT, _ROOT = 1, 2, 4, 8
_COLUMNS = ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15))
_DIAGONALS = ((0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14))


def _compress(np: Any, values: Any, words: Any, counters: Any, lengths: Any, flags: Any) -> Any:
    """One step for many inputs at once: ``values`` is (n, 8), ``words`` (n, 16)."""
    n = len(values)
    state = np.empty((16, n), dtype=np.uint32)
    state[:8] = values.T
    for i in range(4):
        state[8 + i] = _IV[i]
    state[12], state[13], state[14], state[15] = counters & 0xFFFFFFFF, counters >> 32, lengths, flags
    block: List[Any] = [words[:, i] for i in range(16)]

    def turn(x: Any, by: int) -> Any:
        return (x >> np.uint32(by)) | (x << np.uint32(32 - by))

    for _ in range(7):
        for k, (a, b, c, d) in enumerate((*_COLUMNS, *_DIAGONALS)):
            state[a] += state[b] + block[2 * k]
            state[d] = turn(state[d] ^ state[a], 16)
            state[c] += state[d]
            state[b] = turn(state[b] ^ state[c], 12)
            state[a] += state[b] + block[2 * k + 1]
            state[d] = turn(state[d] ^ state[a], 8)
            state[c] += state[d]
            state[b] = turn(state[b] ^ state[c], 7)
        block = [block[i] for i in _PERMUTATION]
    return (state[:8] ^ state[8:]).T


def blake3(data: bytes) -> bytes:
    """The 32 bytes that name ``data``."""
    import numpy as np

    count = max(1, -(-len(data) // _CHUNK))
    text = np.frombuffer(data.ljust(count * _CHUNK, b"\0"), dtype="<u4").reshape(count, 16, 16).astype(np.uint32)
    sizes = np.full(count, _CHUNK, dtype=np.int64)
    sizes[-1] = len(data) - (count - 1) * _CHUNK
    blocks = np.maximum(1, -(-sizes // _BLOCK))
    counters = np.arange(count, dtype=np.uint64)
    values = np.tile(np.array(_IV, dtype=np.uint32), (count, 1))
    with np.errstate(over="ignore"):
        for i in range(int(blocks.max())):
            live = np.nonzero(blocks > i)[0]
            last = blocks[live] == i + 1
            lengths = np.where(last, sizes[live] - i * _BLOCK, _BLOCK).astype(np.uint32)
            flags = np.where(last, _END, 0) | (_START if i == 0 else 0)
            if count == 1:
                flags = flags | np.where(last, _ROOT, 0)
            values[live] = _compress(np, values[live], text[live, i], counters[live], lengths, flags.astype(np.uint32))
        # Joined two by two. The left side is always a full tree, so an odd one at the end waits for the next round.
        while len(values) > 1:
            pairs = len(values) // 2
            words = values[: 2 * pairs].reshape(pairs, 16)
            root = _ROOT if len(values) == 2 else 0
            keys = np.tile(np.array(_IV, dtype=np.uint32), (pairs, 1))
            zeros = np.zeros(pairs, dtype=np.uint64)
            full = np.full(pairs, _BLOCK, dtype=np.uint32)
            joined = _compress(np, keys, words, zeros, full, np.full(pairs, _PARENT | root, dtype=np.uint32))
            values = np.concatenate([joined, values[2 * pairs :]])
    return bytes(values[0].astype("<u4").tobytes())


__all__ = ["blake3"]
