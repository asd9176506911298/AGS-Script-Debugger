#!/usr/bin/env python3
"""Rough AGS disassembly (.s from agscriptxtract) -> pseudo-C converter.

Usage: ags2c.py input.s output.txt

Best effort: a symbolic stack machine with simple if/else structuring. Compared to a real
decompiler the output is rough (no enum names, temporaries such as t4, lvN = N-th 4-byte
local slot), but every emitted statement is tagged with the source line number taken from the
`; line N` markers. main() therefore also returns {function: [{"t": text, "l": line}]},
which the debugger uses to put assembly and C side by side."""
import re, sys

BIN = {'add': '+', 'sub': '-', 'mul': '*', 'div': '/', 'mod': '%',
       'fadd': '+', 'fsub': '-', 'fmul': '*', 'fdiv': '/',
       'cmpeq': '==', 'cmpne': '!=', 'gt': '>', 'lt': '<', 'gte': '>=', 'lte': '<=',
       'fgt': '>', 'flt': '<', 'fgte': '>=', 'flte': '<=',
       'land': '&&', 'lor': '||', 'streq': '==', 'strne': '!=',
       'and': '&', 'or': '|', 'xor': '^', 'shl': '<<', 'shr': '>>'}
IGNORE = {'ptrinit', 'ptrzero', 'ptrzerond', 'ptrassert', 'assert', 'assertlte',
          'dynamicbounds', 'newstr', 'memcpy', 'zeromem', 'thisaddr', 'farsubsp',
          'newuserobject', 'checkbounds', 'loadspoffs'}
TAGGED = {}
CALLRE = re.compile(r'@CALL(\d+)@')


