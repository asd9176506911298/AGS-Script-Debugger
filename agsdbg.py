#!/usr/bin/env python3
"""AGS script debugger: a small bridge between a running AGS game and a browser UI.

    python agsdbg.py [GAME.exe] [--port 8765] [--mock] [-- <extra game arguments>]

What it does
  * creates the two named pipes the AGS engine uses to talk to an external debugger,
  * starts the game with `--enabledebugger <token>`,
  * speaks the engine's debugger protocol (breakpoints, single step, resume),
  * serves the web UI (ui.html) and a tiny JSON API on http://127.0.0.1:<port>/.

Live debugging needs Windows (named pipes, ReadProcessMemory). The UI itself runs anywhere:
`--mock` replaces the engine with a fake one so you can try the interface without the game.

Script data (assembly, C, search index) is read from the `data/` folder, which you generate
from the game's scripts with tools/build_data.py. Game-specific memory addresses live in
config.json (see config.example.json). Protocol notes: docs/PROTOCOL.md.

Only the Python standard library is used.
"""
import argparse, json, os, re, subprocess, sys, threading, time, random, string, mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
# Settings. Everything except "exe" and "port" is optional and only enables the memory features
# (current room number, global variable values). Addresses are offsets from the module base and
# change whenever the game's exe is rebuilt. Override them in config.json.
CFG = {
    "exe": "",                  # path of the game executable (or pass it on the command line)
    "port": 8765,               # web UI port
    "module": "",               # module name used as the memory base, e.g. "Game.exe"
    "room_offset": None,        # offset of the 32-bit "current room" variable
    "globals_ptr": None,        # offset of a pointer to the global script's instance (ccInstance)
    "globals_inst_off": "0xC",  # offset of `globaldata` inside that instance
}
try:
    CFG.update(json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8")))
except Exception:
    pass
def _n(v): return int(v, 0) if isinstance(v, str) else int(v)
MODNAME = CFG["module"]
MEM_OFFSETS = {"room": _n(CFG["room_offset"])} if CFG["room_offset"] else {}
GLOBALS_PTR = _n(CFG["globals_ptr"]) if CFG["globals_ptr"] else None
GLOBALS_INST = _n(CFG["globals_inst_off"])


def safe(n): return re.sub(r"[^\w.-]", "_", n)


# ----------------------------------------------------------------- engine transports
class PipeEngine:
    """The real engine, reached over the two debugger named pipes (see docs/PROTOCOL.md).

    We are the pipe *server*: both pipes are created here before the game starts, and the engine
    connects to them as a client. Engine -> us: XML-ish messages (BREAK, ...) and the literal
    text MSGACK after every message we send. Us -> engine: `<Engine Command="..." />` strings.
    """
    def __init__(self, exe, extra, on_msg, log):
        import ctypes, ctypes.wintypes as wt
        self.ct, self.wt, self.on_msg, self.log = ctypes, wt, on_msg, log
        k = self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateNamedPipeW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPVOID]
        k.CreateNamedPipeW.restype = wt.HANDLE
        k.ConnectNamedPipe.argtypes = [wt.HANDLE, wt.LPVOID]; k.ConnectNamedPipe.restype = wt.BOOL
        k.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]; k.ReadFile.restype = wt.BOOL
        k.WriteFile.argtypes = [wt.HANDLE, wt.LPCVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]; k.WriteFile.restype = wt.BOOL
        token = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        self.h_in = k.CreateNamedPipeW(r"\\.\pipe\AGSEditorDebuggerGameToEd" + token, 1, 0, 1, 65536, 65536, 0, None)
        self.h_out = k.CreateNamedPipeW(r"\\.\pipe\AGSEditorDebuggerEdToGame" + token, 2, 0, 1, 65536, 65536, 0, None)
        if self.h_in in (None, -1) or self.h_out in (None, -1):
            raise SystemExit("CreateNamedPipe failed: %d" % ctypes.get_last_error())
        self.conn = {"in": threading.Event(), "out": threading.Event()}
        self.ack = threading.Event()
        self.send_lock = threading.Lock()
        for h, key in ((self.h_in, "in"), (self.h_out, "out")):
            threading.Thread(target=self._wait, args=(h, key), daemon=True).start()
        cmd = [exe, "--enabledebugger", token] + extra
        log("info", "launching " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(exe)))
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._boot, daemon=True).start()

    def _wait(self, h, key):
        ok = self.k.ConnectNamedPipe(h, None)
        if ok or self.ct.get_last_error() == 535:
            self.conn[key].set(); self.log("info", "engine connected (%s)" % key)

    def _boot(self):
        if self.conn["in"].wait(60) and self.conn["out"].wait(60):
            self.send('<Engine Command="READY" />')

    def _reader(self):
        ct, wt = self.ct, self.wt
        self.conn["in"].wait()
        buf = ct.create_string_buffer(65536); n = wt.DWORD()
        while True:
            if not self.k.ReadFile(self.h_in, buf, 65536, ct.byref(n), None) or n.value == 0:
                self.on_msg(None); return
            data = buf.raw[:n.value].decode("latin-1")
            if "MSGACK" in data:
                self.ack.set(); data = data.replace("MSGACK", "")
            if data.strip():
                self.on_msg(data)

    def send(self, text):
        if not self.conn["out"].wait(10): return False
        with self.send_lock:
            self.ack.clear()
            raw = text.encode("latin-1"); n = self.wt.DWORD()
            if not self.k.WriteFile(self.h_out, raw, len(raw), self.ct.byref(n), None): return False
            self.log("sent", text)
            if not self.ack.wait(3): self.log("warn", "no MSGACK")
            return True

    def alive(self): return self.proc.poll() is None
    def close(self):
        if self.alive(): self.proc.terminate()


