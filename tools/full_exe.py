#!/usr/bin/env python3
"""Build a Fallout 4 executable that runs the whole f4_decomp source, from your own copy of the game.

usage: python3 tools/full_exe.py --image <your Fallout4.exe> [--source decomp] [--out .local/Fallout4_full.exe] [--jobs N]

Every file of the source is compiled, all of it is linked into one image with Microsoft's linker, and every function in that image is compared with the
game: its code, and where each of its references leads. Then your executable is copied, the linked code is added after its last section, and at the old
address of each function the game's code is replaced by a jump to the version built from source. Data, resources and start-up stay the game's, at their
own addresses, so the source's code works on the game's own data.

What a name in the source refers to is read from the game at the same place in the same function, never guessed from the name. Where the address of a
function is taken without calling it, the old address is used (the jump is there), so comparisons of function addresses still work.

A function keeps the game's own code when it is too short for a jump, when its exception data is not like the game's, or when it does not compare equal;
the counts are printed and the list is in .local/full/full.json. Unedited source only: for your own changes use custom_exe.py.

Object files are kept in .local/obj, so a second run compiles only what changed. The first run compiles everything, which takes a while. The image must
be Fallout 4 for PC, version 1.10.163, with plain code; it is checked first and never changed. The result, and everything in .local/, holds the game's
code: never share it. Exit code 0 when it was written, 1 when something is wrong, 3 when the image is not the expected one."""
import argparse, bisect, collections, hashlib, json, os, pickle, re, shutil, struct, sys, time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); import custom_exe as CE
from custom_exe import Fail, ROOT, RELATIVE
FUNCLET = re.compile(r'\?(?:dtor|catch|filt|fin)\$'); CONSTANT = ('__real@', '__xmm@'); PLACE = re.compile(r'\??(?:FUN|DAT)_(1[0-9a-f]{8})(?=@|$)'); GROUP = 100
S = None   # what every worker process needs: see State


class State: pass


def start(path):
    global S; S = pickle.loads(Path(path).read_bytes()); sys.path.insert(0, S.tools); global B; import build_and_match as B; S.image = B.Image(S.exe)


def pool(path, jobs): return ProcessPoolExecutor(jobs, initializer=start, initargs=(str(path),))


def norm(n): return B.ANON.sub('?A0x@', n)


# --- object files

def symbols(b):
    """{index: (name, value, section, storage, aux count)}, table offset, count, offset of the string table"""
    pt, cnt = struct.unpack_from('<II', b, 8); st = pt + 18 * cnt; i = 0; Y = {}
    while i < cnt:
        o = pt + 18 * i; v, sec, _, cl, aux = struct.unpack_from('<IhHBB', b, o + 8)
        if b[o:o + 4] == b'\0\0\0\0': q = st + struct.unpack_from('<I', b, o + 4)[0]; nm = b[q:b.index(b'\0', q)].decode('latin-1')
        else: nm = b[o:o + 8].rstrip(b'\0').decode('latin-1')
        Y[i] = (nm, v, sec, cl, aux); i += 1 + aux
    return Y, pt, cnt, st


def owned(Y, syms):
    """{symbol index: address} of the functions this file is the source of"""
    want = {n: int(a, 16) for a, n in syms.items()}; plain = B.steady(); r = {}
    for i, (nm, v, sec, cl, aux) in Y.items():
        k = plain(nm)
        if sec > 0 and cl in (2, 3) and k in want: r[i] = want[k]
    return r


def is_call(data, off): return data[off - 1] in (0xe8, 0xe9) or off > 1 and data[off - 1] & 0xf0 == 0x80 and data[off - 2] == 0x0f


# --- what each symbol of a file is in the game

