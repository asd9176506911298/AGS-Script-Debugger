# AGS Script Debugger

A browser-based, **side-by-side script debugger for games made with Adventure Game Studio (AGS)**.
Pause a running game, step through its script line by line, and see the **assembly on the left and
C-like pseudo code on the right**, with live values of global variables, a call stack, a full-text
search over every script, and a "whole script" view.

It talks to the engine through the *same external-debugger interface the AGS Editor uses*
(`--enabledebugger`), so it works on compiled games without the original project.
No game files are modified.

> Status: developed and tested against one game (Endacopia, AGS 3.6.0). The debugger protocol part is
> stock AGS engine behaviour and should work with other games; the memory features need per-game
> addresses (see [Configuration](#configuration)). Windows only for live debugging.

## Features

- **Breakpoints, Continue, Pause, Step into / over / out** (F5, F10, F11, Shift+F11).
- **Assembly ⇄ C side by side**, one row per source line, current line highlighted in both.
- **Call stack** as reported by the engine, including the "waiting" script when one is blocked.
- **Global variables**: live values shown next to the code and in a side panel; click one to edit it.
- **Current room number** read from game memory.
- **Browse every script**: tree of sections (global script, modules, rooms, dialogs) and functions.
- **Whole-script view**: show a section as one continuous page instead of one function at a time;
  hide the assembly or the C column to read it like source code.
- **Full-text search** (plain or regex) over all C and assembly, click a hit to jump there.
- **Trace**: single-step N times and list which functions ran, in order.
- Engine function calls in the assembly are annotated with their address in the exe (optional data file).
- Copy the whole engine log with one click.
- A `--mock` mode runs the UI against a fake engine, on any OS.

## How it works

```
 agscriptxtract -l ──► .s files ──► tools/build_data.py ──► data/ (assembly, C, index, search)
                                                                   │
 game.exe --enabledebugger <token>                                 ▼
      ▲   named pipes (XML-ish text)                      agsdbg.py ──http──► browser UI (ui.html)
      └───────────────────────────────────────────────────►  (bridge)
```

1. `agsdbg.py` creates the two named pipes the engine expects and launches the game with
   `--enabledebugger <token>`. The engine connects, we send `READY`, and the game starts running.
2. Breakpoints are sent as `SETBREAK $section$line$`. The engine's per-line hook then pauses the
   script and reports `BREAK` with the active section, line and call chain.
3. The web UI maps `(section, line)` to a function using data generated from the game's own scripts.
4. Optionally the bridge reads the game's memory (room, global variables) with `ReadProcessMemory`.

Details of the protocol and engine quirks are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Requirements

- Python 3.8+ (standard library only).
- Windows, for live debugging (named pipes and process memory access). The UI also runs elsewhere with `--mock`.
- A game built with AGS (the 32-bit Windows engine exe) whose scripts were compiled with line numbers.
- To produce the data: an AGS unpacker (for example [AGSUnpacker](https://github.com/adm244/AGSUnpacker))
  and `agscriptxtract` from agsutils.

## Quick start

```powershell
# 1. Unpack the game data, then extract the scripts (-l adds the "; line N" markers the debugger needs)
agscriptxtract.exe -l "<folder with game28.dta and room*.crm>" scripts

# 2. Build the debugger data (assembly, C, call graph, globals, search index) into .\data
python tools\build_data.py scripts

# 3. Configure (copy the example, edit the path)
copy config.example.json config.json

# 4. Run, then open http://127.0.0.1:8765/
python agsdbg.py
```

Try the interface without the game: `python agsdbg.py --mock`.
Extra arguments for the game go after `--`: `python agsdbg.py -- --test`.

`agscriptxtract` takes a **folder** of unpacked game files, not a single file.

### Optional: an external C view

If you have decompiled C files from another tool (`room1.c`, `gamescript0.c`, ... named like the `.s`
files, with `function name(...) { ... }` blocks), pass the folder with `--ext`:

```powershell
python tools\build_data.py scripts --ext path\to\decompiled
```

Tick **External C** in the UI to show it instead of the built-in converter. There are no line numbers
in such output, so it is aligned to the source lines heuristically and each function is marked
`(alignment approximate)` when the match is weak. Use third-party output only with its author's permission.

## Using the UI

| Control | What it does |
|---|---|
| Gutter dot (left of a row) | Set / clear a breakpoint (also while the game runs). A grey `–` marks a line that can never break. |
| Continue / Pause | Resume, or stop at the next script line. |
| Step into / over / out | Single-step with call depth taken from the engine's call chain. |
| Follow | Jump to the current line whenever the game breaks. |
| Whole script | Show every function of the section in one page. |
| Asm / C | Show or hide a column. |
| External C | Use the optional external decompiler output on the right. |
| Scripts tab | Browse and filter sections and functions. |
| Text search tab (Ctrl+Shift+F) | Search all code; options: C, ext, asm, regex, case. |
| Variables panel | Values of global variables; blank filter = those used in the current function; *show all* lists all; click a value to change it. |
| Trace | Single-step 1000 times and list the functions that ran. |
| copy all (Engine log) | Copy the full log to the clipboard. |

## Configuration

`config.json` (see `config.example.json`):

| Key | Meaning |
|---|---|
| `exe` | Path of the game executable (can also be given on the command line). |
| `port` | Port of the web UI (default 8765). |
| `module` | Module name used as memory base, e.g. `Game.exe`. Leave empty to disable memory features. |
| `room_offset` | Offset (from the module base) of the 32-bit current-room variable. |
| `globals_ptr` | Offset of a pointer to the global script's instance object. |
| `globals_inst_off` | Offset inside that instance of the `globaldata` pointer (default `0xC`). |

Global variable values are read as `[[module + globals_ptr] + globals_inst_off] + variable_offset`.
Names and offsets come from `data/globals.json`, which `build_data.py` generates from the exported
variables of `gamescript0.s`. Find the two offsets once with a memory scanner such as Cheat Engine.
The memory features are read-only except when you edit a variable yourself.

An optional `data/apimap.json` (`{"Character::Say^101": ["40DE30"]}`) makes calls to engine
functions show their address in the exe.

## After a game update

The debugger core does not depend on the game version, but the data does:

1. Unpack the new game and run `agscriptxtract -l` again.
2. Rebuild: `python tools\build_data.py scripts` (existing `data/sec` is replaced).
3. If the executable was rebuilt, the room number or variable values may disappear or be wrong:
   find the new addresses and edit `config.json`. Breakpoints and stepping keep working.

## Limitations and things to know

- **Line numbers**: only lines with a `; line N` marker exist for the debugger. The **first line of a
  script (instruction 0 of the whole script) can never hit a breakpoint**, because the engine reports that
  position as `(unknown section)`. Those rows show a grey `–`; put the breakpoint on the next line.
- Functions such as `room_FirstLoad` run once per game session; `room_RepExec` and
  `repeatedly_execute*` run every frame. Pick the function that matches what you want to catch.
- **Engine (native) functions** like `Character.Say` or `ChangeRoom` are not scripts, so Step into cannot enter
  them. Blocking calls run other scripts (for example `repeatedly_execute_always`) while they wait.
- **Local variables and call arguments are not shown**; they live on the script VM stack and need
  the engine's internal layout. Only global variables are supported.
- The game window shows *not responding* while paused; that is normal.
- `--enabledebugger` changes some engine behaviour (for example it forces windowed mode).
- The built-in C is a rough converter: no enum names, temporaries (`t4`), locals as `lvN`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| A breakpoint never hits | It is on the first line of a script, on a function that is not running (check the room, check that it is not a one-shot function like `room_FirstLoad`), or the row has no gutter dot (no code there). |
| No `room` chip / variables empty | `config.json` offsets are missing or wrong for this exe. |
| Step over stops somewhere unexpected | Recursion, or a blocking call that ran another script; use Step into / Continue. |
| `data/ is missing` | Run `tools/build_data.py` first. |
| Search is slow the first time | `data/search.txt` is loaded into memory on the first query. |

## Repository layout

```
agsdbg.py              bridge: pipes, protocol, memory access, HTTP/JSON API
ui.html                the whole web UI (no dependencies, no build step)
tools/build_data.py    builds data/ from agscriptxtract output
tools/ags2c.py         assembly -> pseudo-C converter with source line tags
tools/make_search.py   builds the full-text index
docs/PROTOCOL.md       notes on the engine's external debugger protocol
config.example.json    settings template
```

## Responsible use and legal

- Not affiliated with Adventure Game Studio or with any game. The repository contains no game assets,
  scripts or decompiled code; `data/` is generated locally from your own copy of the game and is git-ignored.
  Do not publish it.
- Use of a debugger, or of writing to game memory, is usually **not allowed in runs submitted to a leaderboard**.
  Read the game's speedrun rules. This tool is meant for research, learning and practice.
- Works on single-player games you own. The protocol notes come from observing the engine's behaviour
  (decompiling a shipped engine build and experiments), not from official documentation.
