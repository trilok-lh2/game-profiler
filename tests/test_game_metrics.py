#!/usr/bin/env python3
"""File buckets, LoC and people counting of game mode (game_metrics.py)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import ai_evidence
import game_metrics as gm

HAVE_SCC = shutil.which("scc") is not None
CS = "class A {\n  int x;\n  int y;\n}\n"  # 4 code lines


class TreeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tree = Path(self._tmp.name)

    def put(self, path: str, text: str | bytes = CS) -> None:
        p = self.tree / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())

    def unity(self) -> None:
        self.put("ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 2022.3.10f1\n")

    def run_it(self, **kw) -> tuple[gm.Tree, dict[str, tuple[str, str]]]:
        tree = gm.classify(self.tree, ai_header=ai_evidence.credits_ai, **kw)
        return tree, {f.path: (f.bucket, f.rule) for f in tree.files}


@unittest.skipUnless(HAVE_SCC, "scc not installed")
class TestBuckets(TreeCase):
    def test_squirrel_scripts_and_coverage(self) -> None:
        self.put("scripts/game.nut", '// header\n# note\nlocal s = @"// text";\n/* a\nb */\nreturn s;\n')
        self.put("tests/rules.nut", "return true; // test\n")
        self.put("levels/level.tab", b"width=20\n")
        self.put("blob.unknown", b"\x00\x01\x02")
        self.put("local/private.tab", "height=30\n")
        tree, got = self.run_it(versioned={"scripts/game.nut", "tests/rules.nut", "levels/level.tab", "blob.unknown"})
        self.assertEqual(got["scripts/game.nut"][0], gm.HANDWRITTEN)
        rep = gm.report(tree)
        self.assertEqual(rep["total_loc"], 3)
        self.assertEqual(rep["source_by_language"]["Squirrel"]["handwritten"], 3)
        self.assertEqual(rep["test_source_by_bucket"], {"handwritten": {"files": 1, "loc": 1}})
        self.assertEqual(rep["skipped_text_by_extension"], {
            ".tab": {"files": 1, "bytes": 9, "examples": ["levels/level.tab"]},
        })

    def test_bundled_squirrel_preserves_extensions_and_game_scripts(self) -> None:
        for name in ("sqapi.cpp", "sqcompiler.cpp", "sqvm.cpp", "sq_extensions.cpp"):
            self.put(f"src/squirrel/{name}", "int example;\n")
        self.put("src/squirrel/squirrel.h", "/* Copyright (c) 2003 Alberto Demichelis */\nint sq_api;\n")
        self.put("src/sqstdlib/sqstdio.cpp", "int sq_stdio;\n")
        self.put("src/squirrel/demo.nut", "return 1;\n")
        self.put("src/rpg/rules.cpp", "int team;\n")
        self.put("other/squirrel/sqvm.cpp", "int unrelated;\n")
        _, got = self.run_it()
        for path in ("src/squirrel/sqvm.cpp", "src/squirrel/squirrel.h", "src/sqstdlib/sqstdio.cpp"):
            self.assertEqual(got[path], (gm.THIRD_PARTY, "bundled Squirrel runtime source"))
        for path in ("src/squirrel/sq_extensions.cpp", "src/squirrel/demo.nut", "src/rpg/rules.cpp",
                     "other/squirrel/sqvm.cpp"):
            self.assertEqual(got[path][0], gm.HANDWRITTEN)

    def test_every_file_in_one_bucket_and_totals_add_up(self) -> None:
        self.unity()
        self.put("Assets/Scripts/Player.cs")
        self.put("Assets/Plugins/Demigiant/DOTween/Core.cs")
        self.put("Assets/Scripts/Input.g.cs")
        self.put("Library/Cache/x.cs")
        self.put("Library/PackageCache/com.unity.ugui/y.cs")
        tree, got = self.run_it()
        self.assertEqual(got["Assets/Scripts/Player.cs"][0], gm.HANDWRITTEN)
        self.assertEqual(got["Assets/Plugins/Demigiant/DOTween/Core.cs"], (gm.THIRD_PARTY, "known package folder"))
        self.assertEqual(got["Assets/Scripts/Input.g.cs"], (gm.GENERATED, "generated file name"))
        self.assertEqual(got["Library/Cache/x.cs"], (gm.GENERATED, "engine build output"))
        self.assertEqual(got["Library/PackageCache/com.unity.ugui/y.cs"][0], gm.THIRD_PARTY)
        rep = gm.report(tree)
        self.assertEqual(rep["total_loc"], 21)
        self.assertEqual(rep["total_loc"], rep["handwritten_loc"] + rep["data_loc"] + rep["generated_loc"] + rep["third_party_loc"])
        self.assertEqual((rep["engine"], rep["engine_version"]), ("Unity", "2022.3.10f1"))

    def test_mixed_source_and_standalone_data(self) -> None:
        table = "int points[] = {1,\n2,\n3,\n4,\n5};\n"
        self.put("map.cpp", ("void draw();\n" + table).encode("utf-16"))
        self.put("data.json", '{\n"count": 2\n}\n')
        self.put("generated.g.cs", table)
        self.put("Assets/Plugins/DOTween/lib.cs", table)
        tree, _ = self.run_it()
        report = gm.report(tree)
        self.assertEqual([tree.loc(k) for k in gm.BUCKETS], [1, 8, 5, 5])
        self.assertEqual(report["total_loc"], 19)
        for k in gm.BUCKETS:
            self.assertEqual(report[k + "_loc"], sum(r["loc"] for r in report["by_rule"][k].values()))

    def test_numeric_density_without_initializer_context(self) -> None:
        self.put("mesh.h", "{1,2,3,4},\n" * 5)
        self.put("clock.js", "this.time = [\n" + "0,\n" * 7 + "];\n")
        self.put("draw.cpp", "draw(\n" + "10,\n" * 5 + "x);\n")
        self.put("computed.cpp", "int a[] = {\n" + "10,\n" * 5 + "x + 3};\n")
        self.put("comment.c", "/* int a[] = {\n" + "10,\n" * 5 + "}; */\n")
        tree, _ = self.run_it()
        self.assertEqual(tree.loc(gm.DATA), 22)
        self.assertEqual(tree.loc(gm.HANDWRITTEN), 6)
        data_by_file = {item.path: item.data_loc for item in tree.files if item.data_loc}
        self.assertEqual(data_by_file, {"mesh.h": 5, "clock.js": 7, "draw.cpp": 5, "computed.cpp": 5})

    def test_nested_numeric_rows_count_once(self) -> None:
        self.put("map.py", "tiles = [\n[\n" + "1,2,3,\n" * 6 + "],\n]\n")
        tree, _ = self.run_it()
        self.assertEqual((tree.loc(), tree.data_loc, tree.loc(gm.HANDWRITTEN)), (10, 6, 4))

    def rules_for(self, files: dict[str, str]) -> dict[str, str]:
        """``{path: rule}`` of the files put in the third-party bucket."""
        for path, text in files.items():
            self.put(path, text)
        return {p: rule for p, (bucket, rule) in self.run_it()[1].items() if bucket == gm.THIRD_PARTY}

    def test_asset_providers_are_found_in_ordinary_folders(self) -> None:
        self.unity()
        body = " {\n" + CS + "}\n"
        self.assertEqual(self.rules_for({
            "Assets/Scripts/A/Tween.cs": "using System;\nnamespace DG.Tweening.Core" + body,
            "Assets/Scripts/A/Pun.cs": "namespace Photon.Pun" + body,
            "Assets/Scripts/A/Wwise.cs": "/* Copyright (c) 2023 Audiokinetic Inc. */\n" + CS,
            "Assets/Scripts/SDL2-2.0.14/a.cs": CS,
            "Assets/Scripts/Own.cs": "using DG.Tweening;\nnamespace Studio.Game" + body,
            "Assets/Scripts/OurAction.cs": "namespace HutongGames.PlayMaker.Actions" + body,
            "Assets/Scripts/Firebase/OurLogin.cs": "namespace Studio.Login" + body,
            "Source/Hero.cpp": "// Copyright Epic Games, Inc. All Rights Reserved.\nint a;\n",
        }), {
            "Assets/Scripts/A/Tween.cs": "asset provider's namespace",
            "Assets/Scripts/A/Pun.cs": "asset provider's namespace",
            "Assets/Scripts/A/Wwise.cs": "asset provider's copyright line",
            "Assets/Scripts/SDL2-2.0.14/a.cs": "known package folder",
        })

    def test_bundled_libraries_and_same_named_wrappers(self) -> None:
        self.assertEqual(self.rules_for({
            "audio/opus/GameVoice.cpp": CS, "Assets/Scripts/Tracy/Hud.cs": CS,
            "libs/qoi/qoi.h": CS, "libs/libretro-common/math.c": CS,
            "src/json.hpp": "// our game settings\n" + CS,
            "src/qoi.h": "// Quite OK Image\n" + CS,
            "src/glue/libretro.h": "// wrapper for our game\n" + CS,
            "src/include/libretro.h": "// The RetroArch team\n" + CS,
        }), {"libs/qoi/qoi.h": "general library folder", "libs/libretro-common/math.c": "general library folder",
             "src/qoi.h": "library file confirmed by its header", "src/include/libretro.h": "library file confirmed by its header"})

    def test_general_libraries(self) -> None:
        found = self.rules_for({"src/sqlite3.c": CS, "src/util/stb_image.h": CS, "src/googletest-1.14.0/a.cpp": CS,
                                "packages/NLog.5.2.0/n.cs": CS, "lib/asio/a.cpp": CS, "src/uv/libuv/LICENSE.txt": "x",
                                "src/uv/libuv/loop.c": CS,
                                "web/jquery-3.6.0.js": "var a;\n", "src/imgui_helpers.cpp": CS, "src/Boost/Turbo.cs": CS,
                                "src/Bootstrap/Start.cs": CS, "web/jquerySetup.js": "var a;\n"})
        self.assertEqual(found, {"src/sqlite3.c": "general library file", "src/util/stb_image.h": "general library file",
                                 "src/googletest-1.14.0/a.cpp": "general library folder",
                                 "packages/NLog.5.2.0/n.cs": "general library folder",
                                 "lib/asio/a.cpp": "general library folder",
                                 "src/uv/libuv/loop.c": "general library folder",
                                 "web/jquery-3.6.0.js": "general library file"})

    def test_own_code_in_a_folder_named_after_a_library(self) -> None:
        # The first three are real: OpenMW, Atomic Game Engine, Space Station 14.
        own = {"components/sqlite3/db.cpp": CS, "Source/Atomic/Database/SQLite/SQLiteConnection.cpp": CS,
               "Content.Server.Database/Migrations/Sqlite/Init.cs": CS, "src/audio/openal/device.cpp": CS,
               "Assets/Scripts/DOTween/MenuFade.cs": CS}
        self.assertEqual(self.rules_for(own), {})
        self.assertEqual({f.review for f in self.run_it()[0].files}, {"sqlite3", "sqlite", "openal", "dotween"})

    def test_library_aliases_need_package_evidence(self) -> None:
        library_paths = [f"deps/{name}/example.cpp" for name in ("absl", "boost", "bullet", "cereal", "cpprestsdk",
                                                               "fmt", "lzma", "poco")]
        library_paths += ["src/Boost-1.87.0/example.cpp", "src/Physics/Bullet/example.cpp"]
        files = dict.fromkeys(library_paths + ["src/Boost/Turbo.cs", "src/AI/Bullet/Projectile.cs", "src/fmt/log.cpp"], CS)
        files["src/Physics/Bullet/LICENSE.txt"] = "Example library licence\n"
        self.assertEqual(self.rules_for(files), dict.fromkeys(library_paths, "general library folder"))

    def test_the_teams_namespace_wins_over_a_folder_name(self) -> None:
        def cs(name: str) -> str:
            return f"namespace {name} {{\n{CS}}}\n"
        found = self.rules_for({"Assets/Game/a.cs": cs("Studio.Game") * 3, "Assets/DOTween/Fade.cs": cs("Studio.Tweens"),
                                "Assets/DOTween/Core.cs": cs("DG.Tweening"), "Assets/DOTween/Old.cs": CS})
        self.assertEqual(set(found), {"Assets/DOTween/Core.cs", "Assets/DOTween/Old.cs"})

    def test_spdx_on_most_files_is_the_projects_own(self) -> None:
        tag = "// SPDX-License-Identifier: MIT\n"
        spdx = lambda path: tag.strip() in path.read_text()
        for n in "abcd":
            self.put(f"src/{n}.cs", tag + CS)
        self.assertEqual(self.run_it(has_oss_spdx=spdx)[0].loc(gm.THIRD_PARTY), 0)
        for n in "abcdefgh":
            self.put(f"own/{n}.cs", CS * 3)
        self.assertEqual(self.run_it(has_oss_spdx=spdx)[1]["src/a.cs"], (gm.THIRD_PARTY, "open-source SPDX header"))

    def test_a_licence_on_the_main_code_folder_is_the_teams(self) -> None:
        # Unity-Decommissioned keeps its licence in Assets/Decommissioned.
        for name in ("Assets/Racer/a.cs", "Tools/Patcher-1.0.6/a.cs", "Assets/Plugins/Thing/a.cs"):
            self.put(name, CS * 10)
        self.put("Assets/Graph.shader", 'Shader "S" {\nTags { "ShaderGraphShader"="true" }\n}\n')
        self.put("Assets/Small/a.cs", CS)
        roots = ["Assets/Racer/", "Tools/Patcher-1.0.6/", "Assets/Plugins/Thing/", "Assets/Small/"]
        tree, found = self.run_it(license_roots=roots)
        self.assertEqual({p for p, (bucket, _) in found.items() if bucket == gm.HANDWRITTEN}, {"Assets/Racer/a.cs"})
        self.assertEqual(found["Assets/Graph.shader"], (gm.GENERATED, "shader exported by Shader Graph"))

    def test_the_teams_copyright_beats_a_licence_tag(self) -> None:
        # Warzone 2100 puts SPDX tags on its newer files only.
        tag = "// SPDX-License-Identifier: GPL-2.0-or-later\n// Copyright (C) 2025  {} (https://x.net)\n"
        for n in "abcdefgh":
            self.put(f"src/old{n}.cpp", "/* Copyright (C) 2005-2020  Warzone 2100 Project */\n" + CS)
        self.put("src/new.cpp", tag.format("Warzone 2100 Project") + CS)
        self.put("src/curl.cpp", "// Copyright (C) 2020 Warzone 2100 Project\n// Copyright (c) Daniel Stenberg\n" + CS)
        self.put("src/json.cpp", tag.format("Niels Lohmann") + CS)
        _, got = self.run_it(has_oss_spdx=lambda path: "SPDX" in path.read_text())
        self.assertEqual({p for p, (b, _) in got.items() if b == gm.THIRD_PARTY}, {"src/json.cpp"})
        self.assertEqual(gm.copyright_holders("/* Copyright \u00a9 2008-2026 Pioneer Developers. See AUTHORS */"),
                         ["pioneer developers"])

    def test_the_owner_in_the_top_licence_is_the_team(self) -> None:
        # Unity-Discover: every game folder has its own licence, and most of the rest is Photon.
        self.put("LICENSE", "MIT License\nCopyright (c) Meta Platforms, Inc. and its affiliates.\n\nCopyright (c) Exit Games\n")
        own = "// Copyright (c) Meta Platforms, Inc. and affiliates.\n" + CS
        self.put("Assets/Discover/a.cs", own)
        self.put("Assets/Bike/a.cs", own)
        self.put("Assets/Other/a.cs", "// Copyright (c) Someone Else\n" + CS)
        self.put("Assets/Photon/Fusion/Scripts/a.cs", CS * 9)
        self.put("translation/czech.ts", '<?xml version="1.0"?>\n<!DOCTYPE TS>\n<TS></TS>\n')
        tree, got = self.run_it(license_roots=["Assets/Discover/", "Assets/Bike/", "Assets/Other/"])
        self.assertEqual({p for p, (b, _) in got.items() if b == gm.HANDWRITTEN}, {"Assets/Discover/a.cs", "Assets/Bike/a.cs"})
        self.assertNotIn("translation/czech.ts", got)

    def test_licences_and_copyright_count_only_in_comments(self) -> None:
        credits = 'var art = "Logo, licensed under the MIT license"\nvar engine = "Copyright (c) Unity Technologies"\n' + CS
        found = self.rules_for({
            "src/Splash.gd": credits, "tests/streflop/check.cpp": CS,
            "src/Curve.gd": "# Taken from Material Maker, licensed under MIT\n" + CS,
            "src/lapi.c": "/*\n** Lua API\n** See Copyright Notice in lua.h\n*/\n" + CS,
            "xcode/Ogg.framework/Headers/ogg.h": CS, "Assets/Samples/UI Soft Mask/3.5.0/Demo.cs": CS,
            "src/own.cpp": CS * 30})
        self.assertEqual(found, {
            "src/Curve.gd": "open-source licence text in the file", "src/lapi.c": "asset provider's copyright line",
            "xcode/Ogg.framework/Headers/ogg.h": "bundled library or package sample",
            "Assets/Samples/UI Soft Mask/3.5.0/Demo.cs": "bundled library or package sample"})

    def test_a_library_is_found_in_a_project_with_its_own_licence_headers(self) -> None:
        own = {f"src/{n}.cs": "// Licensed under the MIT Licence.\n" + CS for n in "abcdef"}
        lib = {"src/hash.cpp": "// Licensed under the Apache License, Version 2.0\nint a;\n"}
        self.assertEqual(self.rules_for({**own, **lib}), {"src/hash.cpp": "open-source licence text in the file"})

    ZLIB = "/*\n  Copyright (C) 1997 Someone\n\n  Permission is granted to anyone to use\n  this software for any purpose\n*/\n"

    def test_licence_text_in_a_file(self) -> None:
        self.put("src/game.c", "int a;\n" * 50)
        self.assertEqual(self.rules_for({"include/lib.h": self.ZLIB + "int b;\n"}),
                         {"include/lib.h": "open-source licence text in the file"})

    def test_a_licence_on_most_files_is_the_projects_own(self) -> None:
        self.assertEqual(self.rules_for({f"src/{n}.c": self.ZLIB + "int a;\n" for n in "abcd"}), {})

    def test_library_files_need_proof_in_their_header(self) -> None:
        self.assertEqual(self.rules_for({
            "osx/png.h": "/* png.h - header file for PNG reference library\n * libpng version 1.5.4\n */\nint a;\n",
            "src/getopt_long.c": "/* getopt_long.c - implementation of getopt_long() for systems\n that lack it */\nint a;\n",
            "include/SDL_opengles2_gl2ext.h": "#define X\n/* licensed under the SGI Free Software B License */\nint a;\n",
            "web/nestegg.c": "/*\n * Copyright \u00a9 2010 Mozilla Foundation\n */\nint a;\n",
            "web/alloc.c": "/* Distributed under terms of BSD license. */\nint a;\n",
            "tools/lib.c": "/* Copyright (C) 1994, 1995, 1996, 1997, 1998, 1999, 2000, 2001,\n * 2002, 2003\n *   Free Software Foundation, Inc. */\nint a;\n",
            "sound/fm.cpp": "// license:GPL-2.0+\n// copyright-holders:Some One\nint a;\n", "sound/emu.h": "// for MAME code\nint a;\n",
            "osx/libjpeg62/a.c": "int a;\n", "osx/libjpeg62/COPYING": "x",
            # the same names on the game's own files
            "engine/md5.h": "// md5 model\nstruct md5joint { int a; };\n", "src/png.h": "// draws our png\nint a;\n",
            "src/unzip.c": "int a;\n", "src/gl.h": "// our OpenGL layer\nint a;\n", "src/sdl_input.h": "// input through SDL\nint a;\n",
            "src/libpng15/ours.c": "int a;\n",
            "src/gpl.c": "/* Copyright (C) 2005\n * the terms of the GNU GPL as published by the Free Software Foundation */\nint a;\n",
            "src/game.c": "int a;\n" * 60}), {
            "osx/png.h": "library file confirmed by its header", "src/getopt_long.c": "library file confirmed by its header",
            "include/SDL_opengles2_gl2ext.h": "library file confirmed by its header",
            "web/nestegg.c": "asset provider's copyright line", "web/alloc.c": "open-source licence text in the file",
            "sound/fm.cpp": "open-source licence text in the file",
            "tools/lib.c": "asset provider's copyright line", "osx/libjpeg62/a.c": "known package folder"})

    def test_the_teams_copyright_keeps_its_file_in_a_library_folder(self) -> None:
        ours = "// Copyright (c) 2020 Blue Fox Games\n"
        self.assertEqual(self.rules_for({
            "src/a.cpp": ours + "int a;\n" * 20, "lib/zlib/wrap.cpp": ours + "int a;\n", "lib/zlib/inflate.c": "int a;\n",
            "lib/zlib/patched.c": "// Copyright (c) 1995 Zed Author\n" + ours + "int a;\n"}),
            {"lib/zlib/inflate.c": "known package folder", "lib/zlib/patched.c": "known package folder"})

    def test_build_tools_must_sign_their_files(self) -> None:
        fsf = "# Copyright (C) 1996, 1997,\n# 2003 Free Software Foundation, Inc.\n"
        for path, text in {
            "configure.ac": "AC_INIT\n",
            "src/Makefile.in": "# Makefile.in generated by automake 1.9.6 from Makefile.am.\n" + fsf + "a = b\n",
            "src/parse.c": "/* A Bison parser, made by GNU Bison 2.3.  */\nint a;\n",
            "src/scan.c": "#line 3 \"scan.c\"\n/* A lexical scanner generated by flex */\nint a;\n",
            "missing": "#! /bin/sh\nscriptversion=2003\n" + fsf + "a=b\n",
            "m4/lib.m4": "# lib.m4 serial 4\ndnl Copyright (C) 2001-2003 Free Software Foundation, Inc.\nAC_DEFUN\n",
            # written by the team
            "m4/ours.m4": "dnl finds our engine\nAC_DEFUN\n", "tools/Makefile.in": "# hand-made\na = @b@\n",
            "src/menu.c": "// list generated by menu\nint a;\n", "src/mac.m": "// Created by Julian Mayer on 27.03.08.\nint a;\n",
            "src/reader.c": "// Reads the tables generated by flex and Bison.\nint a;\n",
            "src/emit.c": 'const char *h = "generated by automake";\nint a;\n',
        }.items():
            self.put(path, text)
        _, got = self.run_it()
        made = {p for p, (b, _) in got.items() if b == gm.GENERATED}
        self.assertEqual(made & set(got), {p for p in got if p in {
            "src/Makefile.in", "src/parse.c", "src/scan.c", "missing", "m4/lib.m4"}})
        self.assertLessEqual({"src/Makefile.in", "src/parse.c", "src/scan.c"}, made)
        self.assertFalse([p for p, (b, _) in got.items() if b == gm.THIRD_PARTY])

    def test_helper_files_without_a_build_setup_stay(self) -> None:
        self.put("missing", "#! /bin/sh\nscriptversion=2003\na=b\n")
        self.put("src/hq2x.c", "int a;\n")
        tree, got = self.run_it()
        self.assertEqual({b for b, _ in got.values()}, {gm.HANDWRITTEN})
        self.assertEqual(gm.report(tree)["review_folders"], {"often copied scaling filter": 1})

    def test_own_code_in_ambiguous_folders_stays_handwritten(self) -> None:
        self.unity()
        for path in ("Assets/Plugins/OurSdk/Net.cs", "Assets/Scripts/Mirror/Mirror.cs", "Assets/SDK/Own.cs"):
            self.put(path)
        tree, got = self.run_it()
        self.assertEqual({b for b, _ in got.values()}, {gm.HANDWRITTEN})
        self.assertEqual(gm.report(tree)["review_loc"], 12)

    def test_library_folder_without_an_engine_is_not_build_output(self) -> None:
        self.put("Library/Core.cs")
        _, got = self.run_it()
        self.assertEqual(got["Library/Core.cs"][0], gm.HANDWRITTEN)

    def test_unreal(self) -> None:
        self.put("Game/Game.uproject", json.dumps({"EngineAssociation": "5.4"}))
        self.put("Game/Source/Game/Hero.cpp", "int a;\n")
        self.put("Game/Source/ThirdParty/Lib/l.cpp", "int a;\n")
        self.put("Game/Intermediate/Build/x.cpp", "int a;\n")
        self.put("Game/Source/Game/Hero.generated.h", "int a;\n")
        self.put("Game/Plugins/Own/Own.uplugin", json.dumps({"CreatedBy": "Our Studio"}))
        self.put("Game/Plugins/Own/Source/o.cpp", "int a;\n")
        self.put("Game/Plugins/Shop/Shop.uplugin", json.dumps({"MarketplaceURL": "com.epicgames.launcher://x"}))
        self.put("Game/Plugins/Shop/Source/s.cpp", "int a;\n")
        self.put("Engine/Source/Runtime/e.cpp", "int a;\n")
        tree, got = self.run_it()
        self.assertEqual((tree.engine, tree.engine_version), ("Unreal", "5.4"))
        third = {p for p, (b, _) in got.items() if b == gm.THIRD_PARTY}
        self.assertEqual(third, {"Game/Source/ThirdParty/Lib/l.cpp", "Game/Plugins/Shop/Source/s.cpp",
                                 "Engine/Source/Runtime/e.cpp"})
        made = {p for p, (b, _) in got.items() if b == gm.GENERATED}
        self.assertEqual(made, {"Game/Intermediate/Build/x.cpp", "Game/Source/Game/Hero.generated.h"})
        self.assertEqual(got["Game/Plugins/Own/Source/o.cpp"][0], gm.HANDWRITTEN)

    def test_unreal_installed_plugin_by_another_maker(self) -> None:
        """An installed plugin is another maker's when its CreatedBy is not the project's CompanyName; without either
        name it stays handwritten and is listed for review."""
        self.put("Game/Game.uproject", json.dumps({"EngineAssociation": "5.3"}))
        self.put("Game/Config/DefaultGame.ini",
                 "[/Script/EngineSettings.GeneralProjectSettings]\nProjectID=1\nCompanyName=Our Studio\n")
        plugins = {
            "Bought": {"Installed": True, "CreatedBy": "Other Company"},
            "Ours": {"Installed": True, "CreatedBy": "our  studio"},
            "NoMaker": {"Installed": True},
            "NotInstalled": {"CreatedBy": "Other Company"},
            "Unset": {"Installed": False, "CreatedBy": "Other Company"},
        }
        for name, spec in plugins.items():
            self.put(f"Game/Plugins/{name}/{name}.uplugin", json.dumps(spec))
            self.put(f"Game/Plugins/{name}/Source/x.cpp", "int a;\n")
        self.put("Two/Two.uproject", json.dumps({"EngineAssociation": "5.3"}))  # no DefaultGame.ini
        self.put("Two/Plugins/Tool/Tool.uplugin", json.dumps({"Installed": True, "CreatedBy": "Other Company"}))
        self.put("Two/Plugins/Tool/Source/x.cpp", "int a;\n")
        tree, got = self.run_it()
        self.assertEqual(got["Game/Plugins/Bought/Source/x.cpp"],
                         (gm.THIRD_PARTY, "installed plugin by another maker"))
        review = {f.path: f.review for f in tree.files}
        for name in ("Ours", "NoMaker", "NotInstalled", "Unset"):
            self.assertEqual(got[f"Game/Plugins/{name}/Source/x.cpp"][0], gm.HANDWRITTEN, name)
        self.assertEqual(review["Game/Plugins/NoMaker/Source/x.cpp"], "installed plugin, maker or company unknown")
        self.assertEqual(got["Two/Plugins/Tool/Source/x.cpp"][0], gm.HANDWRITTEN)
        self.assertEqual(review["Two/Plugins/Tool/Source/x.cpp"], "installed plugin, maker or company unknown")
        self.assertEqual(review["Game/Plugins/Ours/Source/x.cpp"], "plugins")  # as before
        self.assertEqual(gm.report(tree)["review_folders"]["installed plugin, maker or company unknown"], 2)

    def test_installed_plugin_company_names_ignore_punctuation_and_legal_endings(self) -> None:
        self.put("Game/Game.uproject", json.dumps({"EngineAssociation": "5.3"}))
        self.put("Game/Config/DefaultGame.ini",
                 "[/Script/EngineSettings.GeneralProjectSettings]\nCompanyName=Bhuvan Games Pvt Ltd\n")
        makers = {"A": "Bhuvan Games", "B": "Bhuvan Games, Inc.", "C": "BHUVAN GAMES (Pvt.) Limited",
                  "D": "Bhuvan-Games LLC", "E": "Bhuvan Games GmbH & Co", "F": "Bhuvan Studios Ltd", "G": "Games Ltd"}
        for name, maker in makers.items():
            self.put(f"Game/Plugins/{name}/{name}.uplugin", json.dumps({"Installed": True, "CreatedBy": maker}))
            self.put(f"Game/Plugins/{name}/Source/x.cpp", "int a;\n")
        _, got = self.run_it()
        buckets = {name: got[f"Game/Plugins/{name}/Source/x.cpp"][0] for name in makers}
        self.assertEqual(buckets, {"A": gm.HANDWRITTEN, "B": gm.HANDWRITTEN, "C": gm.HANDWRITTEN, "D": gm.HANDWRITTEN,
                                   "E": gm.HANDWRITTEN, "F": gm.THIRD_PARTY, "G": gm.THIRD_PARTY})

    def test_unreal_marketplace_plugin_named_in_the_uproject(self) -> None:
        """The .uproject's plugin list can hold the MarketplaceURL that the plugin's own .uplugin lacks."""
        self.put("Game/Game.uproject", json.dumps({"EngineAssociation": "5.3", "Plugins": [
            {"Name": "ShopTools", "Enabled": True, "MarketplaceURL": "com.epicgames.launcher://ue/marketplace/product/1"},
            {"Name": "OwnTools", "Enabled": True},
            {"Name": "Empty", "Enabled": True, "MarketplaceURL": ""},
        ]}, indent="\t"))
        for name in ("ShopTools", "OwnTools", "Empty"):
            self.put(f"Game/Plugins/{name}/{name}.uplugin", json.dumps({"CreatedBy": "Someone"}))
            self.put(f"Game/Plugins/{name}/Source/{name}/x.cpp", "int a;\n")
        self.put("Other/ShopTools/ShopTools.uplugin", json.dumps({"CreatedBy": "Someone"}))  # not inside the project
        self.put("Other/ShopTools/x.cpp", "int a;\n")
        _, got = self.run_it()
        self.assertEqual(got["Game/Plugins/ShopTools/Source/ShopTools/x.cpp"],
                         (gm.THIRD_PARTY, "marketplace plugin in the .uproject"))
        for path in ("Game/Plugins/OwnTools/Source/OwnTools/x.cpp", "Game/Plugins/Empty/Source/Empty/x.cpp",
                     "Other/ShopTools/x.cpp"):
            self.assertEqual(got[path][0], gm.HANDWRITTEN, path)

    def test_asset_store_meta(self) -> None:
        self.unity()
        self.put("Assets/Pack/a.cs")
        self.put("Assets/Pack/a.cs.meta", "guid: 1\nAssetOrigin:\n  serializedVersion: 1\n  productId: 12\n")
        _, got = self.run_it()
        self.assertEqual(got["Assets/Pack/a.cs"], (gm.THIRD_PARTY, "Unity Asset Store origin"))

    def test_asset_store_folders(self) -> None:
        """A folder named for the Asset Store holds bought assets; the team's own code in it is still given back."""
        self.unity()
        own = "namespace Studio.Game {\n  class P {\n    int x;\n    int y;\n  }\n}\n"
        self.put("Assets/Scripts/Player.cs", own * 3)
        for folder in ("Asset_Store", "AssetStore", "asset store", "ASSET-STORE"):
            self.put(f"Assets/{folder}/Pack/a.cs")
        for folder in ("MyAssetStore", "Asset_Store_Backup", "Asset_Stores"):  # not the whole folder name
            self.put(f"Assets/{folder}/b.cs")
        self.put("Assets/Asset_Store/Ours/Team.cs", own)  # the team's namespace
        self.put("LICENSE", "Copyright (c) 2024 Bhuvan Games\nAll rights reserved.\n")
        # the team's line; another parent folder, because a Windows disk would merge "asset store" and "Asset Store"
        self.put("Plugins/Asset Store/Signed/s.cs", "// Copyright (c) 2024 Bhuvan Games\n" + CS)
        _, got = self.run_it()
        for folder in ("Asset_Store", "AssetStore", "asset store", "ASSET-STORE"):
            self.assertEqual(got[f"Assets/{folder}/Pack/a.cs"], (gm.THIRD_PARTY, "Asset Store folder"), folder)
        for folder in ("MyAssetStore", "Asset_Store_Backup", "Asset_Stores"):
            self.assertEqual(got[f"Assets/{folder}/b.cs"][0], gm.HANDWRITTEN, folder)
        self.assertEqual(got["Assets/Asset_Store/Ours/Team.cs"], (gm.HANDWRITTEN, "own namespace in a library folder"))
        self.assertEqual(got["Plugins/Asset Store/Signed/s.cs"], (gm.HANDWRITTEN, "the team's copyright line"))

    def test_mono_runtime_in_a_built_unity_game(self) -> None:
        aspx = '<%@ Page Language="C#" %>\n<html>\n<body>\n<% int a = 1; %>\n</body>\n</html>\n'
        self.put("Build/MyGame_Data/Mono/etc/mono/2.0/DefaultWsdlHelpGenerator.aspx", aspx)
        self.put("Finished Prototype/VRMap_Data/Mono/etc/mono/4.0/x.cs")
        self.put("Assets/Mono/Own.cs")  # no built game around it
        self.put("Assets/Data/Mono/Own.cs")  # "Data" is not "<name>_Data"
        self.put("Build/MyGame_Data/Scripts/Own.cs")  # not under Mono
        self.put("Build/MyGame_Data/Monolith/Own.cs")  # the whole folder name only
        _, got = self.run_it()
        rule = (gm.THIRD_PARTY, "Unity's Mono runtime in a built game")
        self.assertEqual(got["Build/MyGame_Data/Mono/etc/mono/2.0/DefaultWsdlHelpGenerator.aspx"], rule)
        self.assertEqual(got["Finished Prototype/VRMap_Data/Mono/etc/mono/4.0/x.cs"], rule)
        for path in ("Assets/Mono/Own.cs", "Assets/Data/Mono/Own.cs", "Build/MyGame_Data/Scripts/Own.cs",
                     "Build/MyGame_Data/Monolith/Own.cs"):
            self.assertEqual(got[path][0], gm.HANDWRITTEN, path)

    def test_procore_folder(self) -> None:
        self.unity()
        self.put("Assets/ProCore/QuickBrush/Editor/qb_Point.cs")
        self.put("Assets/Tools/ProCore/ProGroups/groups_AboutWindow.cs")
        self.put("Assets/Scripts/ProCoreLoader.cs")  # a file, not the folder
        _, got = self.run_it()
        self.assertEqual(got["Assets/ProCore/QuickBrush/Editor/qb_Point.cs"], (gm.THIRD_PARTY, "known package folder"))
        self.assertEqual(got["Assets/Tools/ProCore/ProGroups/groups_AboutWindow.cs"][0], gm.THIRD_PARTY)
        self.assertEqual(got["Assets/Scripts/ProCoreLoader.cs"][0], gm.HANDWRITTEN)

    def test_asset_store_licence_type_in_meta(self) -> None:
        """Older editors write the store licence type instead of AssetOrigin; Free and Pro say nothing."""
        self.unity()
        meta = "fileFormatVersion: 2\nguid: 1\nMonoImporter:\n  licenseType: {}\n  serializedVersion: 2\n"
        for kind in ("Store", "Free", "Pro"):
            self.put(f"Assets/{kind}/a.cs")
            self.put(f"Assets/{kind}/a.cs.meta", meta.format(kind))
        self.put("Assets/Note/a.cs", "// licenseType: Store\n" + CS)  # in the code, not the .meta
        _, got = self.run_it()
        self.assertEqual(got["Assets/Store/a.cs"], (gm.THIRD_PARTY, "Unity Asset Store origin"))
        for path in ("Assets/Free/a.cs", "Assets/Pro/a.cs", "Assets/Note/a.cs"):
            self.assertEqual(got[path][0], gm.HANDWRITTEN, path)

    def test_project_licence_does_not_make_the_project_third_party(self) -> None:
        self.unity()
        self.put("Assets/Scripts/a.cs")
        self.put("Assets/Tools/LibX/b.cs")
        _, got = self.run_it(license_roots=["", "Assets/", "Assets/Tools/LibX/"])
        self.assertEqual(got["Assets/Scripts/a.cs"][0], gm.HANDWRITTEN)
        self.assertEqual(got["Assets/Tools/LibX/b.cs"], (gm.THIRD_PARTY, "open-source licence file"))

    def test_generated_headers(self) -> None:
        self.put("a.cs", "// <auto-generated>\n" + CS)
        self.put("b.cs", "// DO NOT EDIT\n" + CS)
        self.put("c.cs", "// Please do not edit the values below without asking the design team\n" + CS)
        self.put("d.cs", "// Generated by ChatGPT\n" + CS)
        self.put("e.js", "var a=1;" * 2000)
        _, got = self.run_it()
        self.assertEqual({p: b for p, (b, _) in got.items()}, {
            "a.cs": gm.GENERATED, "b.cs": gm.GENERATED, "c.cs": gm.HANDWRITTEN, "d.cs": gm.HANDWRITTEN,
            "e.js": gm.GENERATED,
        })

    def test_more_generator_headers_only_in_comments(self) -> None:
        self.put("grpc.cpp", "// Generated by the gRPC C++ plugin.\n// If you make any local change, they will be lost.\n"
                             "int a;\n")
        self.put("haxe.js", "// Generated by Haxe 4.3.4\nvar a = 1;\n")
        self.put("haxe.py", "# Generated by Haxe 4.3.4\na = 1\n")
        self.put("ids.h", "/* GENERATED AUTOMATICALLY FROM game_ids.def */\nint a;\n")
        self.put("code.cs", 'class A { string s = "Generated by Haxe"; string t = "Generated by the gRPC"; }\n')
        self.put("prose.cs", "// This table is generated automatically from the level list by the designers\n" + CS)
        self.put("late.cpp", "int a;\n" * 20 + "// Generated by Haxe 4.3.4\n")  # not at the top
        _, got = self.run_it()
        self.assertEqual({p: b for p, (b, _) in got.items()}, {
            "grpc.cpp": gm.GENERATED, "haxe.js": gm.GENERATED, "haxe.py": gm.GENERATED, "ids.h": gm.GENERATED,
            "code.cs": gm.HANDWRITTEN, "prose.cs": gm.HANDWRITTEN, "late.cpp": gm.HANDWRITTEN,
        })
        self.assertEqual(got["haxe.js"][1], "generated header")

    def test_shaders_utf16_ignored_and_data_files(self) -> None:
        self.put("s.shader", "float a;\n// note\nfloat b;\n")
        self.put("f.usf", "float a;\n")
        self.put("wide.cpp", "int a;\nint b;\nint c;\n".encode("utf-16"))
        self.put(".gitignore", "hidden.cs\n")
        self.put("hidden.cs")
        self.put("big.json", '{\n"a": 1\n}\n')
        before = sorted(p.name for p in self.tree.rglob("*"))
        tree, got = self.run_it()
        loc = {f.path: f.loc for f in tree.files}
        self.assertEqual(loc, {"s.shader": 2, "f.usf": 1, "wide.cpp": 3, "hidden.cs": 4})
        self.assertEqual((tree.data_loc, tree.utf16_files), (3, 1))
        self.assertEqual(before, sorted(p.name for p in self.tree.rglob("*")), "the measured folder was changed")

    def test_t4_templates_always_count_as_csharp(self) -> None:
        """scc gives .tt files to more than one language, and which one it picks changes between runs."""
        tt = ('<#@ template language="C#" #>\n<#@ output extension=".cs" #>\n// a comment\n'
              "<# for (int i = 0; i < 3; i++) { #>\nclass A<#= i #> {}\n<# } #>\n")
        self.put("Tools/Gen.tt", tt)
        self.put("Tools/Same.cs", tt)  # the same text, counted with C#'s rules
        for _ in range(5):
            tree, _ = self.run_it()
            found = {f.path: (f.language, f.loc) for f in tree.files}
            self.assertEqual(found["Tools/Gen.tt"], ("C#", found["Tools/Same.cs"][1]))

    def test_unversioned_files_and_externals(self) -> None:
        self.put("own.cs")
        self.put("build_output.cs")
        self.put("Net/lib.cs")
        tree, got = self.run_it(versioned={"own.cs"}, external_dirs=["Net"])
        self.assertEqual(set(got), {"own.cs", "Net/lib.cs"})
        self.assertEqual(got["Net/lib.cs"][0], gm.THIRD_PARTY)
        self.assertEqual(tree.unversioned_skipped, 1)

    def test_same_input_same_output(self) -> None:
        self.unity()
        for i in range(30):
            self.put(f"Assets/F{i % 4}/f{i}.cs")
        first, second = (json.dumps(gm.report(self.run_it()[0])) for _ in range(2))
        self.assertEqual(first, second)


