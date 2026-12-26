#!/usr/bin/env python3
"""GVAS reader/writer for twilightModernity (UE5.7, FPropertyTag type-tree dialect).
Nodes are dicts tagged with _t. Byte-exact round-trip is the acceptance test.
Layout learned empirically from scenario.sav:
  header | u8 pad | tag* where tag = name(fstr) [tree] [u8 A]? u32 size, u8 B, payload
  - top-level 'Data' tag omits the leading A byte (header pad plays that role)
  - tree node = fstr name, u32 nchildren, children...
  - array/set/map payloads carry no repeated inner tags (type info lives in tree)
"""
import struct, sys, io

BUILTIN = {'Guid':16, 'DateTime':8, 'Timespan':8, 'Vector':24, 'Rotator':24, 'Vector2D':16, 'LinearColor':16, 'Color':4, 'IntPoint':8}

class R:
    __slots__ = ('d','o')
    def __init__(self, data): self.d = data; self.o = 0
    def read(self, n):
        b = self.d[self.o:self.o+n]
        if len(b) != n: raise EOFError('want %d at %d' % (n, self.o))
        self.o += n; return b
    def u8(self):  o=self.o; self.o+=1; return self.d[o]
    def i32(self): o=self.o; self.o+=4; return struct.unpack_from('<i', self.d, o)[0]
    def u32(self): o=self.o; self.o+=4; return struct.unpack_from('<I', self.d, o)[0]
    def i64(self): o=self.o; self.o+=8; return struct.unpack_from('<q', self.d, o)[0]
    def f64(self): o=self.o; self.o+=8; return struct.unpack_from('<d', self.d, o)[0]
    def f32(self): o=self.o; self.o+=4; return struct.unpack_from('<f', self.d, o)[0]
    def u16(self): o=self.o; self.o+=2; return struct.unpack_from('<H', self.d, o)[0]
    def fstr(self):
        n = self.i32()
        if n == 0: return None
        if n < 0:
            raw = self.read(-2*n); return raw.decode('utf-16-le')[:-1]
        raw = self.read(n); return raw[:-1].decode('utf-8')

