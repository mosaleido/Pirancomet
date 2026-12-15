# Pirancomet (first release, minimal setup)

Nickname: Yggdrasil.

A small tool that stores your conversation records (Claude Code transcripts) and other text locally and lets you search them by words.
It handles text only (audio is out of scope). It needs no external packages (Python standard library only).
Everything runs on your own machine. Storing and searching work even without an internet connection.

## What it does

| Function | File |
|---|---|
| Copy the conversation record every turn and store it one utterance per line (hook) | `talk_capture.py` |
| Import text other than conversations (memos, documents, etc.) | `text_import.py` |
| Index (SQLite + BM25). Search, add, rebuild | `talk_index.py` |
| Search entry point (MCP over standard input/output; one tool, `recall`) | `mcp_server.py` |
| Small round (only two steps: index refresh, then labeling) | `round.py` |
| Labeling (attaches seven tags and a topic to user utterances) | `talk_label.py` / `talk_label_agent.md` |
| Storage location and settings | `paths.py` / `config.yaml` |

Not included: audio, paid features, per-theme summary pages.

## Terms of use

- Completely free, with no usage limit.
- Modification is not permitted.

## Requirements

- Python 3.9 or later (with SQLite full-text search FTS5; ordinary distributions have it)
- To use labeling, `claude` (Claude Code) must be on your PATH. Storing and searching work without labeling.
- Labeling calls `claude` to have an AI attach the tags, so it needs an internet connection. Storing and searching work even without a network (confirmed in a test on 2026-12-13). Without a network, labeling prints "Labeling spawned" and ends, no tags are attached, and utterances stay as "not yet labeled".
- If your machine only has the name `python3`, read `python` as `python3` in this document and in the hook example (`hooks-example.json`). It has not been tested on a Mac, so there is no track record there.

## Installing with Claude Code

1. Put this folder anywhere you like (called `<folder>` below).
2. Decide the storage location. The default is `~/.pirancomet`. To change it, use the environment variable `PIRANCOMET_HOME` or `home:` in `config.yaml`.
   The location of the conversation records can stay at the default (`~/.claude/projects`). If it is elsewhere, use `PIRANCOMET_TRANSCRIPTS` or `transcripts:`.
3. Build the index from your existing conversation records (first time only; a few minutes depending on volume):

       python <folder>/talk_index.py --build

4. Add the hook that stores every turn to your Claude Code settings (`hooks` in `~/.claude/settings.json`).
   Replace `<path to this folder>` in `hooks-example.json` with the path of `<folder>`, and add the two entries `UserPromptSubmit` and `Stop`.
   Whether to add them is up to you (this set does not rewrite your settings file).
