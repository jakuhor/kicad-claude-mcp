"""Design review: power tree and connectivity."""

from __future__ import annotations

import pytest

from kicad_claude.adapters import power_review as pr


def _comp(ref, value, lib="Device:R", dnp=False):
    prop = ' (property (name "dnp"))' if dnp else ""
    lib_name, part = lib.split(":")
    return (f'(comp (ref "{ref}") (value "{value}") (footprint "")'
            f' (libsource (lib "{lib_name}") (part "{part}") (description ""))'
            f' (fields){prop})')


def _net(code, name, *nodes):
    body = " ".join(
        f'(node (ref "{r}") (pin "{n}")' + (f' (pinfunction "{f}_{n}")' if f else "")
        + f' (pintype "{t}"))'
        for r, n, f, t in nodes)
    return f'(net (code "{code}") (name "{name}") {body})'


def _netlist(tmp_path):
    comps = [
        _comp("U1", "BUCK1", "Regulator_Switching:BUCK1"),
        _comp("U2", "LDO1", "Regulator_Linear:LDO1"),
        _comp("U3", "LDO2", "Regulator_Linear:LDO2"),
        _comp("L1", "10u", "Device:L"),
        _comp("L2", "2.2u", "Device:L", dnp=True),
        _comp("R1", "100k"), _comp("R2", "20k"),       # U1 FB divider
        _comp("R3", "100k"), _comp("R4", "47k"),       # U1 EN divider
        _comp("R5", "10k"),                            # U1 PG pull-up
        _comp("C1", "10u", "Device:C"), _comp("C2", "22u", "Device:C"),
        _comp("C3", "1u", "Device:C"),
        _comp("J1", "IN", "Connector:J"), _comp("J2", "OUT", "Connector:J"),
    ]
    nets = [
        _net(1, "VIN", ("J1", "1", "", "passive"), ("U1", "1", "VIN", "power_in"),
             ("R3", "1", "", "passive"), ("C1", "1", "", "passive")),
        _net(2, "GND", ("J1", "2", "", "passive"), ("U1", "2", "GND", "power_in"),
             ("R2", "2", "", "passive"), ("R4", "2", "", "passive"),
             ("C1", "2", "", "passive"), ("C2", "2", "", "passive"),
             ("C3", "2", "", "passive"), ("U2", "2", "GND", "power_in"),
             ("U3", "2", "GND", "power_in")),
        _net(3, "Net-(U1-SW)", ("U1", "3", "SW", "output"), ("L1", "1", "", "passive")),
        _net(4, "+5V", ("L1", "2", "", "passive"), ("R1", "1", "", "passive"),
             ("C2", "1", "", "passive"), ("U2", "1", "IN", "power_in"),
             ("R5", "1", "", "passive"), ("L2", "1", "", "passive")),
        _net(5, "Net-(U1-FB)", ("U1", "4", "FB", "input"), ("R1", "2", "", "passive"),
             ("R2", "1", "", "passive")),
        _net(6, "Net-(U1-EN)", ("U1", "5", "EN", "input"), ("R3", "2", "", "passive"),
             ("R4", "1", "", "passive")),
        _net(7, "PG_5V", ("U1", "6", "PG", "open_collector"), ("R5", "2", "", "passive"),
             ("U2", "3", "EN", "input")),
        _net(8, "+3V3", ("U2", "4", "OUT", "power_out"), ("C3", "1", "", "passive"),
             ("J2", "1", "", "passive")),
        _net(9, "+5V_F", ("L2", "2", "", "passive"), ("U3", "1", "IN", "power_in")),
        _net(10, "unconnected-(U3-EN-Pad3)", ("U3", "3", "EN", "input")),
        _net(11, "+1V8", ("U3", "4", "OUT", "power_out"), ("J2", "2", "", "passive")),
    ]
    text = f'(export (version "E") (components {" ".join(comps)}) (nets {" ".join(nets)}))'
    p = tmp_path / "t.net"
    p.write_text(text, encoding="utf-8")
    return p


