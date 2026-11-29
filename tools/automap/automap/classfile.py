"""Minimal in-memory JVM class file reader.

Never extracts anything to disk: obfuscated names like `aB` and `Ab` collide on
case-insensitive file systems.
"""
import struct
import zipfile

# Operand byte counts for fixed-length opcodes (index = opcode). -1 = special.
_LEN = [0] * 256
for _op, _n in {
    0x10: 1, 0x11: 2, 0x12: 1, 0x13: 2, 0x14: 2,            # bipush sipush ldc ldc_w ldc2_w
    0x15: 1, 0x16: 1, 0x17: 1, 0x18: 1, 0x19: 1,            # loads
    0x36: 1, 0x37: 1, 0x38: 1, 0x39: 1, 0x3a: 1,            # stores
    0x84: 2, 0xa9: 1,                                        # iinc ret
    0xb2: 2, 0xb3: 2, 0xb4: 2, 0xb5: 2,                      # get/put field/static
    0xb6: 2, 0xb7: 2, 0xb8: 2, 0xb9: 4, 0xba: 4,             # invokes
    0xbb: 2, 0xbc: 1, 0xbd: 2, 0xc0: 2, 0xc1: 2, 0xc5: 3,    # new newarray anewarray checkcast instanceof multianewarray
    0xc6: 2, 0xc7: 2, 0xc8: 4, 0xc9: 4,                      # ifnull ifnonnull goto_w jsr_w
}.items():
    _LEN[_op] = _n
for _op in range(0x99, 0xa9):  # if* goto jsr
    _LEN[_op] = 2
_LEN[0xaa] = _LEN[0xab] = _LEN[0xc4] = -1  # tableswitch lookupswitch wide


class Method:
    __slots__ = ("name", "desc", "access", "strings", "calls", "fields", "types", "ninsn", "ops")

    def __init__(self, name, desc, access):
        self.name, self.desc, self.access = name, desc, access
        self.strings, self.calls, self.fields, self.types = [], [], [], []
        self.ninsn = 0
        self.ops = 0  # cheap opcode-shape hash


class ClassInfo:
    __slots__ = ("name", "access", "super", "interfaces", "fields", "methods", "strings")

    def __init__(self):
        self.fields = []   # (name, desc, access)
        self.methods = []  # Method
        self.strings = set()


def parse_class(data, with_code=True):
    u2 = struct.Struct(">H").unpack_from
    u4 = struct.Struct(">I").unpack_from
    pos = 8
    n = u2(data, pos)[0]; pos += 2
    cp = [None] * n
    i = 1
    while i < n:
        tag = data[pos]
        if tag == 1:
            ln = u2(data, pos + 1)[0]
            cp[i] = ("U", data[pos + 3:pos + 3 + ln].decode("utf-8", "replace"))
            pos += 3 + ln
        elif tag in (3, 4):
            pos += 5
        elif tag in (5, 6):
            pos += 9; i += 1
        elif tag in (7, 8, 16, 19, 20):
            cp[i] = (tag, u2(data, pos + 1)[0]); pos += 3
        elif tag in (9, 10, 11, 12, 17, 18):
            cp[i] = (tag, u2(data, pos + 1)[0], u2(data, pos + 3)[0]); pos += 5
        elif tag == 15:  # MethodHandle: (15, ref kind, ref index)
            cp[i] = (15, data[pos + 1], u2(data, pos + 2)[0]); pos += 4
        else:
            raise ValueError("bad cp tag %d" % tag)
        i += 1

    def utf(k):
        return cp[k][1]

    def cls(k):
        return utf(cp[k][1]) if k else None

    def ref(k):  # Fieldref/Methodref -> (owner, name, desc)
        _, c, nt = cp[k]
        return cls(c), utf(cp[nt][1]), utf(cp[nt][2])

    c = ClassInfo()
    c.access, this, sup = struct.unpack_from(">HHH", data, pos); pos += 6
    c.name, c.super = cls(this), cls(sup)
    ni = u2(data, pos)[0]; pos += 2
    c.interfaces = [cls(u2(data, pos + 2 * j)[0]) for j in range(ni)]
    pos += 2 * ni

    def skip_attrs(p):
        na = u2(data, p)[0]; p += 2
        for _ in range(na):
            p += 6 + u4(data, p + 2)[0]
        return p

    nf = u2(data, pos)[0]; pos += 2
    for _ in range(nf):
        acc, nm, ds = struct.unpack_from(">HHH", data, pos)
        c.fields.append((utf(nm), utf(ds), acc))
        pos = skip_attrs(pos + 6)
    nm_ = u2(data, pos)[0]; pos += 2
    for _ in range(nm_):
        acc, nm, ds = struct.unpack_from(">HHH", data, pos)
        m = Method(utf(nm), utf(ds), acc)
        pos += 6
        na = u2(data, pos)[0]; pos += 2
        for _ in range(na):
            an, alen = u2(data, pos)[0], u4(data, pos + 2)[0]
            if with_code and utf(an) == "Code":
                clen = u4(data, pos + 10)[0]
                _walk(data, pos + 14, clen, cp, m, utf, cls, ref)
            pos += 6 + alen
        c.methods.append(m)
        c.strings.update(m.strings)
    if with_code:
        _link_indy(data, pos, c, cp, utf, ref)
    return c