def bind(j):
    """Follow a file's functions, and from them its exception data and tables, next to the game's: what the game has at the place of each reference."""
    path, unit = j; syms = {f['address']: f['symbol'] for f in unit['functions']}; b = Path(path).read_bytes(); obj = B.Obj(b); Y, *_ = symbols(b); mine = owned(Y, syms); IM = S.image; low, high = IM.base, S.end
    got = collections.defaultdict(set); where = collections.defaultdict(list); r = State(); r.taken = []; r.far = []; r.tls = []; r.bad = {int(a, 16) for a, w in B.tables(unit, obj, S.image).items() if w != 'handler flag'}; r.mine = mine; todo = []; met = set(); entry = {}
    for n in range(1, len(obj.sections)):
        if not obj.names[n].startswith('.pdata'): continue
        data, rels = obj.sections[n]; at = {off: sym for off, sym, _ in rels}
        for o in range(0, len(data) - 11, 12):
            if o in at and o + 8 in at: s, x = obj.symbols[at[o]], obj.symbols[at[o + 8]]; g, _, u = struct.unpack_from('<iii', data, o); entry[s[2], s[1] + g] = (x[2], x[1] + u)
    for i, a in mine.items(): _, v, sec, *_ = Y[i]; todo.append((sec, v, v + S.size[a], a, a))
    while todo:
        n, lo, hi, at, fn = todo.pop()
        if (n, lo) in met: continue
        met.add((n, lo)); data, rels = obj.sections[n]; hi = min(hi, len(data)); game = IM.read(at, hi - lo); code = obj.names[n].startswith('.text')
        here = [x for x in rels if lo <= x[0] < hi and x[0] + (8 if x[2] == 1 else 4) <= hi]; skip = {k for off, _, t in here for k in range(off - lo, off - lo + (8 if t == 1 else 4))}
        if len(game) != hi - lo or any(x != y for k, (x, y) in enumerate(zip(data[lo:hi], game)) if k not in skip):
            if obj.names[n].startswith(('.xdata', '.text$x')): r.bad.add(fn)
            continue
        if code and ((n, lo) in entry) != (at in IM.unwind): r.bad.add(fn)
        if code and (n, lo) in entry and at in IM.unwind: s, v = entry[n, lo]; todo.append((s, v, 1 << 30, IM.unwind[at][1], fn))
        for off, sym, t in here:
            name, value, section, _ = obj.symbols[sym]; o = off - lo; f = '<q' if t == 1 else '<i'; a, g = struct.unpack_from(f, data, off)[0], struct.unpack_from(f, game, o)[0]
            if t == 11: r.tls.append((n, off, g)); continue
            to = g - a if t == 1 else low + (g & 0xffffffff) - a if t == 3 else at + o + t + g - a if t in RELATIVE else None
            if to is None: continue
            if not low <= to < high:
                if a and low <= to + a < high: r.far.append((n, off, to + a))   # a placeholder with a distance: the place it reaches
                continue
            if code and t in RELATIVE and to in S.size and not is_call(data, off): r.taken.append((n, off, to))
            got[sym].add(to); where[sym].append((n, off, to))
            if section > 0 and (not code or name.startswith('??_7')): todo.append((section, value, 1 << 30, to, fn))
    r.got = {i: min(a) for i, a in got.items() if len(a) == 1}; r.names = {}
    r.places = [s for i, a in got.items() if len(a) > 1 and (Y[i][0].startswith('$SG') or not Y[i][0].startswith(('$', '.') + CONSTANT)) for s in where[i]]
    for i, a in r.got.items():
        if Y[i][3] != 3 and not Y[i][0].startswith(('$', '.') + CONSTANT): r.names[norm(Y[i][0])] = a
    return r


# --- the same file with every name replaced by its address

