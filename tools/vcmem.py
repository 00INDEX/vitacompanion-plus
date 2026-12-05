#!/usr/bin/env python3
"""vcmem - search and modify PS Vita game memory from a computer.

The console only reads, writes, pauses and dumps, through the VitaCompanion
memory commands. Searching and comparing happen here. A typical session:

    vcmem.py search 1500            # 1500 gold in the game: snapshot and search
    (spend some gold in the game: 1320 left)
    vcmem.py refine eq 1320         # keep the addresses that now hold 1320
    vcmem.py list                   # remaining candidates and their live values
    vcmem.py poke 0x8123ABCD 99999  # change it to check
    vcmem.py export 0x8123ABCD 99999 --name "Gold 99999" --install

When the value is not known, start with `search unknown` and continue with
refine changed / unchanged / inc / dec.

Give the console address with --host or the VITA_HOST environment variable.
Only the Python 3.8+ standard library is needed; whole-snapshot comparisons
are faster when numpy is installed.
"""
import argparse
import array
import bisect
import json
import mmap
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

try:
    import numpy
except ImportError:                                   # optional: only makes comparisons faster
    numpy = None

FTP_PORT = 1337
CMD_PORT = 1338
REMOTE_DIR = "ux0:data/vcmem"
TYPES = {          # name -> (struct format, size in bytes, numpy dtype)
    "u8": ("<B", 1, "u1"), "u16": ("<H", 2, "<u2"), "u32": ("<I", 4, "<u4"),
    "i8": ("<b", 1, "i1"), "i16": ("<h", 2, "<i2"), "i32": ("<i", 4, "<i4"),
    "f32": ("<f", 4, "<f4"),
}
LIVE_LIMIT = 256            # at or below this many candidates, read them directly instead of snapshotting
CHUNK = 1 << 20


class VitaError(Exception):
    pass


class Vita:
    """Talks to the console. Uses Python sockets, falling back to nc when the OS blocks them."""

    def __init__(self, host):
        self.host = host
        self.use_tools = False

    def cmd(self, text, timeout=600):
        if not self.use_tools:
            try:
                with socket.create_connection((self.host, CMD_PORT), timeout=10) as s:
                    s.settimeout(timeout)
                    s.sendall(text.encode() + b"\n")
                    data = b""
                    while True:
                        try:
                            part = s.recv(65536)
                        except socket.timeout:
                            break
                        if not part:
                            break
                        data += part
                        if data.endswith(b"\n"):
                            s.settimeout(0.3)       # a reply ends with a newline; wait briefly for more
                    return data.decode("utf-8", "replace")
            except OSError as e:
                if not shutil.which("nc"):
                    raise VitaError("cannot reach the console at %s:%d: %s" % (self.host, CMD_PORT, e))
                self.use_tools = True
        r = subprocess.run(["nc", "-w", str(int(timeout)), self.host, str(CMD_PORT)],
                           input=text.encode() + b"\n", capture_output=True, timeout=timeout + 30)
        if r.returncode != 0 and not r.stdout:
            raise VitaError("cannot reach the console at %s:%d" % (self.host, CMD_PORT))
        return r.stdout.decode("utf-8", "replace")

    def ok(self, text, timeout=600):
        reply = self.cmd(text, timeout).strip()
        if not reply or reply.startswith("Error"):
            raise VitaError("%s -> %s" % (text, reply or "no reply"))
        return reply

    def _url(self, remote):
        return "ftp://%s:%d/%s" % (self.host, FTP_PORT, remote.replace(":", ":/", 1) if ":/" not in remote else remote)

    def _curl(self, args, timeout=3600):
        r = subprocess.run(["curl", "-s", "-S", "--noproxy", "*", "-g"] + args,
                           capture_output=True, timeout=timeout)
        if r.returncode != 0:
            raise VitaError("FTP failed: %s" % r.stderr.decode("utf-8", "replace").strip())
        return r.stdout

    def fetch(self, remote, local):
        self._curl(["-o", local, self._url(remote)])

    def read(self, remote):
        return self._curl([self._url(remote)])

    def upload(self, local, remote):
        self._curl(["-T", local, self._url(remote)])

    def mkdir(self, remote):
        try:
            self._curl(["--ftp-create-dirs", "-T", os.devnull, self._url(remote + "/.keep")])
        except VitaError:
            pass