class W:
    __slots__ = ('b',)
    def __init__(self): self.b = io.BytesIO()
    def write(self, x): self.b.write(x)
    def u8(self, v):  self.write(struct.pack('<B', v))
    def i32(self, v): self.write(struct.pack('<i', v))
    def u32(self, v): self.write(struct.pack('<I', v))
    def i64(self, v): self.write(struct.pack('<q', v))
    def f64(self, v): self.write(struct.pack('<d', v))
    def f32(self, v): self.write(struct.pack('<f', v))
    def u16(self, v): self.write(struct.pack('<H', v))
    def fstr(self, s):
        if s is None: self.i32(0); return
        try:
            raw = (s + '\x00').encode('ascii'); self.i32(len(raw)); self.write(raw)
        except UnicodeEncodeError:
            raw = (s + '\x00').encode('utf-16-le'); self.i32(-(len(raw)//2)); self.write(raw)
    def getvalue(self): return self.b.getvalue()

def read_header(r):
    h = {}
    assert r.read(4) == b'GVAS'
    h['save_version'] = r.i32(); h['ue4_version'] = r.i32()
    if h['save_version'] >= 3: h['ue5_version'] = r.i32()
    h['engine'] = [r.u16(), r.u16(), r.u16(), r.u32(), r.fstr()]
    h['custom_format'] = r.i32()
    n = r.i32()
    h['custom_versions'] = [(r.read(16), r.i32()) for _ in range(n)]
    h['save_class'] = r.fstr()
    return h

def write_header(w, h):
    w.write(b'GVAS'); w.i32(h['save_version']); w.i32(h['ue4_version'])
    if h['save_version'] >= 3: w.i32(h['ue5_version'])
    ma, mi, pa, cl, br = h['engine']
    w.u16(ma); w.u16(mi); w.u16(pa); w.u32(cl); w.fstr(br)
    w.i32(h['custom_format']); w.i32(len(h['custom_versions']))
    for g, v in h['custom_versions']: w.write(g); w.i32(v)
    w.fstr(h['save_class'])

def read_tree(r):
    name = r.fstr(); n = r.u32()
    return [name, [read_tree(r) for _ in range(n)]]

def write_tree(w, t):
    w.fstr(t[0]); w.u32(len(t[1]))
    for c in t[1]: write_tree(w, c)

def read_props(r):
    out = []
    while True:
        name = r.fstr()
        if name is None or name == 'None':
            out.append({'_t':'end','name':name}); return out
        out.append(read_tag(r, name))

def read_tag(r, name, top=False):
    tree = read_tree(r)
    size = r.u32()
    flags = r.u8()
    p = {'_t':'prop','name':name,'tree':tree,'size':size,'flags':flags}
    if flags & 0x01: p['arrayindex'] = r.i32()
    if flags & 0x02: p['pguid'] = r.read(16)
    if flags & 0x04: raise ValueError('tag extensions at %d for %s' % (r.o, name))
    if tree[0] == 'BoolProperty':
        p['v'] = {'_t':'bool','v':bool(flags & 0x10)}
        return p
    if tree[0] == 'StructProperty' and (flags & 0x08):
        p['v'] = {'_t':'raw','b':r.read(size)}
        return p
    p['v'] = read_payload(r, tree, size)
    return p

def read_payload(r, tree, size):
    t = tree[0]
    if t == 'IntProperty': return {'_t':'i32','v':r.i32()}
    if t == 'UInt32Property': return {'_t':'u32','v':r.u32()}
    if t == 'Int64Property': return {'_t':'i64','v':r.i64()}
    if t == 'DoubleProperty': return {'_t':'f64','v':r.f64()}
    if t == 'FloatProperty': return {'_t':'f32','v':r.f32()}
    if t in ('StrProperty','NameProperty','ObjectProperty','SoftObjectProperty'): return {'_t':'str','v':r.fstr()}
    if t == 'BoolProperty': return {'_t':'u8','v':r.u8()}
    if t == 'ByteProperty':
        if tree[1]: return {'_t':'str','v':r.fstr()}
        return {'_t':'u8','v':r.u8()}
    if t == 'EnumProperty': return {'_t':'str','v':r.fstr()}
    if t == 'TextProperty': return {'_t':'raw','b':r.read(size)}
    if t == 'StructProperty': return read_struct_body(r, tree)
    if t == 'ArrayProperty':
        n = r.u32()
        return {'_t':'list','items':[read_elem(r, tree[1][0]) for _ in range(n)]}
    if t == 'SetProperty':
        pad = r.u32(); n = r.u32()
        return {'_t':'list','pad':pad,'items':[read_elem(r, tree[1][0]) for _ in range(n)]}
    if t == 'MapProperty':
        pad = r.u32(); n = r.u32()
        kt, vt = tree[1][0], tree[1][1]
        return {'_t':'map','pad':pad,'items':[[read_elem(r,kt), read_elem(r,vt)] for _ in range(n)]}
    raise ValueError('payload type %s at %d' % (t, r.o))

def read_struct_body(r, tree):
    stype = tree[1][0][0] if tree[1] else None
    if stype in BUILTIN: return {'_t':'raw','b':r.read(BUILTIN[stype])}
    return {'_t':'struct','props':read_props(r)}

def read_struct_elem(r, tree):
    # container elements: no per-element tag; builtins by table
    return read_struct_body(r, tree)

def _ftext_body(r):
    """Walk one FText by its ETextHistoryType. Nested formats recurse."""
    r.u32()                                   # flags
    hist = struct.unpack('<b', r.read(1))[0]
    if hist == -1:                            # None
        if r.u32():                           # has culture-invariant string
            r.fstr()
    elif hist == 0:                           # Base
        r.fstr(); r.fstr(); r.fstr()          # namespace, key, source string
    elif hist in (1, 2, 3):                   # Named / Ordered / ArgumentFormat
        _ftext_body(r)                        # source format text
        n = r.u32()
        for _ in range(n):
            if hist != 2:                     # named + argument carry a key
                r.fstr()
            _fmt_arg(r)
    elif hist == 10:                          # Transform
        _ftext_body(r); r.u8()
    elif hist == 11:                          # StringTableEntry
        r.fstr(); r.fstr()                    # table id, key
    else:
        raise ValueError('FText history %d at %d' % (hist, r.o))

def _fmt_arg(r):
    """FFormatArgumentValue: u8 type tag then the value."""
    t = r.u8()
    if t == 0:   r.i64()          # Int
    elif t == 1: r.i64()          # UInt
    elif t == 2: r.f32()          # Float
    elif t == 3: r.f64()          # Double
    elif t == 4: _ftext_body(r)   # Text
    elif t == 5: r.u8()           # Gender
    else: raise ValueError('format arg type %d at %d' % (t, r.o))

def read_ftext_inline(r):
    """FText inside an array/map has no tag size, so it must be walked rather than
    skipped. Bytes are kept verbatim so writing stays byte-exact."""
    start = r.o
    _ftext_body(r)
    return {'_t': 'raw', 'b': r.d[start:r.o]}

def read_elem(r, tree):
    t = tree[0]
    if t == 'StructProperty': return read_struct_body(r, tree)
    if t == 'TextProperty': return read_ftext_inline(r)
    if t in ('IntProperty',): return {'_t':'i32','v':r.i32()}
    if t == 'UInt32Property': return {'_t':'u32','v':r.u32()}
    if t == 'Int64Property': return {'_t':'i64','v':r.i64()}
    if t == 'DoubleProperty': return {'_t':'f64','v':r.f64()}
    if t == 'FloatProperty': return {'_t':'f32','v':r.f32()}
    if t in ('StrProperty','NameProperty','ObjectProperty','SoftObjectProperty'): return {'_t':'str','v':r.fstr()}
    if t == 'BoolProperty': return {'_t':'u8','v':r.u8()}
    if t == 'ByteProperty':
        if tree[1]: return {'_t':'str','v':r.fstr()}
        return {'_t':'u8','v':r.u8()}
    if t == 'EnumProperty': return {'_t':'str','v':r.fstr()}
    raise ValueError('elem type %s at %d' % (t, r.o))

# ---------- writing ----------
def write_props(w, props):
    for p in props:
        if p['_t'] == 'end': w.fstr(p['name']); return
        write_tag(w, p)

def write_tag(w, p):
    w.fstr(p['name']); write_tree(w, p['tree'])
    flags = p.get('flags', 0)
    if p['tree'][0] == 'BoolProperty':
        flags = (flags & ~0x10) | (0x10 if p['v']['v'] else 0)
        w.u32(0); w.u8(flags)
        if flags & 0x01: w.i32(p['arrayindex'])
        if flags & 0x02: w.write(p['pguid'])
        return
    body = W()
    if p['v'].get('_t') == 'raw' and p['tree'][0] == 'StructProperty':
        body.write(p['v']['b'])
    else:
        write_payload(body, p['tree'], p['v'])
    pay = body.getvalue()
    size = len(pay)  # engine requires honest sizes: it seeks by them
    w.u32(size); w.u8(flags)
    if flags & 0x01: w.i32(p['arrayindex'])
    if flags & 0x02: w.write(p['pguid'])
    w.write(pay)

def write_payload(w, tree, v):
    t = tree[0]
    if t in ('IntProperty',): w.i32(v['v'])
    elif t == 'UInt32Property': w.u32(v['v'])
    elif t == 'Int64Property': w.i64(v['v'])
    elif t == 'DoubleProperty': w.f64(v['v'])
    elif t == 'FloatProperty': w.f32(v['v'])
    elif t in ('StrProperty','NameProperty','ObjectProperty','SoftObjectProperty'): w.fstr(v['v'])
    elif t == 'BoolProperty': w.u8(v['v'])
    elif t == 'ByteProperty':
        if tree[1]: w.fstr(v['v'])
        else: w.u8(v['v'])
    elif t == 'EnumProperty': w.fstr(v['v'])
    elif t == 'TextProperty': w.write(v['b'])
    elif t == 'StructProperty': write_struct_body(w, v)
    elif t == 'ArrayProperty':
        w.u32(len(v['items']))
        for it in v['items']: write_elem(w, tree[1][0], it)
    elif t == 'SetProperty':
        w.u32(v.get('pad',0)); w.u32(len(v['items']))
        for it in v['items']: write_elem(w, tree[1][0], it)
    elif t == 'MapProperty':
        w.u32(v.get('pad',0)); w.u32(len(v['items']))
        kt, vt = tree[1][0], tree[1][1]
        for k, val in v['items']:
            write_elem(w, kt, k); write_elem(w, vt, val)
    else: raise ValueError('write payload ' + t)

def write_struct_body(w, v):
    if v['_t'] == 'raw': w.write(v['b'])
    else: write_props(w, v['props'])

def write_elem(w, tree, e):
    t = tree[0]
    if t == 'StructProperty': write_struct_body(w, e)
    elif e['_t'] == 'i32': w.i32(e['v'])
    elif e['_t'] == 'u32': w.u32(e['v'])
    elif e['_t'] == 'i64': w.i64(e['v'])
    elif e['_t'] == 'f64': w.f64(e['v'])
    elif e['_t'] == 'f32': w.f32(e['v'])
    elif e['_t'] == 'str': w.fstr(e['v'])
    elif e['_t'] == 'u8': w.u8(e['v'])
    elif e['_t'] == 'raw': w.write(e['b'])
    else: raise ValueError('write elem ' + str(e['_t']))

def load(path):
    data = open(path,'rb').read()
    r = R(data)
    h = read_header(r)
    pad = r.u8()
    roots = []
    while r.o < len(r.d):
        name = r.fstr()
        if name is None or name == 'None':
            roots.append({'_t':'end','name':name})
            break
        roots.append(read_tag(r, name, top=True))
    trailer = r.d[r.o:]
    return h, pad, roots, trailer

def dumps(h, pad, roots, trailer=b''):
    w = W(); write_header(w, h); w.u8(pad)
    for root in roots:
        if root['_t'] == 'end': w.fstr(root['name'])
        else: write_tag(w, root)
    w.write(trailer)
    return w.getvalue()

def save(path, h, pad, roots, trailer=b''):
    open(path,'wb').write(dumps(h, pad, roots, trailer))

if __name__ == '__main__':
    import time
    t0 = time.time()
    h, pad, roots, trailer = load(sys.argv[1])
    print('parsed in %.1fs; class=%s pad=%d trailer=%dB' % (time.time()-t0, h['save_class'], pad, len(trailer)))
    for root in roots:
        if root['_t'] == 'end':
            print('  <end %s>' % root['name']); continue
        print('TOP %s (%s) size=%d' % (root['name'], root['tree'][0], root['size']))
        v = root['v']
        if isinstance(v, dict) and v.get('_t') == 'struct':
            for p in v['props']:
                if p['_t'] == 'prop':
                    pv = p['v']; n = len(pv['items']) if isinstance(pv, dict) and 'items' in pv else ''
                    print('  %-14s %-60s n=%s' % (p['tree'][0].replace('Property',''), p['name'], n))
    if len(sys.argv) > 2 and sys.argv[2] == 'roundtrip':
        t0 = time.time()
        out = dumps(h, pad, roots, trailer)
        orig = open(sys.argv[1],'rb').read()
        if out == orig: print('roundtrip: EXACT (%.1fs)' % (time.time()-t0))
        else:
            print('roundtrip MISMATCH len %d vs %d' % (len(out), len(orig)))
            for i in range(min(len(out), len(orig))):
                if out[i] != orig[i]: print('first diff at', i); break