def conv_func(name, lines, out):
    regs = {'ax': '0', 'bx': '0', 'cx': '0', 'mar': '0', 'op': '0', 'sp': 'sp'}
    st = []        # operand stack
    fst = []       # far-arg stack
    spd = 0
    nargs = 0
    opobj = None
    calls = {}     # id -> [text, kind]
    curline = [0]
    class SL(list):
        def __init__(self): super().__init__(); self.ln = []
        def append(self, x): super().append(x); self.ln.append(curline[0])
    stmts = SL()
    ifs = []       # stack of target labels
    refd = set()
    ncall = 0
    n = len(lines)
    # find referenced labels
    for l in lines:
        m = re.match(r'\s(jzi|jnzi|jmpi)\s+(\S+)', l)
        if m:
            refd.add(m.group(2))

    def emit(t):
        stmts.append('    ' * (len(ifs) + 1) + t)

    def val(r):
        return regs[r]

    def setreg(r, v):
        regs[r] = v

    def memexpr(m):
        mm = re.match(r'^(.*)\+(\d+)$', m)
        if mm and '(' not in mm.group(1):
            return f'{mm.group(1)}.f{mm.group(2)}'
        return m

    i = 0
    while i < n:
        raw = lines[i]
        i += 1
        s = raw.strip()
        if not s or s.startswith(';'):
            mm = re.match(r';\s*line (\d+)', s)
            if mm: curline[0] = int(mm.group(1))
            continue
        lm = re.match(r'^(label\w+):', s)
        if lm:
            lb = lm.group(1)
            while ifs and ifs[-1] == lb:
                ifs.pop()
                emit('}')
            if lb in refd and not any(True for _ in []):
                # label still referenced by an unstructured goto
                stmts.append(f'  {lb}:')
            continue
        parts = s.split(None, 1)
        op = parts[0]
        args = [a.strip() for a in parts[1].split(',')] if len(parts) > 1 else []
        # strings with commas: re-parse li
        if op == 'li':
            reg, v = parts[1].split(',', 1)
            reg = reg.strip(); v = v.strip().lstrip('@')
            if v.startswith('"'):
                v = parts[1].split(',', 1)[1].strip()
            setreg(reg, v)
        elif op == 'mr':
            setreg(args[0], val(args[1]) if args[1] != 'sp' else f'lv{spd//4}')
        elif op in ('memread4', 'memread2', 'memread1'):
            setreg(args[0], memexpr(val('mar')))
        elif op in ('memwrite4', 'memwrite2', 'memwrite1', 'ptrset'):
            emit(f'{memexpr(val("mar"))} = {val(args[0])};')
        elif op == 'ptrget':
            setreg(args[0], memexpr(val('mar')))
        elif op == 'ptrstack':
            setreg('mar', f'lv{(spd - int(args[0]))//4}')
        elif op in ('addi', 'subi', 'muli'):
            r, k = args[0], int(args[1])
            if r == 'sp':
                spd += k if op == 'addi' else -k
            elif r == 'mar' and op == 'addi':
                setreg('mar', f'{val("mar")}+{k}')
            else:
                o = {'addi': '+', 'subi': '-', 'muli': '*'}[op]
                setreg(r, f'({val(r)} {o} {k})')
        elif op in BIN:
            a, b = args
            setreg(a, f'({val(a)} {BIN[op]} {val(b)})')
        elif op == 'not':
            setreg(args[0], f'!{val(args[0])}')
        elif op == 'push':
            if args[0] != 'op':
                st.append(val(args[0]))
            spd += 4
        elif op == 'pop':
            spd -= 4
            if args[0] != 'op':
                setreg(args[0], st.pop() if st else '?')
        elif op == 'farpush':
            fst.append(val(args[0]))
        elif op == 'setfuncargs':
            nargs = int(args[0])
        elif op == 'callobj':
            opobj = val(args[0])
        elif op == 'farcall' or op == 'call':
            fn = val(args[0])
            a = []
            for _ in range(nargs):
                a.append(fst.pop() if fst else '?')
            fn = re.sub(r'\^\d+$', '', fn)
            ncall += 1
            cid = ncall
            kind = 'call'
            if '::' in fn:
                typ, meth = fn.split('::', 1)
                ob = opobj if opobj is not None else typ
                if meth.startswith('get_'):
                    txt = f'{ob}.{meth[4:]}'; kind = 'get'
                elif meth.startswith('set_'):
                    txt = f'{ob}.{meth[4:]} = {a[0] if a else "?"}'; kind = 'set'
                else:
                    txt = f'{ob}.{meth}({", ".join(a)})'
            else:
                txt = f'{fn}({", ".join(a)})'
            opobj = None
            nargs = 0
            calls[cid] = [txt, kind, len(stmts)]
            stmts.append(('CALL', cid))
            setreg('ax', f'@CALL{cid}@')
        elif op == 'jzi' or op == 'jnzi':
            tgt = args[0]
            if st:           # short-circuit inside an expression
                continue
            cond = val('ax')
            if op == 'jnzi':
                cond = f'!{cond}'
            fwd = True
            # forward jump if label appears later in this function
            fwd = any(re.match(rf'^{tgt}:', l.strip()) for l in lines[i:])
            if fwd:
                stmts.append(('IF', cond))
                ifs.append(tgt)
            else:
                emit(f'if ({cond}) goto {tgt};' if op == 'jnzi' else f'if (!({cond})) goto {tgt};')
        elif op == 'jmpi':
            tgt = args[0]
            # else detection: next real line is label == top of ifs
            j = i
            while j < n and (not lines[j].strip() or lines[j].strip().startswith(';')):
                j += 1
            nxt = re.match(r'^(label\w+):', lines[j].strip()) if j < n else None
            fwd = any(re.match(rf'^{tgt}:', l.strip()) for l in lines[i:])
            if ifs and nxt and nxt.group(1) == ifs[-1] and fwd:
                stmts.append('    ' * len(ifs) + '} else {')
                ifs[-1] = tgt
            else:
                emit(f'goto {tgt};')
        elif op == 'ret':
            emit('return;')
        elif op in IGNORE:
            pass
        else:
            emit(f'/* {s} */')
    while ifs:
        ifs.pop(); emit('}')

    # resolve CALL / IF markers
    class TL(list):
        def __init__(self): super().__init__(); self.ln = []; self.cur = 0
        def append(self, x): super().append(x); self.ln.append(self.cur)
    text = TL()
    # first pass: count marker usage in non-CALL statements
    def stext(x):
        return x if isinstance(x, str) else None
    use = {}
    for x in stmts:
        if isinstance(x, tuple) and x[0] == 'IF':
            for m in CALLRE.findall(x[1]):
                use[int(m)] = use.get(int(m), 0) + 1
        elif isinstance(x, str):
            for m in CALLRE.findall(x):
                use[int(m)] = use.get(int(m), 0) + 1
    for cid, c in calls.items():
        for m in CALLRE.findall(c[0]):
            use[int(m)] = use.get(int(m), 0) + 1

    memo = {}
    def expand(t):
        def rep(m):
            cid = int(m.group(1))
            u = use.get(cid, 0)
            if calls[cid][1] == 'set':
                return '?'
            if u <= 1:
                return '(' + expand(calls[cid][0]) + ')' if calls[cid][1] == 'call' else expand(calls[cid][0])
            return f't{cid}'
        return CALLRE.sub(rep, t)

    # indentation of CALL statements: use the indent at emit time -> recompute
    depth = 0
    for si, x in enumerate(stmts):
        text.cur = stmts.ln[si]
        if isinstance(x, tuple) and x[0] == 'CALL':
            cid = x[1]
            c = calls[cid]
            u = use.get(cid, 0)
            ind = '    ' * (depth + 1)
            if u == 0:
                if c[1] != 'get':
                    text.append(f'{ind}{expand(c[0])};')
            elif u > 1:
                text.append(f'{ind}t{cid} = {expand(c[0])};')
        elif isinstance(x, tuple) and x[0] == 'IF':
            ind = '    ' * (depth + 1)
            cond = expand(x[1])
            if cond.startswith('(') and cond.endswith(')'):
                cond = cond[1:-1]
            text.append(f'{ind}if ({cond}) {{')
            depth += 1
        else:
            t = x
            stripped = t.strip()
            if stripped.startswith('}'):
                depth -= 1
            ind = '    ' * (depth + 1)
            if stripped.startswith('}') and stripped != '}':
                text.append(f'{"    " * (depth + 1)}{expand(stripped)}')
                depth += 1
                continue
            text.append(f'{ind}{expand(stripped)}')
            if False:
                pass
    gt = set(re.findall(r'goto (\w+)', '\n'.join(text)))
    pairs = [(t, l) for t, l in zip(text, text.ln) if not (re.match(r'^\s*label\w+:$', t) and t.strip()[:-1] not in gt)]
    text = [t for t, l in pairs]
    TAGGED[name.split('(')[0]] = [{'t': t, 'l': l} for t, l in pairs]
    out.append(f'{name} {{')
    out.extend(text)
    out.append('}\n')


def main(src, dst):
    L = open(src, encoding='utf-8', errors='replace').read().split('\n')
    try:
        start = L.index('.text') + 1
    except ValueError:
        start = 0
    end = len(L)
    for k in range(start, len(L)):
        if L[k].startswith('.strings'):
            end = k
            break
    body = L[start:end]
    out = []
    cur = None
    buf = []
    for l in body:
        m = re.match(r'^([A-Za-z_][\w$:^]*): ; (\d+) args', l)
        if m:
            if cur:
                conv_func(cur, buf, out)
            cur = re.sub(r'\$\d+$', '', m.group(1)) + f'({m.group(2)} args)'
            buf = []
        elif cur:
            buf.append(l)
    if cur:
        conv_func(cur, buf, out)
    open(dst, 'w', encoding='utf-8').write('\n'.join(out))
    return dict(TAGGED)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