def rewrite(j):
    src, dst, m = j; b = bytearray(Path(src).read_bytes()); Y, pt, cnt, st = symbols(b); n = struct.unpack_from('<H', b, 2)[0]; b = b[:st + struct.unpack_from('<I', b, st)[0]]; used = set(); lost = set(); have = set(); H = [20 + 40 * k for k in range(n)]
    fl = [struct.unpack_from('<I', b, h + 36)[0] for h in H]; ours = S.size
    def text(h): s = bytes(b[h:h + 8]).rstrip(b'\0'); return s if s[:1] != b'/' else b[st + int(s[1:]):b.index(b'\0', st + int(s[1:]))]
    kinds = [text(h).decode() for h in H]; first = {}; key = {}; fix = {(s, o): g for s, o, g in m.tls}
    call = lambda a: '__ImageBase' if a == S.base else 'f@%x' % a if a in ours else 'g@%x' % a
    for i, (nm, v, sec, cl, aux) in Y.items():
        if cl == 3 and aux and sec > 0 and v == 0 and sec not in first: first[sec] = i; o = pt + 18 * i + 32; b[o] = 2 if fl[sec - 1] & 0x1000 and b[o] == 1 else b[o]
    heads = set(first.values())
    for i, (nm, v, sec, cl, aux) in Y.items():
        if sec > 0 and i not in heads and sec not in key and fl[sec - 1] & 0x1000 and cl in (2, 3): key[sec] = i
    for k, h in enumerate(H):   # thread-local places: the game's own offset
        raw, rel, _, nr = struct.unpack_from('<IIIH', b, h + 20)
        for r in range(nr):
            va, sy, t = struct.unpack_from('<IIH', b, rel + 10 * r)
            if t == 11: struct.pack_into('<H', b, rel + 10 * r + 8, 0); struct.pack_into('<i', b, raw + va, fix.get((k + 1, va), 0))
    def rename(i, new, sec, cl):
        o = pt + 18 * i; struct.pack_into('<II', b, o, 0, len(b) - st); b.extend(new.encode('latin-1') + b'\0'); b[o + 16] = cl
        if sec is not None: struct.pack_into('<Ih', b, o + 8, 0, sec)
    for i, (nm, v, sec, cl, aux) in Y.items():
        if sec < 0 or cl not in (2, 3, 105) or i in heads: continue
        if i in m.mine: rename(i, call(m.mine[i]), None, 2); continue
        a = m.got.get(i); q = PLACE.match(nm)
        if a is None and cl != 3: a = S.known.get(norm(nm)) or (int(q.group(1), 16) if q else None)
        k = key.get(sec) if sec > 0 and not fl[sec - 1] & 0x20 and kinds[sec - 1].startswith(('.rdata', '.data', '.bss')) else None
        if a is None and k is not None and k != i: z = m.got.get(k) or S.known.get(norm(Y[k][0])); a = z + v - Y[k][1] if z else None   # a second name inside a table
        new = call(a) if a is not None and S.base <= a < S.end else None
        if sec == 0:
            if nm == '__ImageBase': continue
            if new is None: lost.add(nm)
            else: rename(i, new, 0, cl); used.add(new)
            continue
        kind = kinds[sec - 1]
        if kind.startswith('.tls'): b[pt + 18 * i + 16] = 3; continue
        if kind.startswith(('.text$x', '.xdata', '.pdata', '.debug', '.drectve', '.CRT')) and not (kind == '.xdata$x' and cl == 2) or nm.startswith(('$', '.')) and not nm.startswith('$SG') or FUNCLET.match(nm): continue
        if fl[sec - 1] & 0x20:   # code
            if new is None: have.update([nm] if cl == 2 else []); continue
            rename(i, new, None, 2); used.add(new)
            if key.get(sec) == i: b[pt + 18 * first[sec] + 32] = 0x7f   # a copy of another file's function: left out
            continue
        if nm.startswith(CONSTANT): continue
        if new is None:
            if not fl[sec - 1] & 0x1000: b[pt + 18 * i + 16] = 3
            elif cl == 2: have.add(nm)
            continue
        rename(i, new, None if key.get(sec) == i else 0, 2); used.add(new)
    extra = bytearray(); num = {}; done = {(s, o) for s, o, _ in m.far + m.taken}; far = set(m.far)
    for s, off, a, old in [(*x, False) for x in m.places if x[:2] not in done] + [(*x, True) for x in m.far + m.taken]:   # places that need a name of their own
        name = 'g@%x' % a if old else call(a)
        if name not in num: num[name] = cnt + len(num); o = len(b) - st; b += name.encode() + b'\0'; extra += struct.pack('<IIIhHBB', 0, o, 0, 0, 0, 2, 0); used.add(name)
        raw, rel, _, nr = struct.unpack_from('<IIIH', b, H[s - 1] + 20)
        if (s, off, a) in far: struct.pack_into('<i', b, raw + off, 0)
        for r in range(nr):
            if struct.unpack_from('<I', b, rel + 10 * r)[0] == off: struct.pack_into('<I', b, rel + 10 * r + 4, num[name])
    struct.pack_into('<I', b, st, len(b) - st); struct.pack_into('<I', b, 12, cnt + len(num)); b[st:st] = extra; Path(dst).write_bytes(b); return used, lost, have


# --- many files into one: the linker's time grows with the square of the number of files

