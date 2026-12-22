#!/usr/bin/env python3
"""Build the data/ folder used by the debugger from the output of `agscriptxtract -l`.

    python tools/build_data.py SCRIPTS_DIR [--ext EXT_DIR] [--out DIR]

SCRIPTS_DIR   folder with the .s files (gamescript0.s, room1.s, ...)
--ext DIR     optional folder with a third-party decompiler's .c files (room1.c, ...), same base
              names as the .s files, `function name(...) {` style. Shown as an alternative C view.
--out DIR     output folder (default: ../data next to this script's parent)

Generated files
  sec/<section>.json  per script section: functions with assembly blocks, C, (external C)
  index.json          section -> functions -> source lines, plus a static call graph
  globals.json        exported global variables of the game script and their offsets
  nobreak.json        lines where the engine can never hit a breakpoint (first instruction of a script)
  search.txt          full-text index (see make_search.py)
Existing sec/*.json files are deleted first so a rebuild never mixes old and new data.
"""
import argparse, os, re, sys, json, glob
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ags2c as A

ap = argparse.ArgumentParser(description="Build debugger data from agscriptxtract output.")
ap.add_argument("scripts_dir")
ap.add_argument("--ext", default="")
ap.add_argument("--out", default=os.path.join(os.path.dirname(HERE), "data"))
_args = ap.parse_args()
SRC, EXT, OUT = _args.scripts_dir, _args.ext, _args.out
if not glob.glob(os.path.join(SRC, "*.s")):
    sys.exit("no .s files found in %s (run agscriptxtract -l first)" % SRC)
os.makedirs(os.path.join(OUT, 'sec'), exist_ok=True)
for _old in glob.glob(os.path.join(OUT, 'sec', '*.json')):
    os.remove(_old)

def safe(n): return re.sub(r'[^\w.-]', '_', n)

def parse_s(path):
    L = open(path, encoding='utf-8', errors='replace').read().split('\n')
    t0 = L.index('.text') + 1 if '.text' in L else 0
    t1 = next((k for k in range(t0, len(L)) if L[k].startswith('.strings')), len(L))
    funcs, cur = [], None
    for l in L[t0:t1]:
        m = re.match(r'^([A-Za-z_][\w$:^]*): ; (\d+) args', l)
        if m:
            cur = {'raw': m.group(1), 'name': re.sub(r'\$\d+$', '', m.group(1)), 'body': []}
            funcs.append(cur)
        elif cur is not None:
            cur['body'].append(l)
    exports, sections = {}, []
    if '.exports' in L:
        i = L.index('.exports') + 1
        while i + 1 < len(L) and re.match(r'^\d+"', L[i]):
            nm = re.match(r'^\d+"(.*)"', L[i]).group(1)
            off = int(L[i + 1].split(':')[1]); exports[nm] = off; i += 2
    if '.sections' in L:
        for l in L[L.index('.sections') + 1:]:
            m = re.match(r'^"(.*)" = (\d+)', l)
            if m: sections.append((m.group(1), int(m.group(2))))
    return funcs, exports, sections

def asm_blocks(body):
    blocks, cur = [], None
    for l in body:
        m = re.match(r'^; line (\d+)', l)
        if m:
            cur = {'l': int(m.group(1)), 'a': []}; blocks.append(cur); continue
        if not l.strip(): continue
        if cur is None:
            cur = {'l': 0, 'a': []}; blocks.append(cur)
        cur['a'].append(l.rstrip())
    return blocks

def callees(body):
    out, last = [], None
    for l in body:
        s = l.strip()
        m = re.match(r'li\s+ax,\s*([A-Za-z_][\w$^]*)\s*$', s)
        if m: last = m.group(1)
        elif s.startswith(('call ', 'farcall ')) and last:
            out.append(re.sub(r'[\^$]\d+$', '', last)); last = None
    return sorted(set(out))

def ext_funcs(path):
    if not os.path.exists(path): return {}
    res, cur = {}, None
    for l in open(path, encoding='utf-8', errors='replace').read().split('\n'):
        m = re.match(r'^function\s+([\w.]+)\s*\(', l)
        if m: cur = res.setdefault(m.group(1), []); continue
        if cur is not None: cur.append(l)
    return res

import difflib
def key(t):
    t = t.strip()
    if re.match(r'^(\}\s*)?else\b', t) or re.match(r'^[{}]\s*;?$', t) or t.startswith('} else'): return None
    if t.startswith('if') : return 'if'
    if t.startswith('while'): return 'while'
    if t.startswith('return'): return 'return'
    m = re.match(r'^([\w.]+)\s*(\(|=[^=])', t)
    if m: return m.group(1).split('.')[-1]
    return 'x'

def align_ext(jlines, tagged, lines_order):
    nz = [t.rstrip().replace('\t', '    ') for t in jlines if t.strip()]
    out = [{'t': t, 'l': 0} for t in nz]
    jk = [(i, key(t)) for i, t in enumerate(nz)]
    jk = [(i, k) for i, k in jk if k]
    ak = [(x['l'], key(x['t'])) for x in tagged]
    ak = [(l, k) for l, k in ak if k]
    if not jk or not ak: return out, False
    sm = difflib.SequenceMatcher(None, [k for _, k in jk], [k for _, k in ak], autojunk=False)
    line_of = {}
    matched = 0
    for blk in sm.get_matching_blocks():
        for d in range(blk.size):
            line_of[jk[blk.a + d][0]] = ak[blk.b + d][0]; matched += 1
    cur = lines_order[0] if lines_order else 0
    nxt = [None] * (len(nz) + 1)
    for i in range(len(nz) - 1, -1, -1):
        nxt[i] = line_of.get(i, nxt[i + 1])
    for i in range(len(nz)):
        if i in line_of: cur = line_of[i]
        elif nxt[i] is not None and key(nz[i]) is None and False: cur = nxt[i]
        out[i]['l'] = cur
    return out, matched >= 0.85 * len(jk)

