# The AGS engine's external debugger protocol (as observed)

These notes describe how the AGS engine talks to an external debugger (normally the AGS Editor), as
reverse engineered from a shipped AGS 3.6.0 engine build and confirmed by experiment with this tool.
They are not official documentation; details may differ between engine versions.

## 1. Transport: two named pipes

The engine is started with `--enabledebugger <token>`. It then opens two **existing** pipes as a client:

| Pipe | Direction | Purpose |
|---|---|---|
| `\\.\pipe\AGSEditorDebuggerGameToEd<token>` | engine writes, debugger reads | events (`BREAK`, ...) and acknowledgements |
| `\\.\pipe\AGSEditorDebuggerEdToGame<token>` | debugger writes, engine reads | commands |

So the debugger is the pipe server: create both pipes (byte mode, one instance each) *before*
launching the game, with the same token you pass on the command line.

Messages have **no framing**: the engine reads whatever is available in the pipe as one message.
Send one command at a time and wait for the engine's reply `MSGACK` (written on the game-to-debugger pipe)
before sending the next. Text is single-byte (Windows-1252 / Latin-1).

## 2. Startup

1. The engine connects to both pipes during startup and waits for the debugger.
2. The debugger sends `<Engine Command="READY" />`; the engine acknowledges and continues starting the
   game, installing its per-line script hook.

Command-line side effect: `--enabledebugger` also forces windowed mode.

## 3. Commands (debugger → engine)

Every command is a single tag whose text starts with `<Engine Command="`:

| Message | Effect |
|---|---|
| `<Engine Command="READY" />` | Finish the handshake (see above). |
| `<Engine Command="START" EditorWindow="<number>" />` | Tells the engine the editor's window handle (it brings that window to the front on a break). It reads the number after `EditorWindow`, so the attribute must be present. Not needed for this tool. |
| `<Engine Command="SETBREAK $<section>$<line>$" />` | Add a breakpoint. `<section>` is the script section name (`GlobalScript.asc`, `room11.asc`, `Dialog 3`, ...). Up to 79 characters of the name are kept. |
| `<Engine Command="DELBREAK $<section>$<line>$" />` | Remove a breakpoint. |
| `<Engine Command="RESUME" />` | Leave the paused state and keep running. |
| `<Engine Command="STEP" />` | Run until the **next script line hook** (any script), then pause again. Also works as "pause now" while the game is running. |
| `<Engine Command="EXIT" />` | Quit the game. |

`SETBREAK`/`DELBREAK` are accepted both while running and while paused.

## 4. Events (engine → debugger)

When a script reaches a breakpoint line or a pending `STEP`, the engine pauses the game (its window stops
responding) and sends:

```xml
<?xml version="1.0" encoding="Windows-1252"?><Debugger Command="BREAK">  <EngineWindow>85267968</EngineWindow>
<ScriptState><![CDATA[in the active script:
in "room11.asc", line 5
]]></ScriptState> </Debugger>
```

`ScriptState` lists frames of the script that is running:

- `in "<section>", line N` is the current position.
- When the running script was called from other scripts, the callers follow on the same line:
  `in "rellax.asc", line 486 from "rellax.asc", line 975 from ...` (first = current, the rest = call chain).
- If another script instance is blocked (for example waiting inside `Say` or `Wait`), a second block
  `in the waiting script:` with the same format follows.

While paused the engine keeps handling commands and window messages; it resumes on `RESUME` or `STEP`.

## 5. When the hook runs (and when it does not)

- The hook is called for every **line marker** instruction of a script, which exists only if the
  script was compiled with line numbers. `agscriptxtract -l` shows them as `; line N`.
- A breakpoint matches when the hook's section name equals the breakpoint's (`strcmp`) and the
  line numbers are equal. Line numbers are per section (per `.asc` file).
- **The first instruction of a script reports the section `(unknown section)`.** The section lookup
  returns the name of the last section whose start offset is *below* the position, so position 0 never
  matches. Consequence: a breakpoint on the very first line of a script (often the first function of a
  room script) can never be hit, but the line immediately after works. A debugger can resolve
  `(unknown section)` by looking for the script whose first function starts at that line.
- Native (engine) functions do not run script code, so single-stepping jumps over them. Blocking
  native calls (`Say`, `Wait`, `Walk(..., eBlock)`) run the engine's game loop while they wait, so the
  next hook can come from other scripts (`repeatedly_execute_always` ...). The `waiting script` block
  identifies the blocked one; a debugger can use it to implement a sensible *step over*.
- If a plugin asks the engine for script-debug events, the engine counts it and routes the hook to the
  plugin instead of the built-in breakpoint code; built-in breakpoints would then stop working.

## 6. Implementing step over / step out

The engine only offers single step and resume. With the call chain in each `BREAK`:

- *Step over*: remember the current frame (function, caller lines, depth). Repeat `STEP` until the
  call chain shows the same function again at the same depth with a different line, or it returned.
  Ignore stops whose `waiting` frame is the position you are stepping from (the engine is running other
  scripts while you are blocked).
- *Step out*: repeat `STEP` until the depth is smaller than at the start.

## 7. Reading variables from memory (optional, not part of the protocol)

The protocol exposes no variables. This tool reads the global script's `globaldata` block from the
game process instead: global variables are laid out sequentially in the order of the script's `.data`
section (`char`=1, `short`=2, `int`/`float`=4 bytes, arrays multiplied). The block is reachable from the
global script's instance object at a fixed offset from a static pointer in the exe; those two numbers are
game/build specific and are configured in `config.json`.