def load(p):
    b = Path(p).read_bytes(); n, _, pt, cnt, opt = struct.unpack_from('<HIIIH', b, 2); st = pt + 18 * cnt; i = 0; X = []; Y = {}
    def text(o): q = st + o; return b[q:b.index(b'\0', q)]
    for k in range(n):
        h = 20 + opt + 40 * k; nm = b[h:h + 8].rstrip(b'\0'); nm = text(int(nm[1:])) if nm[:1] == b'/' else nm; _, _, size, raw, rel, _, nrel, _, ch = struct.unpack_from('<IIIIIIHHI', b, h + 8)
        if ch & 0x01000000: raise Fail('%s: more than 65,535 references in one section' % p)
        X.append(dict(name=nm, size=size, data=b[raw:raw + size] if raw else None, rel=[struct.unpack_from('<IIH', b, rel + 10 * j) for j in range(nrel)], ch=ch, sel=0, assoc=0, key=None, drop=nm.startswith((b'.debug', b'.CRT', b'.tls', b'.drectve')) or bool(ch & 0x800)))
    while i < cnt:
        o = pt + 18 * i; v, sec, ty, cl, aux = struct.unpack_from('<IhHBB', b, o + 8); nm = text(struct.unpack_from('<I', b, o + 4)[0]) if b[o:o + 4] == b'\0\0\0\0' else b[o:o + 8].rstrip(b'\0'); a = b[o + 18:o + 36] if aux else None; head = False
        if sec > 0:
            s = X[sec - 1]
            if cl == 3 and aux and v == 0 and nm == s['name'] and 'aux' not in s: s['aux'] = a; head = True; s['assoc'], s['sel'] = struct.unpack_from('<HB', a, 12) if s['ch'] & 0x1000 else (0, 0)
            elif s['ch'] & 0x1000 and s['key'] is None and s['sel'] not in (0, 5): s['key'] = nm if cl == 2 else (nm, str(p))
        Y[i] = [nm, v, sec, ty, cl, a, head]; i += 1 + aux
    return X, Y