@pytest.mark.parametrize("text,value", [
    ("4k7", 4700.0), ("10k", 1e4), ("100n", 1e-7), ("2.2u", 2.2e-6),
    ("0R", 0.0), ("49.9", 49.9), ("1M", 1e6), ("49k9", 49900.0), ("abc", None),
    # OP-16: notations KiCAD's simulator reads that the parser used to miss.
    ("10 µF", 1e-5), ("10µF", 1e-5), ("10 μF", 1e-5), ("10μF", 1e-5),
    ("2.2Meg", 2.2e6), ("2.2MEG", 2.2e6), ("4,7k", 4700.0), ("0,1uF", 1e-7),
    ("0.1uF, 50V", 1e-7), ("0.1uF,50V", 1e-7), ("100nF 50V", 1e-7), ("47 nF 50 V", 4.7e-8),
    ("78 182", 78182.0), ("1 000 000", 1e6), ("4.7Ω", 4.7), ("4.7Ω", 4.7),
    ("10 ohm", 10.0), ("10kohm", 1e4), ("100nf", 1e-7), ("1fF", 1e-15), ("-5", -5.0),
    ("10k 1%", 1e4), ("1,5", 1.5),
    ("1,000", None),   # decimal comma or thousands separator: not guessed
    ("DNP", None), ("", None),
])
def test_parse_value(text, value):
    got = pr.parse_value(text)
    assert got == pytest.approx(value) if value is not None else got is None


def test_power_tree(tmp_path):
    nl = pr.parse_netlist(_netlist(tmp_path))
    assert nl.pins["U1"][0].name == "VIN"  # `_<pin>` suffix stripped
    r = pr.analyze(nl, vref={"U1": 0.8})
    regs = {x["name"]: x for x in r["regulators"]}
    assert set(regs) == {"U1", "U2", "U3"}

    u1 = regs["U1"]
    assert u1["topology"] == "switching" and u1["inductor"]["ref"] == "L1"
    assert (u1["input_net"], u1["output_net"]) == ("VIN", "+5V")
    assert u1["enable"]["state"] == "divider_from_input"
    div = u1["feedback"]["divider"]
    assert (div["top"], div["bottom"]) == ("R1", "R2") and div["ratio"] == pytest.approx(6.0)
    assert u1["vout"] == {"value": pytest.approx(4.8), "vref": 0.8, "vref_source": "caller"}
    assert u1["power_good"]["state"] == "pulled_up" and u1["power_good"]["pullup"] == ["R5"]

    u2 = regs["U2"]
    assert u2["topology"] == "linear"
    assert u2["enable"] == {"state": "driven", "net": "PG_5V", "by": ["U1.PG"]}
    assert r["sequencing"] == [{"regulator": "U2", "enabled_by": ["U1.PG"]}]

    rules = {(f["rule"], f["ref"]) for f in r["findings"]}
    assert ("PT-EN-FLOAT", "U3") in rules
    assert ("PT-DNP-LINK", "U3") in rules           # +5V_F only via DNP L2
    assert ("PT-CIN", "U3") in rules and ("PT-COUT", "U3") in rules
    assert ("PT-VOUT-VREF", "U1") not in rules       # Vref given
    assert r["counts"]["error"] == 1

    root = r["tree"][0]
    assert root["rail"] == "VIN" and root["connectors"] == ["J1"]
    five = root["regulators"][0]["output"]
    assert five["rail"] == "+5V"
    assert [c["regulator"] for c in five["regulators"]] == ["U2"]
    linked = five["linked"][0]
    assert linked["rail"] == "+5V_F" and linked["via"] == {"ref": "L2", "value": "2.2u", "dnp": True}
    assert linked["regulators"][0]["output"]["rail"] == "+1V8"


def test_vout_needs_vref(tmp_path):
    r = pr.analyze(pr.parse_netlist(_netlist(tmp_path)))
    u1 = next(x for x in r["regulators"] if x["name"] == "U1")
    assert u1["vout"] is None
    assert any(f["rule"] == "PT-VOUT-VREF" and f["ref"] == "U1" for f in r["findings"])


