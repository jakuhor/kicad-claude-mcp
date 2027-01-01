---
name: fab-checklist
description: Pre-flight gate for a KiCad board before it goes to a fab - rules, schematic, layout, assembly and parts review, fab export and one FAB-READY / NOT FAB-READY verdict. Use when the user says "ready to order", "send to JLCPCB/PCBWay", "generate gerbers", "export the fab package", "tape out" or "release this revision", or asks whether a board is fab-ready.
---

# Fab checklist

Work the phases in order. `fab_release_gate` gives the final verdict; the phases
before it cover what it cannot see. `help("<tool>")` has the arguments.

## Ground rules

- Close KiCad before a tool writes: the tools refuse while it holds the project.
- The checks do not change the design, with two exceptions: the fab preset
  (phase 1) and the zone refill (phase 3). Say so before you run them.
- Never fix a failure silently. Report it, agree on the fix, then run the phase
  again from its top. `annotate_schematic` and `update_pcb_from_schematic` are
  fixes, not checks.
- EMC, thermal, impedance and current results are first-pass estimates. Say so
  when you quote them.
- Do not commit.

**Waivers.** An ERC or DRC error is waived only by the user, as an exclusion
with a comment in KiCad; it then counts under `exclusions` and no longer blocks.
Any other error is fixed, not waived. A warning is waived with one line in the
report: what it is, and why it is safe to ship. Heuristic findings (phases 2
and 3) may turn out to be false: say what in the design proves it.

## 0. Scope

1. `load_toolset(["pcb", "rules", "review", "emc_si", "datasheets", "sourcing", "fab"])`.
2. `set_project`, `list_boards`, then `set_active_board` when there is more than one
   board. `get_project_state` for the counts.
3. `git status`, so that the package can be traced to a known state.
4. Take these from the project's requirements, and ask once for what is missing:
   fab, layer count and stackup, load per rail in A, input voltages, ambient
   temperature, sides the fab assembles, impedance targets.

## 1. Rules (blocks)

Every later check depends on these.

1. `list_fab_presets`, then `apply_fab_preset(preset=…, dry_run=True)`. When the
   project's rules differ, show the comparison and let the user choose `mode`:
   `project`, `preset` or `stricter`. `preset` can loosen the board's own rules.
   Then run it without `dry_run`.
2. `list_net_classes`: power and high-current nets are not on the default class.
3. `list_drc_rules`: the custom rules the design needs are still there.

## 2. Schematic (blocks)

| Check | Tool | Blocks on |
|---|---|---|
| ERC, annotation | `run_erc` | any error |
| Datasheets | `get_datasheet_specs` | an IC without extracted specs: the limit checks skip it |
| Power | `analyze_power_tree(rail_voltages=…)` | errors |
| Connections | `review_connectivity(rail_voltages=…)` | errors |
| Circuits | `review_circuits(rail_voltages=…)` | confirmed errors |
| Ratings | `review_part_ratings(loads=…, ambient_c=…)` | errors |

## 3. Layout (blocks)

Start with the refill: the copper checks read the filled zones.

| Check | Tool | Blocks on |
|---|---|---|
| DRC, schematic parity | `run_drc(refill_zones=True, schematic_parity=True, summary=True)`, saves the board | any error or parity issue |
| Routing | `list_unrouted(summary=True)` | any open connection |
| Trace current | `analyze_pcb_current_capacity`, `calc_trace_current(current_a=…)` for the width needed | a power trace below its load |
| Impedance | `calc_impedance(kind=…, layer=…, width_mm=…)`: without a dielectric height it reads the board's stackup | a missed target |
| Pair skew | `list_diff_pair_candidates`, `validate_diff_pair_length_match` | skew above the interface's limit |
| Voltage spacing | `check_voltage_spacing(rail_voltages=…)` | errors |
| Decoupling | `validate_decoupling_caps` (distance only) | an IC without a capacitor and without a stated reason |
| Return path | `check_return_path_continuity`, `analyze_ground_coverage` | a confirmed break under a fast signal; name the net |
| Heat | `analyze_board_thermal(loads=…, ambient_c=…)` | errors |
| EMC | `analyze_emc(fsw=…)` | nothing: report it, with hot loops, filtering and ground strategy |

## 4. Assembly, fit and parts (blocks)

1. `review_assembly(dfm_preset=…, assembly_sides=…)`: errors block.
2. Board in an enclosure: `check_panel_fit` for each edge with a wall or panel.
   `export_fit_model` prints a trial fit; `export(kind="step")` goes to the
   enclosure's CAD.
3. `audit_lifecycle`, with `temp_range_c=[…]` when a range is specified: an
   end-of-life part blocks. `check_availability` for the stock of critical parts
   at the build quantity. List each single-source part with a second source, or
   say that there is none.
4. Look at `export(kind="render", options={"side": "top"})`, then `"bottom"`, and
   at `render_board` for the silkscreen. Check against the datasheet or the mating
   part: **orientation and pin 1 of every connector**, polarity marks, parts over
   the board edge, mounting holes. Parts in `without_model` are not in the picture:
   check them in `render_board`. Ask the user to confirm the connectors.

## 5. Export and verdict

1. `export_fab_package`. For assembly also `export_fab_bom(fab=…)`: DNP parts must
   be absent from its files.
2. `analyze_gerbers(preset=…)`, and look at the exported Gerbers in a viewer, or
   ask the user to. Checking the board file does not prove the export.
3. `fab_release_gate(preset=…, loads=…, rail_voltages=…, assembly_sides=…, check_lifecycle=True)`,
   for assembly also with `require_mpn=True`.
4. After any later change, export and run the gate again. It blocks on Gerbers
   older than the board.
5. Part rotation and house-part stock: the user checks them in the fab's order
   preview. No tool here knows the fab's rotations.

## Report

One row per phase: `PASS`, `FAIL` or `WAIVED (reason)`. Below it: revision, date,
fab, stackup, exclusions with their comments, waived warnings, DNP parts, known
issues, checks that did not run. Offer to put this into the project's notes.

Then exactly one verdict:

- **`FAB-READY`**: `fab_release_gate` says so, no blocker from phases 1 to 4 is
  open, and the manual looks in phases 4 and 5 are done.
- **`NOT FAB-READY`**: list the open blockers.

Never soften `NOT FAB-READY` into a maybe.
