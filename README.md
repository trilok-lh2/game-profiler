# Game Profiler

Profiles game projects kept in **Subversion**, **Plastic SCM** (Unity Version Control), **Perforce** (Helix Core) or **Mercurial**. It uses fixed rules only, never an LLM, and its output holds numbers and metadata, never source code. Metadata includes commit messages.

## In short

Give it a project's address and it reports how much code the team wrote, how much came from elsewhere, and how many commits, people, merges and reviews the project has.

1. It reads the commit log once: who, when and the full message of every commit.
2. It downloads the latest version of the files and sorts every code file into handwritten, generated or third-party.
3. It looks for signs of AI-written code.
4. It writes one row per project to `summary.csv` and `summary.xlsx`, with the evidence next to it.

None of these systems calls anything a pull request. The closest numbers are:

| | Subversion | Plastic | Perforce | Mercurial |
| --- | --- | --- | --- | --- |
| `merge_count (recorded merges)` | recorded merges | recorded merges | changelists that integrate from another branch | commits with two parents |
| `review_count (Plastic code reviews)` | empty, it has no reviews | code reviews | empty: reviews live in Swarm, a separate server that is not read | empty, it has no reviews |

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
| `merge_count (recorded merges)` | Merges recorded on any branch (a Perforce changelist that integrates from another branch, a Mercurial commit with two parents). Not the same as pull requests: bringing a branch up to date is a merge too, and work committed straight to trunk has none |
| `review_count (Plastic code reviews)` | Code reviews of any status, Plastic's closest match to pull requests. Empty for Subversion, Perforce and Mercurial, or with a warning when the Plastic server could not list them |
| `contributor_count` | Different account names, without build and bot accounts, and without Perforce service and operator accounts. Names that share an email address (ignoring capitals) count as one person: Mercurial's author address and Perforce's user Email; Subversion and Plastic are not joined. Empty, noreply, localhost, build and other shared addresses never join names, nor does an address used by more than 3 names (a warning lists the names). The one noreply address that does join is GitHub's own address for one account (`login@users.noreply.github.com` or `12345+login@users.noreply.github.com`), and only when it is identical. Addresses are only used to tell people apart: no output file, log or warning holds an author's or account's email address, and an account named by its address is shown by the part before the `@`. Only real addresses are hidden, with a dot after the `@`: a name such as `chatouille@work` is shown as it is |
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
2. Folders such as `ThirdParty`, `vendor`, `external`, `node_modules`, and Unity Asset Store folders (`Asset_Store`, `AssetStore`, `Asset Store`, `Asset-Store`, the whole folder name in any capitals; the team's own namespace or copyright line still gives a file back)
3. Folders of a known game provider (`DOTween`, `Wwise`) or general library (`googletest`, `sqlite`), with or without a version, and libraries dropped in as single files (`stb_image.h`, `sqlite3.c`). A number stuck to the name (`libpng15`) needs the same proof as the names below
4. An Unreal engine checked in next to the game, and the Mono runtime's files in a built Unity game (`<name>_Data/Mono/`)
5. Unity Asset Store origin in the `.meta` file (`AssetOrigin`, or `licenseType: Store` from older editors; `Free` and `Pro` say nothing), or a package / plugin manifest naming an outside publisher. An Unreal plugin inside the project is also third-party when the `.uproject` lists it with a `MarketplaceURL`, or when its `.uplugin` says `"Installed": true` and its `CreatedBy` is not the `CompanyName` in the project's `Config/DefaultGame.ini` (capitals, punctuation and legal endings such as `Pvt Ltd`, `Inc`, `LLC`, `GmbH` ignored)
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
- A build tool counts as the author only when the file itself says so in an opening comment ("generated by automake", "made by GNU Bison"). "Created by" or "generated by" with any other name changes nothing, except "Generated by Haxe", "Generated by the gRPC" and "GENERATED AUTOMATICALLY FROM" (in capitals) in a comment in the first 15 lines, which mark generated code. Helper files such as `missing` and `m4/*.m4` also need a `configure.ac` next to or above them. A build tool's file inside a known library folder is third-party.
- Scaling filters that games often copy from each other (`hq2x`, `2xSaI`) stay handwritten without proof, and are listed for review.
- Names a team may use for anything (`Plugins`, `SDK`, `Firebase`) never count.

Folders that were left with the team for these reasons are listed under `review_folders` in `game_loc.json`, and so are installed Unreal plugins without a `CreatedBy` or a project `CompanyName` to compare it with (`installed plugin, maker or company unknown`). To add a library, edit `KNOWN_PACKAGE_DIRS` (game) or `GENERAL_LIBRARY_DIRS` in `game_metrics.py`, in lower case.

The evidence behind each number is in `projects/<name>/`: `game_loc.json` (which rule matched how many lines), `game_history.json` (people and dates), `ai_evidence.json` (rules, paths and commit ids) and `commits.jsonl` (one JSON object per commit: number, author, date, full message and the files it changed).

## Start it

Nothing has to be installed first. Pick one:

| | Windows | macOS | Linux | Opens on |
|---|---|---|---|---|
| Directly | `run.bat` | `run.command` | `./run.sh` | <http://127.0.0.1:8766> |
| In Docker | `run-docker.bat` | `run-docker.command` | `./run-docker.sh` | <http://localhost:8767> |

**Directly:** the first start downloads what is missing (Python, `scc`, `svn`, and Perforce's `p4` r25.2, checked against its SHA-256) into `.tools`, and the pinned Mercurial 7.2.6 (`requirements-hg.txt`, every file checked against its SHA-256) into `.venv`, also into a `.venv` from an earlier start, without admin rights. If a download is blocked (for example `cdist2.perforce.com` for `p4`), the page still opens and says which kind of project cannot be read until the tool is there. Perforce publishes no `p4` r25.2 for Intel Macs; install `p4` yourself there or use Docker. Plastic needs Unity's client (`cm`), which is large and asks for admin rights, so you are asked first. A "no" is remembered in `.tools/no-plastic`; delete that file to be asked again. `SETUP_PLASTIC=1` installs it without the question, `SETUP_PLASTIC=0` never asks. On Linux this works on Debian and Ubuntu (Intel/AMD); elsewhere use Docker.

**In Docker:** the image holds every tool (Mercurial, `p4` on Intel/AMD and ARM, the Plastic client only on Intel/AMD computers). If Docker is missing, you are asked before it is installed. With Docker in place, `docker compose up -d --build` does the same.

**Lines added and removed per commit** are not read, because the commit logs do not have them: each commit would need its own slow request (for Mercurial, a read of every patch). On the command line, `EXTRACT_COMMIT_DETAIL_LIMIT=<number>` reads them for that many of the newest commits (default 0 = none; it used to mean all). They go into `commits.jsonl` and feed one history signal of the AI check, a sudden jump in output.

From the command line:

```bash
SVN_PASSWORD=... python game_profiler.py --svn-url https://host/svn/game/trunk --svn-user alice
PLASTIC_PASSWORD=... python game_profiler.py --plastic-server host:8087 --plastic-user alice --plastic-repo game
P4_PASSWORD=... python game_profiler.py --p4-port ssl:perforce.example.com:1666 --p4-user alice --p4-path //depot/Game/Main
python game_profiler.py --hg-repo /path/to/game     # a local Mercurial repository (the folder with .hg)
```

`--svn-url` and `--plastic-repo` can be repeated. `--resume <run folder>` continues an interrupted run. Projects that failed on a timeout, network or disk error are retried once at the end.

## Good to know

- **It needs the server** for Subversion, Plastic and Perforce: commits, people and dates live there; a folder alone cannot give them. A Mercurial repository holds its whole history, so it is read from its folder.
- **Files you already have.** To skip the download, point `--svn-local-root` / `--plastic-local-root` at updated working copies (in Docker: `./svn-workingcopies`, `./plastic-workspaces`). A Subversion copy is named after the URL's path (`https://host/svn/game/trunk` is `svn-game-trunk`), a Plastic one after its repository. They are read in place and never changed.
- **Which branch.** Lines are counted on the Subversion URL given (`trunk` for a project root) or Plastic's main branch.
- **Passwords** come from the environment or the UI and are never written to disk, logs or the output. Subversion gets it on stdin; `cm configure` briefly shows it on a local command line.
- **Line-by-line judging** covers the largest files up to 80% of the recent handwritten lines, plus every file with a direct trace.

## Perforce

In the UI choose **Perforce (server)**, enter the server (`P4PORT`), user and password, then **List depots and
streams** to browse depots, streams and folders and **Add** the ones to measure (or type them). **Show history
paths** shows, for each one, where its commits will be counted from; change it there if it is wrong. The run cannot
start until the history paths of exactly these paths were shown.

- **One changelist.** The newest submitted changelist when the run starts (or **Changelist** / `--p4-changelist`) is
  pinned: files, history and line authorship all stop there, so a commit made during the run is not counted.
- **Lines from one branch, commits from the project.** Lines are counted on the path given, one branch or stream.
  Commits count on its history path:
  - a classic depot: the folder above the first branch folder (`Main`, `Dev`, `Release_1.2`, `trunk`…, matched as a
    whole name, so `DevTools` is not one): `//depot/Game` for `//depot/Game/Main`. It is never widened to a whole
    depot: when that folder is the depot root, only the given path is read and a warning says so;
  - a stream: that stream and every stream linked to it by parent and child, not the whole stream depot. Stream
    imports are measured as the studio's own code (the folder rules still apply) and listed with their LoC in a
    warning; their commits count only inside the history path.
  - `--p4-history-path [PATH=]HISTORY` (or **Change it to** in the UI) replaces either rule.
- **Where the files come from.** By default a temporary client `<prefix>lh2-profiler-<random>` downloads the code
  and every file a rule reads (`.uproject`, `.uplugin`, `.meta`, `package.json`, licences, lock, ignore and AI tool
  files) at their exact revisions; binary assets and text assets `scc` does not count (`.unity`, `.prefab`, `.asset`…)
  stay empty placeholders, with the same numbers as a full download. `--p4-full-download` downloads everything.
  The client is deleted with a plain `p4 client -d` at the end, also when the run stops early.
- **A workspace you already have.** `--p4-local-root` (Docker: `./p4-workspaces`, mounted read-only) or
  `--p4-local-dir PATH=DIR` measures a synced workspace in place. With `--p4-workspace NAME` every file's revision in
  the workspace is compared with the pinned changelist (a workspace exactly at an older changelist is measured at
  that one, with a warning). Without it only names and sizes are compared, allowing for Windows line endings, and a
  warning says the folder is not fully verified. No `p4` command ever runs with the workspace: it is never changed.
- **Read only.** Only reading commands run; every command is checked against an allowlist before it starts. Nothing
  is submitted, edited or deleted on the server except the temporary client.
- **Load.** At most `P4_PARALLEL` (default 2) commands run against the server at the same time. Line counts use
  `p4 describe -ds` (counts only); added and deleted text files under `P4_PRINT_MAX_BYTES` (2 MB) are printed and
  counted in memory, at most `P4_PRINT_LIMIT` (50,000) of them. A changelist lists at most `P4_DESCRIBE_MAX_FILES`
  (20,000) files.
- **Slow history.** File lists and line counts of the history share one time limit, `P4_DETAIL_TIMEOUT` (seconds;
  default the history limit `EXTRACT_HISTORY_TIMEOUT`). A batch the server refuses ("Request too large",
  `maxresults`) is retried in smaller pieces. What still does not fit is left out with a warning that says what is
  missing; LoC, commit count, contributors and the development period stay complete. When only part of a branch is
  measured, unread changelists cannot be checked for files in that part, so they are counted and the warning says the
  commit count may be too high.
- **Case-insensitive servers** (Windows, or `p4d -C1`): paths are compared without capitals, and each folder is spelled
  one way in the measured tree, because the server keeps the capitals each file was added with.
- **Passwords** are given to `p4` in its environment only (`P4_PASSWORD` on the command line), turned into a ticket
  with `p4 login -p`, and never written to disk, logs, the UI's saved settings or the output. An `ssl:` server needs
  the fingerprint your admin confirmed (`--p4-fingerprint`); it is never trusted automatically.

What has been tested, and what has not:

- Tested only on throw-away Perforce r25.2 servers that the tests create, on Linux: classic and stream depots, a
  stream import, two branches with merges both ways, a bot account, a commit after the pin, a vendor folder, an
  Unreal and a Unity game with known answers, a case-insensitive (`-C1`) server, a read-only user at security level 1,
  and slow or refusing servers simulated in the tests. The UI was tested against such a server, and the Docker image
  built and run once against one.
- **Never tested on a real client server.** Not tried: SSL servers and fingerprints, LDAP, SSO or other logins, unicode
  servers, edge and replica servers, a server on Windows, real limits (`MaxResults`, `MaxScanRows`, `MaxLockTime`),
  triggers on client creation, protections that hide part of a path, very large depots (how long a run takes and how
  much load it puts on the server are unknown). Of the launchers, `run.bat` was tested on Windows 11 (x64), with
  `p4` downloaded and with the download blocked; `run.sh`, `run.command` and the `run-docker` launchers were not run
  with Perforce.

Known limits:

- Lines of a stream import whose change is outside the history get no date in the AI evidence (the file's last
  change does have one).
- If listing the history's changelists (`p4 changes`) runs out of time, the project fails: there is no commit count
  without it.
- Service and operator accounts are left out of the contributors by their account type (`p4 users -a`), and user
  names with the same Email in that list count as one person. When the login may not list users, or the list takes
  longer than 2 minutes, only the name rules apply and no names are joined, and a warning says so.
- Folder names that differ only in non-English letters (`É` / `é`) are not seen as one folder on a case-insensitive
  server; their files are reported in a warning.
- A changelist with more than `P4_DESCRIBE_MAX_FILES` files is counted, but only that many of its files are listed.
- A download needs a user that may create a client workspace; when protections or triggers forbid it, use a synced
  workspace instead.

## Mercurial

Put each repository (a folder with `.hg`, a full clone) in `./hg-repos` (`DEFAULT_HG_REPOS_DIR`; in Docker
`LOCAL_HG_REPOS_DIR`, mounted read-only at `/data/hg-repos`). In the UI choose **Mercurial (local)**, **List
repositories** and **Add** the ones to measure. **Show heads** lists every open head of each repository with its
branch, bookmarks, date (UTC) and number of files, and marks the one that will be measured; pick another head there to
measure it instead. The run cannot start until the heads of exactly these inputs were shown, and a head chosen only
for being the newest must be confirmed (**Confirm: measure this newest head**) or another picked. The server refuses
the start too.

On the command line:

```bash
python game_profiler.py --hg-repo /path/to/game [--hg-branch NAME] [--hg-rev REV] [--hg-heads NODE,NODE]
python game_profiler.py --hg-root /path/to/folder      # every repository right below the folder
```

With several repositories, give `--hg-branch`, `--hg-rev` and `--hg-heads` as `DIR=VALUE`.

- **One pinned commit.** The newest commit when the run starts is pinned and its full hash is saved in
  `projects/<name>/hg_source.json`; a commit or pull during the run is not counted (the run warns that the
  repository changed, and checks that the pinned commits are still there).
- **Commits from every branch, lines from one.** Commits count on every branch, merges and closed branches included,
  up to the pin. Draft commits count; secret commits (private, never shared) are left out with a warning. Change ids
  are the local revision numbers, and revision 0 is a real commit. Lines are counted on one branch, `default` unless
  `--hg-branch` names another branch or a bookmark. Of several open heads on that branch the one with the `@`
  bookmark is measured, then one with a `main`, `master`, `trunk` or `default` bookmark (a converted Git repository's
  main line), else the newest, with a warning that lists the others. A repository without a `default` branch fails
  with the list of its branches and bookmarks.
- **Repeating a run.** `hg_source.json` lists the full hashes of every head at the pin, closed ones included.
  `--hg-heads` with those hashes (and `--hg-rev` with the measured commit) counts exactly the same commits on any
  clone that has them, whatever its local numbers. `--hg-rev` alone measures that commit: if it is a head, every
  commit up to the pin counts; if it is older, its ancestors count, plus commits on unmerged branches dated on or
  before it (approximate: a warning says so).
- **Authors** are counted by name, and names that share the email in the author string count as one person (see
  `contributor_count`). An author with an email only gets the name used with that email on other commits, else the
  part before the `@`; a warning lists different emails that became one name. `convert-repo`, the account
  `hg convert` commits as, is not a person, and its "update tags" commits (dated the day of the conversion) are left
  out of the development period but still count as commits. A commit
  dated 0 (1970) is counted without a date, with a warning. All dates are converted to UTC.
- **Read only.** The client's repository and working copy are never changed and the working copy is never read. The
  profiler makes a temporary view in its own work folder: a `.hg` folder with copies of `requires`, `bookmarks` and
  `localtags`, and a link to the repository's store (a junction on Windows). If no link can be made (for example
  `./outputs` mounted from Windows into Docker), the store is copied after a free-space check. The files are
  exported from the pinned commit with `hg archive` into a temporary folder. Deleting the view removes the link
  first and never deletes through it, also after a killed run.
- **Safety.** Only the profiler's own pinned Mercurial runs (never another `hg` on `PATH`), with `HGPLAIN=1`, an
  empty `HGRCPATH` and `HGRCSKIPREPO=1`: no user or repository config, extension or hook can run (tested with an
  hgrc whose hooks and extension would write a file). Every command is checked against an allowlist of reading
  commands (`log`, `files`, `annotate`, `archive`, `cat` of largefile placeholders, `version`) and options before it
  starts.
- **Largefiles and LFS** are never downloaded: their files are empty placeholders, and a warning gives how many.
  Subrepositories are not read; a warning names them.
- **Time.** The history's line counts have their own time limit, `HG_DETAIL_TIMEOUT` (seconds; default the history
  limit). What does not fit is left out with a warning; LoC, commit count, contributors and the period stay complete.