def _link_indy(data, pos, c, cp, utf, ref):
    """Replace each invokedynamic placeholder in calls by the methods its
    bootstrap arguments point at (the lambda body / method reference), so a
    lambda is called from where it is created, in bytecode order."""
    u2 = struct.Struct(">H").unpack_from
    bsm = []
    na = u2(data, pos)[0]; pos += 2
    for _ in range(na):
        an, alen = u2(data, pos)[0], struct.unpack_from(">I", data, pos + 2)[0]
        if utf(an) == "BootstrapMethods":
            q = pos + 8
            for _ in range(u2(data, pos + 6)[0]):
                nargs = u2(data, q + 2)[0]
                args = [u2(data, q + 4 + 2 * j)[0] for j in range(nargs)]
                bsm.append([ref(cp[a][2]) for a in args if cp[a] and cp[a][0] == 15 and cp[cp[a][2]][0] in (10, 11)])
                q += 4 + 2 * nargs
        pos += 6 + alen
    for m in c.methods:
        if any(len(t) == 2 for t in m.calls):
            out = []
            for t in m.calls:
                if len(t) == 2:
                    b = cp[t[1]][1]
                    out.extend(bsm[b] if b < len(bsm) else ())
                else:
                    out.append(t)
            m.calls = out


def _walk(data, start, length, cp, m, utf, cls, ref):
    end = start + length
    p = start
    h = 0
    n = 0
    while p < end:
        op = data[p]
        n += 1
        h = (h * 31 + op) & 0xFFFFFFFF
        if op in (0x12, 0x13):
            k = data[p + 1] if op == 0x12 else (data[p + 1] << 8 | data[p + 2])
            e = cp[k]
            if e and e[0] == 8:
                m.strings.append(utf(e[1]))
            elif e and e[0] == 7:
                m.types.append(utf(e[1]))
        elif 0xb2 <= op <= 0xb5:
            m.fields.append((op,) + ref(data[p + 1] << 8 | data[p + 2]))
        elif 0xb6 <= op <= 0xb9:
            m.calls.append(ref(data[p + 1] << 8 | data[p + 2]))
        elif op == 0xba:
            m.calls.append(("indy", data[p + 1] << 8 | data[p + 2]))  # resolved by _link_indy
        elif op in (0xbb, 0xbd, 0xc0, 0xc1, 0xc5):
            m.types.append(cls(data[p + 1] << 8 | data[p + 2]))
        ln = _LEN[op]
        if ln >= 0:
            p += 1 + ln
        elif op == 0xc4:  # wide
            p += 6 if data[p + 1] == 0x84 else 4
        else:
            q = p + 1
            q += (-(q - start)) % 4
            if op == 0xaa:
                lo, hi = struct.unpack_from(">ii", data, q + 4)
                p = q + 12 + 4 * (hi - lo + 1)
            else:
                npairs = struct.unpack_from(">i", data, q + 4)[0]
                p = q + 8 + 8 * npairs
    m.ninsn, m.ops = n, h


def read_jar(path, with_code=True):
    """{internal name: ClassInfo} for every class in the jar, read in memory."""
    out = {}
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.filename.endswith(".class") and not info.filename.startswith("META-INF/"):
                c = parse_class(z.read(info), with_code)
                out[c.name] = c
    return out
