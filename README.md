# Game Profiler

Profiles game projects kept in **Subversion** or **Plastic SCM** (Unity Version Control). It uses fixed rules only, never an LLM, and its output holds numbers and metadata, never source code. Metadata includes commit messages.

## In short

Give it a project's address and it reports how much code the team wrote, how much came from elsewhere, and how many commits, people, merges and reviews the project has.

1. It reads the commit log once: who, when and the full message of every commit.
2. It downloads the latest version of the files and sorts every code file into handwritten, generated or third-party.
3. It looks for signs of AI-written code.
4. It writes one row per project to `summary.csv` and `summary.xlsx`, with the evidence next to it.

Neither system calls anything a pull request. The closest numbers are:

| | Subversion | Plastic |
| --- | --- | --- |
| `merge_count (SVN/Plastic merges)` | recorded merges | recorded merges |
| `review_count (Plastic code reviews)` | empty, it has no reviews | code reviews |

## What it reports

`summary.csv` (and `summary.xlsx`) has one row per project:

| Column | Meaning |
| --- | --- |
| `total_loc` | Code and shader lines without blanks and comments. Always `handwritten_loc + generated_loc + third_party_loc` |
| `handwritten_loc` | The project's own source: every code file the next two rules did not match. Can include AI-written code |
| `generated_loc` | Generator headers and file names, engine build folders, files signed by a build tool (automake, Bison and similar), minified files |
| `third_party_loc` | Code from outside the team, see [Third-party code](#third-party-code) |
| `open_source_loc_pct` | Share of code under an open-source licence, computed as in codebase-profiler: package-manager folders, folders with a `LICENSE` / `COPYING` file (one in the top folder gives 100) and `SPDX` tags. It overlaps the line counts above, because it says how code is licensed and not who wrote it |
| `commit_count` | All commits of the project on every branch, merges included |
| `merge_count (SVN/Plastic merges)` | Merges recorded on any branch. Not the same as pull requests: bringing a branch up to date is a merge too, and work committed straight to trunk has none |
| `review_count (Plastic code reviews)` | Code reviews of any status, Plastic's closest match to pull requests. Empty for Subversion, or with a warning when the server could not list them |
| `contributor_count` | Different account names, without build and bot accounts |
| `development_period` | First to last commit date |
| `vibe_coded` | `Yes` or `No`: does some of the handwritten code look AI-written? |
| `vibe_reason` | Why, and how many handwritten lines it covers |
| `warnings`, `error`, `error_class` | Anything that makes a row incomplete |

If the project's last commit is before 2024, the check is skipped: `vibe_coded` is **No** and the reason says it was not checked. Otherwise it is **Yes** when any of these is found:

- **One direct trace**: a commit signed by an AI tool, a file header that credits one, or pasted chat text left in the code.
- **The project has its own AI tool file**, such as `CLAUDE.md`, `AGENTS.md` or a `.cursor` folder, now or earlier in its history. This shows an AI tool was set up, not which code it wrote, so it flags no lines by itself. Files inside copied libraries do not count, nor do files that tell AI tools to stay out.
- **Two signals of different kinds** in the same code: *setup* (AI tool files such as `CLAUDE.md` or `.cursor`), *style* (for example comments that repeat the next line) and *history* (for example a large file that arrived complete in one commit).

Two signals of the same kind are not enough: heavy comments alone would flag games from before AI tools existed. Code older than 29 June 2021 is never flagged. **Yes** can rest on a few lines, so read the reason; **No** does not prove that a person wrote the code.

### Third-party code

Each file is checked in this order, and the first match decides:

1. Subversion externals from another repository
2. Folders such as `ThirdParty`, `vendor`, `external`, `node_modules`
3. Folders of a known game provider (`DOTween`, `Wwise`) or general library (`googletest`, `sqlite`), with or without a version, and libraries dropped in as single files (`stb_image.h`, `sqlite3.c`). A number stuck to the name (`libpng15`) needs the same proof as the names below
4. An Unreal engine checked in next to the game
5. Unity Asset Store origin in the `.meta` file, or a package / plugin manifest naming an outside publisher
6. Package-manager folders, and folders with an open-source licence file. (one that covers the project itself is ignored here)
7. An asset provider's or well-known library author's copyright line, or a provider's own C# namespace (`DG.Tweening`, `Photon.Pun`), wherever the file is. File names that a game may use too (`png.h`, `md5.h`, `getopt.c`) count only when the comments at the top say it is that library
8. An `SPDX` tag, or an MIT, BSD, ISC, zlib, libpng, SGI, Apache, Boost or MPL licence or a MAME header at the top of the file

The team's own code is protected by these rules:

- A folder with a general library's name, or that of a technology teams often wrap (`OpenAL`, `PhysX`, `SDL2`), counts only when something else says it is the library: a version in its name, a holding folder such as `lib`, `Plugins` or `contrib` above it, or a licence, change log or `include` folder inside. The same goes for any library name below `Scripts` or `tests`.
- Files whose copyright line names the team stay with the team, whatever licence they carry, also in a folder with a library's name when nobody else is named. The team is the owner named in the top folder's licence, and any name on the copyright lines of 10% or more of the other code.
- A folder with its own licence is the game, not a library, when it holds over half of the project's code or the licence speaks about the game's own content (artwork, in-game text).
- Licences and copyright count only in comments, so a credits screen in the code changes nothing.
- C# files that declare the team's own namespace stay handwritten, even in a library's folder.
- A licence or `SPDX` tag on over 30% of the remaining lines is the project's own.
- A build tool counts as the author only when the file itself says so in an opening comment ("generated by automake", "made by GNU Bison"). "Created by" or "generated by" with any other name changes nothing. Helper files such as `missing` and `m4/*.m4` also need a `configure.ac` next to or above them. A build tool's file inside a known library folder is third-party.
- Scaling filters that games often copy from each other (`hq2x`, `2xSaI`) stay handwritten without proof, and are listed for review.
- Names a team may use for anything (`Plugins`, `SDK`, `Firebase`) never count.

Folders that were left with the team for these reasons are listed under `review_folders` in `game_loc.json`. To add a library, edit `KNOWN_PACKAGE_DIRS` (game) or `GENERAL_LIBRARY_DIRS` in `game_metrics.py`, in lower case.

The evidence behind each number is in `projects/<name>/`: `game_loc.json` (which rule matched how many lines), `game_history.json` (people and dates), `ai_evidence.json` (rules, paths and commit ids) and `commits.jsonl` (one JSON object per commit: number, author, date, full message and, for Subversion, the files it changed).

## Start it

Nothing has to be installed first. Pick one:

| | Windows | macOS | Linux | Opens on |
|---|---|---|---|---|
| Directly | `run.bat` | `run.command` | `./run.sh` | <http://127.0.0.1:8766> |
| In Docker | `run-docker.bat` | `run-docker.command` | `./run-docker.sh` | <http://localhost:8767> |

**Directly:** the first start downloads what is missing (Python, `scc`, `svn`) into `.tools`, without admin rights. Plastic needs Unity's client (`cm`), which is large and asks for admin rights, so you are asked first. A "no" is remembered in `.tools/no-plastic`; delete that file to be asked again. `SETUP_PLASTIC=1` installs it without the question, `SETUP_PLASTIC=0` never asks. On Linux this works on Debian and Ubuntu (Intel/AMD); elsewhere use Docker.

**In Docker:** the image holds every tool (the Plastic client only on Intel/AMD computers). If Docker is missing, you are asked before it is installed. With Docker in place, `docker compose up -d --build` does the same.

**Lines added and removed per commit** are not read, because neither system's log has them: each commit would need its own slow request. On the command line, `EXTRACT_COMMIT_DETAIL_LIMIT=<number>` reads them for that many of the newest commits (default 0 = none; it used to mean all). They go into `commits.jsonl` and feed one history signal of the AI check, a sudden jump in output. For Plastic they also bring the files each commit changed, which its commit list lacks and the AI check otherwise does without.

From the command line:

```bash
SVN_PASSWORD=... python game_profiler.py --svn-url https://host/svn/game/trunk --svn-user alice
PLASTIC_PASSWORD=... python game_profiler.py --plastic-server host:8087 --plastic-user alice --plastic-repo game
```

`--svn-url` and `--plastic-repo` can be repeated. `--resume <run folder>` continues an interrupted run. Projects that failed on a timeout, network or disk error are retried once at the end.

## Good to know

- **It needs the server.** Commits, people and dates live there; a folder alone cannot give them.
- **Files you already have.** To skip the download, point `--svn-local-root` / `--plastic-local-root` at updated working copies (in Docker: `./svn-workingcopies`, `./plastic-workspaces`). A Subversion copy is named after the URL's path (`https://host/svn/game/trunk` is `svn-game-trunk`), a Plastic one after its repository. They are read in place and never changed.
- **Which branch.** Lines are counted on the Subversion URL given (`trunk` for a project root) or Plastic's main branch.
- **Passwords** come from the environment or the UI and are never written to disk, logs or the output. Subversion gets it on stdin; `cm configure` briefly shows it on a local command line.
- **Line-by-line judging** covers the largest files up to 80% of the recent handwritten lines, plus every file with a direct trace.

## Limits

- Plastic has been tested on a live 11.0.16 server with a username and password, on small projects. Unity's cloud and other logins (LDAP, single sign-on) are untested.
- Subversion has been tested on local repositories and one public `https` project without a login, not yet `svn://` or with a login.
- The style and history limits are provisional. They were checked on two games from before AI tools (both No), not yet on projects known to be AI-written.
- Pictures and 3D models saved as source code (long lists of numbers) are still counted as handwritten.
- Third-party code with none of these marks is counted as handwritten.

## Files

| File | Purpose |
| --- | --- |
| `game_profiler.py` | Command line, runs, resume, output |
| `game_ui.py` | Browser UI |
| `game_sources.py` | Reads one project at a pinned revision |
| `svn_metrics.py`, `plastic_metrics.py` | The `svn` and `cm` commands |
| `game_metrics.py` | Line counts and their buckets, contributors and period |
| `ai_evidence.py` | Rules that look for AI-written code |
| `summary_xlsx.py` | Excel copy of the summary |
| `test_*.py` | Tests: `python -m unittest` |
