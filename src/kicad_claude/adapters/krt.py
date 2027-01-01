"""KiCadRoutingTools (KRT) runner: routes a `.kicad_pcb` directly, no DSN/SES.

KRT (MIT, https://github.com/drandyhaas/KiCadRoutingTools) needs numpy, scipy,
shapely and a native module, so it runs in its own virtual environment as a
child process, on a copy of the board in a temporary folder. Always with
`--board-rules` (its own defaults ignore the project's net classes) and
`--keep-placement` (else it may move parts).

Location: KRT_DIR, else `<repo>/third_party/KiCadRoutingTools`, with the
environment in its `.venv`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from kicad_claude.adapters import pcb_netlist, sch_io
from kicad_claude.adapters.spice_backends import run_tree

logger = logging.getLogger("kicad-claude.adapters.krt")

VERSION = "0.26.0"          # releases come almost daily; this one is tested
COPPER = ("segment", "via", "arc")


class KrtError(RuntimeError):
    pass


def find_krt() -> tuple[Path, Path]:
    """(KRT folder, Python of its environment); raises when not installed or
    when it is another version than the tested one."""
    env = os.environ.get("KRT_DIR")
    root = (Path(env).expanduser() if env else
            Path(__file__).resolve().parents[3] / "third_party" / "KiCadRoutingTools")
    python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not (root / "py_router" / "autoroute.py").is_file() or not python.is_file():
        raise KrtError(f"KiCadRoutingTools {VERSION} with its .venv not found in {root}. "
                       "Install it as README 'Install' says, or use engine='freerouting'.")
    found = (root / "VERSION").read_text(encoding="utf-8").strip()
    if found != VERSION:
        raise KrtError(f"{root} is KiCadRoutingTools {found}; this server is tested with {VERSION}")
    return root, python


def _run(board: Path, out: Path, timeout: float, *extra: str) -> tuple[dict[str, dict], str]:
    """Run autoroute.py; its `AUTOROUTE_<NAME>: {json}` lines (the last of each
    name) and the log's tail."""
    root, python = find_krt()
    log = out.with_suffix(".log")
    cmd = [str(python), "-X", "utf8", str(root / "py_router" / "autoroute.py"), str(board),
           str(out), "--board-rules", "--keep-placement", *extra]
    logger.info("running KiCadRoutingTools: %s", " ".join(cmd))
    try:
        code = run_tree(cmd, board.parent, timeout, log=log)
    except subprocess.TimeoutExpired as exc:
        raise KrtError(f"KiCadRoutingTools timed out after {timeout:g} s; "
                       "the board is unchanged") from exc
    text = log.read_text(encoding="utf-8", errors="replace")
    if code != 0:
        raise KrtError(f"KiCadRoutingTools failed (exit {code}); the board is unchanged. "
                       f"Log tail: {text[-800:]}")
    found = {}
    for line in text.splitlines():
        name, sep, data = line.partition(": ")
        if sep and name.startswith("AUTOROUTE_") and data.startswith("{"):
            try:
                found[name.removeprefix("AUTOROUTE_").lower()] = json.loads(data)
            except ValueError:
                continue
    return found, text[-1000:]


def _items(tree: list) -> Counter:
    """Every top-level item as (head, text); a zone without its fill."""
    return Counter(
        (sch_io.head_of(n), sch_io.dumps_flat(
            [c for c in n if not sch_io.is_call(c, "filled_polygon")]))
        for n in tree[1:] if isinstance(n, list))


def _named(items: Counter) -> list[str]:
    """'GND on In1.Cu' for zones, the head for any other item."""
    out = set()
    for head, text in items:
        net = re.search(r'\(net "([^"]*)"\)', text)
        layers = re.search(r"\(layers? ([^)]*)\)", text)
        out.add(f"{net[1]} on {layers[1]}".replace('"', "") if head == "zone" and net and layers
                else head)
    return sorted(out)


def _is_locked(text: str) -> bool:
    return "(locked yes)" in text


def compare(before: list, after: list) -> dict:
    """What the router did to the board. Raises when it changed anything but
    unlocked tracks and added zones."""
    a, b = _items(before), _items(after)
    gone, new = a - b, b - a
    bad = Counter({k: n for k, n in gone.items() if k[0] not in COPPER or _is_locked(k[1])})
    bad += Counter({k: n for k, n in new.items() if k[0] not in (*COPPER, "zone")})
    if bad:
        raise KrtError("KiCadRoutingTools changed more than tracks: "
                       f"{', '.join(_named(bad))}. The board is unchanged; "
                       "use engine='freerouting'.")
    return {"zones_added": _named(Counter({k: n for k, n in new.items() if k[0] == "zone"})),
            "tracks_and_vias_added": sum(n for k, n in new.items() if k[0] in COPPER),
            "tracks_and_vias_removed": sum(gone.values())}


def route(pcb_path: Path, *, timeout_seconds: float = 900.0) -> dict:
    """Route a copy of the board: {"tree", "stats", "changes", "stdout_tail"}.

    The caller writes the tree. A board whose plane KRT would redraw is
    refused after its dry run (seconds), before any routing.
    """
    pcb_path = Path(pcb_path)
    pro = pcb_path.with_suffix(".kicad_pro")
    if not pro.is_file():
        raise KrtError(f"{pro} not found: without it KiCadRoutingTools has no design rules to keep")
    before = sch_io.parse_file(pcb_path)
    with tempfile.TemporaryDirectory(prefix="kc-krt-", ignore_cleanup_errors=True) as tmp:
        board, out = Path(tmp) / pcb_path.name, Path(tmp) / "routed" / pcb_path.name
        out.parent.mkdir()
        for src in (pcb_path, pro, pcb_path.with_suffix(".kicad_dru")):
            if src.is_file():
                shutil.copy2(src, board.with_suffix(src.suffix))

        plan = _run(board, out, timeout_seconds, "--dry-run")[0].get("analysis")
        if plan is None:
            raise KrtError("KiCadRoutingTools printed no plan; nothing was routed")
        kept = {tuple(p) for p in plan.get("kept_pours") or []}
        poured = {(z["net_name"], layer) for z in pcb_netlist.pour_outlines(before)
                  for layer in z["layers"]}
        redrawn = [f"{net} on {layer}" for net, layer in plan.get("planes") or []
                   if (net, layer) in poured and (net, layer) not in kept]
        if redrawn:
            raise KrtError(
                f"KiCadRoutingTools would replace existing zones: {', '.join(redrawn)}. It keeps "
                "planes only when each of them covers at least half of the board. Nothing was "
                "routed; extend the zone, or use engine='freerouting'.")

        found, tail = _run(board, out, timeout_seconds)
        if not out.is_file():
            raise KrtError(f"KiCadRoutingTools wrote no board. Log tail: {tail}")
        after = sch_io.parse_file(out)
    summary = found.get("summary", {})
    return {"tree": after, "changes": compare(before, after), "stdout_tail": tail,
            "stats": {k: summary.get(k) for k in ("open", "open_nets", "drc", "steps", "seconds")}}
