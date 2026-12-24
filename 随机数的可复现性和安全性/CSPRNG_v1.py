import math
import operator
import secrets
from contextlib import contextmanager
from dataclasses import dataclass

import numpy as np
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_AES_CHUNK = 65536


def _aes_blocks(state: bytes, count: int) -> bytes:
    key, v = state[:32], state[32:]
    first = (int.from_bytes(v, "big") + 1) % (1 << 128)
    enc = Cipher(algorithms.AES(key), modes.CTR(first.to_bytes(16, "big"))).encryptor()
    return enc.update(bytes(16 * count)) + enc.finalize()


def _aes_update(state: bytes, material: bytes) -> bytes:
    if len(material) != 48:
        raise ValueError("AES-256 requires 48 seed bytes")
    return bytes(a ^ b for a, b in zip(_aes_blocks(state, 3), material))


def _aes_generate(state: bytes, size: int) -> tuple[bytes, bytes]:
    if not 1 <= size <= _AES_CHUNK:
        raise ValueError("AES request must be 1 to 65536 bytes")
    stream = _aes_blocks(state, (size + 15) // 16 + 3)
    return stream[-48:], stream[:size]


def _chacha_context(seed: bytes):
    return Cipher(
        algorithms.ChaCha20(seed, bytes(4) + b"LibsodiumDRG"), None
    ).encryptor()


@contextmanager
def _reader(algorithm):
    if algorithm == "aes":
        state = _aes_update(bytes(48), secrets.token_bytes(48))

        def read_aes(n):
            nonlocal state
            state, block = _aes_generate(state, n)
            return block

        yield read_aes
    elif algorithm == "chacha":
        enc = _chacha_context(secrets.token_bytes(32))
        used = 0

        def read_chacha(n):
            nonlocal used
            if used + n > (1 << 38):
                raise OverflowError("ChaCha20 counter limit exceeded")
            used += n
            return enc.update(bytes(n))

        try:
            yield read_chacha
        finally:
            enc.finalize()
    else:
        raise ValueError("algorithm must be 'aes' or 'chacha'")


def _shape(size):
    if size is None:
        return ()
    dims = size if isinstance(size, (tuple, list)) else (size,)
    if any(isinstance(d, (bool, np.bool_)) for d in dims):
        raise TypeError("dimensions must be integers")
    dims = tuple(operator.index(d) for d in dims)
    if any(d < 0 for d in dims):
        raise ValueError("dimensions must be nonnegative")
    return dims


def _result(values, shape, size):
    values = values.reshape(shape)
    return values[()] if size is None and not shape else values


def _words(read, n):
    out = np.empty(n, dtype=np.uint64)
    step = _AES_CHUNK // 8
    for i in range(0, n, step):
        block = out[i : i + step]
        block[:] = np.frombuffer(read(block.nbytes), dtype=np.uint64)
    return out


def _unit(read, n):
    return (_words(read, n) >> 11).astype(np.float64) * (2.0**-53)


def _standard(read, n):
    m = (n + 1) // 2
    u, v = _unit(read, 2 * m).reshape(2, m)
    radius = np.sqrt(-2.0 * np.log1p(-u))
    angle = 2.0 * np.pi * v
    values = np.empty(2 * m)
    values[::2] = radius * np.cos(angle)
    values[1::2] = radius * np.sin(angle)
    return values[:n]


def _parameters(kind, a, b):
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    if not (np.isfinite(a).all() and np.isfinite(b).all()):
        raise ValueError("parameters must be finite")
    if kind == "uniform" and np.any(b < a):
        raise ValueError("high must be >= low")
    if kind == "normal" and np.any(b < 0):
        raise ValueError("scale must be nonnegative")
    return a, b


def _sample(read, kind, a, b, shape):
    n = math.prod(shape)
    if kind == "normal":
        return np.asarray(a + b * _standard(read, n).reshape(shape))
    u = _unit(read, n).reshape(shape)
    with np.errstate(over="ignore"):
        width = b - a
    if np.isfinite(width).all():
        values = a + width * u
    else:
        values = (1.0 - u) * a + u * b
    return np.asarray(np.clip(values, a, np.nextafter(b, a)))


def _probabilities(p, k, normalize=False):
    if p is None:
        return None
    raw = np.asarray(p)
    weights = np.asarray(raw, dtype=np.float64)
    if weights.shape != (k,) or not np.isfinite(weights).all() or (weights < 0).any():
        raise ValueError("expected one finite nonnegative weight per category")
    maximum = weights.max()
    if maximum == 0:
        raise ValueError("at least one weight must be positive")
    if normalize:
        weights = weights / maximum
    total = weights.sum()
    tol = math.sqrt(np.finfo(float).eps)
    if raw.dtype.kind == "f":
        tol = max(tol, math.sqrt(np.finfo(raw.dtype).eps))
    if not normalize and abs(total - 1.0) > tol:
        raise ValueError("p must sum to 1")
    return weights / total


def _indices(read, k, n, p):
    if p is not None:
        cdf = np.cumsum(p)
        cdf /= cdf[-1]
        return np.searchsorted(cdf, _unit(read, n), side="right")
    limit = (1 << 64) - (1 << 64) % k
    indices = np.empty(n, dtype=np.intp)
    pos = 0
    while pos < n:
        words = _words(read, n - pos)
        if limit < (1 << 64):
            words = words[words < np.uint64(limit)]
        indices[pos : pos + words.size] = words % np.uint64(k)
        pos += words.size
    return indices


def _choose(read, k, n, replace, p):
    if replace:
        return _indices(read, k, n, p)
    if n > (k if p is None else np.count_nonzero(p)):
        raise ValueError("too few choices for sampling without replacement")
    if n == 0:
        return np.empty(0, dtype=np.intp)
    if p is None:
        swaps = {}
        out = np.empty(n, dtype=np.intp)
        for i in range(n):
            last = k - i - 1
            j = int(_indices(read, last + 1, 1, None)[0])
            out[i] = swaps.get(j, j)
            swaps[j] = swaps.get(last, last)
        return out
    left = p.copy()
    out = np.empty(n, dtype=np.intp)
    pos = 0
    while pos < n:
        draws = _indices(read, k, n - pos, left)
        first = np.unique(draws, return_index=True)[1]
        selected = draws[np.sort(first)]
        out[pos : pos + selected.size] = selected
        left[selected] = 0.0
        pos += selected.size
    return out


def _component(spec):
    match spec:
        case ("standard_normal",):
            return "normal", 0.0, 1.0
        case ("normal" | "uniform" as kind, a, b):
            a, b = _parameters(kind, a, b)
            if a.ndim == b.ndim == 0:
                return kind, a, b
    raise ValueError("invalid mixture component")


@dataclass(frozen=True)
class Generator:
    algorithm: str = "aes"

    def __post_init__(self):
        if self.algorithm not in ("aes", "chacha"):
            raise ValueError("algorithm must be 'aes' or 'chacha'")

    def _draw(self, kind, a, b, size):
        a, b = _parameters(kind, a, b)
        shape = np.broadcast_shapes(a.shape, b.shape) if size is None else _shape(size)
        a = np.broadcast_to(a, shape)
        b = np.broadcast_to(b, shape)
        with _reader(self.algorithm) as read:
            values = _sample(read, kind, a, b, shape)
        return _result(values, shape, size)

    def uniform(self, low=0.0, high=1.0, size=None):
        return self._draw("uniform", low, high, size)

    def normal(self, loc=0.0, scale=1.0, size=None):
        return self._draw("normal", loc, scale, size)

    def standard_normal(self, size=None, dtype=np.float64):
        dtype = np.dtype(dtype)
        if dtype not in (np.dtype(np.float32), np.dtype(np.float64)):
            raise TypeError("dtype must be float32 or float64")
        shape = _shape(size)
        with _reader(self.algorithm) as read:
            values = _standard(read, math.prod(shape)).astype(dtype, copy=False)
        return _result(values, shape, size)

    def choice(self, a, size=None, replace=True, p=None):
        if isinstance(a, (int, np.integer)):
            k = operator.index(a)
            values = None
        else:
            values = np.asarray(a)
            if values.ndim != 1:
                raise ValueError("a must be a positive integer or 1D array")
            k = values.size
        if k < 1 or k > np.iinfo(np.intp).max:
            raise ValueError("invalid category count")
        shape = _shape(size)
        p = _probabilities(p, k)
        with _reader(self.algorithm) as read:
            indices = _choose(read, k, math.prod(shape), replace, p)
        return _result(indices if values is None else values[indices], shape, size)

    def mixture(self, components, weights=None, size=None):
        components = [_component(spec) for spec in components]
        if not components:
            raise ValueError("at least one component is required")
        shape = _shape(size)
        n = math.prod(shape)
        p = _probabilities(weights, len(components), normalize=True)
        values = np.empty(n)
        with _reader(self.algorithm) as read:
            labels = _indices(read, len(components), n, p)
            for i, (kind, a, b) in enumerate(components):
                mask = labels == i
                count = np.count_nonzero(mask)
                if count:
                    values[mask] = _sample(read, kind, a, b, (count,))
        return _result(values, shape, size)


def default_rng(algorithm="aes"):
    return Generator(algorithm)


if __name__ == "__main__":
    for algorithm in ("aes", "chacha"):
        rng = default_rng(algorithm)
        print(algorithm)
        print("uniform", rng.uniform(low=-2.5, high=5.0, size=5))
        print("normal", rng.normal(loc=10.0, scale=2.0, size=5))
        print("standard_normal", rng.standard_normal(size=(2, 3)))
        print("choice", rng.choice(["A", "B", "C"], size=10, p=[0.2, 0.3, 0.5]))
        print(
            "mixture",
            rng.mixture(
                components=[("normal", 0.0, 1.0), ("uniform", 3.0, 5.0)],
                weights=[0.7, 0.3],
                size=10,
            ),
        )