class Snapshot:
    """A file written by the console's snapshot command: a region table, then the region contents."""

    def __init__(self, path):
        self.path = path
        self.file = open(path, "rb")
        self.map = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ)
        if self.map[:8] != b"VCSNAP1\0":
            raise VitaError("%s is not a snapshot file" % path)
        count = struct.unpack_from("<I", self.map, 8)[0]
        offset = 12 + count * 8
        self.regions = []                         # (address, size, file offset)
        for i in range(count):
            addr, size = struct.unpack_from("<II", self.map, 12 + i * 8)
            self.regions.append((addr, size, offset))
            offset += size
        if offset != len(self.map):
            raise VitaError("snapshot file is incomplete (%d of %d bytes)" % (len(self.map), offset))
        self.starts = [r[0] for r in self.regions]

    def locate(self, addr, size=1):
        i = bisect.bisect_right(self.starts, addr) - 1
        if i < 0:
            return None
        start, length, offset = self.regions[i]
        if addr + size > start + length:
            return None
        return offset + addr - start

    def value(self, addr, fmt, size):
        off = self.locate(addr, size)
        return None if off is None else struct.unpack_from(fmt, self.map, off)[0]

    def total(self):
        return sum(r[1] for r in self.regions)

    def close(self):
        self.map.close()
        self.file.close()


def parse_value(text, kind):
    if kind == "f32":
        return float(text)
    value = int(text, 0)
    fmt, size, _ = TYPES[kind]
    lo, hi = (-(1 << (size * 8 - 1)), (1 << (size * 8 - 1)) - 1) if kind[0] == "i" else (0, (1 << (size * 8)) - 1)
    if not lo <= value <= hi:
        raise VitaError("%s does not fit in %s" % (text, kind))
    return value


def encode(value, kind):
    return struct.pack(TYPES[kind][0], value)


def same(a, b, kind):
    return abs(a - b) <= max(1e-6, abs(b) * 1e-6) if kind == "f32" else a == b


def search_exact(snap, value, kind, aligned=True):
    """Find every position in the snapshot that holds value; returns an array of addresses."""
    needle = encode(value, kind)
    size = len(needle)
    out = array.array("I")
    for start, length, offset in snap.regions:
        end = offset + length
        pos = snap.map.find(needle, offset, end)
        while pos != -1:
            rel = pos - offset
            if not aligned or rel % size == 0:
                out.append(start + rel)
            pos = snap.map.find(needle, pos + 1, end)
    return out


def compare_all(old, new, op, kind, amount=None):
    """First refinement after an unknown-value search: compare two whole snapshots."""
    fmt, size, np_type = TYPES[kind]
    out = array.array("I")
    for start, length, offset in new.regions:
        for rel in range(0, length, CHUNK):
            n = min(CHUNK, length - rel)
            n -= n % size
            old_off = old.locate(start + rel, n) if n else None
            if old_off is None:
                continue
            a = old.map[old_off:old_off + n]
            b = new.map[offset + rel:offset + rel + n]
            if a == b:                                # most memory is unchanged; skip it in bulk
                continue
            base = start + rel
            if numpy is not None:
                x = numpy.frombuffer(a, np_type)
                y = numpy.frombuffer(b, np_type)
                if op == "changed":
                    hit = x != y
                elif op == "inc":
                    hit = (y > x) if amount is None else (y - x == amount)
                else:
                    hit = (y < x) if amount is None else (x - y == amount)
                out.extend((numpy.nonzero(hit)[0] * size + base).astype("<u4").tolist())
                continue
            for i, (x, y) in enumerate(zip(struct.iter_unpack(fmt, a), struct.iter_unpack(fmt, b))):
                x, y = x[0], y[0]
                if x == y:
                    continue
                if (op == "changed" or (op == "inc" and (y > x if amount is None else y - x == amount))
                        or (op == "dec" and (y < x if amount is None else x - y == amount))):
                    out.append(base + i * size)
    return out