def test_analyze_power_tree_tool(tmp_path):
    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.review import design as review

    mcp = FastMCP("t")
    review.register(mcp)
    res = mcp._tool_manager.get_tool("analyze_power_tree").fn(
        netlist_path=str(_netlist(tmp_path)), include_details=False)
    assert isinstance(res["regulators"][0]["input_caps"], int)
    assert "note" in res


# ---- review_connectivity --------------------------------------------------- #

from kicad_claude.adapters import connectivity_review as cr  # noqa: E402


def _cr_netlist(tmp_path):
    comps = [
        _comp("J1", "IN", "Connector:J"),
        _comp("Q1", "PFET", "Device:Q_PMOS"),
        _comp("U1", "MCU", "MCU:MCU"),
        _comp("U2", "EEPROM", "Memory_EEPROM:24LC02"),
        _comp("U3", "EEPROM", "Memory_EEPROM:24LC02"),
        _comp("U4", "SENSOR", "Sensor:S"),
        _comp("L1", "BEAD", "Device:FerriteBead", dnp=True),
        _comp("R1", "4k7"), _comp("C1", "100n", "Device:C"),
    ]
    nets = [
        _net(1, "VIN", ("J1", "1", "", "passive"), ("Q1", "1", "S", "passive")),
        _net(2, "+3V3", ("Q1", "2", "D", "passive"), ("U1", "1", "VDD", "power_in"),
             ("U2", "1", "VCC", "power_in"), ("U3", "1", "VCC", "power_in"),
             ("R1", "1", "", "passive"), ("C1", "1", "", "passive"),
             ("L1", "1", "", "passive"), ("U2", "3", "A0", "input")),
        _net(3, "GND", ("J1", "2", "", "passive"), ("U1", "2", "GND", "power_in"),
             ("U2", "2", "GND", "power_in"), ("U3", "2", "GND", "power_in"),
             ("C1", "2", "", "passive"), ("U3", "3", "A0", "input"),
             ("U4", "2", "GND", "power_in")),
        _net(4, "SDA", ("U1", "3", "I2C1_SDA", "bidirectional"),
             ("U2", "4", "SDA", "bidirectional"), ("U3", "4", "SDA", "bidirectional"),
             ("R1", "2", "", "passive")),
        _net(5, "SCL", ("U1", "4", "I2C1_SCL", "output"),
             ("U2", "5", "SCL", "input"), ("U3", "5", "SCL", "input")),
        _net(6, "+3V3_S", ("L1", "2", "", "passive"), ("U4", "1", "VDD", "power_in")),
        _net(7, "INT", ("U4", "3", "~{INT}", "open_collector"), ("U1", "5", "PA0", "input")),
        _net(8, "unconnected-(U1-VDDA-Pad6)", ("U1", "6", "VDDA", "power_in")),
    ]
    text = f'(export (version "E") (components {" ".join(comps)}) (nets {" ".join(nets)}))'
    p = tmp_path / "c.net"
    p.write_text(text, encoding="utf-8")
    return p


def test_connectivity_review(tmp_path):
    r = cr.analyze(pr.parse_netlist(_cr_netlist(tmp_path)))
    rules = {(f["rule"], f["ref"]) for f in r["findings"]}
    # +3V3 sourced from the connector through Q1's S-D channel
    u1 = next(x for x in r["power_pins"] if x["ref"] == "U1")
    assert u1["rail_sources"]["+3V3"] == "via Q1 from VIN"
    assert ("CR-PWR-NC", "U1") in rules                 # VDDA unconnected
    assert ("CR-PWR-DNP", "U4") in rules                # only via DNP L1
    assert ("CR-DEC-NONE", "U4") in rules
    assert not any(f["rule"] == "CR-PWR-UNSRC" for f in r["findings"])
    assert not any(f["rule"] == "CR-DEC-NONE" and f["ref"] == "U1" for f in r["findings"])
    assert ("CR-OD-PULL", "U4") in rules                # ~{INT} without pull-up
    assert ("CR-I2C-PULLUP", "U1,U2,U3") in rules       # SCL has none
    # U2/U3 same part, different A0 strap -> no conflict
    assert not any(f["rule"] == "CR-I2C-ADDR" for f in r["findings"])
    bus = r["i2c_buses"][0]
    assert bus["pullups"]["SDA"][0]["ref"] == "R1"
    straps = {d["ref"]: d["address_pins"] for d in bus["devices"]}
    assert straps["U2"] == {"A0": "+3V3"} and straps["U3"] == {"A0": "gnd"}


