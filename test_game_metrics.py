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
        self.assertEqual(rep["total_loc"], 20)
        self.assertEqual(rep["total_loc"], rep["handwritten_loc"] + rep["generated_loc"] + rep["third_party_loc"])
        self.assertEqual((rep["engine"], rep["engine_version"]), ("Unity", "2022.3.10f1"))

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

    def test_asset_store_meta(self) -> None:
        self.unity()
        self.put("Assets/Pack/a.cs")
        self.put("Assets/Pack/a.cs.meta", "guid: 1\nAssetOrigin:\n  serializedVersion: 1\n  productId: 12\n")
        _, got = self.run_it()
        self.assertEqual(got["Assets/Pack/a.cs"], (gm.THIRD_PARTY, "Unity Asset Store origin"))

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

    def test_people_are_not_taken_for_machines(self) -> None:
        for name in ("lucia", "cisco", "marcin", "svcoboda", "buildsworth", "horden"):
            self.assertIsNone(gm.BUILD_ACCOUNT.search(name), name)

    def test_empty_history(self) -> None:
        self.assertEqual(gm.history_summary([], lambda n, e: False)["development_period"], "")


if __name__ == "__main__":
    unittest.main()