def keep(old_value, new_value, op, kind, value=None):
    if new_value is None or (old_value is None and op != "eq"):
        return False
    if op == "eq":
        return same(new_value, value, kind)
    if op == "changed":
        return new_value != old_value
    if op == "unchanged":
        return new_value == old_value
    if op == "inc":
        return new_value > old_value if value is None else same(new_value - old_value, value, kind)
    if op == "dec":
        return new_value < old_value if value is None else same(old_value - new_value, value, kind)
    raise VitaError("unknown refinement %s" % op)


class Session:
    """State of one search, kept under ~/.vcmem/<TITLEID>/."""

    def __init__(self, vita, root=None):
        self.vita = vita
        title = self.game_title()
        self.title = title
        self.dir = os.path.join(root or os.path.expanduser("~/.vcmem"), title)
        os.makedirs(self.dir, exist_ok=True)
        self.meta_path = os.path.join(self.dir, "session.json")
        self.cand_path = os.path.join(self.dir, "candidates.bin")
        self.meta = {}
        if os.path.exists(self.meta_path):
            with open(self.meta_path, encoding="utf-8") as f:
                self.meta = json.load(f)

    def game_title(self):
        for line in self.vita.ok("ps").splitlines():
            parts = line.split()
            if len(parts) >= 3 and "game" in parts[2:]:
                return parts[0]
        raise VitaError("no game is running on the console")

    def save(self, candidates=None):
        if candidates is not None:
            with open(self.cand_path, "wb") as f:
                candidates.tofile(f)
            self.meta["count"] = len(candidates)
        with open(self.meta_path, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, ensure_ascii=False, indent=1)

    def candidates(self):
        out = array.array("I")
        if os.path.exists(self.cand_path):
            with open(self.cand_path, "rb") as f:
                out.frombytes(f.read())
        return out

    def snap_path(self, which):
        return os.path.join(self.dir, "%s.snap" % which)

    def snapshot(self, start=None, end=None):
        """Have the console take a snapshot and fetch it; the previous one is kept as prev."""
        self.vita.mkdir(REMOTE_DIR)
        remote = REMOTE_DIR + "/snapshot.bin"
        command = "snapshot game %s" % remote
        if start is not None:
            command += " 0x%08x 0x%08x" % (start, end)
        began = time.time()
        reply = self.vita.ok(command)
        if os.path.exists(self.snap_path("last")):
            os.replace(self.snap_path("last"), self.snap_path("prev"))
        self.vita.fetch(remote, self.snap_path("last"))
        print("%s (%.0f s)" % (reply, time.time() - began), file=sys.stderr)
        return Snapshot(self.snap_path("last"))

    def modules(self):
        """Parse the modules command output: [(name, path, [(segment, address, size)])]."""
        remote = REMOTE_DIR + "/modules.txt"
        self.vita.mkdir(REMOTE_DIR)
        self.vita.ok("modules game %s" % remote)
        out = []
        for line in self.vita.read(remote).decode("utf-8", "replace").splitlines():
            m = re.match(r"\s+seg(\d) (0x[0-9a-f]+) (0x[0-9a-f]+)", line)
            if m and out:
                out[-1][2].append((int(m.group(1)), int(m.group(2), 16), int(m.group(3), 16)))
            elif line.strip():
                name, _, path = line.partition(" ")
                out.append((name, path, []))
        return out

    def peek(self, addr, size):
        reply = self.vita.cmd("peek game 0x%08x %d" % (addr, size)).strip()
        return None if reply.startswith("Error") or len(reply) != size * 2 else bytes.fromhex(reply)


def describe(addr, modules):
    """Label an address as module, segment and offset; anything outside a module is heap."""
    for index, (name, _path, segments) in enumerate(modules):
        for seg, start, size in segments:
            if start <= addr < start + size:
                return "%s seg%d+0x%x" % (name, seg, addr - start), index, seg, addr - start
    return "heap", None, None, None


# ------------------------------------------------------------- subcommands


def cmd_raw(vita, args):
    print(vita.cmd(" ".join([args.command] + args.rest)).rstrip())


def cmd_search(vita, args):
    s = Session(vita)
    kind = args.type
    snap = s.snapshot()
    s.meta = {"type": kind, "unknown": args.value == "unknown", "history": ["search " + args.value]}
    if args.value == "unknown":
        s.save(array.array("I"))
        print("Initial snapshot recorded (%.0f MB). Change the value in the game, then refine changed / inc / dec."
              % (snap.total() / 1e6))
        return
    found = search_exact(snap, parse_value(args.value, kind), kind, not args.unaligned)
    s.save(found)
    print("Found %d candidates. Change the value in the game, then refine." % len(found))


