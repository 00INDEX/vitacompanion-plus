"""Tests for vcmem that replace the PS Vita with an in-memory fake."""
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vcmem

SEG0, SEG1, HEAP = 0x81000000, 0x81010000, 0x82000000


class FakeVita(vcmem.Vita):
    def __init__(self):
        super().__init__("fake")
        self.mem = {SEG0: bytearray(0x2000), SEG1: bytearray(0x2000), HEAP: bytearray(0x4000)}
        self.files = {}
        self.sent = []

    def region(self, addr, size):
        for base, data in self.mem.items():
            if base <= addr and addr + size <= base + len(data):
                return data, addr - base
        return None, None

    def w32(self, addr, value):
        data, off = self.region(addr, 4)
        struct.pack_into("<I", data, off, value)

    def cmd(self, text, timeout=600):
        self.sent.append(text)
        a = text.split()
        if a[0] == "ps":
            return "TEST00001 pid=0x00010101 game\n"
        if a[0] == "snapshot":
            lo, hi = (int(a[3], 16), int(a[4], 16)) if len(a) > 3 else (0x80000000, 0xC0000000)
            regions = [(b, d) for b, d in sorted(self.mem.items()) if lo <= b < hi]
            if not regions:
                return "Error: no memory found in that range.\n"
            blob = b"VCSNAP1\0" + struct.pack("<I", len(regions))
            blob += b"".join(struct.pack("<II", b, len(d)) for b, d in regions)
            blob += b"".join(bytes(d) for _, d in regions)
            self.files[a[2]] = blob
            return "Snapshot: %d regions\n" % len(regions)
        if a[0] == "modules":
            self.files[a[2]] = (b"eboot ux0:/app/TEST00001/eboot.bin\n"
                                b"  seg0 0x81000000 0x00002000 perms=5\n"
                                b"  seg1 0x81010000 0x00002000 perms=6\n")
            return "Wrote 1 modules\n"
        if a[0] == "peek":
            data, off = self.region(int(a[2], 16), int(a[3]))
            return "Error: cannot read\n" if data is None else data[off:off + int(a[3])].hex() + "\n"
        if a[0] == "poke":
            raw = bytes.fromhex(a[3])
            data, off = self.region(int(a[2], 16), len(raw))
            if data is None:
                return "Error: cannot write\n"
            data[off:off + len(raw)] = raw
            return "Wrote %d bytes at %s.\n" % (len(raw), a[2])
        if a[0] == "screenshot":
            pixels = b"".join(bytes([x, y, 200, 255]) for y in range(2) for x in range(4))  # pitch 4, width 3
            self.files[a[1]] = b"VCFB1\0\0\0" + struct.pack("<IIII", 3, 2, 4, 0) + pixels
            return "Screenshot 3x2\n"
        return "Error: Unknown command.\n"

    def fetch(self, remote, local):
        with open(local, "wb") as f:
            f.write(self.read(remote))

    def read(self, remote):
        if remote not in self.files:
            raise vcmem.VitaError("no such file " + remote)
        return self.files[remote]

    def upload(self, local, remote):
        with open(local, "rb") as f:
            self.files[remote] = f.read()

    def mkdir(self, remote):
        pass


class VcmemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vita = FakeVita()
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("HOME", self.old_home))

    def run_cmd(self, *argv):
        out = io.StringIO()
        parser_args = ["--host", "fake"] + list(argv)
        original = vcmem.Vita
        vcmem.Vita = lambda host: self.vita
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                vcmem.main(parser_args)
        finally:
            vcmem.Vita = original
        return out.getvalue()

    def candidates(self):
        return list(vcmem.Session(self.vita).candidates())

    def test_known_value_search_and_refine(self):
        v = self.vita
        money = HEAP + 0x1230
        for addr in (money, HEAP + 0x40, SEG1 + 0x100, SEG0 + 0x10):
            v.w32(addr, 1500)
        v.mem[HEAP][0x2001:0x2005] = struct.pack("<I", 1500)        # an unaligned match is ignored
        self.assertIn("Found 4 candidates", self.run_cmd("search", "1500"))
        v.w32(money, 1320)
        v.w32(HEAP + 0x40, 1320)
        v.w32(SEG1 + 0x100, 7)
        out = self.run_cmd("refine", "eq", "1320")                  # few candidates: read live
        self.assertIn("2 candidates left", out)
        self.assertFalse(any(c.startswith("snapshot") for c in v.sent[-6:]))
        v.w32(money, 1000)
        out = self.run_cmd("refine", "dec")
        self.assertIn("1 candidates left", out)
        self.assertEqual(self.candidates(), [money])
        self.assertIn("0x%08x  1000" % money, out)
        self.assertIn("heap", out)
        self.assertIn("refine eq 1320", self.run_cmd("list"))

    def test_many_candidates_use_ranged_snapshot(self):
        v = self.vita
        for i in range(600):
            v.w32(HEAP + i * 4, 5)
        self.run_cmd("search", "5")
        self.assertEqual(len(self.candidates()), 600)
        v.w32(HEAP + 8, 6)
        v.w32(HEAP + 400, 9)
        out = self.run_cmd("refine", "changed")
        self.assertIn("2 candidates left", out)
        self.assertTrue(any(c.startswith("snapshot game") and "0x82000000 0x82001000" in c for c in v.sent))
        v.w32(HEAP + 8, 7)
        self.assertIn("1 candidates left", self.run_cmd("refine", "unchanged"))
        self.assertEqual(self.candidates(), [HEAP + 400])

    def test_unknown_value_flow(self):
        v = self.vita
        hp = HEAP + 0x3000
        v.w32(hp, 100)
        v.w32(HEAP + 0x500, 40)
        v.w32(SEG1 + 0x20, 9)
        self.assertIn("Initial snapshot recorded", self.run_cmd("search", "unknown"))
        with self.assertRaises(SystemExit):
            self.run_cmd("refine", "unchanged")
        v.w32(hp, 80)
        v.w32(HEAP + 0x500, 55)
        v.w32(SEG1 + 0x20, 1)
        self.assertIn("2 candidates left", self.run_cmd("refine", "dec"))
        self.assertEqual(sorted(self.candidates()), sorted([hp, SEG1 + 0x20]))
        v.w32(hp, 60)
        self.assertIn("1 candidates left", self.run_cmd("refine", "dec", "20"))
        self.assertEqual(self.candidates(), [hp])

    def test_float_and_small_types(self):
        v = self.vita
        struct.pack_into("<f", v.mem[HEAP], 0x10, 12.5)
        v.mem[HEAP][0x21] = 200
        self.assertIn("Found 1 candidates", self.run_cmd("search", "12.5", "-t", "f32"))
        self.assertEqual(self.candidates(), [HEAP + 0x10])
        self.assertIn("Found 1 candidates", self.run_cmd("search", "200", "-t", "u8"))
        self.assertEqual(self.candidates(), [HEAP + 0x21])
        with self.assertRaises(SystemExit):
            self.run_cmd("search", "300", "-t", "u8")

    def test_poke_peek_pointer_and_export(self):
        v = self.vita
        target = HEAP + 0x101C
        v.w32(target, 1)
        v.w32(SEG1 + 0x40, HEAP + 0x1000)          # pointer in the data segment, offset 0x1c
        v.w32(HEAP + 0x3000, target)               # pointer on the heap, offset 0
        self.run_cmd("search", "1")
        self.assertIn("Wrote 4 bytes", self.run_cmd("poke", "0x%x" % target, "99999"))
        self.assertEqual(struct.unpack_from("<I", v.mem[HEAP], 0x101C)[0], 99999)
        self.assertIn("9f 86 01 00", self.run_cmd("peek", "0x%x" % target, "16"))
        out = self.run_cmd("pointer", "0x%x" % target)
        lines = [l for l in out.splitlines() if "->" in l]
        self.assertEqual(len(lines), 2)
        self.assertIn("0x81010040 -> 0x82001000  offset +0x1c  eboot seg1+0x40", lines[0])

        out = self.run_cmd("export", "0x81010100", "255", "-t", "u16", "--name", "Test")
        self.assertEqual(out.strip().splitlines(), ["_V0 Test", "$B200 00000001 00000000", "$0100 00000100 000000FF"])
        out = self.run_cmd("export", "0x%x" % target, "99999", "--pointer", "0x81010040+0x1c")
        self.assertEqual(out.strip().splitlines()[1:],
                         ["$B200 00000001 00000000", "$3201 00000040 0000001C", "$3300 00000000 0001869F"])
        out = self.run_cmd("export", "0x%x" % target, "5")
        self.assertIn("$0200 8200101C 00000005", out)
        self.assertIn("Heap address", out)

        # An existing GBK-encoded file with non-ASCII names must keep its encoding.
        old_name, new_name = "\u91d1\u94b1", "\u7b49\u7ea7"
        v.files["ux0:vitacheat/db/TEST00001.psv"] = (
            "# title\r\n_V0 %s\r\n$0200 81000000 00000001\r\n" % old_name).encode("gbk")
        self.run_cmd("export", "0x81010100", "255", "--name", new_name, "--install")
        installed = v.files["ux0:vitacheat/db/TEST00001.psv"].decode("gbk")
        self.assertTrue(installed.startswith("# title\r\n_V0 %s\r\n" % old_name))
        self.assertTrue(installed.endswith(
            "\r\n\r\n_V0 %s\r\n$B200 00000001 00000000\r\n$0200 00000100 000000FF\r\n" % new_name))
        self.assertIn(old_name, v.files["ux0:vitacheat/db/TEST00001.psv.bak"].decode("gbk"))

    def test_screenshot_to_png(self):
        path = os.path.join(self.tmp.name, "shot.png")
        self.assertIn("3x2", self.run_cmd("shot", path))
        import zlib
        data = open(path, "rb").read()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", data[16:24]), (3, 2))
        idat = data.index(b"IDAT")
        length = struct.unpack(">I", data[idat - 4:idat])[0]
        raw = zlib.decompress(data[idat + 4:idat + 4 + length])
        self.assertEqual(raw, b"\0" + bytes([0, 0, 200, 1, 0, 200, 2, 0, 200]) + b"\0" + bytes([0, 1, 200, 1, 1, 200, 2, 1, 200]))


if __name__ == "__main__":
    unittest.main()