class GameMem:
    """Peek at (and optionally poke) the game process's memory: module base + offset. Windows only.

    Used for the room number and for AGS global variables, which live in the global script's
    `globaldata` block: value = [[module + globals_ptr] + globals_inst_off] + variable_offset.
    """
    def __init__(self, pid, modname, offsets):
        import ctypes, ctypes.wintypes as wt
        self.ct, self.wt, self.pid, self.mod, self.offsets = ctypes, wt, pid, modname.lower(), offsets
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.OpenProcess.restype = wt.HANDLE
        self.k.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        self.k.CreateToolhelp32Snapshot.restype = wt.HANDLE
        self.k.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        self.h = None; self.base = None

    def _find_base(self):
        ct, wt = self.ct, self.wt
        class ME(ct.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("th32ModuleID", wt.DWORD), ("th32ProcessID", wt.DWORD), ("GlblcntUsage", wt.DWORD),
                        ("ProccntUsage", wt.DWORD), ("modBaseAddr", ct.c_void_p), ("modBaseSize", wt.DWORD), ("hModule", ct.c_void_p),
                        ("szModule", ct.c_wchar * 256), ("szExePath", ct.c_wchar * 260)]
        snap = self.k.CreateToolhelp32Snapshot(0x18, self.pid)
        if snap in (None, -1, 0xFFFFFFFF): return None
        me = ME(); me.dwSize = ct.sizeof(ME)
        self.k.Module32FirstW.argtypes = [wt.HANDLE, ct.POINTER(ME)]; self.k.Module32NextW.argtypes = [wt.HANDLE, ct.POINTER(ME)]
        ok = self.k.Module32FirstW(snap, ct.byref(me)); base = None
        while ok:
            if me.szModule.lower() == self.mod: base = me.modBaseAddr; break
            ok = self.k.Module32NextW(snap, ct.byref(me))
        self.k.CloseHandle(snap)
        return base

    def _rd(self, addr, n):
        buf = self.ct.create_string_buffer(n); got = self.ct.c_size_t()
        if self.k.ReadProcessMemory(self.h, addr, buf, n, self.ct.byref(got)) and got.value == n: return buf.raw
        return None

    def write_global(self, off, value, ptr_off, inst_off):
        if self.h is None or self.base is None: return False
        p = self._rd(self.base + ptr_off, 4); q = self._rd(int.from_bytes(p, "little") + inst_off, 4) if p else None
        if not q: return False
        data = int(value).to_bytes(4, "little", signed=True); n = self.ct.c_size_t()
        return bool(self.k.WriteProcessMemory(self.h, int.from_bytes(q, "little") + off, data, 4, self.ct.byref(n)))

    def read_globals(self, items, ptr_off, inst_off):
        """Read all global variables listed in `items` ([{name, off}]) in one go; returns {name: int32}."""
        if self.h is None or self.base is None or not items: return {}
        p = self._rd(self.base + ptr_off, 4)
        if not p: return {}
        inst = int.from_bytes(p, "little")
        q = self._rd(inst + inst_off, 4)
        if not q: return {}
        gd = int.from_bytes(q, "little")
        size = max(i["off"] for i in items) + 4
        blob = self._rd(gd, size)
        if not blob: return {}
        return {i["name"]: int.from_bytes(blob[i["off"]:i["off"] + 4], "little", signed=True) for i in items}

    def read(self):
        try:
            if self.h is None:
                self.h = self.k.OpenProcess(0x0438, False, self.pid)
                if not self.h: self.h = None; return {}
            if self.base is None:
                self.base = self._find_base()
                if self.base is None: return {}
            out = {}
            for name, off in self.offsets.items():
                buf = self.ct.c_int32(); n = self.ct.c_size_t()
                if self.k.ReadProcessMemory(self.h, self.base + off, self.ct.byref(buf), 4, self.ct.byref(n)): out[name] = buf.value
            return out
        except Exception:
            return {}


