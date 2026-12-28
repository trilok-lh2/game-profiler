# Game Profiler

Use this for the first pass of a game licensing review. It counts source and data, identifies likely dependencies and generated files, and summarizes project history. **Handwritten LOC is an estimate of first-party source.** It can include AI-assisted code and unrecognized libraries. Review the evidence before making an ownership decision.

Supports **Subversion**, **Plastic SCM**, **Perforce**, and **Mercurial**. All four use the same LOC and AI-evidence pipeline.

## Start

| System | Local | Docker |
| --- | --- | --- |
| Windows | `run.bat` | `run-docker.bat` |
| macOS | `run.command` | `run-docker.command` |
| Linux | `bash run.sh` | `bash run-docker.sh` |

Open [the local runner](http://127.0.0.1:8766) or [the Docker runner](http://127.0.0.1:8767). The launchers set up dependencies. Plastic requires Unity's `cm` client. The Docker image includes it on Intel/AMD.

1. Choose a version-control system. Enter an SVN URL, connect to a Plastic or Perforce server, or select a local Mercurial repository.
2. Choose a download or use an existing working copy for SVN, Plastic, or Perforce. Put local Mercurial clones under `hg-repos/`. The profiler reads local repositories without modifying the working copy.
3. With the default settings, leave the OpenAI field blank for local analysis. Select **Create output**. Green shows progress or success. Red indicates a failure, including partial failure.

## What gets counted

**Total LOC = Handwritten LOC + Data LOC + Third-party LOC + Generated LOC**

| Bucket | Includes |
| --- | --- |
| Handwritten | First-party source and shaders left after classification |
| Data | Recognized data, configuration and documentation files, plus embedded data from first-party source |
| Third-party | Source attributed to SDKs, engines, packages, external repositories and other providers |
| Generated | Source produced by build tools, generators or minifiers |

Each counted line belongs to one bucket. Standalone data files count as data. Third-party and generated source keep their full counts. Local analysis detects bulk numeric payloads. Some small tables, string records and repeated placement calls can remain handwritten.

For example, FooBillard++'s `chess.c` has 12,141 counted lines. Local analysis puts 12,091 in Data and retains 50 as Handwritten.

## Architecture

```mermaid
flowchart TD
    UI["Browser or CLI"] --> Runner["game_profiler.py"]
    Runner --> SVN["SVN · project or trunk"]
    Runner --> Plastic["Plastic · main branch"]
    SVN --> Source["game_sources.py · revision and history"]
    Plastic --> Source
    Runner --> P4["Perforce · depot path or stream"]
    Runner --> HG["Mercurial · local clone and selected head"]
    P4 --> Source
    HG --> Source
    Source --> Count["game_metrics.py · scc counts"]
    Count --> Data["Data"]
    Count --> Provenance["Check provenance and team evidence"]
    Provenance --> Third["Third-party"]
    Provenance --> Gen["Generated"]
    Provenance --> Mode{"First-party source"}
    Mode -->|Local| Rules["embedded_data.py · local rules"]
    Mode -->|OpenAI enabled| API["openai_loc.py · OpenAI"]
    Rules --> Data
    API --> Data
    Rules --> Own["Handwritten"]
    API --> Own
    Own --> Report["CSV, Excel and JSON evidence"]
    Data --> Report
    Third --> Report
    Gen --> Report
    Source --> History["Commits, contributors and AI indicators"]
    History --> Report
```

## Configuration

Edit `.env` beside `game_profiler.py`. If missing, copy [`.env.example`](.env.example). Restart the runner after changes or run `docker compose up -d --build` for Docker. Settings fall back to the defaults in code. Shell variables override `.env`. Explicit runner or CLI options take priority where available.

```dotenv
LLM_MODE=optional
OPENAI_MODEL=gpt-6-luna
OPENAI_API_KEY=
EXTRACT_WORKERS=4
```

| LLM_MODE | Behaviour |
| --- | --- |
| `disabled` | Local only. Hides the OpenAI controls and rejects `--openai`. |
| `optional` | Local by default, even with a saved key. Enter a key, check **Use the configured OpenAI key**, or pass `--openai` to opt in. |
| `required` | Every run uses OpenAI. A missing key stops the run before any project is processed. |

A key entered in the runner overrides a saved key for that run. Keep `.env` private. It is excluded from Git and Docker builds. A key saved in it is plaintext and Compose passes it into the container environment. Leave it blank for per-run entry.

The template also lists batch sizes, timeouts, retry limits, log level, history and blame limits, workspace paths and the UI port. Uncomment only the settings you want to override. Use `EXTRACT_LOG_LEVEL=DEBUG` for detailed troubleshooting.

## OpenAI analysis

The default model is [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna). Choose a model available to your account that supports the Responses API and structured JSON output. Only the first-party source split uses this model. Resume with the same analysis mode and model.

**Only enable this for code you may share with OpenAI.** Source lines, including comments, are sent in batches. Remove secrets first. The profiler requests `store: false`, keeps the key out of saved settings and reports, and validates returned line ranges. API billing and your organization's data controls apply. A failed request marks the project as failed. No silent fallback occurs.

Approximate extra time for one repository, assuming 2–5 seconds per sequential request. Request counts were measured locally with simulated responses. Latency is illustrative.

| Source sample | Requests | Estimated extra time |
| --- | ---: | ---: |
| Extreme Tux Racer, 14.8k first-party LOC | 28 | 1–2.5 min |
| FooBillard++, 123.5k first-party LOC | 311 | 10–26 min |
| OpenRA, 219.7k first-party LOC | 425 | 14–36 min |

Long lines, throttling and retries can increase runtime. Workers process different repositories concurrently. Start with one worker for a new API account.

## CLI examples

Use Python 3.10+ with `pip install -r requirements.txt`, `scc` and the relevant VCS client on PATH. The examples use a public SVN project and an already configured Plastic client.

```bash
python game_profiler.py --svn-url https://svn.code.sf.net/p/foobillardplus/code/
python game_profiler.py --plastic-server localhost:8087 --plastic-repo game
python game_profiler.py --resume outputs/raw-extracts/RUN_FOLDER
```

For authenticated projects, set `SVN_PASSWORD` or `PLASTIC_PASSWORD` and pass `--svn-user` or `--plastic-user`. Plastic's `cm configure` can briefly expose its password on the local command line.

For an optional run without a stored key, use Bash to prompt for it without echoing it.

```bash
read -rs -p 'OpenAI API key ' OPENAI_API_KEY
export OPENAI_API_KEY
python game_profiler.py --openai --workers 1 --plastic-server localhost:8087 --plastic-repo game
unset OPENAI_API_KEY
```

## Review results and failures

Each run under `outputs/raw-extracts/` has a ZIP alongside it.

- Start with `summary.xlsx` or `summary.csv`. Review failures before comparing totals.
- Inspect `projects/<project>/game_loc.json`. The `file_evidence` entries show paths, counts and reasons for exclusions, mixed files and uncertain matches. A review flag alone does not remove code. The licence percentage overlaps the LOC buckets.
- Check `source_by_language` for counted source files, including Squirrel (`.nut`). `test_source_by_bucket` identifies likely tests by folder or filename. Their LOC is already included in the four totals. The test inventory measures source, with no test execution or coverage measurement.
- Check `skipped_text_by_extension` for uncounted files that look like text. It shows file counts, bytes, and up to five example paths per extension. These files may be game data, documentation, or unrecognized code. The coverage warning means Total LOC covers only the files the profiler counted.
- In local mode, `file_evidence[].data_rules` records the rule that counted each embedded data line. `numeric density` takes precedence when numeric literals and commas make up at least 75% of the non-whitespace characters on a source line. Comment text contributes no numeric characters. The existing rules can still match other rows, including numeric tables, ASCII tile grids, literal object records, XPM pictures, inline image data, and packed tile bytes. Verified TIC-80 visual asset sections add Data LOC because SCC treats those lines as comments. The format recognizers also count standalone Tiled maps, Godot scenes and resources, and Simutrans text and object data.
- `file_evidence[].data_evidence` gives the reason, LOC, and physical line ranges for each rule that counted embedded data. Ranges are one-based and inclusive. For example, `[[12, 14], [18, 18]]` means four counted lines in that file. OpenAI mode identifies model-selected rows as `OpenAI classification`. `data_review_evidence` points to candidate lines still counted as source.
- `file_evidence[].data_provenance` describes recognized payloads and links them to their counted ranges. It can identify OpenGL mesh arrays, palettes, math and codec tables, shader offsets, image bytes, and several game-data forms. A `null` producer means the signature identifies the payload without enough evidence to name its producer. A same-name Blender scene can appear in `data_source_candidates` as a possible source. The detection reasons and provenance describe existing LOC classifications. Summing provenance ranges with rule ranges would count the same lines twice.
- `standalone_data_evidence` lists the path, format, reason, and total LOC for each standalone file counted as data. Its location is the file because the counter returns the file-level LOC total. Where an SVG explicitly identifies an editor, the entry also records that metadata. Binary assets can appear as source candidates and contribute zero text LOC.
- `data_review_loc` shows computed placement records and repetitive draw calls that resemble serialized geometry. They remain in Handwritten LOC for review. Godot resources containing inline script are likewise flagged for review when counted by SCC.
- Read `vibe_coded` together with the reason, flagged LOC, and blame coverage in `ai_evidence.json`. An AI tool instruction file can trigger a project-level Yes with zero flagged lines. No means evidence was insufficient or the check was skipped. Neither answer establishes who wrote the code.
- Check `logs/failures.json` for the failed step and `logs/extract.log` for the sequence. Resume with the same analysis mode to retry failed and unfinished projects. Completed projects are retained. Failed projects restart from the beginning and may repeat API charges.
- Archives contain paths, author information and commit messages. Review them before sharing.

Run `python -m unittest` from the project root to run the regression tests in [`tests/`](tests/). Install `svn`, `svnadmin` and `scc` to enable integration tests. Plastic tests simulate the client. OpenAI tests simulate HTTPS and require no key.

## Perforce and Mercurial

- **Perforce** uses separate paths for the measured files and the history. Use **Show history paths** in the runner to verify the scope before starting. To read a synced workspace, set `LOCAL_P4_WORKSPACES_DIR`. For a fresh download, the client needs permission to create and remove the temporary workspace it uses. No depot changes are submitted.
- **Mercurial** reads a local clone using a temporary view. The runner previews its heads and asks for confirmation when it has to choose the newest without a preferred branch or bookmark. Set `LOCAL_HG_REPOS_DIR` to change the directory mounted by Docker.
- **History** counts recorded merges for each VCS. The review count is available for Plastic only. Contributor grouping can join aliases with a matching account email in Mercurial or Perforce. Author email fields are excluded from exports.
- **Third-party evidence** includes Unity Asset Store metadata, proven Unreal Marketplace plugins, and checked-in Unity or Unreal engine code. The data rules still apply only to first-party source.

```bash
python game_profiler.py --p4-port ssl:perforce.example.com:1666 --p4-user alice --p4-path //depot/Game/Main
python game_profiler.py --hg-repo /path/to/game
```

The Perforce tests use `p4` and a disposable local `p4d` server. The Mercurial tests use the pinned version in `requirements-hg.txt`. Both are available in the test image.

```bash
docker build -f test.Dockerfile -t game-profiler-test .
docker run --rm -v "$PWD:/src:ro" game-profiler-test
```
