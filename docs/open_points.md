# Open points

The one live queue for this server. **Only open items live here.**

- A new field report or gap goes in as a new item at the end, with the next
  free number (numbers are never reused).
- When an item is done, delete it from this file and describe the finished
  capability in `README.md` (the capability, not the history — git keeps
  that).
- Mark decisions taken with the user *(decided, date)* so they are not
  re-asked.

---

Field test 3, 2026-11-16: JH_LED_control rebuilt from `requirements.md`:
schematic, placement and pours, no routing
(`source_repo/test_board_v3/hardware`). All its server items (OP-37 …
OP-39) are done (README). Checked: KiCAD's DRC is right not to flag C11 /
C12 / R15 / C17 beside the ESP32-C6-MINI-1: its courtyard is T-shaped (the
antenna keep-out above the module), and they sit in the notches beside the
body that only the courtyard's bounding box covers (`list_footprints` now
says `courtyard_is_box: false`).

---

Field test 4, 2026-11-17: add a `Mouser` field (Mouser part number) to every
symbol of `~/github/JH_LED_control/hardware`, cost-optimise its BOM and swap
U1. All its server items (OP-40 … OP-44) are done (README).

---

IPC review, 2026-11-19 *(decided)*: no "IPC Class 3 verdict". Class 3 is a
fab acceptance class (IPC-6012 / IPC-A-600) ordered from the fab, not a
layout property; findings say "design margin for Class 3", never
"compliant". IPC values are cited by section and table, not copied in bulk.

## OP-47 — IPC class presets (annular ring, holes)

Add presets to `src/kicad_claude/data/fab_presets.json` for IPC-2221 / 2222
producibility level B with Class 2 and Class 3 ring targets (e.g.
`ipc_class2_level_b`, `ipc_class3_level_b`): `min_via_annular_width`,
`min_via_diameter` / `min_via_drill`, `min_through_hole_diameter`,
`min_hole_to_hole`, `min_clearance`, with `source` naming the standard and
section. No code: `DFM-RING` / `DFM-DRILL` and DRC enforce them. Description
says "design margin", not acceptance. Values need the user's copy of the
standard to verify before they ship.

---

Field report 2026-11-21: pre-layout review of `czechonetwo/MADI_coax_cat5`
(its `docs/tooling_issues.md`). All its server items (OP-48 … OP-51) are done
(README).

Capacitor curves (`fetch_cap_curves`) come over plain HTTP, no browser automation
*(decided, 2026-11-21)*. No source for a fetcher: TDK and Würth block automated
clients, Yageo has curves only as images, Vishay has no curve tool.

---

Field report 2026-11-21, part 2 (MADI `docs/tooling_issues.md` items 5 and 6):
its server items (OP-53, OP-54) are done (README).

Field reports 2026-12-30 (the DC load board and `czechonetwo/MADI_coax_cat5`):
OP-61 … OP-77 are done (README).

OP-78 … OP-80 are done (README): all sheets of a dielectric in `analyze_emc`, and
KiCadRoutingTools in place of Freerouting.