def test_connectivity_i2c_conflict(tmp_path):
    p = _cr_netlist(tmp_path)
    p.write_text(p.read_text(encoding="utf-8").replace(
        '(node (ref "U2") (pin "3") (pinfunction "A0_3") (pintype "input"))', ""),
        encoding="utf-8")
    text = p.read_text(encoding="utf-8").replace(
        '(node (ref "U3") (pin "3")', '(node (ref "U2") (pin "3") (pinfunction "A0_3") '
        '(pintype "input")) (node (ref "U3") (pin "3")')
    p.write_text(text, encoding="utf-8")
    r = cr.analyze(pr.parse_netlist(p), ("i2c",))
    assert any(f["rule"] == "CR-I2C-ADDR" and f["ref"] == "U2,U3" for f in r["findings"])
    assert set(r) == {"i2c_buses", "findings", "counts", "specs_used"}


def test_review_connectivity_tool(tmp_path):
    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.review import design as review

    mcp = FastMCP("t")
    review.register(mcp)
    fn = mcp._tool_manager.get_tool("review_connectivity").fn
    res = fn(checks=["power_pins"], netlist_path=str(_cr_netlist(tmp_path)))
    assert "power_pins" in res and "i2c_buses" not in res
    with pytest.raises(ValueError):
        fn(checks=["bogus"], netlist_path=str(_cr_netlist(tmp_path)))


def _cap_nl(tmp_path, fp, volt):
    p = tmp_path / "cap.net"
    p.write_text(
        '(export (version "E") (components '
        f'(comp (ref "C1") (value "10u") (footprint "{fp}")'
        ' (libsource (lib "Device") (part "C") (description ""))'
        f' (fields (field (name "Voltage") "{volt}")))) (nets '
        + _net(1, "+12V", ("C1", "1", "", "passive")) + " "
        + _net(2, "GND", ("C1", "2", "", "passive")) + "))", encoding="utf-8")
    return pr.parse_netlist(p)


def test_derating_profiles_caps(tmp_path):
    from kicad_claude.adapters import derating

    v = {"+12V": (12.0, "c")}
    # electrolytic 25 V at 12 V = 48 %: passes commercial (80 %) and military (60 %)
    elco = _cap_nl(tmp_path, "Capacitor_THT:CP_Radial_D5.0mm", "25V")
    for prof in derating.PROFILE_NAMES:
        r = cr.analyze(elco, ("cap_voltage",), volts=v, profile=prof)
        assert r["cap_voltage"]["checked"][0]["family"] == "electrolytic"
        assert r["findings"] == [], prof
    # tantalum 20 V at 12 V = 60 %: commercial 80 % passes, military 50 % fails
    tant = _cap_nl(tmp_path, "Capacitor_Tantalum_SMD:CP_EIA-3528-21_Kemet-B", "20V")
    assert cr.analyze(tant, ("cap_voltage",), volts=v)["findings"] == []
    mil = cr.analyze(tant, ("cap_voltage",), volts=v, profile="military")["findings"]
    assert [(f["rule"], f["severity"]) for f in mil] == [("CR-CAP-DERATE", "warning")]
    assert "military profile, tantalum" in mil[0]["message"]
    # an explicit cap_derating overrides the profile
    assert cr.analyze(tant, ("cap_voltage",), volts=v, profile="military",
                      cap_derating=0.9)["findings"] == []
    with pytest.raises(ValueError):
        cr.analyze(tant, ("cap_voltage",), volts=v, profile="space")