5. Register the search entry point with Claude Code:

       claude mcp add pirancomet -- python <folder>/mcp_server.py

   Without a scope it goes to `local` (only inside the folder where you registered it). To use it from whichever folder you start `claude` in, add `-s user`:

       claude mcp add -s user pirancomet -- python <folder>/mcp_server.py

   The scopes are `--scope local` (default) / `project` (stored in that folder's `.mcp.json`) / `user` (any folder). This follows the official guide (what I read at https://code.claude.com/docs/en/mcp on 2026-12-12).

   To check or remove: `claude mcp list` (it shows `Connected` when connected) / `claude mcp get pirancomet` / `claude mcp remove pirancomet`

6. Put the round on a schedule (about once an hour).

   - Linux / Mac (cron): `0 * * * * python <folder>/round.py`
   - Windows: `schtasks /Create /SC HOURLY /TN Pirancomet-Round /TR "python <folder>\round.py"`

   The round has only two steps: the index refresh (`talk_index --refresh`) and labeling (`talk_label --spawn`).
   Only labeling calls the AI (`claude`), and at most once per `label_every_hours` (default 3 hours).

## How to use the search entry point

### recall (search entry point, MCP)

Searches the stored conversation records and the imported text (documents). It is read-only and writes nothing to the index.

| Argument | Meaning |
|---|---|
| `q` | Search words. Words made only of hiragana do not match (text is cut into two-character pieces for lookup, so search with kanji, katakana, or alphanumeric words) |
| `how` | `topic` (default; returns clusters of conversation about the topic) / `utterance` (one utterance at a time) / `verbatim` (only utterances containing the same sentence as q) / `period` (every utterance from since to until, in time order) |
| `who` | `document` = only non-conversation text. `user`, `AI` = only that speaker label within conversations |
| `since`, `until` | `2026-08-10` or `2026-08-10 09:30` (local time of the machine in use; a trailing `Z` or `+09:00` is also accepted) |
| `tags` | Filter by tag: approval / rejection / request / criticism_or_complaint / opinion_or_preference / question / event_report |
| `limit`, `offset` | How many to return, and how many to skip |

Times are stored in UTC (with a trailing Z). They are converted to the local time of the machine (OS or the TZ environment variable) only when displayed and when since/until are read.
`at` and `built` values without a time zone, written by the old version, are read as Japan time.

### Searching and importing from the command line

The same searches work from the command line:

    python <folder>/talk_index.py "search words"                  # search by topic (default)
    python <folder>/talk_index.py "search words" --how utterance  # one utterance at a time
    python <folder>/talk_index.py "exact text" --how verbatim     # only utterances containing that sentence
    python <folder>/talk_index.py --how period --since 2026-01-01 --until 2026-02-01
    python <folder>/talk_index.py "search words" --who document   # only non-conversation text
    python <folder>/talk_index.py "search words" --who user AI    # only those speaker labels within conversations

To import non-conversation text:

    python <folder>/text_import.py memo.txt
    python <folder>/text_import.py minutes.md --title "Monday minutes"
    cat something.txt | python <folder>/text_import.py - --title something

## Connecting AIs other than Claude Code

**There is no track record yet of trying this with any AI other than Claude Code.**
What follows is a procedure that "should work" if you follow each vendor's official guide (what I read on 2026-12-12).
Where the official guide could not confirm something, I wrote "could not confirm". Screen names and steps may change when vendors change them.

What to substitute in the examples:
- `<python>`: the python executable
- `<path to Pirancomet>`: the absolute path of `mcp_server.py`. Inside JSON, write `\` as `\\`

First, what to know:
- Pirancomet is a local MCP server (standard input/output), so any AI tool that runs locally should be able to register it.
- It cannot be registered with browser-based claude.ai, ChatGPT, or the Gemini app.

### Claude Desktop

1. Menu: Claude -> "Settings..." -> "Developer" -> "Edit Config"
2. Config file: Windows `%APPDATA%\Claude\claude_desktop_config.json` / macOS `~/Library/Application Support/Claude/claude_desktop_config.json` / Linux `~/.config/Claude/claude_desktop_config.json`
3. Contents: `{"mcpServers":{"pirancomet":{"command":"<python>","args":["<path to Pirancomet>"]}}}`
4. Quit Claude Desktop completely and start it again.
5. If it appears under "Add files, connectors, and more" at the lower left of the input box -> "Connectors" -> "Manage connectors", it should be connected.
- Logs for when it does not work: `%APPDATA%\Claude\logs` (`mcp.log`, `mcp-server-<name>.log`)

### Codex CLI

In `~/.codex/config.toml` (per project: `.codex/config.toml`):

```
[mcp_servers.pirancomet]
command = "<python>"
args = ['<path to Pirancomet>']
```

From the command line: `codex mcp add pirancomet -- <python> <path to Pirancomet>`. List with `codex mcp list`.

### Antigravity CLI / Gemini CLI

According to the official announcement, on 2026-06-18 Gemini CLI was replaced by Antigravity CLI (command name `agy`) for free users and Google One users. Whether other users can still use Gemini CLI: could not confirm.

- Antigravity CLI: `agy mcp add pirancomet -- <python> <path to Pirancomet>`. As a config file, `~/.gemini/config/mcp_config.json` (the contents have the same `mcpServers` shape as Claude Desktop).
- Gemini CLI: `gemini mcp add pirancomet <python> <path to Pirancomet>` (the default scope is project; use `-s user` for global). As a config file, `~/.gemini/settings.json` (same shape).

### Cursor (Grok Build)

In `~/.cursor/mcp.json` (per project: `.cursor/mcp.json`):
`{"mcpServers":{"pirancomet":{"command":"<python>","args":["<path to Pirancomet>"]}}}`
- In the official table the stdio `type` is "required", but the example omits it. If it does not work, try adding `"type":"stdio"`.

### GitHub Copilot in VS Code

- From the UI: in the command palette, choose "MCP: Add Server" and then "Command (stdio)".
- As a config file (`.vscode/mcp.json`): `{"servers":{"pirancomet":{"type":"stdio","command":"<python>","args":["<path to Pirancomet>"]}}}`
- It may be blocked by your organization's policy. Whether it works on Copilot Free: could not confirm.

### ChatGPT

Pirancomet, which runs locally, cannot be registered with ChatGPT.

## Contents of the storage folder

    <home>/primary/talk/<month>/        raw conversation records (nothing removed)
    <home>/data/talk/<month>/           one utterance per line (conversations)
    <home>/data/text/<month>/           one chunk per line (non-conversation text)
    <home>/data/talk_labels/            tags and topics
    <home>/index/talk-index.sqlite3     index

The raw records may contain password- or token-like strings that appeared in conversations. Do not commit the storage folder to git
(a `.gitignore` that excludes everything is placed automatically at the top of `primary`, `data/talk`, `data/text`, and `data/talk_labels`).
Even if you delete the index, `--build` can rebuild it from the original records.

## Design rules (to avoid contention)

- Only `talk_index.py` writes to the index. Before writing it takes a lock (`index/write.lock`); if it cannot, it gives up and leaves the work to the next round.
- The search entry point is read-only and does not wait for the writing process.
- The hook never stops a conversation no matter what happens (failures are recorded in `data/talk/_state/capture.log.jsonl`).

## Settings (config.yaml)

Storage location, labeling model, call interval, character limit, scoring (recency half-life, etc.).
Every item can be overridden with the environment variable `PIRANCOMET_<NAME IN UPPERCASE>`.