class TestHistorySummary(unittest.TestCase):
    def test_people_period_and_accounts(self) -> None:
        rows = [
            {"user": "Asha", "date": "2020-01-10T10:00:00+00:00"},
            {"user": "STUDIO\\asha", "date": "2021-05-01T10:00:00+00:00"},
            {"user": "ravi", "date": "2019-12-31T10:00:00+00:00"},
            {"user": "jenkins", "date": "2022-02-02T10:00:00+00:00"},
            {"user": "unity-cloud-build", "date": "2022-02-01T10:00:00+00:00"},
            {"user": "", "date": ""},
        ]
        out = gm.history_summary(rows, lambda n, e: False)
        self.assertEqual((out["total_commits"], out["contributor_count"], out["automated_accounts"]), (6, 2, 2))
        self.assertEqual(out["commits_without_author"], 1)
        self.assertEqual(out["development_period"], "2019-12-31 to 2022-02-02")

    def test_rows_out_of_the_period_still_count_as_commits(self) -> None:
        rows = [{"user": "Ann", "date": "2015-01-06T21:18:00+00:00"}, {"user": "Ann", "date": "2026-12-19T16:02:00+00:00"},
                {"user": "convert-repo", "date": "2026-12-26T08:22:50+00:00", "in_period": False}]
        out = gm.history_summary(rows, lambda n, e: n == "convert-repo")
        self.assertEqual((out["total_commits"], out["contributor_count"]), (3, 1))
        self.assertEqual((out["development_period"], out["span_days"]), ("2015-01-06 to 2026-12-19", 4364))

    def test_people_are_not_taken_for_machines(self) -> None:
        for name in ("lucia", "cisco", "marcin", "svcoboda", "buildsworth", "horden"):
            self.assertIsNone(gm.BUILD_ACCOUNT.search(name), name)

    def test_empty_history(self) -> None:
        self.assertEqual(gm.history_summary([], lambda n, e: False)["development_period"], "")