def cmd_refine(vita, args):
    s = Session(vita)
    if not s.meta:
        raise VitaError("no search in progress; run search first")
    kind = s.meta["type"]
    fmt, size, _ = TYPES[kind]
    op = args.op
    value = parse_value(args.value, kind) if args.value is not None else None
    if op == "eq" and value is None:
        raise VitaError("refine eq needs a value")
    old_candidates = s.candidates()

    if s.meta.get("unknown"):                         # first pass after an unknown-value search
        if op not in ("changed", "inc", "dec"):
            raise VitaError("after search unknown, the first refinement must be changed, inc or dec")
        new = s.snapshot()
        old = Snapshot(s.snap_path("prev"))
        result = compare_all(old, new, op, kind, value)
        s.meta["unknown"] = False
    elif len(old_candidates) <= LIVE_LIMIT:           # few candidates: read them live
        previous = s.meta.get("values", {})
        result = array.array("I")
        values = {}
        for addr in old_candidates:
            raw = s.peek(addr, size)
            now = struct.unpack(fmt, raw)[0] if raw else None
            before = previous.get(str(addr))
            if before is None and os.path.exists(s.snap_path("last")):
                before = Snapshot(s.snap_path("last")).value(addr, fmt, size)
            if keep(before, now, op, kind, value):
                result.append(addr)
                values[str(addr)] = now
        s.meta["values"] = values
    else:                                             # many candidates: snapshot only the range they span
        lo = min(old_candidates) & ~0xFFF
        hi = (max(old_candidates) + 0x1000) & ~0xFFF
        new = s.snapshot(lo, hi)
        old = Snapshot(s.snap_path("prev"))
        result = array.array("I", (a for a in old_candidates
                                   if keep(old.value(a, fmt, size), new.value(a, fmt, size), op, kind, value)))
        s.meta.pop("values", None)
    s.meta.setdefault("history", []).append("refine %s%s" % (op, "" if args.value is None else " " + args.value))
    s.save(result)
    print("%d candidates left." % len(result))
    if 0 < len(result) <= 40:
        show(s, result)


def show(s, candidates, limit=40):
    fmt, size, _ = TYPES[s.meta["type"]]
    modules = s.modules()
    for addr in list(candidates)[:limit]:
        raw = s.peek(addr, size)
        value = struct.unpack(fmt, raw)[0] if raw else "unreadable"
        print("0x%08x  %-12s %s" % (addr, value, describe(addr, modules)[0]))
    if len(candidates) > limit:
        print("... %d in total, showing the first %d" % (len(candidates), limit))


def cmd_list(vita, args):
    s = Session(vita)
    candidates = s.candidates()
    print("Game %s, type %s, %d candidates; steps: %s" % (
        s.title, s.meta.get("type"), len(candidates), " -> ".join(s.meta.get("history", []))))
    show(s, candidates, args.count)


def cmd_peek(vita, args):
    s = Session(vita)
    raw = s.peek(int(args.address, 0), args.length)
    if raw is None:
        raise VitaError("cannot read that address")
    for i in range(0, len(raw), 16):
        row = raw[i:i + 16]
        print("0x%08x  %-47s  %s" % (int(args.address, 0) + i, row.hex(" "),
                                     "".join(chr(c) if 32 <= c < 127 else "." for c in row)))


def cmd_poke(vita, args):
    data = encode(parse_value(args.value, args.type), args.type)
    print(vita.ok("poke game 0x%08x %s" % (int(args.address, 0), data.hex())))


def cmd_freeze(vita, args):
    data = encode(parse_value(args.value, args.type), args.type)
    print(vita.ok("freeze add game 0x%08x %s" % (int(args.address, 0), data.hex())))


