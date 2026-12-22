#!/usr/bin/env python3
"""Build data/search.txt (full-text index) from data/sec/*.json.  Usage: make_search.py <data dir>"""
import os, re, sys, json, glob

REGS = {'ax', 'bx', 'cx', 'dx', 'mar', 'sp', 'op'}
TOK = re.compile(r'"(?:[^"\\]|\\.)*"|[A-Za-z_@][\w:^$@]*')

def interesting(asm):
    s = asm.strip()
    if not s or s.startswith(('label', ';')): return False
    parts = s.split(None, 1)
    if len(parts) < 2: return False
    return any(t not in REGS for t in TOK.findall(parts[1]))

def main(data):
    out = open(os.path.join(data, 'search.txt'), 'w', encoding='utf-8')
    n = 0
    for fn in sorted(glob.glob(os.path.join(data, 'sec', '*.json'))):
        d = json.load(open(fn, encoding='utf-8'))
        sec = d['section']
        for f in d['funcs']:
            key = f['file'] + '::' + f['name']
            def w(line, kind, text):
                nonlocal n
                text = text.strip().replace('\t', ' ')
                if text:
                    out.write('%s\t%s\t%s\t%d\t%s\t%s\n' % (sec, key, f['name'], line, kind, text)); n += 1
            for c in f['c']: w(c['l'], 'c', c['t'])
            for c in f.get('ext', []): w(c['l'], 'e', c['t'])
            for b in f['blocks']:
                for a in b['a']:
                    if interesting(a): w(b['l'], 'a', a)
    out.close()
    return n

if __name__ == '__main__':
    print('indexed lines:', main(sys.argv[1]))