def test_derating_profiles_ic_abs(tmp_path):
    nl = _cap_nl(tmp_path, "", "")
    nl.components["U9"] = {"ref": "U9", "value": "IC", "fields": {}}
    nl.pins["U9"] = [pr.Pin("U9", "1", "VIN", "power_in", "+12V")]
    specs = {"U9": {"mpn": "IC9", "pdf": {"file": "ic9.pdf"},
                    "absolute_max": {"VIN": {"max": 14, "unit": "V", "page": 3}}}}
    v = {"+12V": (12.0, "c")}           # 86 % of 14 V
    com = cr.analyze(nl, ("pin_abs_max",), specs=specs, volts=v)["findings"]
    assert com == []                    # commercial 90 %
    mil = cr.analyze(nl, ("pin_abs_max",), specs=specs, volts=v, profile="military")
    assert [f["rule"] for f in mil["findings"]] == ["CR-PIN-DERATE"]


def _budget(tmp_path, specs=None, sleep_states=None):
    from kicad_claude.adapters import part_ratings

    nl = pr.parse_netlist(_netlist(tmp_path))
    pt = pr.analyze(nl, vref={"U1": 0.8}, rail_voltages={"VIN": 12, "+3V3": 3.3})
    return part_ratings.check(nl, pt, specs or {}, {"+3V3": 0.5}, sleep_states=sleep_states)


def test_power_budget_two_regulator_chain(tmp_path):
    b = _budget(tmp_path)["power_budget"]
    u1_in = 4.8 * 0.5 / (0.85 * 12)
    assert b["regulators"]["U2"]["iin"] == pytest.approx(0.5)            # linear
    assert b["regulators"]["U1"]["iin"] == pytest.approx(u1_in, rel=1e-3)
    assert b["input"]["VIN"] == pytest.approx(u1_in, rel=1e-3)
    assert b["total_input_w"] == pytest.approx(12 * u1_in, rel=1e-3)
    assert b["regulator_loss_w"] == pytest.approx(1.5 * 0.5 + 2.4 * 0.15 / 0.85, rel=1e-3)
    rails = {r["rail"]: r for r in b["rails"]}
    assert rails["+3V3"]["power_w"] == pytest.approx(1.65)


def test_sleep_current_divider_and_ldo_iq(tmp_path):
    specs = {"U2": {"mpn": "LDO1", "electrical": {"IQ": {"typ": 50e-6, "unit": "A", "page": 4}}}}
    sc = _budget(tmp_path, specs)["sleep_current"]
    items = {x["ref"]: x for x in sc["items"]}
    assert items["R1"]["current_a"] == pytest.approx(4.8 / 120e3, rel=1e-3)   # FB divider
    assert items["R3"]["current_a"] == pytest.approx(12 / 147e3, rel=1e-3)    # EN divider
    assert items["U2"]["current_a"] == pytest.approx(50e-6)
    assert "U1: no Iq extracted" in sc["nodata"]
    vin = 12 / 147e3 + (4.8 / 120e3 + 50e-6) * 4.8 / (0.85 * 12)
    assert sc["input"]["VIN"] == pytest.approx(vin, rel=1e-3)
    # U1 off in sleep: its output rail and everything below is at 0 V
    off = _budget(tmp_path, specs, {"U1": "off"})["sleep_current"]
    assert "+5V" in off["rails_off"] and "R1" not in {x["ref"] for x in off["items"]}
    assert "U1: no I_shdn extracted" in off["nodata"]


