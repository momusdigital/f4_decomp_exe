#!/usr/bin/env python3
"""Build a Fallout 4 executable with your changes to the source, from your own copy of the game.

usage: python3 tools/custom_exe.py --image <your Fallout4.exe> [--source decomp] [--out .local/Fallout4_custom.exe] [--jobs N]

Edit the source in decomp/ (or in the f4_decomp checkout --source names) and run this. Each file your edits can affect is compiled twice, as the
checked-out commit has it and as it is now, and the functions that came out different are the changed ones. Everything else in the executable stays
your game's own code and data, at its own address. A changed function goes into new space at the end, the old address gets a jump to it, and the
tables Windows needs (exceptions, relocations) are extended for it.

A name the new code uses is, in this order: another changed function; what the same file's matching code uses under that name; the function's or
variable's address in build/units/; the address in a placeholder name (FUN_<address>, DAT_<address>); or something new the file defines, which is
placed with it. Anything else is an error, never a guess.

What to know: where the game's compiler copied a function into its callers, those copies stay as they were unless the caller changes too. A
function shorter than 5 bytes can only be changed when there is padding after it for the jump. New code cannot call a Windows or library function
the game does not already use in that file under that name.

The image must be Fallout 4 for PC, version 1.10.163, from your own copy, with plain code; it is checked first and never changed. The result holds
the game's code: never share it. Exit code 0 when it was written, 1 when something is wrong (nothing is written), 3 when the image is not the
expected one."""
import argparse, collections, hashlib, io, json, os, re, struct, subprocess, sys, tarfile, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
RELATIVE = range(4, 10); CONSTANT = re.compile(r'__real@|__xmm@|__mask@|\?\?_C@|\$SG'); PLACEHOLDER = re.compile(r'(?:FUN|DAT)_(1[0-9a-f]{8})(?![0-9a-f])')
OWN_FILES = ('src/', 'include/', 'third_party/', 'build/units/')


class Fail(Exception): pass


class Layout:
    """What an object file says about its sections besides their content: flags and size."""
    def __init__(self, raw):
        n, opt = struct.unpack_from('<H', raw, 2)[0], struct.unpack_from('<H', raw, 16)[0]; rows = [struct.unpack_from('<IIIIHHI', raw, 20 + opt + 40 * s + 16) for s in range(n)]
        self.size = [0] + [r[0] for r in rows]; self.flags = [0] + [r[6] for r in rows]

    def align(self, n): a = self.flags[n] >> 20 & 15; return 1 << a - 1 if a else 16


def compile_raw(unit, root, compiler):
    """(object file's bytes or None, compiler output); the same command as f4_decomp's build_and_match.compile_unit."""
    with tempfile.TemporaryDirectory() as t:
        out = Path(t) / 'u.obj'; inc = ['/I' + msvc.native(root / x) for x in ['include'] + unit.get('include', [])]
        code, log = msvc.run(*compiler, ['/c', '/nologo', '/W3', '/Gy'] + unit['flags'] + inc + [msvc.native(root / unit['source']), '/Fo' + msvc.native(out)], cwd=t)
        return (None if code or not out.exists() else out.read_bytes()), log


def git(source, *a):
    r = subprocess.run(['git', '-C', str(source), *a], capture_output=True)
    if r.returncode: raise Fail('git %s: %s' % (a[0], r.stderr.decode('utf-8', 'replace').strip()[-300:]))
    return r.stdout


