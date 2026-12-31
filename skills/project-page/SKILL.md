---
name: project-page
description: Build, update or publish an interactive HTML page of a KiCad project - function model, block diagram, schematic, layout viewer, 3D view, parts and cost. Use when the user wants a project page, a design page or interactive HTML of a board, or asks whether such a page still matches the design.
---

# Project page

`export_project_page` (tool set `fab`) writes what is the same for every board:
schematic, layout, 3D view, parts and cost. You write what needs judgement: what
the board does, a function model, a block diagram. `help("export_project_page")`
has the arguments and data formats.

## Update an existing page

1. Run `export_project_page(check_only=True)`, with the page's `out_dir` and
   `bom_csv` if they are not the default ones.
2. Export the sections in `out_of_date`. The tool never changes `index.html`.
3. The tool does not know the sections you wrote. When the schematic or layout
   changed, compare them with the design again (step 4 below).
4. Test, then publish (steps 5 and 6 below).

A page made without this tool has no `viewer/page.js`. Compare it with the design
by hand and do not export into its folder.

## Make a new page

### 1. Understand the board

Read the project's requirements and notes, then the netlist
(`load_toolset(["sch", "fab"])`, `export(kind="netlist")`, `trace_net`). Decide which
behaviour is worth an interactive model: switch positions, signal paths, modes,
a control loop. Leave the model out when the board has none, and say so.

### 2. Export

Set the project with `set_project`, then run `export_project_page`.

- Do what `warnings` says, for example refill the zones.
- `counts["3d"]["plain_box"]` lists the parts without a 3D model. Give the ones
  that people will recognise (connectors, switches, transformers) a shape in
  `shapes`, with sizes from the datasheet or the footprint.
- Parts and cost need a priced BOM from `enrich_bom_with_sourcing`. Ask for the
  number of boards when it is not known. Prices carry a quote date and a
  currency, and are without VAT and shipping; keep that note on the page.

### 3. Write the project sections in `index.html`

- Fill `<p id="about">` with two sentences on what the board does.
- Put each new `<section id="...">` at the comment `Project sections`, with a
  link in `<nav class="toc">`. Use the page's colours (`var(--fg)`,
  `var(--accent)`, ...) so that light and dark both work.
- Take connector order, pin numbers, LED positions, labels and colours from the
  board and schematic, never from memory or an older drawing. `BOARD` in
  `viewer/board.js` has the parts with their positions; reading positions from
  it keeps a drawing right after the next layout change.
- Insert text that comes from the board with `textContent`, never as HTML.
- Keep large data in its own file and load it with `<script src>`. `fetch` does
  not work when the page is opened from disk.

### 4. Compare the model with the netlist

Do this for **every** state, not for one example. For each switch position or
mode, follow the path pin by pin in the netlist and compare it with what the
page shows: which pins are joined, the direction of the arrows, which LED is
lit. Compare drawings of a panel or connector with the layout seen from that
side; a view from the back is mirrored. Tell the user which states you compared.

### 5. Test in a browser

```bash
uv run --no-project python "${CLAUDE_SKILL_DIR}/scripts/check_page.py" "<page folder>" "<folder for screenshots>"
```

It opens the page from disk in headless Edge or Chrome at desktop and phone
width, light and dark. It fails on a script error, an empty section or sideways
overflow, and waits for the content instead of a fixed time. Then **look at the
four screenshots**: the script cannot see a wrong or ugly drawing.

It does not click anything. Test the states of your model with a small script
that calls the model's own functions, and compare them with step 4. Check the
schematic on the screenshots: a page opened from disk shows it in the browser's
own PDF viewer. A hosted page draws it with pdf.js, which this script does not
test.

### 6. Publish

Before anything leaves this computer, tell the user what the page will contain:

- the part fields in `part_fields`, and every schematic sheet with its notes and
  title block;
- the 3D models in `own_models`: a vendor's model may not allow redistribution.
  To leave one out, remove it from the footprint in a copy of the project and
  give the part a shape;
- file paths, names of people or internal notes in the sections you wrote:
  remove them.

Wait for the user's agreement before you publish to a page that other people
can already open.

With an artifact connector, read its own rules first, then publish `index.html`
and every file in `viewer/` with the same relative paths. A hosted page cannot
embed a PDF, so keep the pdf.js viewer. To update a published page, read its
live version first, keep changes made there, and keep its sharing setting.
Ask the user to look at the schematic on the hosted page.

Without a connector, give the user the path of `index.html`. The page opens from
disk; pdf.js and three.js need an internet connection.

## Report

Name the sections, the date of the data, the states you compared with the
netlist, the parts shown as plain boxes, and what you did not check.
