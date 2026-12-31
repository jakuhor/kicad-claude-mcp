"""Two-dimensional static field calculation of trace impedance.

Finite volumes on a graded rectangular grid, fine at the copper corners. The
capacitance per length is found twice, with the dielectrics and with air:
Z = 1 / (c * sqrt(C * C_air)). Half of the cross section is enough because every
geometry is symmetric about x = 0. Lossless, smooth copper, rectangular traces.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

EPS0 = 8.8541878128e-12
C0 = 299792458.0
GROWTH = 1.5                        # cell to cell on the coarse grid
FIRST = 1 / 128                     # coarse cell at a copper corner, of the smallest dimension


@dataclass(frozen=True)
class Section:
    """Cross section of one trace, or of a pair driven in opposite phase. In mm."""

    width: float
    height: float                   # dielectric between the trace and the plane below
    er: float
    copper: float
    pair_gap: float | None = None   # gap between the traces of a pair
    pour_gap: float | None = None   # trace edge to the ground pour on the same layer
    mask: float = 0.0               # solder mask over laminate, trace and pour
    mask_er: float = 3.8
    top_height: float | None = None  # dielectric above the trace, to a second plane
    top_er: float | None = None


def _cells(length: float, first: float, both: bool) -> list[float]:
    """Cell sizes over `length`, growing from `first` away from one end or both."""
    part = length / 2 if both else length
    n = max(1, math.ceil(math.log(1 + part * (GROWTH - 1) / first) / math.log(GROWTH) - 1e-9))
    sizes = [GROWTH ** i for i in range(n)]
    scale = part / sum(sizes)
    sizes = [s * scale for s in sizes]
    return sizes + sizes[::-1] if both else sizes


def _axis(points: list[float], fine: set[float], first: float) -> list[float]:
    """Grid lines through `points`, with small cells at those in `fine`."""
    lines = [points[0]]
    for a, b in zip(points, points[1:]):
        size = min(first, (b - a) / 2)
        cells = _cells(b - a, size, a in fine and b in fine)
        if b in fine and a not in fine:
            cells.reverse()
        for c in cells:
            lines.append(lines[-1] + c)
        lines[-1] = b
    return lines


def _halved(lines: list[float]) -> list[float]:
    return sorted(lines + [(a + b) / 2 for a, b in zip(lines, lines[1:])])


def _grid(s: Section) -> tuple[list[float], list[float]]:
    """The coarse grid lines."""
    left = s.pair_gap / 2 if s.pair_gap else 0.0
    right = left + (s.width if s.pair_gap else s.width / 2)
    reach = 12 * max(s.height + (s.top_height or s.height), s.width, s.pair_gap or 0, s.pour_gap or 0)
    first = min(s.height, s.width, s.pair_gap or 9e9, s.pour_gap or 9e9) * FIRST
    xs = {0.0: False, right: True, right + reach: False}
    if left:
        xs[left] = True
    if s.pour_gap:
        xs[right + s.pour_gap] = True
    top = s.height + s.copper
    ys = {0.0: False, s.height: True, top: True}
    if s.top_height:
        ys[top + s.top_height] = False
    else:
        ys[top + reach] = False
        if s.mask:
            ys[s.height + s.mask] = ys[top + s.mask] = True
            sides = [right + s.mask, left - s.mask] + ([right + s.pour_gap - s.mask] if s.pour_gap else [])
            for x in sides:
                if 0 < x < right + (s.pour_gap or reach):
                    xs.setdefault(x, True)
    def axis(points):
        merged: list[float] = []
        for p in sorted(points):
            if not merged or p - merged[-1] > 1e-6:      # equal but for rounding
                merged.append(p)
        return _axis(merged, {p for p in merged if points[p]}, first)
    return axis(xs), axis(ys)


def _capacitance(s: Section, xs: list[float], ys: list[float], air: bool) -> float:
    """Capacitance per metre of one trace; the other conductors are at 0 V."""
    nx, ny = len(xs), len(ys)
    left = s.pair_gap / 2 if s.pair_gap else 0.0
    right = left + (s.width if s.pair_gap else s.width / 2)
    pour = right + s.pour_gap if s.pour_gap else math.inf
    bottom, top = s.height, s.height + s.copper
    tol = 1e-7

    def er(x: float, y: float) -> float:
        if air:
            return 1.0
        if y < bottom:
            return s.er
        if s.top_height:
            return s.top_er or s.er if y > top else (s.er + (s.top_er or s.er)) / 2
        near = left - s.mask < x < right + s.mask or x > pour - s.mask
        return s.mask_er if s.mask and y < (top if near else bottom) + s.mask else 1.0

    # Conductance of every link between two nodes: east[k] to k + 1, north[k] to k + nx.
    n = nx * ny
    east, north = [0.0] * n, [0.0] * n
    for j in range(ny - 1):
        dy = ys[j + 1] - ys[j]
        ym = (ys[j] + ys[j + 1]) / 2
        for i in range(nx - 1):
            dx = xs[i + 1] - xs[i]
            e = er((xs[i] + xs[i + 1]) / 2, ym) / 2
            k = j * nx + i
            east[k] += e * dy / dx
            east[k + nx] += e * dy / dx
            north[k] += e * dx / dy
            north[k + 1] += e * dx / dy

    volt: list[float | None] = [None] * n
    for j, y in enumerate(ys):
        at_copper = bottom - tol <= y <= top + tol
        for i, x in enumerate(xs):
            if at_copper and left - tol <= x <= right + tol:
                volt[j * nx + i] = 1.0
            elif (j in (0, ny - 1) or i == nx - 1 or (s.pair_gap and i == 0)
                  or (at_copper and x >= pour - tol)):
                volt[j * nx + i] = 0.0
    x = _solve(east, north, volt, nx)
    return EPS0 * (1 if s.pair_gap else 2) * sum(
        g * (x[k] - x[k + step]) ** 2 for links, step in ((east, 1), (north, nx))
        for k, g in enumerate(links) if g)


def _solve(east: list[float], north: list[float], volt: list[float | None], nx: int) -> list[float]:
    """Node voltages: conjugate gradients, preconditioned by a modified
    incomplete Cholesky factorization."""
    n = len(volt)
    number = [-1] * n
    free = [k for k in range(n) if volt[k] is None]
    for u, k in enumerate(free):
        number[k] = u
    m = len(free)                    # index m is a dummy that stays 0
    diag, rhs = [0.0] * m, [0.0] * m
    link: list[list] = [[], [], [], []]   # west, south, east, north as (weight, unknown)
    for u, k in enumerate(free):
        for side, (g, o) in enumerate(((east[k - 1] if k % nx else 0.0, k - 1),
                                       (north[k - nx] if k >= nx else 0.0, k - nx),
                                       (east[k], k + 1), (north[k], k + nx))):
            diag[u] += g
            v = volt[o] if g else 0.0
            if g and v is None:
                link[side].append((g, number[o]))
            else:
                rhs[u] += g * (v or 0.0)
                link[side].append((0.0, m))
    wg, wi = map(list, zip(*link[0]))
    sg, si = map(list, zip(*link[1]))
    eg, ei = map(list, zip(*link[2]))
    ng, ni = map(list, zip(*link[3]))
    inv = [0.0] * (m + 1)
    for u in range(m):
        a, b = wi[u], si[u]
        d = diag[u]
        if wg[u]:
            d -= wg[u] * inv[a] * (wg[u] + 0.97 * ng[a])
        if sg[u]:
            d -= sg[u] * inv[b] * (sg[u] + 0.97 * eg[b])
        inv[u] = 1 / d
    x, r = [0.0] * m, rhs
    p = [0.0] * (m + 1)
    z = [0.0] * (m + 1)
    old = start = 0.0
    lower = list(zip(wg, wi, sg, si, inv))
    upper = list(zip(range(m), eg, ei, ng, ni, inv))[::-1]
    whole = list(zip(diag, wg, wi, sg, si, eg, ei, ng, ni))
    for step in range(400):
        for u, (g1, a, g2, b, d) in enumerate(lower):
            z[u] = (r[u] + g1 * z[a] + g2 * z[b]) * d
        for u, g1, a, g2, b, d in upper:
            z[u] += (g1 * z[a] + g2 * z[b]) * d
        new = sum(map(float.__mul__, r, z))
        start = start or new
        if new <= 1e-10 * start:     # energy error, relative to the first step
            break
        beta = new / old if old else 0.0
        p = [a + beta * b for a, b in zip(z, p)]
        q = [d * v - g1 * p[a] - g2 * p[b] - g3 * p[c] - g4 * p[e]
             for v, (d, g1, a, g2, b, g3, c, g4, e) in zip(p, whole)]
        alpha = new / sum(map(float.__mul__, p, q))
        x = [a + alpha * b for a, b in zip(x, p)]
        r = [a - alpha * b for a, b in zip(r, q)]
        old = new
    else:
        raise RuntimeError("the field calculation did not converge")
    return [x[number[k]] if v is None else v for k, v in enumerate(volt)]


def _ohms(s: Section, xs: list[float], ys: list[float]) -> float:
    z = 1 / (C0 * math.sqrt(_capacitance(s, xs, ys, False) * _capacitance(s, xs, ys, True)))
    return 2 * z if s.pair_gap else z


def coarse_ohms(s: Section) -> float:
    """Impedance on the coarse grid only, about 1 % low. For a first search."""
    return _ohms(s, *_grid(s))


def impedance(s: Section) -> dict:
    """Impedance (differential for a pair) in ohms, from two nested grids.

    The error falls about four times when every cell is halved, so a third of
    the last change is added. `error_ohms` is that correction: a cautious
    estimate of what the grid leaves, not of the material data.
    """
    if min(s.width, s.height, s.er, s.copper, s.mask_er) <= 0 or s.mask < 0:
        raise ValueError("width, heights, copper thickness and permittivity must be positive")
    if any(v is not None and v <= 0 for v in (s.pair_gap, s.pour_gap, s.top_height, s.top_er)):
        raise ValueError("gaps and heights must be positive")
    xs, ys = _grid(s)
    coarse = _ohms(s, xs, ys)
    xs, ys = _halved(xs), _halved(ys)
    fine = _ohms(s, xs, ys)
    step = (fine - coarse) / 3
    return {"ohms": fine + step, "error_ohms": abs(step), "coarse_ohms": coarse, "fine_ohms": fine,
            "nodes": [len(xs), len(ys)],
            "smallest_cell_mm": min(b - a for a, b in [*zip(xs, xs[1:]), *zip(ys, ys[1:])])}


def solve_width(s: Section, target_ohms: float, tolerance_ohms: float = 0.1) -> tuple[Section, dict]:
    """The section with the width for `target_ohms`, starting at `s.width`."""
    def search(s: Section, z: Callable[[Section], float], tolerance: float) -> Section:
        slope = -0.5 * target_ohms                  # dZ / d ln(width), corrected on the way
        last = None
        for _ in range(12):
            now = z(s)
            if abs(now - target_ohms) <= tolerance:
                return s
            u = math.log(s.width)
            if last and abs(u - last[0]) > 1e-9:
                slope = min((now - last[1]) / (u - last[0]), -0.05 * target_ohms)
            last = (u, now)
            width = s.width * math.exp(max(-1.0, min(1.0, (target_ohms - now) / slope)))
            if not 0.02 <= width <= 20:
                raise ValueError(f"target {target_ohms} ohm needs a width outside 0.02 - 20 mm "
                                 f"(at {s.width:.3f} mm it is {now:.1f} ohm)")
            s = replace(s, width=width)
        raise ValueError(f"no width found for {target_ohms} ohm (last: {s.width:.3f} mm, {now:.1f} ohm)")

    s = search(s, coarse_ohms, 0.01 * target_ohms)
    found: dict = {}

    def full(s: Section) -> float:
        found.update(impedance(s))
        return found["ohms"]

    return search(s, full, tolerance_ohms), found