RAWCALLS = {}
index = {'sections': {}, 'funcs': {}}
stats = {'ext_exact': 0, 'ext_total': 0}
for path in sorted(glob.glob(os.path.join(SRC, '*.s'))):
    base = os.path.splitext(os.path.basename(path))[0]
    funcs, exports, sections = parse_s(path)
    tagged = A.main(path, os.devnull)
    A.TAGGED.clear()
    jf = ext_funcs(os.path.join(EXT, base + '.c')) if EXT else {}
    sec_by_func, last = {}, sections[0][0] if sections else base
    for f in funcs:
        off = exports.get(f['raw'])
        if off is not None and sections:
            last = [n for n, o in sections if o <= off][-1]
        sec_by_func[f['raw']] = last
    for f in funcs:
        sec = sec_by_func[f['raw']]
        blocks = asm_blocks(f['body'])
        order = []
        for b in blocks:
            if b['l'] and (not order or order[-1] != b['l']): order.append(b['l'])
        c = tagged.get(f['name'], [])
        jl = jf.get(f['name'], [])
        j, exact = align_ext(jl, c, order)
        if jl: stats['ext_total'] += 1; stats['ext_exact'] += exact
        entry = {'name': f['name'], 'file': base, 'section': sec, 'blocks': blocks, 'c': c, 'ext': j,
                 'extExact': exact, 'callees': callees(f['body']), 'lines': sorted({b['l'] for b in blocks if b['l']})}
        fn = os.path.join(OUT, 'sec', safe(sec) + '.json')
        d = json.load(open(fn)) if os.path.exists(fn) else {'section': sec, 'funcs': []}
        d['funcs'].append(entry)
        json.dump(d, open(fn, 'w'), separators=(',', ':'))
        index['sections'].setdefault(sec, {'file': safe(sec) + '.json', 'funcs': []})['funcs'].append(
            {'name': f['name'], 'file': base, 'key': base + '::' + f['name'], 'lines': entry['lines']})
        RAWCALLS[base + '::' + f['name']] = (base, entry['callees'])
        index['funcs'].setdefault(f['name'], []).append({'section': sec, 'file': base})
defs = {}
for k in RAWCALLS: defs.setdefault(k.split('::', 1)[1], []).append(k)
cg = {}
for k, (base, cs) in RAWCALLS.items():
    res = []
    for c in cs:
        cand = defs.get(c, [])
        local = [x for x in cand if x.startswith(base + '::')]
        res += local or [x for x in cand if not x.startswith('room')]
    cg[k] = sorted(set(res))
index['callgraph'] = cg
json.dump(index, open(os.path.join(OUT, 'index.json'), 'w'), separators=(',', ':'))
# ---- extra data files (globals, non-breakable lines, full-text index)
def sizeof(t, n):
    return {'char': 1, 'short': 2, 'int': 4, 'float': 4, 'long': 4}.get(t, 4) * n
glob_file = os.path.join(SRC, 'gamescript0.s')
if os.path.exists(glob_file):
    L = open(glob_file, encoding='utf-8', errors='replace').read().split('\n')
    end = next((i for i, l in enumerate(L) if i > 0 and l.startswith('.')), len(L))
    off, gl = 0, []
    for l in L[1:end]:
        m = re.match(r'^(export\s+)?(\w+)(?:\[(\d+)\])?\s+(\w+)\s*=', l)
        if not m: continue
        if m.group(1): gl.append({'name': m.group(4), 'off': off})
        off += sizeof(m.group(2), int(m.group(3) or 1))
    json.dump(gl, open(os.path.join(OUT, 'globals.json'), 'w'))
    print('globals:', len(gl))
nb = []
for path in sorted(glob.glob(os.path.join(SRC, '*.s'))):
    L = open(path, encoding='utf-8', errors='replace').read().split('\n')
    if '.text' not in L: continue
    secs = re.findall(r'^"(.*)" = (\d+)', '\n'.join(L[L.index('.sections') + 1:]), re.M) if '.sections' in L else []
    for i in range(L.index('.text'), len(L)):
        m = re.match(r'^([A-Za-z_][\w$:^]*): ; (\d+) args', L[i])
        if m:
            for j in range(i + 1, min(i + 8, len(L))):
                mm = re.match(r'^; line (\d+)', L[j])
                if mm and secs: nb.append({'section': secs[0][0], 'line': int(mm.group(1)), 'func': re.sub(r'\$\d+$', '', m.group(1))}); break
            break
json.dump(nb, open(os.path.join(OUT, 'nobreak.json'), 'w'))
import make_search
print('search lines:', make_search.main(OUT))
print('sections', len(index['sections']), 'funcs', sum(len(v['funcs']) for v in index['sections'].values()), stats)