class MockEngine:
    """Fake engine for trying the UI without the game: it "executes" the first function of the
    first section found in data/ one source line every 50 ms, honouring breakpoints and STEP."""
    def __init__(self, on_msg, log):
        self.on_msg, self.log = on_msg, log
        idx = json.load(open(os.path.join(DATA, "index.json")))
        self.section, self.lines = next((sec, f["lines"]) for sec, d in idx["sections"].items()
                                        for f in d["funcs"] if len(f["lines"]) > 3)
        self.pos = 0; self.breaks = set(); self.paused = False
        self.step = False; self.go = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True); self.t.start()

    def _emit(self, line):
        self.paused = True
        self.on_msg('<?xml version="1.0" encoding="Windows-1252"?><Debugger Command="BREAK">  <EngineWindow>1</EngineWindow>   '
                    '<ScriptState><![CDATA[in the active script:\nin "%s", line %d\n]]></ScriptState> </Debugger>\n' % (self.section, line))

    def _run(self):
        time.sleep(0.5)
        while True:
            self.go.wait(); self.go.clear(); self.paused = False
            time.sleep(0.05)
            while True:
                line = self.lines[self.pos % len(self.lines)]; self.pos += 1
                if self.step or line in self.breaks:
                    self.step = False; self._emit(line); break
                time.sleep(0.05)

    def send(self, text):
        self.log("sent", text)
        m = re.search(r'Command="(\w+)(?: \$([^$]*)\$(\d+)\$)?', text)
        c = m.group(1)
        if c in ("SETBREAK", "DELBREAK"):
            (self.breaks.add if c == "SETBREAK" else self.breaks.discard)(int(m.group(3)))
        elif c == "STEP": self.step = True; self.go.set()
        elif c == "RESUME": self.go.set()
        return True

    def alive(self): return True
    def close(self): pass
    pid = None