def cmd_pointer(vita, args):
    """Find pointers to an address in the last snapshot, listing those in module segments first."""
    s = Session(vita)
    target = int(args.address, 0)
    if not os.path.exists(s.snap_path("last")):
        raise VitaError("no snapshot yet; run search or snap first")
    snap = Snapshot(s.snap_path("last"))
    modules = s.modules()
    low = target - args.max_offset
    hits = []
    for start, length, offset in snap.regions:
        if numpy is not None:
            words = numpy.frombuffer(snap.map, "<u4", length // 4, offset)
            for i in numpy.nonzero((words >= low) & (words <= target))[0].tolist():
                hits.append((start + i * 4, int(words[i])))
        else:
            for i, (word,) in enumerate(struct.iter_unpack("<I", snap.map[offset:offset + length - length % 4])):
                if low <= word <= target:
                    hits.append((start + i * 4, word))
    static = [(a, w, describe(a, modules)) for a, w in hits]
    static.sort(key=lambda h: (h[2][1] is None, target - h[1]))
    print("%d pointers to within 0x%x below 0x%08x:" % (len(hits), args.max_offset, target))
    for addr, word, (text, _index, _seg, _off) in static[:args.count]:
        print("0x%08x -> 0x%08x  offset +0x%x  %s" % (addr, word, target - word, text))
    if not any(h[2][1] is not None for h in static):
        print("None of them is in a module segment. Run pointer on one of the addresses above to look one level up.")


def cheat_code(s, addr, value, kind, name, pointer=None):
    """Build a VitaCheat .psv code. Addresses in a module are written module-relative."""
    size_digit = {1: "0", 2: "1", 4: "2"}[TYPES[kind][1]]
    data = int.from_bytes(encode(value, kind), "little")
    modules = s.modules()
    lines = ["_V0 %s" % name]
    if pointer is not None:                           # one-level pointer: pointer address plus offset
        base, offset = pointer
        _text, index, seg, rel = describe(base, modules)
        if index is not None:
            lines.append("$B2%02X %08X 00000000" % (index, seg))
            base = rel
        lines.append("$3%s01 %08X %08X" % (size_digit, base, offset))
        lines.append("$3300 00000000 %08X" % data)
        return lines
    _text, index, seg, rel = describe(addr, modules)
    if index is None:
        lines.append("# Heap address: this code will probably stop working after the game restarts.")
        lines.append("$0%s00 %08X %08X" % (size_digit, addr, data))
    else:
        lines.append("$B2%02X %08X 00000000" % (index, seg))
        lines.append("$0%s00 %08X %08X" % (size_digit, rel, data))
    return lines


def cmd_export(vita, args):
    s = Session(vita)
    kind = args.type
    pointer = None
    if args.pointer:
        base, offset = args.pointer.split("+")
        pointer = (int(base, 0), int(offset, 0))
    lines = cheat_code(s, int(args.address, 0), parse_value(args.value, kind), kind, args.name, pointer)
    text = "\n".join(lines)
    print(text)
    if not args.install:
        return
    remote = "ux0:vitacheat/db/%s.psv" % s.title
    try:
        current = vita.read(remote)
    except VitaError:
        current = ("# %s\n" % s.title).encode()
    with tempfile.TemporaryDirectory() as tmp:
        backup = os.path.join(tmp, "backup")
        with open(backup, "wb") as f:
            f.write(current)
        vita.upload(backup, remote + ".bak")
        encoding = "utf-8"
        try:
            current.decode("utf-8")
        except UnicodeDecodeError:
            encoding = "gbk"                          # older Chinese cheat files are GBK; keep their encoding
        updated = os.path.join(tmp, "updated")
        with open(updated, "wb") as f:
            f.write(current.rstrip(b"\r\n") + b"\r\n\r\n" + text.replace("\n", "\r\n").encode(encoding, "replace") + b"\r\n")
        vita.upload(updated, remote)
    print("Appended to %s (previous file kept as .bak). Reload the cheats in VitaCheat to see it." % remote)


def write_png(path, width, height, rgb):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\0" + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def cmd_shot(vita, args):
    vita.mkdir(REMOTE_DIR)
    remote = REMOTE_DIR + "/screenshot.bin"
    print(vita.ok("screenshot %s" % remote), file=sys.stderr)
    data = vita.read(remote)
    if data[:8] != b"VCFB1\0\0\0":
        raise VitaError("unexpected screenshot file format")
    width, height, pitch, _fmt = struct.unpack_from("<IIII", data, 8)
    pixels = memoryview(data)[24:]
    rgb = bytearray(width * height * 3)
    for y in range(height):
        row = pixels[y * pitch * 4:y * pitch * 4 + width * 4]
        rgb[y * width * 3:(y + 1) * width * 3:3] = row[0::4]        # pixels are R, G, B, A on the console
        rgb[y * width * 3 + 1:(y + 1) * width * 3:3] = row[1::4]
        rgb[y * width * 3 + 2:(y + 1) * width * 3:3] = row[2::4]
    write_png(args.output, width, height, bytes(rgb))
    print("Saved %s (%dx%d)" % (args.output, width, height))


def cmd_snap(vita, args):
    s = Session(vita)
    snap = s.snapshot()
    print("Snapshot of %d regions, %.0f MB, saved as %s" % (len(snap.regions), snap.total() / 1e6, snap.path))


def main(argv=None):
    p = argparse.ArgumentParser(description="Search and modify PS Vita game memory through VitaCompanion")
    p.add_argument("--host", default=os.environ.get("VITA_HOST"), help="console IP address; defaults to the VITA_HOST environment variable")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("ps", "modules", "maps", "pause", "resume", "version"):
        q = sub.add_parser(name, help="send the %s command to the console as is" % name)
        q.add_argument("rest", nargs="*")
        q.set_defaults(func=cmd_raw)
    q = sub.add_parser("unfreeze", help="stop freezing every value")
    q.set_defaults(func=lambda vita, args: print(vita.ok("freeze clear")))
    q = sub.add_parser("frozen", help="list the frozen values")
    q.set_defaults(func=lambda vita, args: print(vita.ok("freeze list")))
    q = sub.add_parser("snap", help="take a snapshot without searching")
    q.set_defaults(func=cmd_snap)
    q = sub.add_parser("search", help="start a search: the current value, or unknown")
    q.add_argument("value")
    q.add_argument("-t", "--type", choices=TYPES, default="u32")
    q.add_argument("--unaligned", action="store_true", help="also match addresses not aligned to the value size")
    q.set_defaults(func=cmd_search)
    q = sub.add_parser("refine", help="filter: eq VALUE | changed | unchanged | inc [AMOUNT] | dec [AMOUNT]")
    q.add_argument("op", choices=["eq", "changed", "unchanged", "inc", "dec"])
    q.add_argument("value", nargs="?")
    q.set_defaults(func=cmd_refine)
    q = sub.add_parser("list", help="list the candidates and their live values")
    q.add_argument("-n", "--count", type=int, default=40)
    q.set_defaults(func=cmd_list)
    q = sub.add_parser("peek", help="read memory")
    q.add_argument("address")
    q.add_argument("length", nargs="?", type=int, default=64)
    q.set_defaults(func=cmd_peek)
    for name, func, text in (("poke", cmd_poke, "write memory"), ("freeze", cmd_freeze, "keep a value frozen")):
        q = sub.add_parser(name, help=text)
        q.add_argument("address")
        q.add_argument("value")
        q.add_argument("-t", "--type", choices=TYPES, default="u32")
        q.set_defaults(func=func)
    q = sub.add_parser("pointer", help="find pointers to an address")
    q.add_argument("address")
    q.add_argument("--max-offset", type=lambda v: int(v, 0), default=0x1000)
    q.add_argument("-n", "--count", type=int, default=30)
    q.set_defaults(func=cmd_pointer)
    q = sub.add_parser("export", help="print a VitaCheat code")
    q.add_argument("address")
    q.add_argument("value")
    q.add_argument("-t", "--type", choices=TYPES, default="u32")
    q.add_argument("--name", default="New cheat")
    q.add_argument("--pointer", help="write a one-level pointer code: BASE+OFFSET, e.g. 0x81234560+0x1c")
    q.add_argument("--install", action="store_true", help="append it to vitacheat/db/<TITLEID>.psv on the console")
    q.set_defaults(func=cmd_export)
    q = sub.add_parser("shot", help="save the console screen as a PNG")
    q.add_argument("output")
    q.set_defaults(func=cmd_shot)
    args = p.parse_args(argv)
    if not args.host:
        p.error("give the console address with --host or the VITA_HOST environment variable")
    try:
        args.func(Vita(args.host), args)
    except VitaError as e:
        sys.exit("Error: %s" % e)


if __name__ == "__main__":
    main()
