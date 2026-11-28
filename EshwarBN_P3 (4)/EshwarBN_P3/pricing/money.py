"""Integer-only money helpers. All amounts are minor units (cents/paise)."""


def pct(amount: int, bps: int) -> int:
    """amount * bps/10000, rounded half-up, integers only."""
    return (amount * bps + 5000) // 10000


def spread(total: int, weights: list[int]) -> list[int]:
    """Split `total` across lines proportionally to `weights`, losing nothing.

    Largest-remainder method; remainder ties go to the LAST line, so
    1000 over three equal lines is [333, 333, 334]. sum(result) == total.
    Zero-weight lines never receive anything.
    """
    n = len(weights)
    big_w = sum(weights)
    if total == 0 or big_w == 0:
        return [0] * n
    base = [total * w // big_w for w in weights]
    rem = [total * w % big_w for w in weights]
    left = total - sum(base)
    for i in sorted(range(n), key=lambda i: (-rem[i], -i))[:left]:
        base[i] += 1
    return base