def learn(unit, obj, image):
    """What the game uses for each name of a file whose code matches: ({name: address}, {thread-local name: offset}). Follows the functions, and from
    them the exception data, the cleanup code and the tables of the object and of the game side by side; a piece that is not the game's teaches nothing."""
    names = {}; own = {}; tls = {}; todo = []; met = set(); entry = {}; bad = B.compare(unit, obj, image)
    for n in range(1, len(obj.sections)):
        if not obj.names[n].startswith('.pdata'): continue
        data, rels = obj.sections[n]; at = {off: sym for off, sym, _ in rels}
        for o in range(0, len(data) - 11, 12):
            if o in at and o + 8 in at: b, _, u = struct.unpack_from('<iii', data, o); s, x = obj.symbols[at[o]], obj.symbols[at[o + 8]]; entry[s[2], s[1] + b] = (x[2], x[1] + u)
    for f in unit['functions']:
        here = [x for x in obj.by_name.get(f['symbol'], []) if x[1] > 0]
        if len(here) == 1 and f['address'] not in bad: todo.append((here[0][1], here[0][0], here[0][0] + f['size'], int(f['address'], 16))); names[f['symbol']] = int(f['address'], 16)
    while todo:
        n, lo, hi, at = todo.pop()
        if (n, lo) in met: continue
        met.add((n, lo)); data, rels = obj.sections[n]; hi = min(hi, len(data)); game = image.read(at, hi - lo); code = obj.names[n].startswith('.text')
        here = [r for r in rels if lo <= r[0] < hi and r[0] + (8 if r[2] == 1 else 4) <= hi]; skip = {j for off, _, k in here for j in range(off - lo, off - lo + (8 if k == 1 else 4))}
        if len(game) != hi - lo or any(x != y for j, (x, y) in enumerate(zip(data[lo:hi], game)) if j not in skip): continue
        if code and (n, lo) in entry and at in image.unwind: s, v = entry[n, lo]; todo.append((s, v, 1 << 30, image.unwind[at][1]))
        for off, sym, kind in here:
            name, value, section, storage = obj.symbols[sym]; o = off - lo; fmt = 'q' if kind == 1 else 'i'; mine, theirs = struct.unpack_from('<' + fmt, data, off)[0], struct.unpack_from('<' + fmt, game, o)[0]
            if kind == 11: tls[name] = theirs - mine; continue
            if kind == 1: to = theirs - mine
            elif kind == 3: to = image.base + (theirs & 0xffffffff) - mine
            elif kind in RELATIVE: to = at + o + kind + theirs - mine
            else: continue
            if CONSTANT.match(name): continue
            if storage != 3: names.setdefault(name, to)
            elif not name.startswith(('$', '.')): own.setdefault(name, set()).add(to)   # the file's own static, or the function that ends one
            if section > 0 and (not code or name.startswith('??_7')): todo.append((section, value, 1 << 30, to))
    for name, to in own.items():
        if len(to) == 1: names.setdefault(name, min(to))
    return names, tls


class Exe:
    """The executable being built: the game's, with new space after its last section."""
    def __init__(self, image):
        d = self.raw = bytearray(image.data); self.base = image.base; pe = struct.unpack_from('<I', d, 60)[0]; self.opt = pe + 24; count = struct.unpack_from('<H', d, pe + 6)[0]
        first = self.opt + struct.unpack_from('<H', d, pe + 20)[0]; self.last = first + 40 * (count - 1); self.sections = [struct.unpack_from('<IIII', d, first + 40 * i + 8) for i in range(count)]
        self.start = struct.unpack_from('<I', d, self.opt + 56)[0]; self.new = bytearray(); self.entries = []; self.pointers = []

    def offset(self, rva):
        for _, va, size, raw in self.sections:
            if va <= rva < va + size: return raw + rva - va
        raise Fail('%#x is not in the executable' % (self.base + rva))

    def put(self, data, align):
        self.new += bytes(-len(self.new) % align); at = self.start + len(self.new); self.new += data; return at

    def poke(self, rva, fmt, value):
        try: struct.pack_into('<' + fmt, self.new, rva - self.start, value)
        except struct.error: raise Fail('a reference does not reach its target')

    def peek(self, rva, fmt): return struct.unpack_from('<' + fmt, self.new, rva - self.start)[0]

    def table(self, index, more):
        """Move one of the header's tables to the new space with more entries at its end."""
        at = self.opt + 112 + 8 * index; rva, size = struct.unpack_from('<II', self.raw, at); o = self.offset(rva); struct.pack_into('<II', self.raw, at, self.put(bytes(self.raw[o:o + size]) + more, 4), size + len(more))

    def finish(self):
        if self.entries: self.table(3, b''.join(struct.pack('<III', *e) for e in sorted(self.entries)))   # the new addresses are the highest: the table stays sorted
        if self.pointers:
            pages = collections.defaultdict(list); out = b''
            for p in self.pointers: pages[p & ~0xfff].append(0xa000 | p & 0xfff)
            for page, l in sorted(pages.items()): l = sorted(l) + [0] * (len(l) % 2); out += struct.pack('<II', page, 8 + 2 * len(l)) + struct.pack('<%dH' % len(l), *l)
            self.table(5, out)
        _, va, _, raw = self.sections[-1]; end = raw + self.start - va
        if len(self.raw) > end: raise Fail('the executable has data after its last section')
        self.new += bytes(-len(self.new) % 512); d = self.raw + bytes(end - len(self.raw)) + self.new; size = len(d) - raw
        struct.pack_into('<II', d, self.last + 8, size, va); struct.pack_into('<I', d, self.last + 16, size); struct.pack_into('<I', d, self.last + 36, 0xe0000060)   # code and data: read, write, run
        struct.pack_into('<I', d, self.opt + 56, va + size + 0xfff & ~0xfff); struct.pack_into('<I', d, self.opt + 64, 0); return bytes(d)