def test_unsourced_rail_names_a_mistyped_output(tmp_path):
    # a module's LDO output typed power_in sources the rail: one finding per
    # part and net, naming the pin to fix (AIRDOS05 vs kicad-happy, 2026-11-12)
    comps = [_comp("U16", "BT_MODULE"), _comp("U15", "LVL")]
    nets = [_net(1, "+1.8V", ("U16", "A5", "MLDO_OUT", "power_in"),
                 ("U16", "A17", "VDD_IO", "power_in"), ("U16", "B18", "VDD_IO", "power_in"),
                 ("U15", "1", "VCCA", "power_in")),
            _net(2, "GND", ("U16", "G1", "GND", "power_in"), ("U15", "2", "GND", "power_in"))]
    p = tmp_path / "u.net"
    p.write_text(f'(export (version "E") (components {" ".join(comps)}) (nets {" ".join(nets)}))',
                 encoding="utf-8")
    r = cr.analyze(pr.parse_netlist(p))
    un = [f for f in r["findings"] if f["rule"] == "CR-PWR-UNSRC"]
    assert [f["ref"] for f in un] == ["U15", "U16"]
    assert all("U16.MLDO_OUT looks like the source" in f["message"] for f in un)
    assert "MLDO_OUT, VDD_IO on +1.8V" in un[1]["message"]


def test_mpn_left_over_from_a_part_swap(tmp_path):
    """OP-57: J4 became an etherCON (Value, footprint) but kept the RJ45's
    MPN; generic values and matching MPNs pass."""
    from kicad_claude.adapters import connectivity_review as crv

    nl = pr.Netlist()

    def part(ref, value, fp, mpn, lib="Connector:RJ45_Shielded"):
        nl.components[ref] = {"ref": ref, "value": value, "footprint": fp, "lib_id": lib,
                              "fields": {"MPN": mpn, "Manufacturer": "Amphenol"}}

    part("J4", "NE8FBH", "Connector_Neutrik:Neutrik_NE8FBH", "RJHSE-5380")
    part("J5", "NE8FBH", "Connector_Neutrik:Neutrik_NE8FBH", "NE8FBH")
    part("J6", "RJ45_Shielded", "Connector_RJ:RJ45_Amphenol_RJHSE538X", "RJHSE-5380")
    part("J7", "Conn_01x04", "Connector_JST:JST_XH_B4B-XH-A", "1935161",
         lib="Connector_Generic:Conn_01x04")
    part("U1", "TLV76133", "Package_TO_SOT_SMD:SOT-223-3_TabPin2", "TLV76133DCYR",
         lib="Regulator_Linear:TLV76133")
    part("R1", "10k", "Resistor_SMD:R_0603_1608Metric", "RC0603FR-0710KL", lib="Device:R")
    findings: list = []
    out = crv.check_part_fields(nl, findings)
    assert [f["ref"] for f in findings] == ["J4"]
    assert findings[0]["rule"] == "CR-MPN-STALE" and "Amphenol" in findings[0]["message"]
    assert out == {"checked": 2, "stale": ["J4"], "variant": []}  # U1: Value is its symbol name
    assert "part_fields" in crv.CHECKS


def test_mpn_of_another_variant_than_the_value(tmp_path):
    """OP-63: the etherCON's Value and footprint said -LED1, the MPN -LED."""
    from kicad_claude.adapters import connectivity_review as crv

    nl = pr.Netlist()

    def part(ref, value, fp, mpn, lib="x:generic"):
        nl.components[ref] = {"ref": ref, "value": value, "footprint": fp, "lib_id": lib,
                              "fields": {"MPN": mpn}}

    part("J4", "NE8FBH-C5-LED1", "MADI:NE8FBH-C5-LED1", "NE8FBH-C5-LED")
    part("J5", "NE8FBH-C5-LED1", "MADI:J", "NE8FBH-C5-LED", lib="MADI:NE8FBH-C5-LED1")
    part("D1", "TPD1E01B04", "Diode_SMD:D_0402_1005Metric", "TPD1E01B04DPYR")   # reel suffix
    part("U1", "LM358DR (dual)", "Package_SO:SOIC-8", "LM358DR")                # a note
    part("J6", "NE8FBH-C5-LED1", "MADI:NE8FBH-C5-LED1", "NE8FBH-C5-LED1")
    findings: list = []
    out = crv.check_part_fields(nl, findings)
    assert out["variant"] == ["J4", "J5"] and out["stale"] == []
    assert {f["rule"] for f in findings} == {"CR-MPN-VARIANT"}
    assert "footprint" in findings[0]["message"] and "footprint" not in findings[1]["message"]
