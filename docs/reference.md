# vitro-crate reference

Everything the [README](../README.md) leaves out: install variants, provider setup,
both build modes in detail, every command-line option and environment variable,
corporate certificates, and the PDF tool.

## Install and set up

### Requirements

- **Python ≥ 3.12**
- **[uv](https://docs.astral.sh/uv/)** (recommended package manager)

### Install

```bash
# Clone the repo
git clone <repo-url> && cd vitro-crate

# Install with everything (dev tools + LangChain)
uv sync --group dev --extra langchain

# Minimal install (just the builder library, no agent):
uv sync

# With LangChain agent support:
uv sync --extra langchain
```

Behind a corporate proxy or a private CA? See [Corporate / Private CA Certificates](#corporate--private-ca-certificates).

### Set up your LLM provider

The builder uses an LLM agent to orchestrate crate creation. There are **two ways** to configure it:

#### Option A: First-run wizard (easiest)

Just run the interactive agent — if no provider is configured, you'll be
prompted to set one up:

```bash
uv run python -m main --interactive
```

This walks you through provider choice, API key, endpoint, and model,
then saves everything to `~/.config/vitro-crate/config.toml`.

You can also run the wizard explicitly:

```bash
uv run python -m main --configure
```

And view your current configuration at any time:

```bash
uv run python -m main --show-config
```

#### Option B: Environment variables

> **API key convention:** All env vars are available as `VITRO_*` (preferred, scoped) or as the standard unprefixed name (backward-compatible fallback).  
> The `VITRO_*` variant always takes precedence when both are set.
> Config file values are used as fallbacks — env vars always win.
#### OpenAI / OpenAI-compatible (recommended — works with Ollama, LiteLLM, OpenAI, etc.)

```bash
# Required: API key
export VITRO_OPENAI_API_KEY="sk-..."           # or OPENAI_API_KEY

# Optional: custom endpoint (Ollama, local proxy, etc.)
export VITRO_OPENAI_BASE_URL="http://localhost:11434/v1"  # or OPENAI_BASE_URL

# Optional: model name (default: gpt-4o)
export VITRO_OPENAI_MODEL="llama3.2"           # or OPENAI_MODEL

# Optional: cheap drafter model for bounded extraction (model tiering).
# Unset = single model (the drafter uses VITRO_OPENAI_MODEL).
export VITRO_OPENAI_DRAFTER_MODEL="gpt-4o-mini"

# Optional: enable reasoning ("thinking") on reasoning-capable models
# (o-series, gpt-5.x). Values: low | medium | high. Default is OFF (leave
# unset). To DISABLE reasoning, just omit this var — only gpt-5.1 accepts the
# extra value "none" (to force its default reasoning off while keeping
# temperature=0); o-series and gpt-4o reject "none", so leave it unset there.
# When reasoning is active the builder stops sending temperature=0, which
# reasoning models reject while thinking.
export VITRO_OPENAI_REASONING_EFFORT="medium"
```

#### Anthropic

```bash
# Required: API key
export VITRO_ANTHROPIC_API_KEY="sk-ant-..."    # or ANTHROPIC_API_KEY

# Optional: model name (default: claude-sonnet-4-20250514)
export VITRO_ANTHROPIC_MODEL="claude-sonnet-4-20250514"  # or ANTHROPIC_MODEL

# Optional: cheap drafter model for bounded extraction (model tiering).
# Unset = single model (the drafter uses VITRO_ANTHROPIC_MODEL).
export VITRO_ANTHROPIC_DRAFTER_MODEL="claude-haiku-4"
```

---

## Usage

### Interactive build mode

`--interactive` runs the build: a **conversational ReAct agent** that decides the
order of tool calls turn by turn, reading the folder's files on demand (see
[the ReAct loop](design/react-loop.md) and [D15](adr/D15-the-react-loop-is-the-build.md)).

```bash
# On a research data folder: it starts building at once.
uv run python -m main --interactive -i /path/to/experiment/

# Without --input it starts with an empty crate and waits for an instruction.
uv run python -m main --interactive

# Specify provider / model / endpoint:
uv run python -m main --interactive --provider openai --model gpt-4o-mini
uv run python -m main --interactive --provider openai --api-base http://localhost:11434/v1
```

### Unattended build mode

`--unattended` runs the same build with nobody at the keyboard. A question the
agent asks gets no answer: nothing is approved or chosen on anyone's behalf, what
the deposit and the lookups do not state stays empty, and the maturity report lists
it. The crate is exported and the run ends. It exits 1 when no crate was written.

```bash
uv run python -m main --unattended -i /path/to/experiment/ -o /path/to/crate/
```

The questions nobody answered are kept in the session. The run ends by naming them
and the command that puts them to a person:

```bash
uv run python -m main --resume <session-id> --interactive
```

It needs `--input` or `--resume`, and is not combined with `--interactive` or
`--smoke-test`. A declared EU grant CORDIS could not be asked about is named at the
end too, since its funder is then written by name; rebuild when CORDIS is reachable
(see [Network access](#network-access)).

**Smoke-testing the interactive path (`--smoke-test`).** For **testing**, not for
producing a crate you would keep. It runs the same interactive build with nobody at
the keyboard: every choice prompt confirms its **pre-selected** option and every
open field is answered with the literal string `"yes, continue"`. That is how the
HITL path, which only asks behind a real interactive frontend, can be exercised end
to end in CI or a scripted check. It takes an optional wall-clock budget in minutes
(`--smoke-test 20`): the run winds down at its next question once the time is spent
and exports what it has; without one it drives a few turns and stops.

```bash
uv run python -m main --smoke-test -i /path/to/experiment/
```

- It **implies `--interactive`** (on its own it would have nothing to answer) and
  also answers the agent's conversational "what next?" prompts for a bounded number
  of turns (or, with `--smoke-test MINUTES`, until the budget is spent), then ends
  the session the way Ctrl+D would.
- The run prints a prominent notice that the answers are synthetic — once at the
  start, and again next to the exported crate path. Nothing is written *into* the
  crate: `"yes, continue"` lands in prose fields (a name, a description), so the
  crate **looks** real and is not. Treat its output as a build artifact, never as
  metadata.
- Filesystem access is **not** widened: a scan-root escalation pre-selects the
  refusal, so confirming the pre-selection denies it (see [D9](adr/D9-approved-scan-roots-security-guard-rail.md)).

**Starting the ReAct agent.** Given an input folder, the agent starts building and
checks back only when it genuinely needs you; `--prompt/-P` replaces that first
instruction with your own. Without a folder it waits for one. The session stays
interactive throughout.

**Looking at a crate you already have.** `--graph` writes the entity explorer for
any crate and opens it — no LLM configuration needed:

```bash
uv run python -m main --graph -i /path/to/crate/          # or a ro-crate-metadata.json
uv run python -m main --graph --view labprocesses -i /path/to/crate/
```

**A BioStudies record for a crate.** `--pagetab` writes the crate's PageTab record
(`<accession>.pagetab.json`, or `--output`) for the VHP4Safety collection, in the layout
`bsmeta.py` writes, ready for `bsmeta.py submit`. Only what the crate states goes in. Another
collection is another mapping in `profiles/pagetab/` (`--pagetab <name>`, or a path to one):

```bash
uv run python -m main --pagetab -i /path/to/crate/
```

**What ships inside the crate.** Alongside the metadata and your payload, every
build embeds a **maturity report** (`ro-crate-metadata-maturity.html`): profile
conformance, FAIR maturity, MIT coverage, reproducibility readiness — and an
**interactive entity explorer**. The FAIRplus DSM section reproduces the published
assessment sheet's own percentage grid, cell for cell, so the numbers are ones an
outside assessor can reach by filling the same sheet in by hand or answering the
online tool its heading links. The explorer draws the crate's whole entity graph,
with views you turn on and off and combine (Researcher, Files, Assays,
LabProcesses, Chemicals, Biological models, Persons & Organisations,
Citations), a search box, and a panel that shows any entity's properties, its
links and its JSON-LD. Open the file in a browser — it is one self-contained
page with no network access of any kind, so it works from a USB stick, an
archive, or a laptop on a plane.

**Where the crate is written.** The completed build is written to disk as a valid
RO-Crate (`ro-crate-metadata.json` plus payload), and the **absolute** output path
is printed at the end. The destination is chosen as follows:

- `--output` / `-o` always wins.
- **Default** (no `--output`, with `--input`): **`output/<name>_crate`**, where
  `<name>` is the input folder's name with a trailing `_extracted` stripped. For
  example, `-i /data/experiment/` writes to `output/experiment_crate`. Re-runs are
  versioned `_v2` / `_v3` …, so a rebuild never overwrites a previous export — and
  builds stay out of a curated input tree.
- No `--input` (conversation mode): the session working directory
  (`sessions/<session_id>/working_crate/`).

```bash
# Default: writes to output/experiment_crate (versioned _v2/_v3… on re-run)
uv run python -m main --interactive -i /path/to/experiment/

# Override the destination explicitly:
uv run python -m main --interactive -i /path/to/experiment/ -o /path/to/my-crate/
```

### Configuration file (pre-populated)

Settings are stored in ``~/.config/vitro-crate/config.toml`` (Linux/macOS)
or ``%APPDATA%\\vitro-crate\\config.toml`` (Windows).
You can pre-populate this file so the builder doesn't prompt you on first run:

```toml
# ~/.config/vitro-crate/config.toml
[openai]
api_key = "sk-proj-..."
base_url = "https://api.openai.com/v1"
model = "gpt-4o"
# Optional: cheap drafter model (model tiering). Omit for a single model.
drafter_model = "gpt-4o-mini"
# Optional: reasoning ("thinking") for reasoning models (gpt-5.x / o-series):
# low|medium|high. Omit to disable reasoning; only gpt-5.1 accepts "none".
# reasoning_effort = "medium"

[anthropic]
api_key = "sk-ant-..."
model = "claude-sonnet-4-20250514"
# Optional: cheap drafter model (model tiering). Omit for a single model.
drafter_model = "claude-haiku-4"

[_global]
# How many times to retry LLM API calls on transient errors
# (rate limits, 5xx, network blips)
max_retries = 5

[agent]
# Maximum tool-calling iterations per request before the agent
# stops to avoid an endless loop. Increase for complex tasks,
# decrease to catch runaway loops earlier. Default: 100.
max_iterations = 100
# Approximate token budget for the message history replayed to the
# model each turn. The transcript is trimmed/pruned before every call
# so verbose tool outputs (e.g. scan listings, already in CrateState)
# aren't replayed verbatim and per-turn input stays bounded. Default: 12000.
max_history_tokens = 12000
```

Environment variables (``VITRO_*``) always win over the config file:

| Variable | Description | Default |
|----------|-------------|---------|
| ``VITRO_OPENAI_API_KEY`` | API key for OpenAI / compatible providers | — |
| ``VITRO_OPENAI_BASE_URL`` | API base URL override | — (unset ⇒ the SDK's own default, ``https://api.openai.com/v1``) |
| ``VITRO_OPENAI_MODEL`` | Model name for OpenAI | ``gpt-4o`` |
| ``VITRO_OPENAI_DRAFTER_MODEL`` | Cheap drafter model for OpenAI (model tiering) | — (uses ``VITRO_OPENAI_MODEL``) |
| ``VITRO_OPENAI_REASONING_EFFORT`` | Reasoning ("thinking") effort for reasoning-capable OpenAI models (o-series, gpt-5.x): ``low``/``medium``/``high``, plus ``none`` (gpt-5.1 only) to force reasoning off. Omit to disable reasoning. | — (off) |
| ``VITRO_ANTHROPIC_API_KEY`` | API key for Anthropic | — |
| ``VITRO_ANTHROPIC_MODEL`` | Model name for Anthropic | ``claude-sonnet-4-20250514`` |
| ``VITRO_ANTHROPIC_DRAFTER_MODEL`` | Cheap drafter model for Anthropic (model tiering) | — (uses ``VITRO_ANTHROPIC_MODEL``) |
| ``VITRO_MAX_RETRIES`` | LLM API retry count on transient errors | ``3`` |
| ``VITRO_MAX_ITERATIONS`` | Max tool-calling iterations per request | ``100`` |
| ``VITRO_MAX_HISTORY_TOKENS`` | Approx. token budget for replayed message history per turn | ``12000`` |

Once in the agent loop, you can type requests like:

> *"Scan my data folder and draft an investigation"*
> *"Look up Silychristin A on PubChem"*
> *"Draft a cell culture process for HepG2 cells"*
> *"Build the crate and validate it"*
> *"Assess MIT coverage"*

When the agent needs a decision it shows the choices in a box: Enter confirms the
highlighted row, ↑/↓ move, and the last row, *Something else — let me type an
answer*, opens the text box. A question with no choices is a plain text box, and
a dim line above the `❯` box says what it is waiting for — an answer, a next step
(or `continue`), or a change.

While iterating, the agent checks conformance with `build_and_validate`, which
assembles and validates the crate **in memory** (no files written) and returns
issues keyed to the entity and property that failed. Only when the crate is
conformant does it call `export_crate` to write the RO-Crate directory to disk.

### Batch / info mode

```bash
# Scan input and print summary (no agent):
uv run python -m main -i /path/to/experiment/

# Resume a previous session:
uv run python -m main --resume 20250620_143022
```

### Full CLI reference

```
python -m main [options]

Options:
  -i, --input PATH       Path to input directory with research data
  -o, --output PATH      Output path for the RO-Crate directory. Defaults to
                         output/<name>_crate when --input is given — <name> is
                         the input folder name with a trailing _extracted
                         stripped — versioned _v2/_v3… so a rebuild never
                         overwrites a previous export. With no --input it is the
                         session working_crate/
      --metadata-only, --no-metadata-only
                         Write the crate without its payload, for a deposit
                         whose data is not public yet. The metadata is that of
                         the full crate: each file stays described, under a
                         local identifier with its path, and is not included.
                         The report inside it describes the crate as written.
                         The output folder must not hold other files. Kept with
                         the session; --no-metadata-only turns it off
      --profile {isa-tox,isa}
                         The profile the crate claims. isa-tox is the default.
                         isa is for a study without an exposure: the crate
                         states the ISA profile alone, is judged on RO-Crate
                         and ISA, and gets no exposure step. Kept with the
                         session
      --dsm-answers PATH
                         YAML answering the FAIRplus DSM indicators no crate can
                         evidence — hosting environment and enterprise
                         governance — as `DSM-1-H1: true`, one per line. They
                         describe your repository rather than one build, so the
                         same file serves every deposit; omit an indicator to
                         leave it unassessed. Kept with the session, so a
                         --resume needs no flag
  -r, --resume SESSION   Resume a previous session by ID (--session is an
                         accepted alias)
  -I, --interactive      Run in interactive build mode: the ReAct agent loop,
                         where the LLM orchestrates the tool calls (requires
                         LangChain + API key)
      --unattended       Build from --input (or a --resume session) with nobody
                         at the keyboard: a question gets no answer, what the
                         deposit and the lookups do not state stays empty and is
                         reported, and the crate is exported. Unanswered
                         questions are kept in the session for a later --resume
                         --interactive. Exits 1 when no crate was written
      --smoke-test [MINUTES]
                         TESTING: drive the interactive build with nobody at the
                         keyboard — confirm every pre-selected choice, answer
                         every open field "yes, continue". Implies --interactive.
                         Takes an optional wall-clock budget
                         in minutes (--smoke-test 20): the run winds down at its
                         next question once the time is spent and exports what it
                         has; without one it drives a few turns and stops. The
                         crate it writes holds synthesised answers, not curated
                         metadata
  -P, --prompt TEXT      With --interactive, the agent's first instruction, in
                         place of the default it gets with an input folder
                         ("Build the crate and validate it."). Without a folder
                         it waits for one. The session stays interactive
                         afterwards
  -p, --provider STR     LLM provider: 'openai' or 'anthropic' (auto-detected from env)
  -m, --model STR        Model name override (e.g. gpt-4o-mini, llama3.2, claude-sonnet-4)
  -b, --api-base URL     Custom API base URL for OpenAI-compatible providers
                         (e.g. http://localhost:11434/v1 for Ollama)
      --configure        Run the interactive setup wizard to configure LLM provider
      --show-config      Show current LLM configuration and exit
  -D, --dashboard        Show the profiler dashboard for the latest session (or
                         the one named by --resume)
  -g, --graph            Write the crate's interactive entity explorer and open
                         it. Source is --input (a crate dir or
                         ro-crate-metadata.json) or a session (--resume <id>,
                         else the latest). Needs no LLM config
      --view VIEW        With --graph, which view the explorer opens on:
                         'researcher' (default), 'crate', or 'labprocesses'
                         ('provenance' is the same view under its old name, still
                         accepted). Every view is a toggle inside the page
      --graph-out PATH   Path for the --graph HTML file (default: a temp file)
      --no-browser       With --graph, write the file but do not open a browser
      --pagetab [NAME]   Write the crate's BioStudies PageTab record to
                         <accession>.pagetab.json (or --output). NAME is a
                         mapping in profiles/pagetab/ or a path to one
                         (default: vhp4safety). Source as for --graph
  -v, --verbose          Increase verbosity (-v = INFO, -vv = DEBUG)
                            -v: INFO level — normal progress messages
                            -vv: DEBUG level — tool internals, scanner
                               timing, and profiling log output
```

---

## Examples

### Using with Ollama (local, free)

```bash
# 1. Install and start Ollama: https://ollama.com
# 2. Pull a tool-calling model:
ollama pull llama3.2

# 3. Set env vars and run:
export VITRO_OPENAI_API_KEY="ollama"                    # Ollama accepts any non-empty key
export VITRO_OPENAI_BASE_URL="http://localhost:11434/v1"
export VITRO_OPENAI_MODEL="llama3.2"

uv run python -m main --interactive
```

### Using with LiteLLM proxy

```bash
export VITRO_OPENAI_API_KEY="sk-litellm-key"
export VITRO_OPENAI_BASE_URL="http://localhost:4000/v1"
export VITRO_OPENAI_MODEL="gpt-4o-mini"

uv run python -m main --interactive
```

### Using with OpenAI

```bash
export VITRO_OPENAI_API_KEY="sk-proj-..."
uv run python -m main --interactive --model gpt-4o-mini
```

---

## Network access

A build asks these services for identifiers, never the model. With a model provider
configured it needs to reach them over HTTPS:

| Service | Host | What it gives |
|---|---|---|
| ROR | `api.ror.org` | organisations' ROR IDs |
| ORCID | `pub.orcid.org` | people's ORCID iDs |
| Crossref | `api.crossref.org` | publications by DOI or title |
| CORDIS | `cordis.europa.eu` | an EU grant: its DOI and the European Commission as funder |
| Cellosaurus | `api.cellosaurus.org` | cell-line accessions |
| PubChem | `pubchem.ncbi.nlm.nih.gov` | chemicals |
| CompTox | `comptox.epa.gov` | DTXSIDs |
| Compound Wiki | `compoundcloud.wikibase.cloud` | chemicals' wiki items |
| AOP-Wiki | `aopwiki.org` | pathways and key events |
| EBI OLS | `www.ebi.ac.uk` | ontology terms |

Without one of them the build still finishes, minus what that service adds: an
identifier it would have confirmed stays empty, and the crate reports it as missing
rather than invent one. Validation itself reaches no host.

---

## Corporate / Private CA Certificates

If your organisation uses a private CA (e.g. for a proxy or internal PyPI mirror),
Python's ``certifi`` bundle won't include it, which causes SSL errors like
``invalid peer certificate: UnknownIssuer``.

### Option A: Environment variable (simplest)

```bash
export SSL_CERT_FILE=/path/to/your/corp-ca.pem
export REQUESTS_CA_BUNDLE=/path/to/your/corp-ca.pem
```

Set these in your ``.bashrc``, ``.profile``, or pass them inline:

```bash
SSL_CERT_FILE=/path/to/corp-ca.pem uv run python -m main --interactive
```

> **WSL tip:** Your Windows CA cert is typically at ``/mnt/c/Users/<you>/corp-ca.pem``.
> Set ``SSL_CERT_FILE`` to that path, or copy/symlink it into the Linux CA store:
> ```bash
> sudo cp /mnt/c/Users/<you>/corp-ca.pem /usr/local/share/ca-certificates/corp-ca.crt
> sudo update-ca-certificates
> ```
> After ``update-ca-certificates``, ``certifi-system-store`` will pick it up automatically.

### Option B: ``certifi-system-store`` (manual install)

The ``certifi-system-store`` package patches ``certifi`` to use the system's
CA store (``/etc/ssl/certs``) instead of its own bundle.  Install it manually:

```bash
uv add certifi-system-store
```

This works for ``requests``, ``httpx``, ``openai``, and all other HTTP clients.

### Option C: ``VITRO_OPENAI_CA_BUNDLE`` (LLM endpoint only)

Trust the private CA for the OpenAI-compatible endpoint alone, leaving the rest of
the process on the default trust store:

```bash
export VITRO_OPENAI_CA_BUNDLE=/path/to/your/corp-ca.pem
```

Also settable as ``ca_bundle`` under ``[openai]`` in the config file. A path that
does not exist is rejected with an error rather than silently ignored.

---

## All Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `VITRO_OPENAI_API_KEY` | For OpenAI | — | OpenAI / OpenAI-compatible API key |
| `OPENAI_API_KEY` | Fallback | — | Same, unprefixed fallback |
| `VITRO_OPENAI_BASE_URL` | No | — | Custom endpoint URL (Ollama, LiteLLM, etc.) |
| `OPENAI_BASE_URL` | Fallback | — | Same, unprefixed fallback |
| `VITRO_OPENAI_MODEL` | No | `gpt-4o` | Model name for OpenAI-compatible providers |
| `OPENAI_MODEL` | Fallback | `gpt-4o` | Same, unprefixed fallback |
| `VITRO_OPENAI_DRAFTER_MODEL` | No | — (uses `VITRO_OPENAI_MODEL`) | Cheap drafter model (model tiering). Unset → single model, unchanged behaviour |
| `VITRO_OPENAI_REASONING_EFFORT` | No | — (off) | Reasoning ("thinking") effort for reasoning-capable OpenAI models (o-series, gpt-5.x): `low`/`medium`/`high`. `none` forces reasoning off on gpt-5.1 only (o-series/gpt-4o reject the `none` value — omit the var instead). Omit for non-reasoning models. Value is normalized (trimmed + lowercased). When active, the builder stops sending `temperature=0` (reasoning models reject it while thinking). |
| `VITRO_OPENAI_CA_BUNDLE` | No | — | Path to a PEM CA bundle used to verify **only** the OpenAI-compatible endpoint (private / corporate CA). Also settable as `ca_bundle` in `[openai]`. A path that does not exist is an error, not a silent fallback. |
| `VITRO_OPENAI_USE_RESPONSES_API` | No | — (routed by model name) | Force Responses-API routing on/off (`1`/`true`/`yes`/`on`). Needed for custom or Azure deployment names the reasoning-model heuristic cannot recognise. |
| `VITRO_OPENAI_MODEL_PROVIDER` | No | — | Model vendor prefix for **cost display only** (e.g. `deepseek`, `azure`, `openai`, `together`). Also settable as `model_provider` in `[openai]`. |
| `VITRO_ANTHROPIC_API_KEY` | For Anthropic | — | Anthropic API key |
| `ANTHROPIC_API_KEY` | Fallback | — | Same, unprefixed fallback |
| `VITRO_ANTHROPIC_MODEL` | No | `claude-sonnet-4-20250514` | Model name for Anthropic |
| `ANTHROPIC_MODEL` | Fallback | `claude-sonnet-4-20250514` | Same, unprefixed fallback |
| `VITRO_ANTHROPIC_DRAFTER_MODEL` | No | — (uses `VITRO_ANTHROPIC_MODEL`) | Cheap drafter model (model tiering). Unset → single model, unchanged behaviour |
| `VITRO_ANTHROPIC_MODEL_PROVIDER` | No | — | Model vendor prefix for **cost display only**. Also settable as `model_provider` in `[anthropic]`. |
| `VITRO_MAX_RETRIES` | No | `3` | Max retry attempts for LLM API calls (configurable via ``[_global]`` in config file) |
| `VITRO_MAX_ITERATIONS` | No | `100` | Max tool-calling iterations per request before the agent stops to avoid endless loops. Set in `[agent]` section of config file. |
| `VITRO_MAX_HISTORY_TOKENS` | No | `12000` | Approximate token budget for the message history replayed to the model each turn. The transcript is trimmed/pruned before every call so verbose tool outputs aren't replayed verbatim and per-turn input stays bounded. Set in `[agent]` section of config file. |
| `VITRO_TEMPERATURE` | No | `0` | Sampling temperature, applied identically to both providers and both model tiers. A non-numeric value fails loudly rather than resolving to `0`. Never sent to a reasoning model. |
| `VITRO_REQUEST_TIMEOUT` | No | `600` | Per-request wall-clock timeout (seconds) for the chat model. A non-positive or unparseable value falls back to the default — the model is never built without a finite timeout. |
| `VITRO_NO_STREAM` | No | — (off) | `1`/`true`/`yes`/`on` forces response streaming off everywhere. |
| `VITRO_TIMEZONE` | No | `Europe/Amsterdam` | IANA timezone name for timestamps (config file `[display] timezone` is the fallback). An unknown name falls back to UTC. |
| `VITRO_SESSION_DIR` | No | `sessions` | Root directory for per-run session artifacts. |
| `VITRO_VALIDATE_SERIAL` | No | — (off) | `1`/`true`/`yes` forces the SHACL passes to run serially instead of in parallel. |
| `VITRO_NO_PINNED_FOOTER` | No | — (off) | `1`/`true`/`yes` uses the scrolling status bar instead of the pinned terminal footer — the escape-free escape hatch for a terminal that mishandles it. |
| `VITRO_DESCRIBE_EXTERNAL_TERMS` | No | — (off) | Opt in to the self-contained style: describe every externally-referenced vocabulary term as a node in the crate. |

For OpenAI-compatible providers (Ollama, LiteLLM, vLLM, etc.):
- Set `VITRO_OPENAI_API_KEY` (any non-empty value works for Ollama)
- Set `VITRO_OPENAI_BASE_URL` to the provider's `/v1` endpoint
- Set `VITRO_OPENAI_MODEL` to the model name the provider serves

---

## PDF Extraction Tool

The builder includes a PDF extraction tool (`extract_pdf_text`) that reads scientific publications and extracts structured content:

- **Text extraction** — all readable text content (via `pdfplumber`)
- **Table detection** — tables with ruling lines are extracted as pipe-delimited markdown tables; aligned columnar text appears as `[Text]` entries
- **Image metadata** — images are reported with their dimensions (width × height in points)
- **Structured output** — content is formatted with `[Page N]`, `[Text]`, `[Table N]`, and `[Image]` section markers so the LLM agent can understand document layout
- **Security guards** — files >100 MB are skipped; password-protected PDFs are rejected; invalid/corrupt PDFs return `None`

This is useful when a research folder contains PDFs of related publications that contain experimental data (IC₅₀ values, cell viability stats, dosing information). The agent can call `extract_pdf_text` on any PDF in the approved scan root to extract information for entity drafting.

```python
from builder.tools.scanner import extract_pdf_text

result = extract_pdf_text("/path/to/publication.pdf")
# Returns: "[Page 1]\n[Text] Abstract\n[Text] ...\n[Table 1 (3 rows)]\n| Compound | IC50 | Cell Line |\n| --- | --- | --- |\n| ..."
```