def changed_files(source):
    """Files of the source that differ from the checked-out commit."""
    out = [x[3:].decode('utf-8', 'replace') for x in git(source, 'status', '--porcelain=v1', '--no-renames', '--untracked-files=all', '-z').split(b'\0') if x]
    other = [f for f in out if not f.startswith(OWN_FILES)]
    if other: print('not part of the build, ignored:', ', '.join(other[:5]) + (' ...' if len(other) > 5 else ''))
    return [f for f in out if f.startswith(OWN_FILES)]


def image_check_message(passed, need):
    """Return the image-check message, with the common Steam DRM explanation when it fails."""
    if passed >= need:
        return 'custom_exe: image check passed'
    message = 'custom_exe: this is not Fallout 4 1.10.163 with plain code; see README.md'
    message += ('\nIf this is a Steam copy, it is usually DRM-wrapped (SteamStub) and its .text is encrypted '
                'on disk; the tool needs a plaintext image (e.g. GOG/GOTY or another plaintext build). '
                'See README.md.')
    return message


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--image', required=True); ap.add_argument('--source', default=str(ROOT / 'decomp')); ap.add_argument('--out', default=str(ROOT / '.local/Fallout4_custom.exe'))
    ap.add_argument('--jobs', type=int, default=os.cpu_count() or 4); ap.add_argument('--move', metavar='FILE', help='for testing: also move the functions whose addresses the file lists, changed or not')
    a = ap.parse_args(); source = Path(a.source).resolve(); t0 = time.time()
    if not (source / 'tools/build_and_match.py').is_file(): raise Fail('%s is not an f4_decomp checkout (git submodule update --init)' % source)
    sys.path.insert(0, str(source / 'tools')); global B, msvc; import build_and_match as B, compare_builds as P, msvc
    if Path(a.out).resolve() == Path(a.image).resolve(): raise Fail('--out is your own executable')
    image = B.Image(a.image); spec = json.loads((source / 'build/image_check.json').read_text())
    passed = sum(hashlib.sha256(image.read(int(p['address'], 16), p['size'])).hexdigest() == p['sha256'] for p in spec['probes'])
    if passed < spec['need']:
        print(image_check_message(passed, spec['need'])); return 3
    move = set(Path(a.move).read_text().split()) if a.move else set(); edits = changed_files(source)
    if not edits and not move: raise Fail('nothing in %s differs from its commit: edit the source first' % source)

    with tempfile.TemporaryDirectory() as t:
        base = Path(t) / 'base'; base.mkdir(); units = lambda root: {u['source']: u for p in sorted((root / 'build/units').glob('*.json')) for u in json.loads(p.read_text())['units']}
        def fetch(paths):   # these files as the checked-out commit has them
            if paths:
                with tarfile.open(fileobj=io.BytesIO(git(source, 'archive', '--format=tar', 'HEAD', *paths))) as tar: tar.extractall(base, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
        fetch(['build/units', 'include', 'third_party']); old, new = units(base), units(source); where_ = {f['address']: s for s, u in new.items() for f in u['functions']}
        todo = {where_[x] for x in move if x in where_} | {s for s in new if old.get(s) != new[s]} | {f for f in edits if f in new}
        if move - set(where_): raise Fail('not in build/units: %s' % ', '.join(sorted(move - set(where_))[:5]))
        shared = [f for f in edits if f not in new and f.startswith(('src/', 'include/', 'third_party/'))]
        if shared: todo |= {f for f in P.users(source, {p.relative_to(source).as_posix() for d in ('src', 'include', 'third_party') for p in (source / d).rglob('*') if p.is_file()}, shared) if f in new}
        gone = {f['address'] for u in old.values() for f in u['functions']} - set(where_)
        if gone: raise Fail('no longer in build/units: %s' % ', '.join(sorted(gone)[:5]))
        todo = sorted(todo); from_ = {f['address']: s for s, u in old.items() for f in u['functions']}; before = sorted({from_[f['address']] for s in todo for f in new[s]['functions'] if f['address'] in from_})
        fetch([s for s in before if not s.startswith('third_party/')]); print('%d files to compile, each as committed and as edited' % len(todo), flush=True)
        ready = {c: msvc.prepare(c) for c in sorted({u['compiler'] for u in [new[s] for s in todo] + [old[s] for s in before]})}
        def one(job):
            root, u = job; raw, log = compile_raw(u, root, ready[u['compiler']])
            if raw is None: raise Fail('%s%s does not compile:\n%s' % (u['source'], ' (as committed)' if root == base else '', '\n'.join([l.strip() for l in log.splitlines() if 'error' in l][:12])))
            return raw
        with ThreadPoolExecutor(a.jobs) as pool: raws = list(pool.map(one, [(base, old[s]) for s in before] + [(source, new[s]) for s in todo]))
    was = {s: B.Obj(r) for s, r in zip(before, raws)}; now = {s: (B.Obj(r), Layout(r)) for s, r in zip(todo, raws[len(before):])}
    try: then = {x: d for s in before for x, d in P.describe(old[s], was[s]).items()}; mine = {s: P.describe(new[s], now[s][0]) for s in todo}
    except ValueError as e: raise Fail('%s. When a function is renamed or gets other parameters, change its symbol in build/units/ too' % e)
    changed = {x: s for s in todo for x, d in mine[s].items() if x in move or x not in then or d[:2] != then[x][:2]}
    if not changed: raise Fail('the edits do not change what any function compiles to')

    known = collections.defaultdict(set)   # every name with one address in the whole recipe
    for u in new.values():
        for f in u['functions']: known[f['symbol']].add(int(f['address'], 16))
        for n, v in u['symbols'].items(): known[n] |= {int(x, 16) for x in ([v] if isinstance(v, str) else v)}
    exe = Exe(image); size = {f['address']: f['size'] for u in new.values() for f in u['functions']}; moved = {}; homes = {}; files = collections.defaultdict(list); jobs = []
    for x, s in sorted(changed.items()): files[s].append(x)
    symbol = {f['address']: f['symbol'] for u in new.values() for f in u['functions']}; learned = {}
    for s in before: learned[s] = learn(old[s], was[s], image)

    def place(s, n):
        """Address of a section of a file's object in the new space."""
        if (s, n) not in homes: o, l = now[s]; homes[s, n] = exe.put(o.sections[n][0] or bytes(l.size[n]), max(l.align(n), 16 if o.names[n].startswith('.text') else 4)); jobs.append((s, n))
        return homes[s, n]
    for s, l in files.items():
        for x in l: v, n = next(h for h in now[s][0].by_name[symbol[x]] if h[1] > 0); moved[x] = place(s, n) + v
    fresh = {symbol[x]: exe.base + r for x, r in moved.items()}; entries = {}
    for s in files:   # code section -> its exception entries
        o = now[s][0]
        for n in range(1, len(o.sections)):
            if o.names[n].startswith('.pdata'):
                for off, sym, _ in o.sections[n][1]:
                    if off % 12 == 0: entries.setdefault((s, o.symbols[sym][2]), []).append((n, off))
    names_of = {}; tls_of = {}
    for s in files:
        names_of[s], tls_of[s] = {}, {}
        for b in {from_[f['address']] for f in new[s]['functions'] if f['address'] in from_}: names_of[s].update(learned[b][0]); tls_of[s].update(learned[b][1])

    def target(s, sym):
        name, value, section, storage = now[s][0].symbols[sym]
        if storage != 3 and name in fresh: return fresh[name]
        if section > 0 and (s, section) in homes: return exe.base + homes[s, section] + value
        if not CONSTANT.match(name) and not name.startswith(('$', '.')) and name in names_of[s]: return names_of[s][name]
        if section > 0 and (CONSTANT.match(name) or storage == 3): return exe.base + place(s, section) + value
        v = new[s]['symbols'].get(name)
        if isinstance(v, str): return int(v, 16)
        if len(known.get(name, ())) == 1: return min(known[name])
        m = PLACEHOLDER.match(name.lstrip('?_').split('@')[0])
        if m: return int(m.group(1), 16)
        if section > 0: return exe.base + place(s, section) + value
        raise Fail('%s: no address for %s. Give it one under "symbols" in the file\'s entry in build/units/' % (s, name))

    while jobs:
        s, n = jobs.pop(); o = now[s][0]; at = homes[s, n]
        for off, sym, kind in o.sections[n][1]:
            p = at + off
            if kind == 11:
                if o.symbols[sym][0] not in tls_of[s]: raise Fail('%s: a thread-local variable the file did not use before: %s' % (s, o.symbols[sym][0]))
                exe.poke(p, 'i', exe.peek(p, 'i') + tls_of[s][o.symbols[sym][0]]); continue
            to = target(s, sym)
            if kind in RELATIVE: exe.poke(p, 'i', exe.peek(p, 'i') + to - (exe.base + p + kind))
            elif kind == 3: exe.poke(p, 'I', exe.peek(p, 'i') + to - exe.base)
            elif kind == 1: exe.poke(p, 'Q', exe.peek(p, 'q') + to); exe.pointers.append(p)
            else: raise Fail('%s: relocation type %d is not handled' % (s, kind))
        for pn, off in entries.get((s, n), ()):
            data, rels = o.sections[pn]; at_ = {x: y for x, y, _ in rels}; row = []
            for j in (0, 4, 8):
                _, value, section, _ = o.symbols[at_[off + j]]
                if section <= 0: raise Fail('%s: an exception entry without its data' % s)
                row.append(place(s, section) + value + struct.unpack_from('<i', data, off + j)[0])
            exe.entries.append(tuple(row))
    for x, r in moved.items():   # the jump at the old address
        rva = int(x, 16) - exe.base; o = exe.offset(rva); room = size[x]
        while room < 5 and exe.raw[o + room] == 0xcc: room += 1
        if room < 5: raise Fail('%s: only %d bytes, no room for a jump' % (x, size[x]))
        exe.raw[o:o + max(5, size[x])] = b'\xe9' + struct.pack('<i', r - rva - 5) + b'\xcc' * max(0, size[x] - 5)
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True); part = out.with_name(out.name + '.part'); part.write_bytes(exe.finish()); os.replace(part, out)
    print('%d functions changed:' % len(moved)); [print('  %s  %s  now at %#x' % (x, symbol[x][:120], exe.base + r)) for x, r in list(sorted(moved.items()))[:40]]
    if len(moved) > 40: print('  and %d more' % (len(moved) - 40))
    print('written: %s, %d s. It holds the game\'s code: do not share it.' % (out, time.time() - t0)); return 0


if __name__ == '__main__':
    try: sys.exit(main())
    except Fail as e: sys.exit('custom_exe: %s' % e)