# ----------------------------------------------------------------- debugger state / logic
class Debugger:
    def __init__(self, make_engine):
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.seq = 0; self.logs = []
        self.status = "running"; self.stack = []; self.breaks = []
        self.busy = ""; self.abort = False; self.brk_seq = 0
        self.index = json.load(open(os.path.join(DATA, "index.json")))
        self.byline = {}
        for sec, s in self.index["sections"].items():
            m = {}
            for f in s["funcs"]:
                for l in f["lines"]: m.setdefault(l, f["key"])
            self.byline[sec] = m
        self.engine = make_engine(self._on_msg, self.log)
        try: self.gitems = json.load(open(os.path.join(DATA, "globals.json")))
        except Exception: self.gitems = []
        try: self.nobreak = json.load(open(os.path.join(DATA, "nobreak.json")))
        except Exception: self.nobreak = []
        self.mem = None; self.trace = []; self.trace_busy = False
        pid = getattr(getattr(self.engine, 'proc', None), 'pid', None)
        if pid and sys.platform == 'win32' and MODNAME and (MEM_OFFSETS or GLOBALS_PTR):
            self.mem = GameMem(pid, MODNAME, MEM_OFFSETS)

    # --- logging / state
    def log(self, tag, text):
        with self.lock:
            self.seq += 1
            self.logs.append({"n": self.seq, "t": time.strftime("%H:%M:%S"), "tag": tag, "text": text[:2000]})
            del self.logs[:-300]

    def snapshot(self):
        with self.lock:
            return {"status": self.status, "stack": self.stack, "breaks": self.breaks, "busy": self.busy,
                    "seq": self.seq, "brk_seq": self.brk_seq, "logs": [dict(l, text=l["text"][:300]) for l in self.logs[-40:]],
                    "alive": self.engine.alive(), "globals": self._globals(), "mem": (self.mem.read() if self.mem else ({"room": 1} if isinstance(self.engine, MockEngine) else {})), "trace": self.trace, "trace_busy": self.trace_busy}

    def _globals(self):
        if self.mem and GLOBALS_PTR: return self.mem.read_globals(self.gitems, GLOBALS_PTR, GLOBALS_INST)
        if isinstance(self.engine, MockEngine):
            return {g["name"]: (g["off"] * 7) % 13 for g in self.gitems}
        return {}

    def set_var(self, name, value):
        it = next((g for g in self.gitems if g["name"] == name), None)
        if not it: return
        ok = self.mem.write_global(it["off"], value, GLOBALS_PTR, GLOBALS_INST) if (self.mem and GLOBALS_PTR) else isinstance(self.engine, MockEngine)
        self.log("write", "%s = %s (%s)" % (name, value, "ok" if ok else "FAILED"))

    # --- full-text search over data/search.txt  (columns: section, key, func, line, kind[c|j|a], text)
    def search(self, q, kinds="ce", regex=False, case=False, limit=500):
        if not q: return {"results": [], "total": 0}
        if getattr(self, "_stext", None) is None:
            try: self._stext = open(os.path.join(DATA, "search.txt"), encoding="utf-8").read()
            except Exception: self._stext = ""
            self._slow = self._stext.lower()
        text = self._stext
        res, seen, total = [], set(), 0
        try:
            rx = re.compile(q if regex else re.escape(q), 0 if case else re.I)
        except re.error as e:
            return {"error": str(e), "results": [], "total": 0}
        def positions():
            if not regex and not case:
                ql, pos = q.lower(), 0
                while True:
                    pos = self._slow.find(ql, pos)
                    if pos < 0: return
                    yield pos; pos += max(1, len(ql))
            else:
                for m in re.finditer(r"[^\n]+", text):          # regex: test the text column of every line (so ^ and $ work)
                    ln = m.group(0)
                    if rx.search(ln[ln.rfind("\t") + 1:]): yield m.start()
        last_line_end = -1
        for pos in positions():
            if pos < last_line_end: continue
            a = text.rfind("\n", 0, pos) + 1
            b = text.find("\n", pos); b = len(text) if b < 0 else b
            last_line_end = b
            p = text[a:b].split("\t", 5)
            if len(p) < 6 or p[4] not in kinds or not rx.search(p[5]): continue
            k = (p[1], p[3], p[5])
            if k in seen: continue
            if p[4] == "e" and (p[1], p[5]) in seen: continue    # same statement already found in the exact-line C
            seen.add(k); seen.add((p[1], p[5])) if p[4] == "c" else None; total += 1
            if len(res) < limit:
                res.append({"section": p[0], "key": p[1], "func": p[2], "line": int(p[3]), "kind": p[4], "text": p[5][:300]})
            if total >= 20000: break
        return {"results": res, "total": total}

    def locate(self, sec, line): return self.byline.get(sec, {}).get(line)

    def _on_msg(self, data):
        if data is None:
            with self.cv: self.status = "exited"; self.cv.notify_all()
            self.log("info", "engine closed the pipe"); return
        for m in re.finditer(r"<\?xml.*?</Debugger>", data, re.S):
            x = m.group(0)
            self.log("engine", re.sub(r"\s+", " ", x)[:1500])
            if 'Command="BREAK"' in x:
                st = re.search(r"CDATA\[(.*?)\]\]", x, re.S)
                txt = st.group(1).replace("\\n", "\n") if st else ""
                stack, kind = [], "active"
                for part in re.split(r"(in the (?:active|waiting) script:)", txt):
                    if "waiting script" in part: kind = "waiting"; continue
                    if "active script" in part: kind = "active"; continue
                    # one line: in "A", line N from "B", line M from ...   (first = current frame, rest = callers)
                    for ln in part.split("\n"):
                        for i, (sec, line) in enumerate(re.findall(r'"([^"]*)", line (\d+)', ln)):
                            k = kind if i == 0 else ("caller" if kind == "active" else "wcaller")
                            stack.append({"kind": k, "section": sec, "line": int(line), "key": self.locate(sec, int(line))})
                # the engine reports pc==0 (first instruction of a script) as "(unknown section)": resolve it from the line number
                hint = {x["section"] for x in stack}
                for x in stack:
                    if x["section"] == "(unknown section)":
                        c = [n for n in self.nobreak if n["line"] == x["line"]]
                        c = [n for n in c if n["section"] in hint] or c
                        if c:
                            x["section"] = c[0]["section"]; x["key"] = self.locate(x["section"], x["line"]); x["firstLine"] = True
                with self.cv:
                    self.stack = stack; self.status = "paused"; self.brk_seq += 1; self.cv.notify_all()
        rest = re.sub(r"<\?xml.*?</Debugger>", "", data, flags=re.S).strip()
        if rest: self.log("engine", rest)

    # --- primitive commands
    def _send(self, cmd): return self.engine.send('<Engine Command="%s" />' % cmd)

    def resume(self):
        with self.cv: self.status = "running"; self.stack = []
        self._send("RESUME")

    def pause(self): self._send("STEP")

    def set_break(self, sec, line, on=True):
        self.engine.send('<Engine Command="%s $%s$%d$" />' % ("SETBREAK" if on else "DELBREAK", sec, line))
        with self.lock:
            t = {"section": sec, "line": line}
            if on and t not in self.breaks: self.breaks.append(t)
            if not on and t in self.breaks: self.breaks.remove(t)

    def clear_all(self):
        for b in list(self.breaks): self.set_break(b["section"], b["line"], False)

    def exit_game(self):
        self._send("EXIT")

    # --- trace: single-step N times and record which functions run, in order
    def start_trace(self, n):
        with self.lock:
            if self.busy or self.status != "paused": return
            self.busy = "trace"; self.abort = False; self.trace = []
        threading.Thread(target=self._do_trace, args=(n,), daemon=True).start()

    def _do_trace(self, n):
        try:
            seq = []
            def add():
                a = next((x for x in self.stack if x["kind"] == "active"), None)
                if not a: return
                k = a["key"] or (a["section"] + "::?")
                if seq and seq[-1]["key"] == k and seq[-1]["section"] == a["section"]:
                    seq[-1]["steps"] += 1; seq[-1]["last"] = a["line"]
                else:
                    seq.append({"key": k, "section": a["section"], "first": a["line"], "last": a["line"], "steps": 1})
                self.trace = list(seq)
            add()
            for _ in range(n):
                if self.abort or not self._step_once(): break
                add()
        finally:
            with self.lock: self.busy = ""

    # --- stepping
    def reach(self, key):
        cg, seen, todo = self.index["callgraph"], {key}, [key]
        while todo:
            for c in cg.get(todo.pop(), []):
                if c not in seen: seen.add(c); todo.append(c)
        return seen

    def _step_once(self, timeout=60):
        with self.cv:
            n = self.brk_seq; self.status = "running"
        self._send("STEP")
        with self.cv:
            end = time.time() + timeout
            while self.brk_seq == n and self.status != "exited" and not self.abort and time.time() < end:
                self.cv.wait(0.2)
            return self.brk_seq != n

    def step(self, mode):
        with self.lock:
            if self.busy or self.status != "paused" or not self.stack: return
            self.busy = mode; self.abort = False
        threading.Thread(target=self._do_step, args=(mode,), daemon=True).start()

    def _frames(self):
        with self.lock:
            return ([x for x in self.stack if x["kind"] in ("active", "caller")],
                    [x for x in self.stack if x["kind"] == "waiting"])

    def _do_step(self, mode):
        try:
            act0, _ = self._frames()
            if not act0: return
            key0, sec0, line0 = act0[0]["key"], act0[0]["section"], act0[0]["line"]
            callers0 = [(x["section"], x["line"]) for x in act0[1:]]
            d0 = len(act0)
            if mode == "into":
                self._step_once(); return
            visited = {(sec0, line0)}
            for _ in range(100000):
                if not self._step_once() or self.abort: return
                act, wt = self._frames()
                if not act: return
                if wt and (wt[0]["section"], wt[0]["line"]) in visited:
                    continue          # our script is blocked (Say/Wait...); the engine is running other scripts meanwhile
                idx = len(act) - d0
                inside = idx >= 0 and act[idx]["key"] == key0 and [(x["section"], x["line"]) for x in act[idx + 1:]] == callers0
                if not inside: return  # returned to the caller (or an unrelated script)
                visited.add((act[0]["section"], act[0]["line"]))
                if idx > 0: continue   # inside a function we called
                if mode == "over" and act[idx]["line"] != line0: return
        finally:
            with self.lock: self.busy = ""