What has been tested, and what has not:

- Tested with Mercurial 7.2.6 on repositories the tests create, on Windows 11 (x64) and Linux (Docker): a Unity and
  an Unreal game with known answers (the Unity one gives the same LoC as the Perforce test of the same files),
  branches, merges, a closed branch, several heads, bookmarks, a converted-Git-style repository whose newest head is
  gh-pages, local tags, secret and draft commits, a commit dated 1970, dates in +09:00 and -08:00 near midnight,
  largefiles, LFS, an old repository without a store, a read-only repository, hgrc code, a
  commit and a strip during the run, a failed and a killed run, then resume or a new run. The UI was tested with a
  full run over HTTP. The Docker image built and ran from the UI with `./outputs` and the repositories mounted from
  Windows: the store link worked there, and a run with the link forced to fail used the copy with the same numbers.
  Repositories made on Windows and read on Linux (Docker) store names in the Windows code page: such names are read
  as Windows-1252, with a warning. `run.bat` (Windows 11) and `run.sh` (Linux, in Docker) installed Mercurial into a
  new `.venv` and into an existing one without it; with pip blocked they showed the note and opened the page.
- **Never tested:** a real client repository (how long a large history takes is unknown), folder or file names with
  non-English letters on Windows (Mercurial on Windows uses the ANSI code page, so the tests could not even commit
  such a name there; they are tested on Linux only), a repository made on Linux or macOS with such names read on
  Windows (Mercurial there reads the names in the ANSI code page, so they may be shown garbled), repositories on network drives, Mercurial versions other than 7.2.6 writing the repository, the
  `evolve` extension's obsolete commits beyond hidden ones, shared repositories (`hg share`, read through their
  source), subrepositories (only named in a warning), narrow and shallow (`remotefilelog`) clones (refused by their
  requirements, without a test), and `run.command` on macOS.

