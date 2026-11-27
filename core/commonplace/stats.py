"""Success rates with honest intervals, and capped pooling across users."""

from math import sqrt

Z = 1.959964  # 95%


def wilson(successes, n, z=Z):
    """Wilson score interval for a proportion; (nan, nan) when n == 0."""
    if n == 0:
        return float("nan"), float("nan")
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return centre - half, centre + half


def newcombe_diff(s1, n1, s2, n2, z=Z):
    """Interval for p2 - p1 (Newcombe's hybrid score method)."""
    if n1 == 0 or n2 == 0:
        return float("nan"), float("nan"), float("nan")
    p1, p2 = s1 / n1, s2 / n2
    l1, u1 = wilson(s1, n1, z)
    l2, u2 = wilson(s2, n2, z)
    d = p2 - p1
    lo = d - sqrt((p2 - l2) ** 2 + (u1 - p1) ** 2)
    hi = d + sqrt((u2 - p2) ** 2 + (p1 - l1) ** 2)
    return d, lo, hi


def pool(exports, cap=20):
    """Sum per-user counts, capping each user's episodes per (metric, skill, version).

    The cap limits how much any one account can move a result, which is the
    first defence against tampering inside a closed community. Within a capped
    user the success share is kept.
    """
    totals = {}
    for export in exports:
        for row in export.get("rows", []):
            key = (row.get("metric", "-"), row["skill"], row["variant"])
            s, f = row["success"], row["failure"]
            n = s + f
            if n > cap:
                s = round(s * cap / n)
                f = cap - s
            t = totals.setdefault(key, {"success": 0, "failure": 0, "unknown": 0, "users": 0})
            t["success"] += s
            t["failure"] += f
            t["unknown"] += row.get("unknown", 0)
            t["users"] += 1
            for field, hist in row.items():  # histograms a pack declares, e.g. failed tries
                if not isinstance(hist, dict):
                    continue
                done = sum(hist.values())
                scale = min(1.0, cap / done) if done else 1.0  # the same cap on completed episodes
                agg = t.setdefault(field, {})
                for k, v in hist.items():
                    agg[k] = agg.get(k, 0) + v * scale
            setup = t.setdefault("setup", {})
            for trait, on in (export.get("setup") or {}).items():
                setup[trait] = setup.get(trait, 0) + bool(on)
    return totals