# ----------------------------------------------------------------- http
class H(BaseHTTPRequestHandler):
    dbg = None
    def log_message(self, *a): pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store"); self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/api/state": return self._json(self.dbg.snapshot())
        if p == "/api/search":
            from urllib.parse import parse_qs
            q = parse_qs(urlparse(self.path).query)
            g = lambda k, d="": q.get(k, [d])[0]
            return self._json(self.dbg.search(g("q"), g("kinds", "ce"), g("re") == "1", g("cs") == "1"))
        if p == "/api/log":
            b = "\n".join("%s %s: %s" % (l["t"], l["tag"], l["text"]) for l in self.dbg.logs).encode("utf-8", "replace")
            self.send_response(200); self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if p == "/": p = "/ui.html"
        base = DATA if p.startswith("/data/") else HERE
        rel = p[6:] if p.startswith("/data/") else p[1:]
        fn = os.path.normpath(os.path.join(base, rel))
        if not fn.startswith(base) or not os.path.isfile(fn):
            # optional data files: answer with an empty value so the browser console stays clean
            empty = {"apimap.json": b"{}", "nobreak.json": b"[]", "globals.json": b"[]"}.get(os.path.basename(fn))
            if empty is not None and p.startswith("/data/"):
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(empty))); self.end_headers(); self.wfile.write(empty); return
            self.send_response(404); self.end_headers(); return
        b = open(fn, "rb").read()
        self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(fn)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        j = json.loads(self.rfile.read(n) or b"{}"); c = j.get("cmd"); d = self.dbg
        if c == "resume": d.resume()
        elif c == "pause": d.pause()
        elif c in ("into", "over", "out"): d.step(c)
        elif c == "abort": d.abort = True
        elif c == "trace": d.start_trace(int(j.get("n", 1000)))
        elif c == "break": d.set_break(j["section"], int(j["line"]), True)
        elif c == "clear": d.set_break(j["section"], int(j["line"]), False)
        elif c == "clearall": d.clear_all()
        elif c == "setvar": d.set_var(j["name"], int(j["value"]))
        elif c == "exit": d.exit_game()
        else: return self._json({"error": "unknown"}, 400)
        self._json(d.snapshot())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("exe", nargs="?")
    ap.add_argument("--port", type=int, default=_n(CFG["port"]))
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    if not os.path.exists(os.path.join(DATA, "index.json")):
        sys.exit("data/ is missing or empty. Build it first:\n"
                 "  agscriptxtract -l <unpacked game dir> <scripts dir>\n"
                 "  python tools/build_data.py <scripts dir>")
    if a.mock:
        mk = lambda om, lg: MockEngine(om, lg)
    else:
        if sys.platform != "win32": sys.exit("Needs Windows (named pipes). Use --mock to try the UI.")
        a.exe = a.exe or CFG["exe"]
        if not a.exe: sys.exit("usage: agsdbg.py <game.exe>   (or set \"exe\" in config.json; see config.example.json)")
        extra = [x for x in a.rest if x != "--"]
        mk = lambda om, lg: PipeEngine(a.exe, extra, om, lg)
    H.dbg = Debugger(mk)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    print("Open http://127.0.0.1:%d/" % a.port)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: H.dbg.engine.close()


if __name__ == "__main__":
    main()
