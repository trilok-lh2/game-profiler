"""Game data formats and negative fixtures for the rule-based splitter."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import embedded_data
import game_metrics as gm


GRID = """    "########",
    "#..x...#",
    "#..#...#",
    "#...@..#",
    "########",
"""
RECORDS = """    {name: "coin", x: 2, y: 7},
    {name: "door", x: 4, y: 3},
    {name: "exit", x: 1, y: 4},
    {name: "flag", x: 8, y: 1},
"""
XPM = """/* XPM */
static const char *sprite[] = {
"4 2 2 1",
". c None",
"# c #101010",
".##.",
"#..#"
};
"""


class TestPayloadRules(unittest.TestCase):
    def test_numeric_density_threshold_and_comments(self):
        source = (
            b"\t{ 12,      2,\t3 }  \r\n"  # 6 of 8 after excluding whitespace
            b"{1,   2, 3}\r\n"            # 5 of 7
            b"-1.2,0xFF,+2e-3,\r\n"
            b"a12345,b67890\r\n"
            b",,,,,,,,,\r\n"
            b"/*\r\n123,456,789,\r\n*/\r\n"
            b"// 123,456,789,\r\n"
            b"123,456, // note\r\n"
        )
        self.assertEqual(embedded_data.payload_rows(source, "cpp"), ({"numeric density": {1, 3}}, {}))
        lua_comment = b"--[=[\n123,456,789,\n]=]\n"
        self.assertEqual(embedded_data.payload_rows(lua_comment, "lua"), ({}, {}))

    def test_numeric_density_takes_precedence_and_initializer_covers_other_rows(self):
        source = b"int points[] = {1,\n2,\n3,\n4,\n5};\n"
        self.assertEqual(embedded_data.payload_rows(source, "c"), (
            {"numeric density": {2, 3, 4}, "numeric initializer": {1, 5}}, {},
        ))

    def test_multiple_payload_formats_share_one_source_file(self):
        source = (
            "const levelLayout = [\n" + GRID + "];\n"
            "const objectSpawns = [\n" + RECORDS + "];\n"
            'const icon = "data:image/png;base64,iVBORw0KGgo' + "A" * 64 + '";\n'
            "const overworldPalette = [0x000000, 0xff0000, 0x00ff00, 0xffffff, 0x101010, 0x303030];\n"
            "function step() { score += 1; }\n"
        )
        rows, review = embedded_data.payload_rows(source.encode(), "js")
        self.assertEqual({key: len(value) for key, value in rows.items()}, {
            "ASCII tile grid": 5, "literal game records": 4, "inline image data URI": 1, "named numeric table": 1,
        })
        self.assertEqual(len(set.union(*rows.values())), 11)
        self.assertNotIn(len(source.splitlines()), set.union(*rows.values()))
        self.assertFalse(review)

    def test_grid_shaped_strings_without_map_context_remain_source(self):
        source = "const help = [\n" + GRID + "];\n"
        self.assertEqual(embedded_data.payload_rows(source.encode(), "js"), ({}, {}))
        quoted = "const help = `\nconst levelLayout = [\n" + GRID + "];\n`;\n"
        self.assertEqual(embedded_data.payload_rows(quoted.encode(), "js"), ({}, {}))

    def test_records_containing_calls_or_math_stay_in_source(self):
        for expression in ("nextX()", "1 + 2"):
            source = "const objectSpawns = [\n" + RECORDS.replace("x: 2", f"x: {expression}") + "];\n"
            self.assertEqual(embedded_data.payload_rows(source.encode(), "js"), ({}, {}))

    def test_stage_coordinates_computed_from_state_are_review_only(self):
        source = "const objectSpawns = [\n" + RECORDS.replace("y: ", "y: floor - ") + "];\n"
        self.assertEqual(embedded_data.payload_rows(source.encode(), "js"),
                         ({}, {"computed placement records": {2, 3, 4, 5}}))

    def test_xpm_requires_complete_dimensions_and_palette(self):
        rules, _ = embedded_data.payload_rows(XPM.encode(), "h")
        self.assertEqual(rules, {"XPM image": {3, 4, 5, 6, 7}})
        corrupt = XPM.replace("#..#", "@..#")
        self.assertEqual(embedded_data.payload_rows(corrupt.encode(), "h"), ({}, {}))

    def test_only_active_draw_calls_land_in_review(self):
        calls = "".join(f"glDrawElements(GL_TRIANGLES, 3, GL_UNSIGNED_INT, &Indices[{i}]);\n" for i in range(12))
        data, review = embedded_data.payload_rows((calls + "/*\n" + calls + "*/\n").encode(), "cpp")
        self.assertEqual(data, {})
        self.assertEqual(review, {"repeated draw calls": set(range(1, 13))})

    def test_packed_tile_hex_requires_a_complete_literal(self):
        valid = 'local tiles = hexdata("' + "af" * 32 + '")'
        self.assertEqual(embedded_data.payload_rows(valid.encode(), "lua")[0], {"packed tile bytes": {1}})
        odd = valid.replace('")', 'f")')
        self.assertEqual(embedded_data.payload_rows(odd.encode(), "lua")[0], {})

    def test_cartridge_like_source_inside_a_string_is_not_extra_data(self):
        raw = b"-- script: lua\nlocal text = [[\n-- <TILES>\n-- 000:aabbccdd\n-- </TILES>\n]]\n"
        self.assertEqual(embedded_data.cartridge_visual_rows(raw), set())


class TestDataEvidence(unittest.TestCase):
    def test_classify_reports_counted_ranges_provenance_and_standalone_locations(self):
        mesh = "\n".join((
            "static const GLfloat positions[] = {",
            "  1.0f, 2.0f, 3.0f,",
            "",
            "  4.0f, 5.0f, 6.0f,",
            "};",
            "static const GLint indices[] = {",
            "  0,1,0,",
            "};",
            "void draw(void) {",
            "  glVertexPointer(3, GL_FLOAT, 0, positions);",
            "  glDrawElements(GL_TRIANGLES, 3, GL_UNSIGNED_INT, indices);",
            "}",
        ))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src-graphics").mkdir()
            (root / "src/mesh.c").write_text(mesh, encoding="utf-8")
            (root / "src-graphics/mesh.blend").write_bytes(b"BLENDER-v257\0")
            (root / "logo.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" inkscape:version="1.2"/>',
                encoding="utf-8",
            )
            with patch.object(gm, "_scc", return_value=[("src/mesh.c", "C", 11), ("logo.svg", "SVG", 1)]):
                report = gm.report(gm.classify(root))
                scoped = gm.report(gm.classify(root, versioned={"src/mesh.c", "logo.svg"}))

        item = report["file_evidence"][0]
        self.assertEqual((item["path"], item["loc"], item["data_loc"]), ("src/mesh.c", 8, 3))
        self.assertEqual(item["data_evidence"][0]["line_ranges"], [[2, 2], [4, 4], [7, 7]])
        self.assertEqual(item["data_evidence"][0]["loc"], 3)
        self.assertIn("75%", item["data_evidence"][0]["reason"])
        self.assertEqual(item["data_provenance"][0]["kind"], "indexed_mesh")
        self.assertIsNone(item["data_provenance"][0]["producer"])
        self.assertEqual(item["data_provenance"][0]["line_ranges"], [[2, 2], [4, 4]])
        self.assertEqual(item["data_source_candidates"][0]["path"], "src-graphics/mesh.blend")
        self.assertNotIn("data_source_candidates", scoped["file_evidence"][0])
        standalone = report["standalone_data_evidence"][0]
        self.assertEqual((standalone["path"], standalone["data_loc"], standalone["scope"]), ("logo.svg", 1, "file"))
        self.assertEqual(standalone["provenance"]["producer"], "Inkscape")
        self.assertEqual((report["total_loc"], report["data_loc"]), (12, 4))

    def test_multiple_types_and_commented_bindings(self):
        code = b'''static const unsigned char icon[] = {
0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
};
static const int finesine[] = {
12,24,36,48,
};
static const GLfloat positions[] = {
1.0f, 2.0f, 3.0f,
};
// glVertexPointer(3, GL_FLOAT, 0, positions);
// glDrawElements(GL_TRIANGLES, 3, GL_UNSIGNED_INT, indices);
'''
        rules, _ = embedded_data.payload_rows(code, "c")
        self.assertEqual(
            [(entry["kind"], entry["line_ranges"]) for entry in embedded_data.provenance(code, "c", rules)],
            [("raster_image", [[2, 2]]), ("math_lookup_table", [[5, 5]])],
        )


@unittest.skipUnless(shutil.which("scc"), "scc not installed")
class TestDataIntegration(unittest.TestCase):
    def test_numeric_density_counts_short_source_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "level.lua").write_text("local points = {\n  123,456,789,\n}\n", encoding="utf-8")
            report = gm.report(gm.classify(root))
        self.assertEqual((report["total_loc"], report["data_loc"], report["handwritten_loc"]), (3, 1, 2))
        self.assertEqual(report["file_evidence"][0]["data_rules"], {"numeric density": 1})

    def test_data_format_accounting_and_reject_unrelated_extensions(self):
        files = {
            "main.tscn": '[gd_scene format=3]\n\n[node name="Main" type="Node2D"]\n',
            "thing.tres": '[gd_resource format=3]\n[resource]\nvalue = 7\n',
            "mixed.tscn": '[gd_scene format=3]\n[sub_resource type="GDScript"]\nscript/source = "func f(): pass"\n',
            "stage.tmx": '<?xml version="1.0"?>\n<map version="1.0">\n<!-- note -->\n</map>\n',
            "tiles.tsx": '<tileset tilewidth="8" tileheight="8" name="tiles"/>\n',
            "App.tsx": 'export function App() { return <span/>; }\n',
            "random.dat": "obj=code word standing alone\n",
            "random.tab": "field\tvalue\n",
            "simutrans/config/simuconf.tab": "# header\nwidth=17\n",
            "simutrans/text/en.tab": "# translator\nEnglish\nMenu\nMenu\n",
            "src/simutrans/game.c": "int count = 0;\n",
            "themes.src/test.dat": "Obj=menu\n# palette\nname=Example\n",
            "cart.lua": "-- script: lua\nfunction TIC() end\n-- <TILES>\n-- 000:aabbccddeeff\n-- </TILES>\n"
                        "-- <MAP1>\n-- 001:001122ab\n-- </MAP1>\n-- <TILES>\n-- 000:aabbccddeeff\n",
            "vendor/picture.h": XPM,
            "sprite.h": XPM,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for rel, text in files.items():
                file = root / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8")
            report = gm.report(gm.classify(root))
        self.assertEqual(report["total_loc"], sum(report[f"{bucket}_loc"] for bucket in gm.BUCKETS))
        self.assertEqual(report["standalone_game_data"], {
            "Godot scene": {"files": 1, "loc": 2}, "Godot resource": {"files": 1, "loc": 3},
            "Tiled map": {"files": 1, "loc": 3}, "Tiled tileset": {"files": 1, "loc": 1},
            "Simutrans configuration": {"files": 1, "loc": 1}, "Simutrans translation": {"files": 1, "loc": 3},
            "Simutrans object definitions": {"files": 1, "loc": 2},
        })
        evidence = {entry["path"]: entry for entry in report["file_evidence"]}
        self.assertEqual(evidence["cart.lua"]["data_rules"], {"TIC-80 visual data": 2})
        self.assertEqual(evidence["cart.lua"]["data_evidence"][0]["line_ranges"], [[4, 4], [7, 7]])
        self.assertEqual(evidence["cart.lua"]["data_provenance"][0]["producer"], "TIC-80 project serializer")
        self.assertEqual(evidence["cart.lua"]["loc"], 1)
        self.assertEqual(evidence["sprite.h"]["data_rules"], {"XPM image": 5})
        self.assertEqual((evidence["vendor/picture.h"]["bucket"], evidence["vendor/picture.h"]["data_loc"]),
                         ("third_party", 0))