class TestPeopleByEmail(unittest.TestCase):
    """Names that share an email address are one person; shared and made-up addresses join nobody."""

    @staticmethod
    def summary(*pairs: tuple[str, str]) -> dict:
        return gm.history_summary([{"user": n, "email": e, "date": "2024-01-01T00:00:00+00:00"} for n, e in pairs],
                                  lambda n, e: False)

    def test_one_email_is_one_person_ignoring_capitals(self) -> None:
        out = self.summary(("Gavin Clayton", "gav@studio.example"), ("Interkarma", "GAV@Studio.Example"),
                           ("Interkarma", "gav@studio.example"), ("Andy", "andy@studio.example"))
        self.assertEqual(out["contributor_count"], 2)
        self.assertEqual(out["contributors"][0], {"name": "Interkarma", "commits": 3, "automated": False,
                                                  "other_names": ["Gavin Clayton"]})
        self.assertEqual(out["warnings"], [])

    def test_joins_carry_over_through_a_second_address(self) -> None:
        out = self.summary(("talljosh", "josh@bartletts.example"), ("Josh Bartlett", "josh@bartletts.example"),
                           ("Josh Bartlett", "jb@work.example"), ("J. D. Bartlett", "jb@work.example"))
        self.assertEqual(out["contributor_count"], 1)

    def test_shared_and_made_up_addresses_join_nobody(self) -> None:
        for email in ("", "   ", "noreply@github.com", "no-reply@studio.example", "donotreply@studio.example",
                      "123-bob@users.noreply.gitlab.com", "bob@noreply.github.com", "bob@users.noreply.github.co",
                      "123+bob@users.noreply.github.com.studio.example", "+bob@users.noreply.github.com",
                      "123+@users.noreply.github.com", "bob_smith@users.noreply.github.com",
                      "41898282+github-actions[bot]@users.noreply.github.com", "7+jenkins@users.noreply.github.com",
                      "bob@localhost", "root@build-pc.localdomain",
                      "josh@strider", "you@example.com", "user@example.org", "build@studio.example",
                      "jenkins@studio.example", "ci@studio.example", "svc-import@studio.example", "team@studio.example",
                      "dev@studio.example", "unconfigured@null.spigotmc.org", "bob@pc.(none)", "nobody",
                      "info@studio.example"):
            with self.subTest(email=email):
                self.assertEqual(gm.joinable_email(email), "")
                self.assertEqual(self.summary(("Ann", email), ("Ben", email))["contributor_count"], 2)

    def test_real_addresses_can_join(self) -> None:
        for email in ("rdaneel53@gmail.com", "Peter.Karlsson84@hotmail.example",
                      "avatar.heljara+bitbucket@gmail.com", "cisco@studio.example"):
            with self.subTest(email=email):
                self.assertEqual(gm.joinable_email(email), email.casefold())

    def test_github_per_user_addresses_join(self) -> None:
        # GitHub gives each account its own noreply address, in an old and a new form: one address, one person.
        for email in ("relinu@users.noreply.github.com", "29184+relinu@users.noreply.github.com",
                      "60984430+DIY-Blub@users.noreply.github.com"):
            with self.subTest(email=email):
                self.assertEqual(gm.joinable_email(email), email.casefold())
                self.assertEqual(self.summary(("Chris", email), ("relinu", email))["contributor_count"], 1)
        # Only the identical address joins: the two forms of one login are not compared.
        self.assertEqual(self.summary(("relinu", "relinu@users.noreply.github.com"),
                                      ("Chris", "29184+relinu@users.noreply.github.com"))["contributor_count"], 2)
        # More than 3 names on one GitHub address is still taken for a shared one.
        names = ["a", "b", "c", "d"]
        out = self.summary(*[(n, "5+team-account@users.noreply.github.com") for n in names])
        self.assertEqual(out["contributor_count"], 4)
        self.assertEqual(len(out["warnings"]), 1)

    def test_an_address_of_more_than_three_names_joins_nobody(self) -> None:
        names = ["Joshua (MordenTral) Statzer", "J", "mordentral", "morden"]
        out = self.summary(*[(n, "morden@noxhub.example") for n in names])
        self.assertEqual(out["contributor_count"], 4)
        self.assertEqual(out["warnings"], [
            '4 names use one email address ("J", "Joshua (MordenTral) Statzer", "morden", "mordentral"): more than 3, '
            "so it is taken for a shared address and they are counted as different people"])
        self.assertEqual(self.summary(*[(n, "morden@noxhub.example") for n in names[:3]])["contributor_count"], 1)

    def test_no_address_is_written_out(self) -> None:
        names = ["Joshua (MordenTral) Statzer", "J", "mordentral", "morden"]
        rows = [{"user": n, "email": "morden@noxhub.example", "date": ""} for n in names]
        rows += [{"user": "ann@studio.example", "email": "ann@studio.example", "date": ""},  # an account named by address
                 {"user": "ann@home.example", "email": "", "date": ""},
                 {"user": "Bob <bob@studio.example>", "email": "", "date": ""},  # an author string that did not parse
                 {"user": "build@studio.example", "email": "", "date": ""}]
        out = gm.history_summary(rows, lambda n, e: False)
        self.assertEqual(out["contributor_count"], 7)  # the addresses still tell people apart
        self.assertNotIn("@", json.dumps(out))
        self.assertEqual(sorted(p["name"] for p in out["contributors"] + out["automated"]),
                         ["Bob <bob>", "J", "Joshua (MordenTral) Statzer", "ann", "ann", "build", "morden", "mordentral"])

    def test_hide_email(self) -> None:
        self.assertEqual(gm.hide_email("alice@x.io"), "alice")
        self.assertEqual(gm.hide_email("Bob <bob@studio.example>"), "Bob <bob>")
        self.assertEqual(gm.hide_email("thanks bob@studio.example."), "thanks bob.")
        self.assertEqual(gm.hide_email("29184+relinu@users.noreply.github.com"), "29184+relinu")
        self.assertEqual(gm.hide_email("STUDIO\\bob"), "STUDIO\\bob")
        self.assertEqual(gm.hide_email("J. D. Bartlett"), "J. D. Bartlett")
        # Only a real address is hidden: the part after the @ must hold a dot.
        for name in ("chatouille@work", "Chatouille@home", "Smashery@smashery-pc", "bob@x.", "me@ home.example"):
            with self.subTest(name=name):
                self.assertEqual(gm.hide_email(name), name)

    def test_names_that_only_look_like_addresses_are_kept(self) -> None:
        out = gm.history_summary([{"user": "chatouille@work", "email": "chat@home.example", "date": ""},
                                  {"user": "Chatouille@home", "email": "chat@home.example", "date": ""}],
                                 lambda n, e: False)
        self.assertEqual(out["contributor_count"], 1)
        person = out["contributors"][0]
        self.assertEqual(sorted([person["name"], *person["other_names"]]), ["Chatouille@home", "chatouille@work"])
        self.assertNotIn("chat@home.example", json.dumps(out))

    def test_machines_are_not_joined_to_people(self) -> None:
        out = gm.history_summary([{"user": "Ann", "email": "ann@studio.example", "date": ""},
                                  {"user": "jenkins", "email": "ann@studio.example", "date": ""}], lambda n, e: False)
        self.assertEqual((out["contributor_count"], out["automated_accounts"]), (1, 1))
        self.assertNotIn("other_names", out["contributors"][0])

    def test_rows_without_email_count_by_name(self) -> None:
        out = gm.history_summary([{"user": "Ann", "date": ""}, {"user": "ann", "date": ""}, {"user": "Ben", "date": ""}],
                                 lambda n, e: False)
        self.assertEqual((out["contributor_count"], out["warnings"]), (2, []))


if __name__ == "__main__":
    unittest.main()