def combine(j):
    files, out = j; O = [load(p) for p in files]; best = {}; sec = []; num = {}
    for f, (X, Y) in enumerate(O):   # which copy of a function or table several files carry stays
        for k, s in enumerate(X):
            if s['drop'] or s['key'] is None: continue
            if s['sel'] == 0x7f or isinstance(s['key'], bytes) and s['key'][:2] == b'g@': s['drop'] = True; continue
            if s['key'] not in best or s['sel'] == 6 and s['size'] > O[best[s['key']][0]][0][best[s['key']][1]]['size']: best[s['key']] = (f, k)
    for f, (X, Y) in enumerate(O):
        gone = {k for k, s in enumerate(X) if s['drop'] or s['key'] is not None and best[s['key']] != (f, k)}
        while True:
            more = {k for k, s in enumerate(X) if s['sel'] == 5 and k not in gone and s['assoc'] - 1 in gone}
            if not more: break
            gone |= more
        for k in range(len(X)):
            if k not in gone: sec.append((f, k)); num[f, k] = len(sec)
    if len(sec) > 0xff00: raise Fail('too many sections in one group')
    names = {}; sym = []; new = {}; strs = bytearray()
    def put(nm, v, s, ty, cl, a=None):
        if len(nm) > 8: r = struct.pack('<II', 0, 4 + len(strs)); strs.extend(nm + b'\0')
        else: r = nm.ljust(8, b'\0')
        sym.append(r + struct.pack('<IHHBB', v, s & 0xffff, ty, cl, 1 if a else 0)); at = len(sym) - 1
        if a: sym.append(a)
        return at
    for f, k in sec:
        s = O[f][0][k]; a = bytearray(s.get('aux') or bytes(18)); struct.pack_into('<IH', a, 0, s['size'], len(s['rel'])); struct.pack_into('<H', a, 12, num[f, s['assoc'] - 1] if s['sel'] == 5 else 0); s['own'] = put(s['name'], 0, num[f, k], 0, 3, bytes(a))
        if isinstance(s['key'], bytes): y = next(y for y in O[f][1].values() if y[4] == 2 and y[2] == k + 1 and y[0] == s['key']); names[s['key']] = put(y[0], y[1], num[f, k], y[3], 2)
    for f, (X, Y) in enumerate(O):
        for i, (nm, v, s, ty, cl, a, head) in Y.items():
            if s <= 0 or (f, s - 1) not in num: continue
            if head: new[f, i] = X[s - 1]['own']
            elif cl == 2:
                if nm not in names: names[nm] = put(nm, v, num[f, s - 1], ty, 2)
                elif not X[s - 1]['ch'] & 0x1000: raise Fail('%s is defined twice' % nm.decode('latin-1'))
                new[f, i] = names[nm]
            elif cl in (3, 6): new[f, i] = put(nm, v, num[f, s - 1], ty, cl)
    big = collections.Counter(); weak = []
    for X, Y in O:
        for nm, v, s, ty, cl, a, _ in Y.values():
            if s == 0 and cl == 2 and v: big[nm] = max(big[nm], v)
    for f, (X, Y) in enumerate(O):
        for i, (nm, v, s, ty, cl, a, head) in Y.items():
            if (f, i) in new or cl == 103: continue
            if s >= 0 and cl == 2:
                if nm not in names: names[nm] = put(nm, big.get(nm, 0), 0, ty, 2)
                new[f, i] = names[nm]
            elif cl == 105: weak.append((f, i))
            elif s == -1 and nm[:1] != b'@': new[f, i] = put(nm, v, s, ty, cl)
    for f, i in weak:
        nm, v, s, ty, cl, a, _ = O[f][1][i]
        if nm not in names: c = bytearray(a); struct.pack_into('<I', c, 0, new[f, struct.unpack_from('<I', a)[0]]); names[nm] = put(nm, 0, 0, ty, 105, bytes(c))
        new[f, i] = names[nm]
    pos = 20 + 40 * len(sec); head = bytearray(); body = bytearray()
    def name8(nm):
        if len(nm) <= 8: return nm.ljust(8, b'\0')
        o = 4 + len(strs); strs.extend(nm + b'\0'); return (b'/%d' % o).ljust(8, b'\0')
    for f, k in sec:
        s = O[f][0][k]; Y = O[f][1]; raw = rel = 0
        if s['data'] is not None and s['size']: raw = pos + len(body); body += s['data']
        if s['rel']:
            rel = pos + len(body)
            for va, i, t in s['rel']:
                j = new.get((f, i)) if t else 0
                if j is None:   # a label inside a copy that was left out: the same place in the one that stayed
                    nm, v, q, ty, *_ = Y[i]; kk = O[f][0][q - 1]['key'] if q > 0 else None
                    if kk not in best: raise Fail('%s: a reference to %s, which was left out' % (files[f], nm.decode('latin-1')))
                    j = new[f, i] = put(b'$moved', v, num[best[kk]], ty, 3)
                body += struct.pack('<IIH', va, j, t)
        head += name8(s['name']) + struct.pack('<IIIIIIHHI', 0, 0, s['size'], raw, rel, 0, len(s['rel']), 0, s['ch'])
    Path(out).write_bytes(struct.pack('<HHIIIHH', 0x8664, len(sec), 0, pos + len(body), len(sym), 0, 0) + head + body + b''.join(sym) + struct.pack('<I', 4 + len(strs)) + strs)


# --- the linked image

