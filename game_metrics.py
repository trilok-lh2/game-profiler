"""Game LOC totals use four disjoint buckets.

    total_loc = handwritten_loc + data_loc + third_party_loc + generated_loc

Standalone data files count as data. Third-party and generated source keep their
full counts. Only first-party source is split into handwritten and embedded data.

"Handwritten" means the project's own source. It can include AI-written code: see ``ai_evidence.py``.

What this module does that a plain scc run does not:
  * shaders and Squirrel scripts are counted even when scc does not recognize them;
  * T4 templates (.tt) always count as C#: scc gives the extension to more than one language, picked per run;
  * committed files are counted even when a .gitignore / .ignore / .sccignore would hide them;
  * UTF-16 source (common in Unreal and Visual Studio projects) is converted to a scratch UTF-8 copy first,
    because scc treats it as binary;
  * data files (JSON, XML, INI, YAML ...) are reported on their own, not mixed into the code.

Folder names that often hold the studio's own code (``Assets/Plugins``, Unreal ``Plugins``, ``SDK``) never decide a
bucket. They are only totalled as ``review_loc``.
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import embedded_data
import openai_loc

RULES_VERSION = "game-2.7"

THIRD_PARTY = "third_party"
GENERATED = "generated"
HANDWRITTEN = "handwritten"
DATA = "data"
BUCKETS = (HANDWRITTEN, DATA, THIRD_PARTY, GENERATED)

VCS_DIRS = {".git", ".hg", ".svn", ".plastic", ".plastic4"}

# Extensions scc does not know, counted with the rules of a language that shares their comment syntax.
SHADER_EXTS = ("shader", "hlsl", "hlsli", "usf", "ush", "cginc", "compute", "fx", "fxh", "gdshader", "raytrace")
# T4 templates (.tt), which write C#: scc gives the extension to more than one language and picks one per run.
COUNT_AS = ",".join(f"{ext}:C" for ext in SHADER_EXTS) + ",tt:C#"
SHADER_LANGUAGE = "Shader"

# scc languages that are content, configuration or documentation rather than code.
DATA_LANGUAGES = {
    "json", "jsonc", "json5", "jsonl", "xml", "xml schema", "ini", "yaml", "toml", "csv", "markdown", "plain text",
    "license", "svg", "msbuild", "properties file", "gitignore", "ignore", "restructuredtext", "asciidoc", "org",
    "tex", "document type definition", "extensible stylesheet language transformations", "patch", "docker ignore",
    "systemd", "visual studio solution", "gettext translation", "po file", "module-definition",
    "macromedia extensible markup language", "xaml",
    "godot scene", "godot resource", "tiled map", "tiled tileset",
    "simutrans translation", "simutrans configuration", "simutrans object definitions",
}
GAME_DATA_EXTS = {".tscn", ".escn", ".tres", ".tmx", ".tsx", ".tab", ".dat"}

# Text source extensions checked for UTF-16. Kept wide: a miss here is a file silently not counted.
SOURCE_EXTS = {
    ".cs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".m", ".mm", ".java", ".kt",
    ".swift", ".js", ".jsx", ".ts", ".tsx", ".lua", ".py", ".gd", ".rs", ".go", ".as", ".uc", ".uci", ".hx", ".boo",
    ".vb", ".fs", ".rb", ".php", ".pl", ".sh", ".bat", ".ps1", ".sql", ".glsl", ".vert", ".frag", ".geom", ".comp",
    ".metal", ".wgsl", ".nut", *(f".{e}" for e in SHADER_EXTS),
}

# ── third-party evidence ────────────────────────────────────────────────────

THIRD_PARTY_DIRS = {
    "thirdparty", "third_party", "third-party", "third party", "3rdparty", "3rd_party", "3rd-party", "3rd party",
    "vendor", "vendors", "extern", "external", "externals", "node_modules", "packagecache", "site-packages",
    ".venv", "venv",
}
# Where teams keep what they bought in the Unity Asset Store; the whole folder name, any capitals.
ASSET_STORE_DIRS = {"asset_store", "assetstore", "asset store", "asset-store"}
# General libraries any project can contain. Folder names require supporting package evidence.
GENERAL_LIBRARY_DIRS = {
    # C and C++
    "abseil", "abseil-cpp", "absl", "googletest", "gtest", "gmock", "googlemock", "catch2", "doctest", "sqlite", "sqlite3",
    "eigen", "eigen3", "glm", "fmt", "fmtlib", "boost", "bullet", "libevent", "libuv", "libzmq", "zeromq", "grpc",
    "curl", "expat", "libexpat",
    "libxml2", "pcre", "pcre2", "icu", "libiconv", "bzip2", "liblzma", "minizip", "miniz", "brotli", "libsodium",
    "cryptopp", "libtomcrypt", "jsoncpp", "yaml-cpp", "rapidxml", "cjson", "lodepng", "libwebp", "libtiff", "giflib",
    "opencv", "opencv2", "harfbuzz", "wxwidgets", "pybind11", "xxhash", "mimalloc", "jemalloc", "tbb", "nanosvg", "stb",
    # C#
    "log4net", "nlog", "nunit", "sharpziplib", "icsharpcode.sharpziplib", "dotnetzip", "ionic.zip", "protobuf-net",
    "restsharp", "litjson", "minijson", "simplejson", "sharpdx", "opentk", "websocket-sharp", "mono.cecil",
    # web pages and tools next to the game
    "jquery", "jquery-ui", "lodash", "font-awesome", "fontawesome", "angularjs", "ckeditor", "tinymce", "codemirror",
    "bower_components",
    # C and C++: scripting and data
    "duktape", "quickjs", "mujs", "jerryscript", "chaiscript", "sol2", "luabind", "luabridge", "lua-cjson",
    "luasocket", "luafilesystem", "mruby", "msgpack", "msgpack-c", "capnproto", "cereal", "libconfig", "inih", "simpleini",
    "toml11", "tomlplusplus", "leveldb", "rocksdb", "lmdb", "hiredis",
    # C and C++: compression, security and network
    "libzip", "zziplib", "lzma", "lzma-sdk", "lzmasdk", "lzo", "minilzo", "zlib-ng", "libdeflate", "wolfssl", "boringssl",
    "libressl", "gnutls", "asio", "websocketpp", "uwebsockets", "cpp-httplib", "miniupnpc", "libnatpmp",
    "libircclient", "webrtc", "libcef", "poco", "cpprestsdk",
    # C and C++: text, geometry and helpers
    "utf8cpp", "utfcpp", "fribidi", "sheenbidi", "msdfgen", "msdf-atlas-gen", "freetype2", "freetype-gl", "libusb",
    "hidapi", "unittest++", "unittestpp", "cppunit", "gflags", "glog", "tclap", "cxxopts", "cli11", "fast_float",
    "double-conversion", "robin-map", "robin_hood", "unordered_dense", "parallel-hashmap", "concurrentqueue",
    "readerwriterqueue", "enkits", "taskflow", "eastl", "eabase", "breakpad", "crashpad", "stackwalker", "libunwind",
    "minhook", "cityhash", "murmurhash", "murmurhash3", "clipper2", "clipperlib", "earcut", "poly2tri",
    # C#
    "autofac", "automapper", "castle.core", "ninject", "serilog", "ndesk.options", "npgsql", "sqlite-net",
    "sqlite4unity3d", "litedb", "csvhelper", "epplus", "npoi", "yamldotnet", "tomlyn", "google.protobuf",
    "system.reactive", "bouncycastle", "nlua", "moonsharp", "neolua", "jint", "naudio", "nvorbis", "nlayer",
    "stbimagesharp", "imagesharp", "skiasharp", "0harmony", "jetbrains.annotations", "fluentassertions", "xunit",
    "nsubstitute", "moq", "utf8json", "smartformat",
    # Java
    "okhttp", "okio", "gson", "retrofit", "lwjgl", "lwjgl3", "jbox2d", "kryonet", "joml", "guava", "slf4j", "log4j",
    "netty",
    # JavaScript
    "pixi.js", "pixijs", "three.js", "threejs", "babylonjs", "howler.js", "moment.js", "momentjs", "requirejs",
    "socket.io", "datatables", "select2", "chart.js", "chartjs", "mathjax", "highlight.js", "ace-builds",
    "monaco-editor", "swfobject", "modernizr", "cannon.js", "matter-js", "ammo.js", "dat.gui", "gl-matrix",
    "tween.js", "gsap",
    # found missing in tests on real games
    "lcc", "portable-file-dialogs",
    # Require independent package evidence. Teams write their own adapters under these names.
    "libretro-common", "sokol", "qoi", "pl_mpeg", "fontstash", "basisu", "nanovg",
    "tinyobjloader-c", "simdjson", "jsoncons", "rapidcsv", "minizip-ng", "libarchive",
    "libjxl", "libavif", "libspng", "libheif", "libyuv", "libass", "libopenmpt", "libsoxr",
    "libebur128", "speex", "opus", "vorbis", "theora", "soundtouch",
    "tracy", "tracy-profiler", "remotery", "microprofile", "marl", "mimalloc-redirect",
    "spirv-tools-shared", "dxc", "directx-headers", "d3d12memoryallocator", "webgpu-headers",
    "dawn", "wgpu-native", "vma", "glmnet", "squirrel", "wren", "angelscript-sdk",
    "steamworksnet", "unitymathematics", "unitycollections", "unity.addressables",
    "unity.render-pipelines.core", "godot-sqlite", "godot-cpp-bindings", "godotopenxr",
    "filament", "meshoptimizer-js", "basis_universal_transcoder", "meshopt", "assimpnet",
}
# Libraries that are usually dropped in as single files, wherever they are.
_LIBRARY_FILE = re.compile(
    r"(?:^|/)(?:stb_\w+\.[ch]|imstb_\w+\.h|sqlite3(?:ext)?\.[ch]|miniz\.[ch]|tinyxml2?\.(?:h|cpp)|lodepng\.(?:h|c|cpp)"
    r"|cjson\.[ch]|pugixml\.[ch]pp|pugiconfig\.hpp|xxhash\.[ch]|catch\.hpp|doctest\.h|miniaudio\.h|glad\.[ch]"
    r"|imgui\.(?:h|cpp)|imgui_(?:demo|draw|tables|widgets|internal|impl_\w+)\.(?:h|cpp)|jquery(?:-ui)?(?:[-.]\d[\w.]*)?\.js"
    r"|minijson\.cs|simplejson\.cs)$")
# Names that a library's file and a game's own file can share ("md5.h" is also a 3D model format). The name counts only
# when the comments at the top of the file say it is that library.
_CONFIRMED_FILES = [(re.compile(r"(?:^|/)(?:" + name + r")$"), re.compile(proof, re.I)) for name, proof in (
    (r"qoi\.h", r"Quite OK Image|phoboslab\.org"),
    (r"cgltf(?:_write)?\.h", r"jkuhlmann/cgltf|single-file glTF"),
    (r"libretro\.h", r"libretro API header|RetroArch team"),
    (r"json(?:_fwd)?\.hpp", r"JSON for Modern C\+\+|nlohmann/json"),
    (r"dr_(?:mp3|wav|flac)\.h", r"mackron/dr_libs|David Reid"),
    (r"tiny_obj_loader\.h", r"tinyobjloader|Syoyo Fujita"),
    (r"tiny_gltf\.h", r"syoyo/tinygltf|Syoyo Fujita"),
    (r"vk_mem_alloc\.h", r"Vulkan Memory Allocator|GPUOpen-LibrariesAndSDKs"),
    (r"nanovg(?:_gl\d?)?\.[ch]|fontstash\.h", r"Mikko Mononen|memononen"),
    (r"ufbx\.[ch]", r"ufbx/ufbx|UFBX -|Samuli Raivio"),
    (r"sokol_\w+\.h", r"floooh/sokol|Andre Weissflog"),
    (r"mikktspace\.[ch]", r"Morten S\S*rensen|Morten S\S* Mikkelsen|MikkTSpace"),
    (r"pl_mpeg\.h", r"phoboslab|Dominic Szablewski"),
    (r"png(?:conf|libconf|priv|struct|info)?\.h|png\w*\.c", r"libpng version|PNG reference library|libpng licen[sc]e"),
    (r"jpeglib\.h|jconfig\.h|jmorecfg\.h|jerror\.h", r"Independent JPEG Group"),
    (r"zlib\.h|zconf\.h", r"'zlib' general purpose compression|zlib\.h --|zconf\.h --"),
    (r"bzlib\.h", r"bzip2/libbzip2"),
    (r"(?:sdl_opengl\w*_)?(?:gl|gl2|gl3|gl31|glx?|wgl|egl|gl2|gl3)(?:ext|platform)?\.h",
     r"Khronos Group|SGI Free Software (?:B License|License B)|Silicon Graphics"),
    (r"sdl\.h|sdl_\w+\.h", r"Simple DirectMedia Layer"),
    (r"glew\.[ch]|wglew\.h|glxew\.h", r"OpenGL Extension Wrangler"),
    (r"getopt(?:_long|1|_int)?\.[ch]", r"implementation of getopt|getopt for GNU|declarations for getopt|NetBSD Foundation"),
    (r"nestegg\.[ch]", r"Mozilla Foundation"),
    (r"halloc\.[ch]", r"swapped\.cc/halloc|Alex Pankratov"),
    (r"unzip\.[ch]|zip\.[ch]|ioapi\.[ch]|crypt\.h", r"Gilles Vollant|MiniZip"),
    (r"md5\w*\.[ch](?:pp)?", r"RSA Data Security|Peter Deutsch|Colin Plumb|Alexander Peslyak|Solar Designer"),
    (r"sha1\.[ch](?:pp)?", r"Steve Reid|Paul E\. Jones"),
    (r"uthash\.h|utlist\.h|utarray\.h|utstring\.h", r"Troy D\. Hanson"),
    (r"dirent\.h", r"Toni R[o\u00f6]nkk[o\u00f6]"),
    (r"stdint\.h|inttypes\.h", r"Alexander Chemeris"),
    (r"d?l?malloc\.[ch]", r"Doug Lea"),
    (r"strnatcmp\.[ch]", r"Martin Pool"),
    (r"mt19937\w*\.[ch](?:pp)?|mersenne\w*\.(?:h|c|cpp)", r"Makoto Matsumoto"),
)]
# Scaling filters that most emulators and 2D games copied from each other, often with the header replaced.
_OFTEN_COPIED = re.compile(r"(?:^|/)(?:hq[234]x\w*|2xsai\w*)\.\w+$")
# Game providers. Generic words (Mirror, Spine, Bolt, Photon ...) are in AMBIGUOUS_DIRS instead: a game can easily have
# its own folder with that name.
KNOWN_PACKAGE_DIRS = {
    "fmod", "fmodstudio", "wwise", "aksoundengine", "criware", "demigiant", "dotween", "dotweenpro",
    "photonunitynetworking", "photonlibs", "photonrealtime", "photonchat", "textmesh pro", "textmeshpro", "sirenix",
    "odin inspector", "cinemachine", "zenject", "extenject", "unirx", "unitask", "newtonsoft.json", "json.net",
    "leantween", "ngui", "playmaker", "steamworks.net", "steamworkssdk", "googleplaygames", "googlemobileads",
    "facebooksdk", "appsflyer", "astarpathfindingproject", "easy save 3", "naughtyattributes", "dissonance",
    "eossdk", "eos-sdk", "imgui", "dear imgui", "rapidjson", "nlohmann", "glfw", "sdl2", "bullet3", "box2d",
    "physx", "assimp", "freetype", "zlib", "libpng", "openssl", "cocos2d", "cocos2d-x", "asset store tools",
    "assetstoretools", "behavior designer", "rewired", "amplifyshadereditor", "oculus", "steamvr",
    # Unity Asset Store publishers and products
    "moremountains", "opsive", "pixel crushers", "pixelcrushers", "hutonggames", "rootmotion", "febucci", "doozy",
    "doozyui", "i2 localization", "i2localization", "magicacloth", "magicacloth2", "dynamicbone", "animancer",
    "easytouch", "easytouchbundle", "invector-3rdpersoncontroller", "procedural worlds", "vegetation studio",
    "vegetation studio pro", "unistorm", "kriptofx", "hovl studio", "epic toon fx", "jmo assets", "synty",
    "syntystudios", "polygonal mind", "amplifyimpostors", "amplifyocclusion", "highlightplus", "best http",
    "besthttp", "fishnet", "photonvoice", "photonfusion", "vcontainer", "messagepack", "fullserializer",
    "triangle.net", "leantouch", "leanpool", "kinematiccharactercontroller",
    # online services, advertising and analytics
    "playfabsdk", "playfabeditorextensions", "maxsdk", "externaldependencymanager", "playservicesresolver",
    "discord_game_sdk", "discord-rpc", "easyanticheat", "battleye",
    # C and C++ libraries
    "sdl3", "sdl_image", "sdl_mixer", "sdl_ttf", "sdl_net", "glew", "glad", "openal-soft", "libogg", "libvorbis",
    "libcurl", "luajit", "tinyxml", "tinyxml2", "pugixml", "joltphysics", "recastnavigation", "enet", "raknet",
    "slikenet", "spdlog", "angelscript", "freeimage", "libjpeg", "libjpeg-turbo", "jpeg-6", "jpeg-6b", "lz4", "zstd",
    "directxtk", "directxtex", "meshoptimizer", "miniaudio", "speedtree", "scaleform", "havok", "ffmpeg", "libtheora",
    "steamworks_sdk", "steamworks sdk", "mbedtls", "libwebsockets", "protobuf", "flatbuffers",
    # Unity: code, editor and AI tools
    "photon unity networking", "mirrornetworking", "zstring", "memorypack", "messagepipe", "odinserializer",
    "odin serializer", "odin validator", "yarnspinner", "yarn spinner", "adventure creator", "adventurecreator",
    "corgiengine", "topdownengine", "infiniterunnerengine", "behaviordesigner", "emerald ai", "nodecanvas",
    "flowcanvas", "paradoxnotion", "xnode", "naninovel", "articy", "ingamedebugconsole", "srdebugger", "stompyrobot",
    "tayx", "lunarconsole", "loxodon", "xlua", "tolua", "sluaunity", "hybridclr", "ilruntime", "opencvforunity",
    "probuilder", "progrids", "polybrush", "procore",
    # Unity: visuals, terrain and animation
    "microsplat", "megasplat", "crestocean", "stylizedwater2", "stylized water 2", "cozy weather", "weathermaker",
    "weather maker", "enviro3", "curvysplines", "dreamteck", "bansheegz", "easyroads3d", "meshbaker", "gpuinstancer",
    "the vegetation engine", "quickoutline", "quick outline", "final ik", "finalik", "puppetmaster",
    "fimpossible creations", "umotioneditor", "veryanimation", "live2d", "spine-unity", "spine-csharp", "spine-cpp",
    "spine-c", "dragonbones", "anima2d", "puppet2d", "tk2d", "tk2droot", "2dtoolkit", "supertiled2unity",
    "tiled2unity", "univrm", "unigltf", "gltfast", "gltfutility", "trilib", "trilib2",
    # Unity: interface, sound, video and phones
    "unity-ui-extensions", "unity ui extensions", "enhancedscroller", "superscrollview", "textanimator",
    "text animator", "supertextmesh", "trueshadow", "softmaskforugui", "nicevibrations", "nice vibrations",
    "masteraudio", "darktonic", "dark tonic", "koreographer", "avprovideo", "avpro video", "zfbrowser", "vuplex",
    "uniwebview", "nativegallery", "nativeshare", "nativefilepicker", "simplefilebrowser", "voxelbusters",
    "easymobile",
    # networking, stores and VR
    "kcp2k", "litenetlib", "riptidenetworking", "lidgren", "lidgren.network", "darkrift", "forgenetworking", "mlapi",
    "smartfoxserver", "sfs2x", "normcore", "nakama", "colyseus", "facepunch.steamworks", "heathen engineering",
    "epiconlineservices", "gamenetworkingsockets", "steamnetworkingsockets", "yojimbo", "openvr", "openxr-sdk",
    "vrtk", "hurricanevr", "mrtk", "microsoft.mixedreality.toolkit", "vrcsdk", "udonsharp", "vuforia", "easyar",
    # Unreal and Godot plugins
    "vrexpansionplugin", "voxelplugin", "ultradynamicsky", "cesiumforunreal", "runtimemeshcomponent",
    "advancedsessionsplugin", "advancedsteamsessions", "unlua", "puerts", "sluaunreal", "varest", "dialogic",
    "dialogue_manager", "gdunit4", "terrain_3d", "phantom_camera", "godot-jolt", "godotsteam", "beehave", "limboai",
    "godot-cpp", "zylann.terrain", "zylann.hterrain",
    # engines, physics and rendering
    "irrlicht", "irrlichtmt", "bgfx", "bimg", "raylib", "sfml", "love2d", "libgdx", "monogame", "fna", "nuklear",
    "imguizmo", "implot", "rmlui", "librocket", "cegui", "mygui", "noesisgui", "optick", "easy_profiler", "renderdoc",
    "vulkanmemoryallocator", "vulkan-headers", "volk", "glslang", "spirv-cross", "spirv-headers", "spirv-tools",
    "spirv-reflect", "shaderc", "directxmesh", "uvatlas", "nvapi", "ags_lib", "fidelityfx", "fidelityfx-sdk",
    "ffx_fsr2", "basis_universal", "ktx-software", "libktx", "astc-encoder", "astcenc", "libsquish", "compressonator",
    "etcpak", "tinyobjloader", "tinygltf", "cgltf", "fbxsdk", "openfbx", "ufbx", "draco", "openexr", "tinyexr",
    "gl3w", "freeglut", "sdl_gfx", "sdl2_image", "sdl2_mixer", "sdl2_ttf", "sdl2_net", "bulletphysics",
    "reactphysics3d", "openvdb", "opensubdiv", "flecs", "entt", "rvo2", "fastnoise", "fastnoiselite", "libnoise",
    "mikktspace", "xatlas", "ozz-animation", "v-hacd", "vhacd", "mojoshader", "physfs", "physicsfs",
    # sound and video
    "openal", "libopus", "opusfile", "libflac", "dr_libs", "minimp3", "mpg123", "libmad", "libsndfile",
    "libsamplerate", "soloud", "libmodplug", "libxmp", "libvpx", "libaom", "dav1d", "binksdk", "steamaudio",
    "speexdsp", "rnnoise", "kissfft", "pffft",
    # found missing in tests on real games
    "discordgamesdk", "_mkglow", "mkglow", "gamespy", "streflop",
}
# "SDL2-2.0.14", "zlib_1.2.11": the same library with its version in the folder name.
_FOLDER_VERSION = re.compile(r"[-_. ]v?\d+(?:\.\d+)+[a-z]?$")
_FOLDER_DIGITS = re.compile(r"(?<=[a-z]{3})\d{1,4}$")  # "libpng15", "zlib123": needs more proof than the name
# Namespaces that only the provider's own source declares; found wherever the files were moved to. Teams write their own
# PlayMaker actions in HutongGames.PlayMaker.Actions, so that one is left out.
_PROVIDER_NAMESPACE = re.compile(
    r"^[ \t]*namespace[ \t]+(?:DG\.(?:Tweening|DemiLib|DemiEditor|DOTweenEditor)|HutongGames\.PlayMaker(?!\.Actions)|MoreMountains"
    r"|Opsive|PixelCrushers|Sirenix|Photon\.(?:Pun|Realtime|Chat|Voice)|ExitGames|RootMotion|Febucci|Doozy|TMPro|Cinemachine"
    r"|Zenject|UniRx|Cysharp\.Threading|VContainer|Newtonsoft\.Json|MessagePack|FullSerializer|FMODUnity|FMOD|AK\.Wwise|CriWare"
    r"|Spine\.Unity|FishNet|BestHTTP|I2\.Loc|ES3Internal|Rewired|KinematicCharacterController|MagicaCloth2?|Animancer"
    r"|BehaviorDesigner|AmplifyShaderEditor|AmplifyImpostors|HighlightPlus|Lean\.(?:Touch|Pool)|Steamworks|Valve\.VR"
    r"|PlayFab|Firebase|GameAnalyticsSDK|GoogleMobileAds|AppsFlyerSDK|Facebook\.Unity|UnityStandardAssets)(?![\w])", re.M)
# Epic is missing on purpose: Unreal's templates put its copyright line into the team's own new files.
_PROVIDER_COPYRIGHT = re.compile(
    r"(?:copyright|\(c\)|\u00a9)[^\n]{0,40}?\b(?:Audiokinetic|Firelight Technologies|Unity Technologies|NVIDIA|Exit Games"
    r"|Demigiant|Esoteric Software|CRI Middleware|Facebook Technologies|Khronos Group|RAD Game Tools|Havok|Sirenix"
    # authors of widely copied libraries: zlib, JPEG, SDL, Lua, Ogg/Vorbis, curl, Box2D, Bullet, RapidJSON
    r"|Jean-loup Gailly|Mark Adler|Thomas G\. Lane|Sam Lantinga|Lua\.org|Xiph\.Org|Daniel Stenberg|Erin Catto"
    r"|Erwin Coumans|Milo Yip|Silicon Graphics|Info-ZIP|Gilles Vollant|Sun Microsystems|Free Software Foundation"
    # libpng and WebM's nestegg
    r"|Glenn Randers-Pehrson|Guy Eric Schalnat|Mozilla Foundation"
    r"|Stefan Gustavson|Stephan M\. Bernsee|Michael Kremmel|GameSpy Industries|Andrei Alexandrescu)\b"
    r"|copyright notice in lua\.h|by the Xiph\.Org Foundation", re.I)
# How older Unity editors mark an asset bought in the Asset Store, in its .meta file ("Free" and "Pro" say nothing).
_STORE_LICENCE = re.compile(rb"^[ \t]*licenseType:[ \t]*Store[ \t]*\r?$", re.M)
# Apple library bundles, Photon's products in its own folder, and where Unity's package manager unpacks a package's samples: Assets/Samples/<name>/<version>/.
_BUNDLED = re.compile(r"\.(?:xc)?framework/|(?:^|/)assets/samples/[^/]+/\d+\.\d+[^/]*/|(?:^|/)photon/(?:fusion|quantum|photon)[^/]*/")
# A built Unity game (<name>_Data next to <name>.exe) carries the Mono runtime's own files.
_PLAYER_MONO = re.compile(r"(?:^|/)[^/]+_data/mono/")
# "Copyright (C) 1994, 1995,\n# 1996  Free Software Foundation": the years push the name far away or onto the next line.
_YEARS_WRAPPED = re.compile(r"((?:19|20)\d\d)[ \t]*,?[ \t]*\n[ \t*#;/]*(?:dnl[ \t]+)?(?=(?:19|20)\d\d\b|Free Software Foundation)")
_YEAR_LIST = re.compile(r"(?:\b(?:19|20)\d\d\b[ \t,\-\u2013]*)+")
_NAMESPACE = re.compile(r"^[ \t]*namespace[ \t]+([A-Za-z_]\w*)", re.M)
OWN_NAMESPACE_SHARE = 0.30  # a namespace on this share of the team's C# lines is the team's
NAME_RULES = {"known package folder", "general library folder", "general library file", "Asset Store folder"}
HEADER_LINES = 40
MAIN_FOLDER_SHARE = 0.50  # a licensed folder with this much of the project's code is the game, not a library
_HOLDER = re.compile(r"copyright(?:text)?[ \t:]*(?:(?:\(c\)|\u00a9)[ \t]*)?((?:[\d,\-\u2013 \t]|present|by\b)*[^\W\d_][^\n]*)", re.I)
_LICENCE_FILE = re.compile(r"(?:un)?licen[sc]e|copying|copyright", re.I)
# Rules that say who published the code, not who wrote it: the team's own copyright line overrules them.
LICENCE_RULES = {"asset provider's copyright line", "open-source licence file", "outside Unity package",
                 "library file confirmed by its header"}
TEAM_HOLDER_SHARE = 0.10  # a copyright holder named on this share of the team's lines is the team
OWN_LICENCE_SHARE = 0.30  # above this share of the remaining lines, the licence is the project's own
_OPEN_LICENCE_TEXT = re.compile(
    r"(?P<mit>permission is hereby granted,? free of charge|(?:released|licensed|distributed) under (?:the )?(?:terms of the )?MIT\b)"
    r"|(?P<zlib>permission is granted to anyone to use this software)"
    r"|(?P<bsd>redistribution and use in source and binary forms)"
    r"|(?P<apache>licensed under the apache license)"
    r"|(?P<boost>distributed under the boost software license)"
    r"|(?P<mpl>subject to the terms of the mozilla public license)"
    r"|(?P<isc>permission to use, copy, modify, and(?:/or)? distribute this software for any purpose with or without fee"
    r"|(?:made available|released|licensed|distributed) under an? ISC(?:-style)? licen[sc]e)"
    r"|(?P<sgi>licensed under the sgi free software (?:b license|license b))"
    r"|(?P<bsd2>(?:released|licensed|distributed) under (?:the )?(?:terms of (?:the )?)?BSD licen[sc]e)"
    r"|(?P<png>released under the libpng license)"
    r"|(?P<mame>\blicense:[\w.+-]+ copyright-holders:)", re.I)  # the two lines every MAME file starts with
AMBIGUOUS_DIRS = {
    "plugins", "sdk", "sdks", "lib", "libs", "library", "libraries", "packages", "mirror", "spine", "bolt", "photon",
    "obi", "lua", "standard assets", "samples", "imported",
    # Services: the folder is as often the team's own wrapper as the provider's code.
    "firebase", "gameanalytics", "applovin", "ironsource", "levelplay", "unityads", "chartboost", "vungle", "adcolony",
    "onesignal", "playfab",
}
# Technologies teams often write their own layer for, in a folder with the same name ("Audio/OpenAL", "Physics/PhysX").
OFTEN_WRAPPED = {
    "sdl2", "sdl3", "glfw", "openal", "physx", "box2d", "havok", "joltphysics", "fmod", "wwise", "criware", "oculus", "steamvr",
    "openvr", "ffmpeg", "imgui", "dear imgui", "irrlicht", "sfml", "raylib", "monogame", "libgdx", "fna", "love2d", "bgfx",
    "nakama", "colyseus", "physfs", "entt", "flecs", "speedtree", "scaleform", "renderdoc", "steamaudio", "easyanticheat",
    "battleye", "nvapi", "fidelityfx", "enet", "raknet", "freetype", "assimp", "zlib", "lz4", "zstd", "libpng", "openssl",
    "vuforia", "easyar", "xlua", "live2d", "noesisgui", "angelscript", "luajit", "protobuf", "flatbuffers", "unlua",
    "rmlui", "nuklear", "volk", "draco", "appsflyer", "discord-rpc", "eossdk", "googleplaygames", "googlemobileads",
    "yojimbo", "openvdb", "optick", "darkrift", "mlapi", "litenetlib", "mrtk", "cegui",
    "gamespy",
}
# Folders that hold libraries, and what a copied library brings along. Build files are not on the list: every module of
# a team's own code has them too.
OWN_FOLDERS = {"scripts", "test", "tests"}  # below these, a library's name is often on code that only uses it
LIBRARY_HOLDERS = {"lib", "libs", "library", "libraries", "plugins", "addons", "contrib", "deps", "dep", "dependencies",
                   "sdk", "sdks", "middleware", "packages", "imported", "submodules"}
_LIBRARY_PAPERS = re.compile(r"^(?:licen[sc]e|copying|copyright|changelog|changes|authors|configure)(?:[-._].*)?$|^include$", re.I)
UNITY_PACKAGE_PREFIXES = ("com.unity.", "com.google.", "com.facebook.", "com.demigiant.", "com.cysharp.",
                          "com.valvesoftware.", "com.epicgames.", "com.meta.", "com.oculus.")
# Unreal's project settings: the company that makes the game.
_COMPANY_NAME = re.compile(r"^[ \t]*CompanyName[ \t]*=[ \t]*\"?([^\"\r\n]*?)\"?[ \t]*\r?$", re.M)
INSTALLED_PLUGIN_UNKNOWN = "installed plugin, maker or company unknown"
LEGAL_ENDINGS = {"ltd", "pvt", "inc", "llc", "gmbh", "corp", "co", "limited"}


def company_key(name: str) -> str:
    """One spelling per company: capitals, punctuation and legal endings ("Pvt Ltd", "Inc.") do not matter."""
    words = re.findall(r"[^\W_]+", name.casefold())
    while len(words) > 1 and words[-1] in LEGAL_ENDINGS:
        words.pop()
    return " ".join(words)

UPLUGIN_VENDORS = re.compile(r"epic games|audiokinetic|firelight|nvidia|valve|wwise|criware", re.I)
# A licence file this high up describes the project itself, not one component inside it.
_PROJECT_LEVEL_DIRS = {"", "assets/", "source/", "src/", "packages/", "scripts/", "plugins/", "game/", "client/", "server/"}

# ── generated evidence ──────────────────────────────────────────────────────

GENERATED_NAME = re.compile(
    r"(\.g\.cs$|\.g\.i\.cs$|\.designer\.cs$|\.generated\.[a-z+]+$|\.gen\.[a-z+]+$|_generated\.(h|cs|py|ts)$"
    r"|_pb2(_grpc)?\.py$|\.pb\.(h|cc|go|cs)$|\.grpc\.cs$|(^|/)moc_[^/]+\.cpp$|(^|/)qrc_[^/]+\.cpp$"
    r"|\.assemblyattributes\.cs$|(^|/)assemblyinfo\.cs$|\.min\.(js|css)$)",
    re.I,
)
_GENERATED_HEADER = re.compile(
    r"<auto-?generated|\bauto-?\s?generated\b|automatically generated|@generated\b|generated by a tool"
    r"|generated code exported from unrealheadertool|\bgenerated by \S+\.(?:py|pl|lua|rb|js|sh|php)\b",
    re.I,
)
_DO_NOT_EDIT = re.compile(r"\bDO NOT (?:EDIT|MODIFY)\b")  # upper case on purpose: prose uses lower case
# Generators that sign their output in an opening comment; only comments count, so code naming the tool does not.
_GENERATOR_COMMENT = re.compile(r"\bGENERATED AUTOMATICALLY FROM\b|(?i:\bgenerated by the grpc\b|\bgenerated by haxe\b)")
# What Unity's Shader Graph writes into the shader code it exports.
_SHADER_EXPORT = re.compile(r"\"ShaderGraphShader\"\s*=\s*\"true\"|^\s*// GraphKeywords:|^\s*// Graph Functions\s*$", re.M)
# The tool must sign the file itself: a comment line that starts with the statement and names a known tool. Looser
# wording is in handwritten files too ("Created by Julian Mayer", "list generated by menu").
_BUILD_TOOLS = r"(?:automake|aclocal|autoheader|autom4te|(?:GNU )?Autoconf|configure|libtool|(?:GNU )?Bison|(?:GNU )?flex|gperf|re2c|ragel|swig|protoc|premake\d?|cmake|cython|glade|fluid|wxFormBuilder|wxGlade|glad|gSOAP|ANTLR)"
_TOOL_SIGNED = re.compile(
    r"^[ \t/*#;]*(?:dnl[ \t]+)?(?:[\w./-]+[ \t]+)?(?:generated|created)(?: automatically)?(?: from [\w./-]+)? (?:by|with|using) "
    + _BUILD_TOOLS + r"\b"
    r"|^[ \t/*#;]*(?:A Bison parser, made (?:by|from)|A lexical scanner generated by flex|(?:ANSI-C|C\+\+|C|KR-C) code produced by gperf)",
    re.I | re.M)
# Files the GNU build tools copy into a project. Only next to a configure.ac, and only with the tools' own header.
_BUILD_HELPER = re.compile(
    r"(?:^|/)(?:configure|aclocal\.m4|missing|mkinstalldirs|install-sh|depcomp|compile|ylwrap|py-compile|test-driver"
    r"|config\.(?:guess|sub|rpath)|ltmain\.sh|libtool)$|(?:^|/)m4/[^/]+\.m4$")
_BUILD_HELPER_HEADER = re.compile(r"Free Software Foundation|^scriptversion=|Generated by GNU Autoconf", re.I | re.M)
_HEADER_BYTES = 2048
MINIFIED_LINE_BYTES = 255
MINIFIED_MIN_BYTES = 5_000

# Engine folder -> build output that only means "generated" next to that engine's project file.
ENGINE_OUTPUT_DIRS = {
    "Unity": {"library", "temp", "obj", "logs", "build", "builds", "memorycaptures"},
    "Unreal": {"intermediate", "binaries", "deriveddatacache", "saved"},
    "Godot": {".godot", ".import"},
}


@dataclass
class CodeFile:
    path: str  # relative, forward slashes
    language: str
    loc: int
    bucket: str = HANDWRITTEN
    rule: str = "own source"
    review: str = ""  # an ambiguous folder name this file sits under
    data_loc: int = 0
    data_rows: set[int] = field(default_factory=set, repr=False)  # one-based, for AI blame weights
    data_rules: dict[str, int] = field(default_factory=dict)
    data_review_loc: int = 0
    data_review_rules: dict[str, int] = field(default_factory=dict)
    data_evidence: list[dict] = field(default_factory=list, repr=False)
    data_provenance: list[dict] = field(default_factory=list, repr=False)
    data_review_evidence: list[dict] = field(default_factory=list, repr=False)
    data_source_candidates: list[dict] = field(default_factory=list, repr=False)


@dataclass
class Tree:
    """The classified code files of one checkout, plus what was counted but is not code."""

    root: Path
    engine: str
    engine_version: str
    files: list[CodeFile]
    data_loc: int = 0
    utf16_files: int = 0
    unversioned_skipped: int = 0
    warnings: list[str] = field(default_factory=list)

    data_files: int = 0
    embedded_files: int = 0
    embedded_lines: int = 0
    analysis: str = "local"
    skipped_text: dict[str, dict[str, Any]] = field(default_factory=dict)
    standalone_game_data: dict[str, dict[str, int]] = field(default_factory=dict)
    standalone_data_evidence: list[dict] = field(default_factory=list, repr=False)

    def loc(self, bucket: str | None = None) -> int:
        if bucket == DATA:
            return self.data_loc
        return sum(f.loc for f in self.files if bucket is None or f.bucket == bucket) + (
            self.data_loc if bucket is None else 0
        )

    def handwritten(self) -> list[CodeFile]:
        return [f for f in self.files if f.bucket == HANDWRITTEN]


# ── engine ──────────────────────────────────────────────────────────────────


def detect_engine(tree: Path) -> tuple[str, str, list[tuple[str, str]]]:
    """``(engine, version, [(engine, project folder)])``. The folder is relative, "" for the tree root."""
    found: list[tuple[str, str, str]] = []
    for root, dirs, names in os.walk(tree):
        dirs[:] = sorted(d for d in dirs if d not in VCS_DIRS)
        rel = Path(root).relative_to(tree).as_posix()
        rel = "" if rel == "." else rel
        if rel.count("/") >= 4:
            dirs[:] = []
        for name in sorted(names):
            low = name.lower()
            if low == "projectversion.txt" and Path(root).name == "ProjectSettings":
                text = _head(Path(root, name)).decode("utf-8", "replace")
                m = re.search(r"m_EditorVersion:\s*(\S+)", text)
                parent = Path(rel).parent.as_posix()
                found.append(("Unity", "" if parent == "." else parent, m.group(1) if m else ""))
            elif low.endswith(".uproject"):
                m = re.search(rb'"EngineAssociation"\s*:\s*"([^"]*)"', _head(Path(root, name), 65536))
                version = m.group(1).decode("utf-8", "replace") if m else ""
                # A source-built engine is recorded as a GUID, which is not a version.
                found.append(("Unreal", rel, version if re.match(r"^\d+(\.\d+)*$", version) else ""))
            elif low == "project.godot":
                found.append(("Godot", rel, ""))
            elif low.endswith(".yyp"):
                found.append(("GameMaker", rel, ""))
            elif low.endswith(".cryproject"):
                found.append(("CryEngine", rel, ""))
    if not found:
        return "unknown", "", []
    found.sort(key=lambda f: (f[1].count("/") if f[1] else -1, f[1], f[0]))
    engines = sorted({f[0] for f in found})
    version = next((f[2] for f in found if f[2]), "") if len(engines) == 1 else ""
    return "; ".join(engines), version, [(e, d) for e, d, _ in found]


# ── counting ────────────────────────────────────────────────────────────────


def _head(path: Path, limit: int = _HEADER_BYTES) -> bytes:
    try:
        with path.open("rb") as fh:
            return fh.read(limit)
    except OSError:
        return b""


def utf16_encoding(head: bytes) -> str:
    """The UTF-16 flavour of a file from its first bytes, "" when it is not UTF-16."""
    if head.startswith(b"\xff\xfe") and not head.startswith(b"\xff\xfe\x00\x00"):
        return "utf-16"
    if head.startswith(b"\xfe\xff"):
        return "utf-16"
    if len(head) >= 32:
        half = len(head) // 2
        if head[1::2].count(0) > 0.7 * half and head[0::2].count(0) < 0.05 * half:
            return "utf-16-le"
        if head[0::2].count(0) > 0.7 * half and head[1::2].count(0) < 0.05 * half:
            return "utf-16-be"
    return ""


def read_text(path: Path, limit: int = 4_000_000) -> str:
    """Source text whatever its encoding; "" when unreadable or larger than ``limit``."""
    try:
        if path.stat().st_size > limit:
            return ""
        data = path.read_bytes()
    except OSError:
        return ""
    enc = utf16_encoding(data[:_HEADER_BYTES])
    return data.decode(enc, "replace") if enc else data.decode("utf-8-sig", "replace")


def _scc(folder: Path, timeout: int) -> list[tuple[str, str, int]]:
    """``(relative path, scc language, code lines)`` for every file scc recognises under ``folder``."""
    if not shutil.which("scc"):
        raise RuntimeError("scc not found on PATH")
    base = folder.resolve()
    proc = subprocess.run(
        ["scc", "--by-file", "--format", "json", "--no-gitignore", "--no-ignore", "--no-scc-ignore",
         "--count-as", COUNT_AS, "--exclude-dir", ",".join(sorted(VCS_DIRS)), "."],
        capture_output=True, text=True, timeout=timeout, cwd=base,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "scc failed")[-500:])
    out = []
    for lang in json.loads(proc.stdout or "[]") or []:
        for f in lang.get("Files") or []:
            rel = os.path.normpath(str(f.get("Location") or "")).replace("\\", "/")
            if rel.rsplit(".", 1)[-1].lower() in SHADER_EXTS:
                name = SHADER_LANGUAGE
            else:
                name = str(lang.get("Name") or "Unknown")
            out.append((rel, name, int(f.get("Code") or 0)))
    return out


_SQUIRREL_TOKENS = re.compile(
    r'@"(?:[^"]|"")*"|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|'
    r'(?P<comment>/\*.*?(?:\*/|\Z)|//[^\r\n]*|\#[^\r\n]*)',
    re.S,
)
_TEST_DIRS = {"test", "tests", "__tests__", "unit_tests", "integration_tests", "playmodetests", "editmodetests"}
_TEST_NAME = re.compile(r"^test[_-]|(?:[._-](?:test|tests|spec)|[A-Z]\w*Tests?)$")
_SQUIRREL_VM_FILES = set(
    "sqapi sqarray sqbaselib sqclass sqclosure sqcompiler sqdebug sqfuncproto sqfuncstate sqlexer "
    "sqmem sqobject sqopcodes sqpcheader sqstate sqstring sqtable squserdata squtils sqvm".split()
)
_SQUIRREL_LIBRARY_FILES = set(
    "sqstdaux sqstdblob sqstdblobimpl sqstdio sqstdmath sqstdrex sqstdstream sqstdstring sqstdsystem".split()
)


def _bundled_squirrel(tree: Path, paths: set[str]) -> set[str]:
    """Recognize upstream files by the VM layout and the upstream notice in its public header."""
    sources_by_dir: dict[Path, dict[str, list[str]]] = {}
    for rel in paths:
        path = Path(rel)
        if path.suffix.lower() in {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp"}:
            sources_by_dir.setdefault(path.parent, {}).setdefault(path.stem.lower(), []).append(rel)
    bundled: set[str] = set()
    for runtime, files in sources_by_dir.items():
        if runtime.name.lower() != "squirrel" or not {"sqapi", "sqcompiler", "sqvm"} <= files.keys():
            continue
        layout = runtime.parent
        headers = (runtime, layout, layout / "include")
        if not any(
            p in paths and re.search(rb"copyright[^\r\n]+alberto demichelis", _head(tree / p), re.I)
            for parent in headers for p in [(parent / "squirrel.h").as_posix()]
        ):
            continue
        components = [
            (runtime, _SQUIRREL_VM_FILES),
            (layout / "sqstdlib", _SQUIRREL_LIBRARY_FILES),
            (runtime / "sqstdlib", _SQUIRREL_LIBRARY_FILES),
            *((parent, _SQUIRREL_LIBRARY_FILES | {"squirrel", "sqconfig"}) for parent in headers),
        ]
        for folder, upstream_names in components:
            for stem, files in sources_by_dir.get(folder, {}).items():
                if stem in upstream_names:
                    bundled.update(files)
    return bundled


def _looks_like_text(head: bytes) -> bool:
    if not head:
        return False
    if utf16_encoding(head):
        return True
    # Many translations use legacy 8-bit encodings. NUL and C0 control bytes catch common binary assets.
    return b"\0" not in head and not re.search(rb"[\x01-\x08\x0e-\x1f]", head)


def _game_data(path: Path, rel: str, head: bytes, simutrans: bool) -> tuple[str, int] | None:
    """Identify game data by its format or repository context, then count its visible data lines."""
    suffix = path.suffix.lower()
    if not _looks_like_text(head):
        return None
    if suffix in {".tscn", ".escn", ".tres"}:
        text = read_text(path, limit=50_000_000)
        heading = "gd_resource" if suffix == ".tres" else "gd_scene"
        if not re.search(rf"(?m)^\s*\[{heading}(?:\s|\])", text[:4096]) or re.search(
            r"(?m)^\s*(?:script/source|source_code)\s*=", text
        ):
            return None
        return ("Godot resource" if suffix == ".tres" else "Godot scene",
                sum(bool(line.strip() and not line.lstrip().startswith(";")) for line in text.splitlines()))
    if suffix in {".tmx", ".tsx"} and re.search(
        rb"(?s)^\s*(?:<\?xml[^>]+\?>\s*)?(?:<!--.*?-->\s*)*<" +
        (rb"map(?:\s|>)" if suffix == ".tmx" else rb"tileset\s+[^>]*\btilewidth\s*="),
        head.removeprefix(b"\xef\xbb\xbf"),
    ):
        text = read_text(path, limit=50_000_000)
        if text:
            visible = re.sub(r"<!--.*?-->", lambda match: "\n" * match[0].count("\n"), text, flags=re.S)
            return ("Tiled map" if suffix == ".tmx" else "Tiled tileset",
                    sum(bool(line.strip()) for line in visible.splitlines()))
    if not simutrans or suffix not in {".tab", ".dat"} or not (
        rel.startswith(("simutrans/", "themes.src/")) or rel in {"src/base.tab", "src/toolkit_text.dat", "src/script_ai_text.dat"}
    ):
        return None
    text = read_text(path, limit=50_000_000)
    if not text:
        return None
    if suffix == ".dat" and not re.search(r"(?im)^\s*obj\s*=", text):
        return None
    kind = "Simutrans object definitions" if suffix == ".dat" else (
        "Simutrans translation" if rel.startswith("simutrans/text/") or rel == "src/base.tab" else "Simutrans configuration"
    )
    return kind, sum(bool(line.strip() and not line.lstrip().startswith("#")) for line in text.splitlines())


def _count(
    tree: Path, timeout: int, *,
    skipped_text: dict[str, dict[str, Any]] | None = None,
    in_scope: Callable[[str], bool] = lambda path: True,
) -> tuple[list[tuple[str, str, int]], int]:
    """Count SCC languages and Squirrel, and record text files missed by both counters."""
    rows = {path: (path, lang, loc) for path, lang, loc in _scc(tree, timeout)}
    converted = 0
    simutrans = (tree / "simutrans/config/simuconf.tab").is_file() and (tree / "src/simutrans").is_dir()
    with tempfile.TemporaryDirectory(prefix="game-utf8-") as tmp:
        for root, dirs, names in os.walk(tree):
            dirs[:] = sorted(d for d in dirs if d not in VCS_DIRS)
            for name in sorted(names):
                path = Path(root, name)
                rel = path.relative_to(tree).as_posix()
                ext = path.suffix.lower()
                audit = skipped_text is not None and rel not in rows and in_scope(rel)
                if ext not in SOURCE_EXTS and ext not in GAME_DATA_EXTS and not audit:
                    continue
                if path.is_symlink() or not path.is_file():
                    continue
                head = _head(path)
                if ext in GAME_DATA_EXTS and (data := _game_data(path, rel, head, simutrans)):
                    rows[rel] = (rel, *data)
                    continue
                if ext in {".tscn", ".escn", ".tres"}:
                    # Keep mixed resources that SCC counted under source for review.
                    if rel in rows:
                        rows[rel] = (rel, "Godot resource to review", rows[rel][2])
                if ext == ".nut" and _looks_like_text(head):
                    text = read_text(path, limit=50_000_000)
                    if text:
                        code = _SQUIRREL_TOKENS.sub(
                            lambda match: "\n" * match[0].count("\n") if match["comment"] else match[0], text
                        )
                        rows[rel] = (rel, "Squirrel", sum(bool(line.strip()) for line in code.splitlines()))
                        continue
                if ext in SOURCE_EXTS and utf16_encoding(head):
                    text = read_text(path, limit=50_000_000)
                    if text:
                        copy = Path(tmp, rel)
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        copy.write_text(text, encoding="utf-8")
                        converted += 1
                    continue
                if skipped_text is not None and audit and _looks_like_text(head):
                    try:
                        size = path.stat().st_size
                    except OSError:
                        continue
                    entry = skipped_text.setdefault(ext or "(no extension)", {"files": 0, "bytes": 0, "examples": []})
                    entry["files"] += 1
                    entry["bytes"] += size
                    if len(entry["examples"]) < 5:
                        entry["examples"].append(rel)
        if converted:
            for path, lang, loc in _scc(Path(tmp), timeout):
                rows[path] = (path, lang, loc)
    return sorted(rows.values()), converted


# ── rules ───────────────────────────────────────────────────────────────────


_COMMENT = re.compile(
    r"/\*.*?(?:\*/|\Z)|--\[\[.*?(?:\]\]|\Z)|\"\"\".*?(?:\"\"\"|\Z)|(?<!:)//[^\n]*|^[ \t]*(?:\#|--|;|')[^\n]*", re.S | re.M)


def header_comments(text: str) -> str:
    """The comments in a file's opening lines. Code is left out: a credits screen names other people's licences too."""
    return "\n".join(_COMMENT.findall("\n".join(text.splitlines()[:HEADER_LINES])))


def copyright_holders(text: str) -> list[str]:
    """Names on the copyright lines of a text, shortened to two words: "meta platforms" for "(c) 2023 Meta Platforms, Inc."."""
    out = []
    for line in _HOLDER.findall(text):
        name = re.split(r"[(<]|https?:|all rights reserved|\S+@", line, maxsplit=1, flags=re.I)[0]
        words = re.findall(r"[^\W_]+", re.sub(r"\b(?:19|20)\d\d\b|\bpresent\b|^\W*by\b|^\W*the\b", " ", name.lower()))
        if len("".join(words)) > 2 and words[:2] != ["free", "software"]:
            out.append(" ".join(words[:2]))
    return out


def looks_like_library(parents: list[str], versioned: bool, children: Iterable[str]) -> bool:
    """Is a folder with a library's name really that library, and not the team's own code around it? Lower-case names."""
    return versioned or bool(LIBRARY_HOLDERS & set(parents)) or any(_LIBRARY_PAPERS.match(c) for c in children)


class Rules:
    """Third-party and generated evidence for one tree, gathered once, then asked per file."""

    def __init__(
        self,
        tree: Path,
        projects: list[tuple[str, str]],
        *,
        external_dirs: Iterable[str] = (),
        license_roots: Iterable[str] = (),
        dependency_roots: Iterable[str] = (),
        has_oss_spdx: Callable[[Path], bool] = lambda path: False,
        ai_header: Callable[[str], bool] = lambda text: False,
    ) -> None:
        self.tree = tree
        self.projects = projects
        self.external_dirs = [d.strip("/").lower() + "/" for d in external_dirs]
        self.license_roots = [r.lower() for r in license_roots if self._component_root(r)]
        self.dependency_roots = [r.lower() for r in dependency_roots if r]
        self.has_oss_spdx = has_oss_spdx
        self.ai_header = ai_header
        self._plugin_cache: dict[str, str] = {}
        self._library_cache: dict[str, bool] = {}
        self._autotools_cache: dict[str, bool] = {}
        self._engine_dirs = {
            ((d.lower() + "/") if d else "") + out + "/"
            for engine, d in projects for out in ENGINE_OUTPUT_DIRS.get(engine, ())
        }
        self._has_unreal = any(e == "Unreal" for e, _ in projects)
        # {Unreal project folder + "/": names (lower case) of the plugins its .uproject lists with a MarketplaceURL}
        self._uproject_market = {
            (d.lower() + "/") if d else "": self._marketplace_in_uproject(tree / d) for e, d in projects if e == "Unreal"
        }
        # {Unreal project folder + "/": its CompanyName from Config/DefaultGame.ini, "" when not set}
        self._company = {(d.lower() + "/") if d else "": self._company_name(tree / d) for e, d in projects if e == "Unreal"}
        self._plugin_note: dict[str, str] = {}  # folder -> review note of the manifest that decided it

    def _component_root(self, root: str) -> bool:
        low = root.lower()
        prefixes = {""} | {d.lower() + "/" for _, d in self.projects if d}
        return not any(low == p + top for p in prefixes for top in _PROJECT_LEVEL_DIRS)

    def third_party(self, rel: str) -> str:
        low = rel.lower()
        dirs = low.split("/")[:-1]
        if any(low.startswith(d) for d in self.external_dirs):
            return "svn external from another repository"
        for i, d in enumerate(dirs):
            if d in THIRD_PARTY_DIRS:
                return "third-party folder"
            if d in ASSET_STORE_DIRS:
                return "Asset Store folder"  # only a name: the team's namespace or copyright line gives it back
            name = _FOLDER_VERSION.sub("", d)
            if name in KNOWN_PACKAGE_DIRS or d in KNOWN_PACKAGE_DIRS:
                doubtful = name in OFTEN_WRAPPED or OWN_FOLDERS & set(dirs[:i])
                if not doubtful or self._library_folder(rel, i, name != d):
                    return "known package folder"
            elif name in GENERAL_LIBRARY_DIRS and self._library_folder(rel, i, name != d):
                return "general library folder"
            elif (name := _FOLDER_DIGITS.sub("", d)) != d and name in KNOWN_PACKAGE_DIRS | GENERAL_LIBRARY_DIRS:
                if self._library_folder(rel, i, False):
                    return "known package folder"
        if _BUNDLED.search(low):
            return "bundled library or package sample"
        if _PLAYER_MONO.search(low):
            return "Unity's Mono runtime in a built game"
        if _LIBRARY_FILE.search(low):
            return "general library file"
        if self._in_engine_source(dirs):
            return "engine source"
        if self._asset_store(rel):
            return "Unity Asset Store origin"
        if why := self._plugin_manifest(rel):
            return why
        if any(low.startswith(r) for r in self.dependency_roots):
            return "package-manager folder"
        if any(low.startswith(r) for r in self.license_roots):
            return "open-source licence file"
        if self.build_tool(rel):
            return ""  # the build tools' copyright line is in every file they write; see generated()
        text = self._start_of(rel)
        top = header_comments(text)
        if _PROVIDER_COPYRIGHT.search(_YEAR_LIST.sub(" ", _YEARS_WRAPPED.sub(r"\1, ", top))):
            return "asset provider's copyright line"
        if any(name.search(low) and proof.search(top) for name, proof in _CONFIRMED_FILES):
            return "library file confirmed by its header"
        if rel.endswith(".cs") and _PROVIDER_NAMESPACE.search(text):
            return "asset provider's namespace"
        return ""

    def build_tool(self, rel: str) -> str:
        """Files that a parser generator or the GNU build tools wrote or copied in."""
        text = self._start_of(rel)
        if _TOOL_SIGNED.search("\n".join(text.splitlines()[:15])):
            return "signed by a build tool"
        if _BUILD_HELPER.search(rel.lower()) and self._autotools(rel) \
                and _BUILD_HELPER_HEADER.search("\n".join(text.splitlines()[:HEADER_LINES])):
            return "build tool helper file"
        return ""

    def _autotools(self, rel: str) -> bool:
        """Is there a configure.ac in the file's folder or above it?"""
        parts = rel.split("/")[:-1]
        for i in range(len(parts), -1, -1):
            folder = "/".join(parts[:i])
            if folder not in self._autotools_cache:
                self._autotools_cache[folder] = any((self.tree / folder / n).is_file() for n in ("configure.ac", "configure.in"))
            if self._autotools_cache[folder]:
                return True
        return False

    def namespace(self, rel: str) -> str:
        """First part of the C# namespace a file declares: ``Studio`` for ``Studio.Game.UI``."""
        found = _NAMESPACE.search(read_text(self.tree / rel)) if rel.lower().endswith(".cs") else None
        return found.group(1) if found else ""

    def _start_of(self, rel: str) -> str:
        head = _head(self.tree / rel, 16_384)
        return head.decode(utf16_encoding(head) or "utf-8", "replace")

    def open_licence_header(self, rel: str) -> str:
        """The open-source licence named or quoted in the file's opening lines (possibly wrapped), "" without one."""
        if self.has_oss_spdx(self.tree / rel):
            return "spdx"
        top = header_comments(self._start_of(rel))
        found = _OPEN_LICENCE_TEXT.search(re.sub(r"[\s*/#;]+", " ", top))
        return found.lastgroup or "" if found else ""

    def holders(self, rel: str) -> set[str]:
        return set(copyright_holders(header_comments(self._start_of(rel))))

    def project_owner(self) -> set[str]:
        """The first copyright holder in each licence file of the top folder; later ones are often of bundled libraries."""
        out: set[str] = set()
        for path in self.tree.iterdir():
            if path.is_file() and _LICENCE_FILE.match(path.name):
                out.update(copyright_holders(read_text(path, limit=1_000_000))[:1])
        return out

    def _library_folder(self, rel: str, depth: int, versioned: bool) -> bool:
        parts = rel.split("/")[: depth + 1]
        folder = "/".join(parts)
        if folder not in self._library_cache:
            try:
                children = os.listdir(self.tree / folder)
            except OSError:
                children = []
            self._library_cache[folder] = looks_like_library([p.lower() for p in parts[:-1]], versioned, children)
        return self._library_cache[folder]

    def _in_engine_source(self, dirs: list[str]) -> bool:
        """An Unreal engine checked in next to the game: Engine/Source, Engine/Plugins, Engine/Shaders."""
        for i, d in enumerate(dirs[:-1]):
            if d == "engine" and dirs[i + 1] in {"source", "plugins", "shaders"}:
                prefix = Path(self.tree, *Path(*dirs[: i + 1]).parts)
                return self._has_unreal or self._ci_exists(prefix, "build", "build.version")
        return False

    def _ci_exists(self, folder: Path, *parts: str) -> bool:
        """``folder/parts`` exists, ignoring case (paths here were lower-cased)."""
        current = self.tree
        for part in [*folder.relative_to(self.tree).parts, *parts]:
            try:
                match = next((p for p in current.iterdir() if p.name.lower() == part.lower()), None)
            except OSError:
                return False
            if match is None:
                return False
            current = match
        return True

    def _asset_store(self, rel: str) -> bool:
        """Unity records a store asset in its .meta file: newer editors the product, older ones the licence type."""
        head = _head(self.tree / (rel + ".meta"), 8192)
        return b"AssetOrigin:" in head or bool(_STORE_LICENCE.search(head))

    def _plugin_manifest(self, rel: str) -> str:
        """The nearest package.json / .uplugin above the file, when it names an outside publisher."""
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        chain = []
        verdict = note = ""
        while parent:
            if parent in self._plugin_cache:
                verdict, note = self._plugin_cache[parent], self._plugin_note.get(parent, "")
                break
            chain.append(parent)
            found = self._manifest_verdict(self.tree / parent)
            if found is not None:
                verdict, note = found, self._plugin_note.get(parent, "")
                break
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        for folder in chain:
            self._plugin_cache[folder] = verdict
            if note:
                self._plugin_note[folder] = note
        return verdict

    @staticmethod
    def _marketplace_in_uproject(folder: Path) -> set[str]:
        """The plugins a .uproject in ``folder`` lists with a MarketplaceURL, by lower-case name."""
        out: set[str] = set()
        try:
            names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".uproject"))
        except OSError:
            return out
        for name in names:
            try:
                data = json.loads(read_text(folder / name, limit=1_000_000) or "{}")
            except json.JSONDecodeError:
                continue
            plugins = data.get("Plugins") if isinstance(data, dict) else None
            for entry in plugins if isinstance(plugins, list) else []:
                if isinstance(entry, dict) and str(entry.get("MarketplaceURL") or "").strip():
                    out.add(str(entry.get("Name") or "").strip().lower())
        out.discard("")
        return out

    @staticmethod
    def _company_name(folder: Path) -> str:
        """CompanyName in the project's Config/DefaultGame.ini, "" when the file or the name is missing."""
        config = folder / "Config"
        try:
            ini = next((p for p in config.iterdir() if p.name.lower() == "defaultgame.ini"), None)
        except OSError:
            return ""
        found = _COMPANY_NAME.search(read_text(ini, limit=1_000_000)) if ini else None
        return found.group(1).strip() if found else ""

    def _project_of(self, rel_folder: str, table: dict[str, Any]) -> str | None:
        """The key of ``table`` for the deepest Unreal project folder holding ``rel_folder``, None outside them."""
        low = rel_folder.lower() + "/"
        inside = [p for p in table if low.startswith(p)]
        return max(inside, key=len) if inside else None

    def _installed_by_other(self, rel_folder: str, created_by: str) -> str:
        """An installed plugin: third party when its maker is not the project's company. Without either name it stays
        with the team, and its folder is listed for review."""
        project = self._project_of(rel_folder, self._company)
        company = self._company.get(project, "") if project is not None else ""
        if not created_by.strip() or not company:
            self._plugin_note[rel_folder] = INSTALLED_PLUGIN_UNKNOWN
            return ""
        same = company_key(created_by) == company_key(company)
        return "" if same else "installed plugin by another maker"

    def _listed_in_uproject(self, rel_folder: str, plugin: str) -> bool:
        """Is the plugin in ``rel_folder`` inside an Unreal project whose .uproject lists it with a MarketplaceURL?"""
        low = rel_folder.lower() + "/"
        return any(low.startswith(prefix) and plugin.lower() in names for prefix, names in self._uproject_market.items())

    def _manifest_verdict(self, folder: Path) -> str | None:
        """None: no manifest here, look higher. "": a manifest that does not name an outside publisher."""
        try:
            names = os.listdir(folder)
        except OSError:
            return None
        for name in sorted(names):
            low = name.lower()
            if low != "package.json" and not low.endswith(".uplugin"):
                continue
            try:
                data = json.loads(read_text(folder / name, limit=1_000_000) or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if low == "package.json":
                return "outside Unity package" if str(data.get("name") or "").startswith(UNITY_PACKAGE_PREFIXES) else ""
            if str(data.get("MarketplaceURL") or data.get("FabURL") or "").strip():
                return "marketplace plugin"
            if self._listed_in_uproject(folder.relative_to(self.tree).as_posix(), name[: -len(".uplugin")]):
                return "marketplace plugin in the .uproject"
            if UPLUGIN_VENDORS.search(str(data.get("CreatedBy") or "")):
                return "vendor plugin"
            if data.get("Installed") is True:
                return self._installed_by_other(folder.relative_to(self.tree).as_posix(), str(data.get("CreatedBy") or ""))
            return ""
        return None

    def generated(self, rel: str) -> str:
        low = rel.lower()
        if any(low.startswith(d) for d in self._engine_dirs):
            return "engine build output"
        if self._has_unreal and "/intermediate/" in "/" + low:
            return "engine build output"
        if GENERATED_NAME.search(low):
            return "generated file name"
        if why := self.build_tool(rel):
            return why
        path = self.tree / rel
        head = _head(path)
        enc = utf16_encoding(head)
        text = head.decode(enc or "utf-8", "replace")
        top = "\n".join(text.splitlines()[:15])
        # "Generated by ChatGPT" is AI evidence about handwritten code, not tool output.
        signed = _GENERATED_HEADER.search(top) or _DO_NOT_EDIT.search(top) or _GENERATOR_COMMENT.search(header_comments(top))
        if signed and not self.ai_header(top):
            return "generated header"
        if low.endswith(".shader") and _SHADER_EXPORT.search(read_text(path)):
            return "shader exported by Shader Graph"
        if self._minified(path):
            return "minified or embedded data"
        return ""

    @staticmethod
    def _minified(path: Path) -> bool:
        try:
            size = path.stat().st_size
            if size < MINIFIED_MIN_BYTES:
                return False
            with path.open("rb") as fh:
                data = fh.read(2_000_000)
        except OSError:
            return False
        return len(data) / (data.count(b"\n") + 1) > MINIFIED_LINE_BYTES

    def review(self, rel: str) -> str:
        """Why a handwritten file deserves a look; it stays handwritten."""
        low = rel.lower()
        if any(name.search(low) for name, _ in _CONFIRMED_FILES):
            return "possible library filename"
        if _OFTEN_COPIED.search(low):
            return "often copied scaling filter"
        self._plugin_manifest(rel)
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if note := self._plugin_note.get(parent, ""):
            return note
        names = AMBIGUOUS_DIRS | KNOWN_PACKAGE_DIRS | GENERAL_LIBRARY_DIRS
        return next((d for d in low.split("/")[:-1] if d in names), "")


_STANDALONE_DATA_REASONS = {
    "SVG": "The file was counted as SVG vector artwork.",
    "Tiled map": "The .tmx file has the expected map element.",
    "Tiled tileset": "The .tsx file has the expected tileset element and tile width.",
    "Godot scene": "The file has a Godot scene header and no recognized inline script source field.",
    "Godot resource": "The file has a Godot resource header and no recognized inline script source field.",
    "Simutrans object definitions": "The file declares an object in a recognized Simutrans directory.",
    "Simutrans configuration": "The file is in a recognized Simutrans configuration location.",
    "Simutrans translation": "The file is in a recognized Simutrans translation location.",
}


def _standalone_data_entry(root: Path, path: str, language: str, loc: int) -> dict:
    entry = {"path": path, "data_loc": loc, "scope": "file", "format": language,
             "reason": _STANDALONE_DATA_REASONS.get(
                 language, f"The counter identified {language} as a standalone data format."
             )}
    if language == "SVG":
        head = _head(root / path, 8192)
        svg = re.search(rb"<svg\b[^>]*>", head, re.S)
        if svg and re.search(rb"""\binkscape:version\s*=\s*["'][^"']+["']""", svg[0]) and (
            b"http://www.inkscape.org/namespaces/inkscape" in svg[0]
        ):
            entry["provenance"] = {"kind": "vector_image", "producer": "Inkscape",
                                   "producer_confidence": "declared",
                                   "reason": "The SVG root declares the Inkscape namespace and an Inkscape version."}
    return entry


def _mesh_source_candidates(root: Path, rel: str, in_scope: Callable[[str], bool]) -> list[dict]:
    source = Path(rel)
    candidates = []
    for folder in dict.fromkeys((source.parent, Path("src-graphics"), Path("art"), Path("models"), Path("assets"))):
        candidate = folder / source.with_suffix(".blend").name
        path = root / candidate
        if (not in_scope(candidate.as_posix()) or path.is_symlink()
                or not path.resolve().is_relative_to(root.resolve()) or not path.is_file()):
            continue
        if _head(path, 12).startswith(b"BLENDER"):
            candidates.append({"path": candidate.as_posix(), "format": "Blender scene", "confidence": "possible",
                               "reason": "An in-scope Blender scene shares the mesh source file's stem."})
    return candidates


def classify(
    tree: Path,
    *,
    external_dirs: Iterable[str] = (),
    versioned: set[str] | None = None,
    license_roots: Iterable[str] = (),
    dependency_roots: Iterable[str] = (),
    has_oss_spdx: Callable[[Path], bool] = lambda path: False,
    ai_header: Callable[[str], bool] = lambda text: False,
    openai_key: str = "",
    openai_model: str = openai_loc.MODEL,
    tick: Callable[[int, int, str], None] | None = None,
    timeout: int = 600,
    log: logging.Logger | None = None,
) -> Tree:
    """Count and bucket every code file under ``tree``.

    ``versioned`` (repo-relative paths) drops files the repository does not hold: a local working copy often
    contains build output that was never committed."""
    engine, version, projects = detect_engine(tree)
    external_dirs = list(external_dirs)
    prefixes = tuple(d.strip("/") + "/" for d in external_dirs)

    def in_scope(rel: str) -> bool:
        return versioned is None or rel in versioned or rel.startswith(prefixes)

    skipped_text: dict[str, dict[str, Any]] = {}
    rows, converted = _count(tree, timeout, skipped_text=skipped_text, in_scope=in_scope)
    squirrel_files = _bundled_squirrel(tree, {rel for rel, _, _ in rows if in_scope(rel)})
    rules = Rules(
        tree, projects, external_dirs=external_dirs, license_roots=license_roots,
        dependency_roots=dependency_roots, has_oss_spdx=has_oss_spdx, ai_header=ai_header,
    )
    out = Tree(root=tree, engine=engine, engine_version=version, files=[], utf16_files=converted,
               skipped_text=skipped_text)
    if skipped_text:
        ordered = sorted(skipped_text, key=lambda ext: (-skipped_text[ext]["bytes"], ext))
        out.warnings.append(
            f"LOC coverage: {sum(entry['files'] for entry in skipped_text.values()):,} uncounted text files "
            f"({', '.join(ordered[:5])}). See skipped_text_by_extension in game_loc.json."
        )
    for rel, language, loc in rows:
        if not in_scope(rel):
            out.unversioned_skipped += 1
            continue
        qt_translation = rel.lower().endswith(".ts") and _head(tree / rel, 200).lstrip().startswith(b"<")
        if language.lower() in DATA_LANGUAGES or qt_translation:
            # Qt keeps translations in XML files that are also called .ts
            out.data_loc += loc
            out.data_files += 1
            if loc:
                out.standalone_data_evidence.append(
                    _standalone_data_entry(tree, rel, "Qt translation XML" if qt_translation else language, loc)
                )
            if Path(rel).suffix.lower() in GAME_DATA_EXTS:
                entry = out.standalone_game_data.setdefault(language, {"files": 0, "loc": 0})
                entry["files"] += 1
                entry["loc"] += loc
            continue
        item = CodeFile(rel, language, loc)
        if why := rules.third_party(rel):
            item.bucket, item.rule = THIRD_PARTY, why
        elif rel in squirrel_files:
            item.bucket, item.rule = THIRD_PARTY, "bundled Squirrel runtime source"
        elif why := rules.generated(rel):
            item.bucket, item.rule = GENERATED, why
        else:
            item.review = ("possible script embedded in Godot resource" if language == "Godot resource to review"
                           else rules.review(rel))
        out.files.append(item)
    _keep_own_licensed_folders(out, rules)
    _keep_own_namespace(out, rules)
    _apply_licence_headers(out, rules)
    # Finish all provenance corrections before splitting mixed source files.
    own = [item for item in out.handwritten() if item.loc > 0]

    def sources(selected=None):
        for index, item in enumerate(own):
            if selected is not None and index not in selected:
                continue
            path = tree / item.path
            if path.is_symlink() or not path.resolve().is_relative_to(tree.resolve()):
                raise RuntimeError("Source path outside checkout or symbolic link")
            text = read_text(path, limit=50_000_000)
            if not text:
                if openai_key:
                    raise openai_loc.AnalysisError(f"Cannot read source file {index+1} or file exceeds 50 MB.")
                out.warnings.append(f"Skipped embedded data check for {item.path} (unreadable or too large)")
                continue
            yield index, path.suffix[1:].lower(), text

    def record_data_evidence(item: CodeFile, raw: bytes, ext: str, evidence: dict[str, set[int]]) -> None:
        item.data_evidence.extend(embedded_data.row_evidence(evidence))
        provenance = embedded_data.provenance(raw, ext, evidence)
        item.data_provenance.extend(provenance)
        if any(entry["kind"] == "indexed_mesh" for entry in provenance):
            item.data_source_candidates = _mesh_source_candidates(tree, item.path, in_scope)

    data_rows: dict[int, set[int]] = {}
    if openai_key:
        out.analysis = openai_model
        if log:
            log.info("OpenAI %s: %d source files, %d code lines", out.analysis, len(own), out.loc(HANDWRITTEN))
        counts = openai_loc.classify(sources(), openai_key, tick, len(own), openai_model, data_rows=data_rows)
        # The model supplies the counted rows. Local signatures explain any payloads they intersect.
        for index, ext, text in sources(data_rows):
            if counts[index] <= own[index].loc:
                record_data_evidence(own[index], text.encode(), ext, {"OpenAI classification": data_rows[index]})
    else:
        for index, ext, text in sources():
            raw = text.encode()
            evidence, candidates = embedded_data.payload_rows(raw, ext)
            if evidence:
                data_rows[index] = set().union(*evidence.values())
                own[index].data_rules = {rule: len(rows) for rule, rows in evidence.items()}
                if len(data_rows[index]) <= own[index].loc:
                    record_data_evidence(own[index], raw, ext, evidence)
            if candidates:
                own[index].data_review_loc = len(set().union(*candidates.values()))
                own[index].data_review_rules = {rule: len(rows) for rule, rows in candidates.items()}
                own[index].data_review_evidence = embedded_data.row_evidence(candidates)
        counts = {index: len(rows) for index, rows in data_rows.items()}
    for index, count in counts.items():
        item = own[index]
        if count > item.loc:
            if openai_key:
                raise openai_loc.AnalysisError(f"OpenAI exceeded scc count for source file {index+1}. Retry the project.")
            out.warnings.append(f"Data rows exceeded scc count for {item.path}, retained as source")
            item.data_rules.clear()
        elif count:
            item.data_loc = count
            item.data_rows = data_rows.get(index, set())
            item.loc -= count
            out.data_loc += count
            out.embedded_lines += count
            out.embedded_files += 1
    for item in out.handwritten():
        if not item.path.lower().endswith(".lua"):
            continue
        path = tree / item.path
        if path.is_symlink():
            continue
        visual_rows = embedded_data.cartridge_visual_rows(read_text(path, limit=50_000_000).encode())
        extra_rows = visual_rows - item.data_rows
        if extra_rows:
            extra = len(extra_rows)
            if not item.data_loc:
                out.embedded_files += 1
            out.embedded_lines += extra
            out.data_loc += extra
            item.data_loc += extra
            item.data_rows.update(extra_rows)
            item.data_rules["TIC-80 visual data"] = extra
            record_data_evidence(item, b"", "lua", {"TIC-80 visual data": extra_rows})
    if log is not None:
        log.info(
            "loc: engine=%s total=%s handwritten=%s generated=%s third_party=%s data=%s (utf16 converted=%s)",
            engine, *(f"{n:,}" for n in (out.loc(), out.loc(HANDWRITTEN), out.loc(GENERATED), out.loc(THIRD_PARTY),
                                        out.data_loc)), converted,
        )
    return out


def _keep_own_licensed_folders(tree: Tree, rules: Rules) -> None:
    """Give back a folder with a licence file that holds most of the project's code: that is the game, not a library.

    Folders with a version in their path, or below a folder that holds libraries, stay third party at any size."""
    folders: dict[str, list[CodeFile]] = {}
    for f in tree.files:
        if f.rule != "open-source licence file":
            continue
        root = min((r for r in rules.license_roots if f.path.lower().startswith(r)), key=len)
        if not re.search(r"\d\.\d", root) and not LIBRARY_HOLDERS & set(root.split("/")):
            folders.setdefault(root, []).append(f)
    pool = tree.loc(HANDWRITTEN) + sum(f.loc for files in folders.values() for f in files)
    for files in folders.values():
        if sum(f.loc for f in files) > MAIN_FOLDER_SHARE * pool:
            for f in files:
                f.review = f.rule
                why = rules.generated(f.path)
                f.bucket, f.rule = (GENERATED, why) if why else (HANDWRITTEN, "main code folder with its own licence")


def _keep_own_namespace(tree: Tree, rules: Rules) -> None:
    """Give back files that only a folder or file name made third party, when they declare the team's own namespace.

    Teams keep wrappers and extensions of a library in a folder with its name."""
    named = [f for f in tree.files if f.rule in NAME_RULES and f.path.lower().endswith(".cs")]
    if not named:
        return
    lines: Counter[str] = Counter()
    own = [f for f in tree.files if f.bucket == HANDWRITTEN and f.path.lower().endswith(".cs")]
    for f in own:
        lines[rules.namespace(f.path)] += f.loc
    team = {n for n, loc in lines.items() if n and loc >= OWN_NAMESPACE_SHARE * sum(f.loc for f in own)}
    for f in named:
        if rules.namespace(f.path) in team:
            f.review = f.rule
            why = rules.generated(f.path)
            f.bucket, f.rule = (GENERATED, why) if why else (HANDWRITTEN, "own namespace in a library folder")


def _team_holders(tree: Tree, rules: Rules) -> set[str]:
    """The owner named in the project's licence, and copyright holders named across the team's own files. Files with an open-source licence have no say in it."""
    own = [f for f in tree.files if f.bucket == HANDWRITTEN]
    lines: Counter[str] = Counter()
    for f in own:
        names = rules.holders(f.path)
        if names and not rules.open_licence_header(f.path):
            for name in names:
                lines[name] += f.loc
    limit = TEAM_HOLDER_SHARE * sum(f.loc for f in own)
    return rules.project_owner() | {name for name, loc in lines.items() if loc >= limit}


def _apply_licence_headers(tree: Tree, rules: Rules) -> None:
    """Files that open with an open-source licence are third party, unless that is how the project marks its own files.

    Each licence is judged alone, so a library is still found in a project that marks its own files with another one."""
    team = _team_holders(tree, rules)
    for f in tree.files:
        if f.rule not in LICENCE_RULES | NAME_RULES:
            continue
        holders = rules.holders(f.path)
        # In a folder with a library's name the team must be the only owner: teams also sign libraries they patched.
        if team & holders if f.rule in LICENCE_RULES else holders and holders <= team:
            f.review = f.rule
            why = rules.generated(f.path)
            f.bucket, f.rule = (GENERATED, why) if why else (HANDWRITTEN, "the team's copyright line")
    own = [f for f in tree.files if f.bucket == HANDWRITTEN]
    limit = OWN_LICENCE_SHARE * sum(f.loc for f in own)
    by_licence: dict[str, list[CodeFile]] = {}
    for f in own:
        if (licence := rules.open_licence_header(f.path)) and not team & rules.holders(f.path):
            by_licence.setdefault(licence, []).append(f)
    for licence, files in by_licence.items():
        if sum(f.loc for f in files) <= limit:
            for f in files:
                why = "open-source SPDX header" if licence == "spdx" else "open-source licence text in the file"
                f.bucket, f.rule, f.review = THIRD_PARTY, why, ""


def report(tree: Tree) -> dict[str, Any]:
    """The JSON detail behind the summary columns: which rule decided how many files and lines."""
    rules: dict[str, dict[str, dict[str, int]]] = {b: {} for b in BUCKETS}
    if tree.data_files:
        rules[DATA]["standalone data"] = {"files": tree.data_files, "loc": tree.data_loc - tree.embedded_lines}
    if tree.embedded_files:
        rules[DATA]["embedded data"] = {"files": tree.embedded_files, "loc": tree.embedded_lines}
    languages: dict[str, dict[str, int]] = {}
    tests: dict[str, dict[str, int]] = {}
    for f in tree.files:
        entry = rules[f.bucket].setdefault(f.rule, {"files": 0, "loc": 0})
        entry["files"] += 1
        entry["loc"] += f.loc
        language = languages.setdefault(f.language, {"files": 0, **dict.fromkeys(BUCKETS, 0)})
        language["files"] += 1
        language[f.bucket] += f.loc
        language[DATA] += f.data_loc
        path = Path(f.path)
        if _TEST_DIRS.intersection(part.lower() for part in path.parts[:-1]) or _TEST_NAME.search(path.stem):
            test = tests.setdefault(f.bucket, {"files": 0, "loc": 0})
            test["files"] += 1
            test["loc"] += f.loc
    review: Counter[str] = Counter()
    for f in tree.files:
        if f.review:
            review[f.review] += f.loc
    return {
        "rules_version": RULES_VERSION,
        "data_analysis": tree.analysis,
        "engine": tree.engine,
        "engine_version": tree.engine_version,
        "total_loc": tree.loc(),
        "handwritten_loc": tree.loc(HANDWRITTEN),
        "generated_loc": tree.loc(GENERATED),
        "third_party_loc": tree.loc(THIRD_PARTY),
        "data_loc": tree.data_loc,
        "review_loc": sum(review.values()),
        "file_evidence": [
            {"path": f.path, "bucket": f.bucket, "loc": f.loc, "data_loc": f.data_loc,
             "rule": f.rule, "review": f.review,
             **({"data_rules": f.data_rules} if f.data_rules else {}),
             **({"data_evidence": f.data_evidence} if f.data_evidence else {}),
             **({"data_provenance": f.data_provenance} if f.data_provenance else {}),
             **({"data_source_candidates": f.data_source_candidates} if f.data_source_candidates else {}),
             **({"data_review_evidence": f.data_review_evidence} if f.data_review_evidence else {}),
             **({"data_review_loc": f.data_review_loc, "data_review_rules": f.data_review_rules} if f.data_review_loc else {})}
            for f in tree.files if f.bucket != HANDWRITTEN or f.review or f.data_loc or f.data_review_loc
        ],
        "standalone_game_data": tree.standalone_game_data,
        "standalone_data_evidence": tree.standalone_data_evidence,
        "data_review_loc": sum(f.data_review_loc for f in tree.files),
        "review_folders": dict(sorted(review.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_rule": {b: dict(sorted(r.items(), key=lambda kv: (-kv[1]["loc"], kv[0]))) for b, r in rules.items()},
        "source_by_language": dict(sorted(languages.items())),
        "test_source_by_bucket": tests,
        "skipped_text_by_extension": dict(sorted(tree.skipped_text.items())),
        "code_files": len(tree.files),
        "utf16_files_converted": tree.utf16_files,
        "unversioned_files_skipped": tree.unversioned_skipped,
        "warnings": tree.warnings,
    }


# ── people and time ─────────────────────────────────────────────────────────

BUILD_ACCOUNT = re.compile(
    r"\b(?:jenkins|teamcity|bamboo|buildbot|autobuild|gitlab-runner|horde)\b|unity[-_ ]?cloud[-_ ]?build"
    r"|(?:^|[\\/._-])(?:build|builder|buildserver|buildmachine|buildagent|buildmaster|ci|svc|automation|robomerge)(?:$|[@._-])",
    re.I,
)
UNKNOWN_AUTHOR = "(unknown)"


def person_key(name: str) -> str:
    """One key per account: case and a Windows ``DOMAIN\\`` prefix do not make a different person."""
    return name.strip().rsplit("\\", 1)[-1].casefold()


# Addresses that many people share or that a machine made up: never a reason to take two names for one person.
SHARED_EMAIL = re.compile(
    r"no-?reply|do-?not-?reply|(?:^|[.@])(?:localhost|localdomain|local|lan|internal|invalid|test|\(none\))$"
    r"|@(?:[^@]+\.)?example\.(?:com|org|net)$"
    r"|^(?:root|admin|administrator|user|users|nobody|none|unknown|unconfigured|anonymous|test|git|hg|svn|p4|perforce"
    r"|team|dev|devs|developer|developers|info|support|contact|office|hello|mail|you|me|name|email)@",
    re.I,
)
# GitHub gives every account its own noreply address, "login@" or "12345+login@users.noreply.github.com": unlike
# other noreply addresses it belongs to one person. A login is letters, digits and single inner hyphens; apps
# ("name[bot]") are not people.
GITHUB_USER_NOREPLY = re.compile(r"^(?:\d+\+)?([a-z0-9](?:-?[a-z0-9])*)@users\.noreply\.github\.com$")
MAX_NAMES_PER_EMAIL = 3  # an address used by more names than this is shared (a team or a placeholder), not one person
# A real address: the part after the @ holds a dot between other characters ("bob@studio.example", not "bob@work").
EMAIL_IN_TEXT = re.compile(r"([^\s<>@\"'(),;:]+)@(?:[^\s<>@\"'(),;:.]+\.)+[^\s<>@\"'(),;:.]+")


def hide_email(name: str) -> str:
    """An account or author name as it may be written out: any email address in it becomes the part before the @.
    Addresses are only read to tell people apart; no output file, log or warning holds one. A name that only looks
    like one, with no dot after the @ ("chatouille@work"), is shown unchanged."""
    return EMAIL_IN_TEXT.sub(r"\1", name)


def joinable_email(email: str) -> str:
    """The address, in lower case, if names that share it can be taken for one person; else "". Empty, noreply,
    localhost and machine names without a dot, placeholders, role addresses and build accounts are not. GitHub's
    per-account noreply address is the one noreply address that is a person's."""
    email = (email or "").strip().casefold()
    if github := GITHUB_USER_NOREPLY.match(email):
        return "" if BUILD_ACCOUNT.search(github.group(1)) else email
    local, at, domain = email.rpartition("@")
    if not at or not local or "." not in domain or SHARED_EMAIL.search(email) or BUILD_ACCOUNT.search(local):
        return ""
    return email


def _join_by_email(people: dict[str, dict[str, Any]], emails: dict[str, set[str]]) -> tuple[dict[str, str], list[str]]:
    """For each person key, the key of the person it is joined to (names sharing a usable address), and warnings."""
    names_of: dict[str, set[str]] = {}
    for key, found in emails.items():
        for email in found:
            names_of.setdefault(email, set()).add(key)
    parent = {key: key for key in people}

    def root(key: str) -> str:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    warnings = []
    for email, keys in sorted(names_of.items()):
        if len(keys) < 2:
            continue
        if len(keys) > MAX_NAMES_PER_EMAIL:
            shown = ", ".join(f'"{n}"' for n in sorted(people[k]["name"] for k in keys))
            warnings.append(f"{len(keys)} names use one email address ({shown}): more than {MAX_NAMES_PER_EMAIL}, so it "
                            "is taken for a shared address and they are counted as different people")
            continue
        first, *rest = sorted(keys)
        for key in rest:
            a, b = root(first), root(key)
            if a != b:
                parent[max(a, b)] = min(a, b)
    return {key: root(key) for key in people}, warnings


def history_summary(
    commits: Iterable[dict[str, Any]], is_bot: Callable[[str, str], bool]
) -> dict[str, Any]:
    """Commit count, contributors and development period from ``{"user", "date"}`` rows (ISO dates).

    A row may have ``email``: names (ignoring case) that share a usable address are one person (see
    ``joinable_email``; an address used by more than ``MAX_NAMES_PER_EMAIL`` names joins nobody). A row with
    ``in_period`` false counts as a commit, but its date is not part of the development period."""
    from datetime import datetime

    total = 0
    people: dict[str, dict[str, Any]] = {}
    emails: dict[str, set[str]] = {}
    first = last = None
    unknown = 0
    for c in commits:
        total += 1
        name = (c.get("user") or "").strip()
        if not name:
            unknown += 1
        else:
            key = person_key(name)
            entry = people.setdefault(key, {"name": hide_email(name), "commits": 0,
                                            "automated": bool(is_bot(name, "")) or bool(BUILD_ACCOUNT.search(name))})
            entry["commits"] += 1
            email = joinable_email(c.get("email") or "")
            if email and not entry["automated"]:
                emails.setdefault(key, set()).add(email)
        ts = datetime.fromisoformat(c["date"]) if c.get("date") and c.get("in_period", True) else None
        if ts is None:
            continue
        first = ts if first is None or ts < first else first
        last = ts if last is None or ts > last else last
    joined_to, warnings = _join_by_email(people, emails)
    groups: dict[str, list[dict[str, Any]]] = {}
    for key, p in people.items():
        if not p["automated"]:
            groups.setdefault(joined_to[key], []).append(p)
    humans = []
    for members in groups.values():
        members.sort(key=lambda p: (-p["commits"], p["name"].casefold()))
        person = {**members[0], "commits": sum(p["commits"] for p in members)}
        if len(members) > 1:
            person["other_names"] = [p["name"] for p in members[1:]]
        humans.append(person)
    machines = [p for p in people.values() if p["automated"]]
    return {
        "total_commits": total,
        "contributor_count": len(humans),
        "automated_accounts": len(machines),
        "commits_without_author": unknown,
        "first_commit": first.isoformat() if first else "",
        "last_commit": last.isoformat() if last else "",
        "span_days": (last - first).days if first and last else "",
        "development_period": f"{first:%Y-%m-%d} to {last:%Y-%m-%d}" if first and last else "",
        "contributors": sorted(humans, key=lambda p: (-p["commits"], p["name"].casefold())),
        "automated": sorted(machines, key=lambda p: (-p["commits"], p["name"].casefold())),
        "warnings": warnings,
    }