Known limits:

- Only local repositories: nothing is pulled or downloaded, so a clone that is behind its server is measured as it is.
- Lines in largefiles, LFS files and subrepositories are not counted.
- A name stored in a Windows code page other than Western (Windows-1252) is read with wrong letters on Linux, and on
  a Windows folder mounted into Docker, two such names that differ only in those letters cannot be told apart.
- `--hg-rev` alone with an older commit takes unmerged branches by their recorded date, which a committer can set.

## Limits

- Plastic has been tested on a live 11.0.16 server with a username and password, on projects of up to 140,000 lines but only 110 commits. Unity's cloud and other logins (LDAP, single sign-on) are untested.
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
| `svn_metrics.py`, `plastic_metrics.py`, `p4_metrics.py` | The `svn`, `cm` and `p4` commands |
| `p4_ui.py` | The Perforce part of the browser UI |
| `hg_metrics.py`, `hg_ui.py` | Mercurial: the reading commands, their allowlist and the temporary view; its part of the browser UI |
| `requirements-hg.txt` | The pinned Mercurial, with the SHA-256 of every file |
| `game_metrics.py` | Line counts and their buckets, contributors and period |
| `ai_evidence.py` | Rules that look for AI-written code |
| `summary_xlsx.py` | Excel copy of the summary |
| `test_*.py` | Tests: `python -m unittest`. The Perforce tests need `p4` and `p4d`, the Mercurial tests `requirements-hg.txt`; `test.Dockerfile` has everything: `docker build -f test.Dockerfile -t game-profiler-test .` then `docker run --rm -v "$PWD:/src:ro" game-profiler-test` |