class View:
    """An executable as Windows maps it."""
    def __init__(s, p):
        b = s.b = Path(p).read_bytes(); q = struct.unpack_from('<I', b, 60)[0]; n, o = struct.unpack_from('<H', b, q + 6)[0], struct.unpack_from('<H', b, q + 20)[0]
        s.dir = [struct.unpack_from('<II', b, q + 136 + 8 * i) for i in range(16)]; s.base = struct.unpack_from('<Q', b, q + 48)[0]; s.sections = [struct.unpack_from('<IIII', b, q + 24 + o + 40 * i + 8) for i in range(n)]
    def at(s, a, n):
        r = a - s.base
        for vs, va, sz, at in s.sections:
            if va <= r < va + max(vs, sz): return (s.b[at + r - va:at + min(r - va + n, sz)] + bytes(n))[:n]
        return b''
    def entries(s): r, z = s.dir[3]; return sorted(x for x in struct.iter_unpack('<III', s.at(s.base + r, z // 12 * 12)) if x[0])


def check(j):
    """[(address, None or why it is not the game's)]: code, and where every reference leads"""
    path, syms = j; b = Path(path).read_bytes(); Y, *_ = symbols(b); mine = owned(Y, syms); G, V, new = S.game, S.linked, S.new; out = []; opt = struct.unpack_from('<H', b, 16)[0]
    for i, a in mine.items():
        nm, v, s, *_ = Y[i]; size = S.size[a]; raw, rel, _, nr = struct.unpack_from('<IIIH', b, 20 + opt + 40 * (s - 1) + 20); n = new.get(a); bad = None; hole = set()
        if n is None: out.append((a, 'not in the image')); continue
        g, m = G.at(a, size), V.at(n, size)
        for r in range(nr):
            o, y, t = struct.unpack_from('<IIH', b, rel + 10 * r); o -= v
            if not 0 <= o < size: continue
            hole.update(range(o, o + (8 if t == 1 else 4)))
            if t == 11: bad = bad or (None if g[o:o + 4] == m[o:o + 4] else 'a thread-local place'); continue
            f = '<q' if t == 1 else '<i'; x, z = struct.unpack_from(f, g, o)[0], struct.unpack_from(f, m, o)[0]
            if t in RELATIVE: x += a + o + t; z += n + o + t
            elif t == 3: x += S.base; z += S.base
            if a <= x < a + size: ok = z - n == x - a
            elif t in RELATIVE and x in new and not is_call(g, o): ok = z == x
            else: ok = z == new.get(x, x)
            c = Y[y][0]; c = len(c[c.index('@') + 1:]) // 2 - struct.unpack_from('<i', b, raw + v + o)[0] if c.startswith(CONSTANT) else 0   # a constant is named after its value; some code reads only its end
            if not ok and not (z >= S.end and 0 < c <= 16 and G.at(x, c) == V.at(z, c)): bad = bad or 'a reference leads elsewhere'
        if any(g[k] != m[k] for k in range(size) if k not in hole): bad = 'other code'
        out.append((a, bad))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); ap.add_argument('--image', required=True); ap.add_argument('--source', default=str(ROOT / 'decomp')); ap.add_argument('--out', default=str(ROOT / '.local/Fallout4_full.exe')); ap.add_argument('--jobs', type=int, default=os.cpu_count() or 4)
    a = ap.parse_args(); src = Path(a.source).resolve(); t0 = time.time(); say = lambda *x: print('%4d s ' % (time.time() - t0), *x, flush=True); global B, S
    if not (src / 'tools/build_and_match.py').is_file(): raise Fail('%s is not an f4_decomp checkout (git submodule update --init)' % src)
    if Path(a.out).resolve() == Path(a.image).resolve(): raise Fail('--out is your own executable')
    sys.path.insert(0, str(src / 'tools')); import build_and_match as B, msvc; CE.B = B; CE.msvc = msvc; image = B.Image(a.image); spec = json.loads((src / 'build/image_check.json').read_text())
    if sum(hashlib.sha256(image.read(int(p['address'], 16), p['size'])).hexdigest() == p['sha256'] for p in spec['probes']) < spec['need']: print('full_exe: this is not Fallout 4 1.10.163 with plain code; see README.md'); return 3
    U = [u for p in sorted((src / 'build/units').glob('*.json')) for u in json.loads(p.read_text())['units'] if u['functions']]; L = ROOT / '.local'; W = L / 'full'; OBJ = L / 'obj'; shutil.rmtree(W, ignore_errors=True); (W / 'obj').mkdir(parents=True); OBJ.mkdir(exist_ok=True)

    # 1. compile
    ready = {c: msvc.prepare(c) for c in sorted({u['compiler'] for u in U})}; h = hashlib.sha256()
    for d in ('include', 'third_party'):
        for p in sorted((src / d).rglob('*')):
            if p.is_file(): h.update(p.relative_to(src).as_posix().encode() + p.read_bytes())
    shared = h.digest(); fresh = []
    def one(u):
        o = OBJ / (u['source'].replace('/', '__') + '.obj'); s = o.with_suffix('.sha'); k = hashlib.sha256(shared + json.dumps([u['compiler'], u['flags'], u.get('include')]).encode() + (src / u['source']).read_bytes()).hexdigest()
        if o.exists() and s.exists() and s.read_text() == k: return str(o)
        raw, log = CE.compile_raw(u, src, ready[u['compiler']])
        if raw is None: raise Fail('%s does not compile:\n%s' % (u['source'], log[-600:]))
        t = o.with_suffix('.part'); t.write_bytes(raw); os.replace(t, o); s.write_text(k); fresh.append(1)
        if len(fresh) % 2000 == 0: say(len(fresh), 'files compiled')
        return str(o)
    with ThreadPoolExecutor(a.jobs) as e: objs = list(e.map(one, U))
    syms = [{f['address']: f['symbol'] for f in u['functions']} for u in U]; say(len(U), 'files,', len(fresh), 'compiled now')

    # 2. bind every reference by address
    S = State(); S.exe = str(Path(a.image).resolve()); S.tools = str(src / 'tools'); S.base = image.base; S.end = image.base + struct.unpack_from('<I', image.data, struct.unpack_from('<I', image.data, 60)[0] + 80)[0]; S.size = {int(f['address'], 16): f['size'] for u in U for f in u['functions']}; S.known = {}
    st = W / 'state'; save = lambda: st.write_bytes(pickle.dumps(S)); save(); n = min(a.jobs, 14)
    with pool(st, n) as e: M = list(e.map(bind, zip(objs, U), chunksize=50))
    known = collections.defaultdict(set)
    for u in U:
        for f in u['functions']: known[f['symbol']].add(int(f['address'], 16))
        for k, v in u['symbols'].items(): known[k] |= {int(x, 16) for x in ([v] if isinstance(v, str) else v)}
    for m in M:
        for k, v in m.names.items(): known[k].add(v)
    S.known = {k: min(v) for k, v in known.items() if len(v) == 1}; save(); parts = [str(W / 'obj' / ('%05d.obj' % i)) for i in range(len(U))]
    with pool(st, n) as e: R = list(e.map(rewrite, zip(objs, parts, M), chunksize=50))
    used = set().union(*(r[0] for r in R)); lost = sorted(set().union(*(r[1] for r in R)) - set().union(*(r[2] for r in R))); game = sorted(int(x[2:], 16) for x in used if x[:2] == 'g@'); say('references bound;', len(game), 'addresses of the game used')

    # 3. link: the game as it is mapped is the first section, so its addresses are the real ones
    mem = bytearray(S.end - S.base - 0x1000); strs = bytearray(); rows = bytearray(); G = View(a.image)
    for vs, va, sz, at in G.sections: mem[va - 0x1000:va - 0x1000 + sz] = G.b[at:at + sz]
    for nm, v, s in [('g@%x' % x, x - S.base - 0x1000, 1) for x in game] + [(x, 0, 2) for x in lost]: rows += struct.pack('<IIIhHBB', 0, 4 + len(strs), v, s, 0, 2, 0); strs += nm.encode('latin-1') + b'\0'
    row = lambda name, size, raw, ch: name + struct.pack('<IIIIIIHHI', 0, 0, size, raw, 0, 0, 0, 0, ch)
    (W / 'game.obj').write_bytes(struct.pack('<HHIIIHH', 0x8664, 2, 0, 100 + len(mem) + 16, len(rows) // 18, 0, 0) + row(b'.game\0\0\0', len(mem), 100, 0xe0d00020) + row(b'.text\0\0\0', 16, 100 + len(mem), 0x60500020) + mem + b'\xcc' * 16 + rows + struct.pack('<I', 4 + len(strs)) + strs)
    groups = [(parts[i:i + GROUP], str(W / ('c%05d.obj' % i))) for i in range(0, len(parts), GROUP)]
    with pool(st, n) as e: list(e.map(combine, groups))
    cl, env = msvc.prepare('vs2012'); link = cl.parent / 'link.exe'; join = ';'; env = dict(env); extra = [msvc.native(cl.parents[3] / x) for x in ('Common7/IDE', 'VC/bin')]
    for k in ('WINEPATH', 'PATH') if os.name == 'nt' else ('WINEPATH',): env[k] = join.join(extra + ([env[k]] if env.get(k) else []))
    (W / 'all.rsp').write_text('\r\n'.join(['/NOLOGO', '/DLL', '/NOENTRY', '/NODEFAULTLIB', '/MACHINE:X64', '/OPT:NOREF', '/OPT:NOICF', '/INCREMENTAL:NO', '/IGNORE:4078', '/BASE:%#x' % S.base] + ['"%s"' % x for x in ['/MAP:' + msvc.native(W / 'all.map'), '/OUT:' + msvc.native(W / 'all.dll'), msvc.native(W / 'game.obj')] + [msvc.native(g[1]) for g in groups]]), encoding='utf-16')
    code, log = msvc.run(link, env, ['@' + msvc.native(W / 'all.rsp')], cwd=str(W), timeout=1800)
    if code or not (W / 'all.dll').exists(): raise Fail('the linker stopped:\n%s' % log[-1500:])

    # 4. compare every function with the game
    S.game, S.linked = G, View(W / 'all.dll'); S.new = {int(x, 16): int(y, 16) for x, y in re.findall(r'^ \d{4}:[0-9a-f]{8}\s+f@([0-9a-f]+)\s+([0-9a-f]{16})', (W / 'all.map').read_text(encoding='latin-1'), re.M)}; save()
    with pool(st, min(n, 8)) as e: bad = {x: w for r in e.map(check, zip(objs, syms), chunksize=100) for x, w in r if w}
    say(len(S.new), 'functions linked,', len(S.new) - len(bad), 'compare equal, references included')

    # 5. the executable
    exe = CE.Exe(image); V = S.linked
    if exe.start != S.end - S.base or V.sections[1][1] != exe.start: raise Fail('the linker did not put the code after the game')
    new = bytearray(V.dir[3][0] - exe.start)
    for vs, va, sz, at in V.sections[1:]:
        if va < V.dir[3][0]: k = min(vs, sz); new[va - exe.start:va - exe.start + k] = V.b[at:at + k]
    exe.new = new; ours, theirs = V.entries(), G.entries(); exe.entries = ours; r, z = V.dir[5]; d = V.at(S.base + r, z); o = 0
    while o < z: page, k = struct.unpack_from('<II', d, o); exe.pointers += [page + (x & 0xfff) for x in struct.unpack_from('<%dH' % ((k - 8) // 2), d, o + 8) if x >> 12 == 10]; o += k
    X, T = [x[0] for x in ours], [x[0] for x in theirs]; part = lambda l, k, s, n: [(x[0] - s, x[1] - x[0]) for x in l[bisect.bisect_left(k, s):bisect.bisect_left(k, s + n)]]; other = set().union(*(m.bad for m in M)); keep = {}; done = 0
    for x, y in sorted(S.new.items()):
        s = room = S.size[x]; f = exe.offset(x - S.base)
        while room < 5 and exe.raw[f + room] == 0xcc and x + room not in S.new: room += 1
        p, q = part(ours, X, y - S.base, s), part(theirs, T, x - S.base, s)
        if x in bad: keep[x] = bad[x]
        elif room < 5: keep[x] = 'no room for a jump'
        elif x in other or len(p) != len(q) or any(i[0] != j[0] or abs(i[1] - j[1]) > 1 for i, j in zip(p, q)): keep[x] = 'other exception data'
        else: exe.raw[f:f + max(5, s)] = b'\xe9' + struct.pack('<i', y - x - 5) + b'\xcc' * max(0, s - 5); done += 1
    for x, w in keep.items():   # our own code calls the version from source by its new address: send those calls back to the game's
        if w != 'no room for a jump' and S.size[x] >= 5: n = S.new[x] - S.base - exe.start; new[n:n + 5] = b'\xe9' + struct.pack('<i', x - S.new[x] - 5)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True); part_ = out.with_name(out.name + '.part'); part_.write_bytes(exe.finish()); os.replace(part_, out)
    (W / 'full.json').write_text(json.dumps(dict(from_source=done, kept={hex(x): w for x, w in keep.items()}), indent=1)); [p.unlink() for p in list(W.glob('*.obj')) + [st, W / 'all.dll']]; shutil.rmtree(W / 'obj')
    say(done, 'functions run from source,', len(keep), 'keep the game\'s code:', dict(collections.Counter(keep.values()))); print('written: %s. It holds the game\'s code: do not share it.' % out); return 0


if __name__ == '__main__':
    try: sys.exit(main())
    except Fail as e: sys.exit('full_exe: %s' % e)
