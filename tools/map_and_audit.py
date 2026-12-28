#!/usr/bin/env python3
"""Prepare Maelstrom CoffeeLdr COFF .o from ld -r merged chisel-bof objects:
1. Materialize .bss into a file-backed unique section `.bssdat` (appended at EOF so
   symbol table and string table offsets are untouched). CoffeeLdr maps and sizes
   sections by SizeOfRawData ONLY, so an unbacked .bss overlaps neighbouring sections.
2. Rename undefined external symbols to __imp_DLL$Func via objcopy (all relocs by symbol index).
3. Audit: T go, only __imp_ imports from Beacon/KERNEL32/WS2_32, zero .bss section/vars,
   no ADDR32 anywhere, ALL relocations to undefined symbols are IMAGE_REL_AMD64_REL32, size < 8 MiB.
"""
import re
import struct
import subprocess
import sys
from pathlib import Path

PREFIX = "x86_64-w64-mingw32-"
WS = {
    "closesocket", "connect", "gethostbyname", "getsockopt", "ioctlsocket", "recv",
    "select", "send", "setsockopt", "shutdown", "socket", "WSAGetLastError",
    "WSAStartup", "__WSAFDIsSet", "WSACleanup", "freeaddrinfo", "getaddrinfo",
}
K32 = {
    "GetTickCount64", "VirtualAlloc", "GetTickCount", "Sleep", "HeapAlloc",
    "HeapFree", "GetProcessHeap", "GetLastError", "CloseHandle",
}


def run(*args):
    return subprocess.check_output(args, text=True)


def materialize_bss(src_path: str, dst_path: str) -> int:
    data = Path(src_path).read_bytes()
    _, nsec, _, _, _, opthdr, _ = struct.unpack_from("<HHIIIHH", data, 0)
    shoff = 20 + opthdr
    buf = bytearray(data)
    total = 0
    for i in range(nsec):
        off = shoff + i * 40
        name = bytes(buf[off:off + 8]).rstrip(b"\x00").decode()
        if name != ".bss":
            continue
        vsize, vaddr, rsize = struct.unpack_from("<III", buf, off + 8)
        chars_s = struct.unpack_from("<I", buf, off + 36)[0]
        raw_size = rsize if rsize else vsize
        if raw_size == 0:
            continue
        pad = (-len(buf)) % 16
        if pad:
            buf.extend(b"\x00" * pad)
        new_rptr = len(buf)
        buf.extend(b"\x00" * raw_size)
        new_chars = (chars_s & ~0x00000080) | 0x00000040
        buf[off:off + 8] = b".bssdat\x00"
        struct.pack_into("<I", buf, off + 8, raw_size)
        struct.pack_into("<I", buf, off + 16, raw_size)
        struct.pack_into("<I", buf, off + 20, new_rptr)
        struct.pack_into("<I", buf, off + 36, new_chars)
        total += raw_size
    Path(dst_path).write_bytes(bytes(buf))
    return total



def fold_relocs_to_sections(path: str) -> int:
    """CoffeeLdr in Maelstrom only treats non-__imp_ symbols with Type != 0x20 as section-relative
    (it adds SecMap[SectionNumber-1].Ptr + in-place addend and IGNORES Symbol->Value).
    Fold every reloc whose target symbol lives in a section (SectionNumber > 0) onto that
    section's section-symbol (Value == 0, StorageClass == 3, Type == 0) and add Symbol->Value
    into the in-place addend. Import relocs (SectionNumber == 0, __imp_*) are left untouched."""
    data = bytearray(Path(path).read_bytes())
    _, nsec, _, sptr, nsym, opth, _ = struct.unpack_from("<HHIIIHH", data, 0)
    shoff = 20 + opth

    sec_rep = {}
    i = 0
    while i < nsym:
        o = sptr + i * 18
        sval = struct.unpack_from("<I", data, o + 8)[0]
        ssec = struct.unpack_from("<h", data, o + 12)[0]
        stype = struct.unpack_from("<H", data, o + 14)[0]
        scls = data[o + 16]
        naux = data[o + 17]
        if ssec > 0 and scls == 3 and sval == 0 and stype == 0 and ssec not in sec_rep:
            sec_rep[ssec] = i
        i += 1 + naux

    folded = 0
    for si in range(nsec):
        soff = shoff + si * 40
        rsize = struct.unpack_from("<I", data, soff + 16)[0]
        rdata = struct.unpack_from("<I", data, soff + 20)[0]
        rptr = struct.unpack_from("<I", data, soff + 24)[0]
        nrel = struct.unpack_from("<H", data, soff + 32)[0]
        for r in range(nrel):
            ro = rptr + r * 10
            va = struct.unpack_from("<I", data, ro)[0]
            sidx = struct.unpack_from("<I", data, ro + 4)[0]
            rtype = struct.unpack_from("<H", data, ro + 8)[0]
            so = sptr + sidx * 18
            sval = struct.unpack_from("<I", data, so + 8)[0]
            ssec = struct.unpack_from("<h", data, so + 12)[0]
            if ssec <= 0:
                assert rtype == 4, f"FAIL import reloc rtype={rtype} not REL32"
                continue
            assert ssec in sec_rep, f"FAIL no section symbol for target section {ssec}"
            to = rdata + va
            if rtype in (3, 4):  # ADDR32NB, REL32
                cur = struct.unpack_from("<i", data, to)[0]
                struct.pack_into("<i", data, to, cur + sval)
            elif rtype == 1:  # ADDR64
                cur = struct.unpack_from("<Q", data, to)[0]
                struct.pack_into("<Q", data, to, cur + sval)
            else:
                raise SystemExit(f"FAIL unexpected local reloc type {rtype}")
            struct.pack_into("<I", data, ro + 4, sec_rep[ssec])
            folded += 1

    # Post-check: no reloc points at a defined symbol with Value != 0 or Type == 0x20
    for si in range(nsec):
        soff = shoff + si * 40
        rptr = struct.unpack_from("<I", data, soff + 24)[0]
        nrel = struct.unpack_from("<H", data, soff + 32)[0]
        for r in range(nrel):
            ro = rptr + r * 10
            sidx = struct.unpack_from("<I", data, ro + 4)[0]
            so = sptr + sidx * 18
            sval = struct.unpack_from("<I", data, so + 8)[0]
            ssec = struct.unpack_from("<h", data, so + 12)[0]
            stype = struct.unpack_from("<H", data, so + 14)[0]
            if ssec > 0:
                assert sval == 0 and stype == 0, f"FAIL unfolded reloc to sym value={sval} type={stype}"

    Path(path).write_bytes(bytes(data))
    return folded


def main():
    if len(sys.argv) != 5:
        sys.exit("usage: map_and_audit.py merged.o bssfixed.o mapped_tmp.o final.o")
    merged, bssfixed, mapped, final = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    bss_bytes = materialize_bss(merged, bssfixed)

    u = [l.split()[-1] for l in run(f"{PREFIX}nm", "-u", bssfixed).splitlines() if l.strip()]
    renames = []
    for s in u:
        if s.startswith("__imp_Beacon"):
            continue
        bare = s[6:] if s.startswith("__imp_") else s
        if bare in WS:
            new = f"__imp_WS2_32${bare}"
        elif bare in K32:
            new = f"__imp_KERNEL32${bare}"
        else:
            sys.exit(f"FAIL: unmapped undefined symbol: {s}")
        renames.append(f"{s}={new}")
    subprocess.run([f"{PREFIX}objcopy", *[f"--redefine-sym={r}" for r in renames], bssfixed, mapped], check=True)
    subprocess.run([f"{PREFIX}strip", "--strip-unneeded", "-o", final, mapped], check=True)
    folded = fold_relocs_to_sections(final)

    sym_text = run(f"{PREFIX}nm", final)
    assert re.search(r" T (go|_go)$", sym_text, re.M), "FAIL: missing T go entry"
    undef = {l.split()[-1] for l in run(f"{PREFIX}nm", "-u", final).splitlines() if l.strip()}
    for s in undef:
        assert s.startswith("__imp_"), f"FAIL non-__imp_ undefined: {s}"
        assert s.startswith(("__imp_Beacon", "__imp_KERNEL32$", "__imp_WS2_32$")), f"FAIL disallowed import lib: {s}"

    rel_txt = run("objdump", "-r", final)
    all_types = re.findall(r"IMAGE_REL_AMD64_[A-Z0-9_]+", rel_txt)
    assert "IMAGE_REL_AMD64_ADDR32" not in all_types, "FAIL ADDR32 present (CoffeeLdr unsupported)"
    print(f"relocs folded to section symbols: {folded}")
    imp_relocs = 0
    for line in rel_txt.splitlines():
        m = re.match(r"^([0-9a-fA-F]+)\s+(\S+)\s+(.+)$", line.strip())
        if not m:
            continue
        rtype, sym = m.group(2), m.group(3).strip()
        base = sym.split("+")[0].split()[0]
        if base in undef:
            imp_relocs += 1
            assert rtype == "IMAGE_REL_AMD64_REL32", f"FAIL import {base} reloc {rtype} != REL32"
            # Find section raw data containing file offset of this reloc record is easier via
            # mapping relAddr from section headers — done below in second pass.

    hdr = run("objdump", "-h", final)
    for line in hdr.splitlines():
        if line.strip().startswith(".bss"):
            raise SystemExit(f"FAIL .bss section still present: {line}")

    # Opcode check: every import REL32 site in final .o must target a pointer slot via indirect
    # addressing (FF 15 / FF 25 or REX 8B), never direct E8/E9 (which would jump into FunMap data).
    raw = Path(final).read_bytes()
    _, nsec_c, _, sptr, nsym_c, opth, _ = struct.unpack_from("<HHIIIHH", raw, 0)
    strt_c = sptr + nsym_c * 18
    for si in range(nsec_c):
        soff = 20 + opth + si * 40
        rptr_s = struct.unpack_from("<I", raw, soff + 20)[0]
        relptr_s = struct.unpack_from("<I", raw, soff + 24)[0]
        nrel_s = struct.unpack_from("<H", raw, soff + 32)[0]
        for ri in range(nrel_s):
            va, sidx, rtype = struct.unpack_from("<IIH", raw, relptr_s + ri * 10)
            sym_o = sptr + sidx * 18
            n1 = struct.unpack_from("<I", raw, sym_o)[0]
            if n1 == 0:
                o_str = struct.unpack_from("<I", raw, sym_o + 4)[0]
                sname = raw[strt_c + o_str: raw.index(b"\0", strt_c + o_str)].decode()
            else:
                sname = raw[sym_o:sym_o + 8].rstrip(b"\x00").decode()
            if sname in undef:
                pos = rptr_s + va
                b1, b2 = raw[pos - 2], raw[pos - 1]
                ok_ff = (b1 == 0xFF and b2 in (0x15, 0x25))
                ok_mov = (b1 == 0x8B)  # ModRM follows 8B; REX was b2 (0x48..0x4F)
                assert ok_ff or ok_mov, f"FAIL direct/indirect-unsafe import site for {sname} opcode bytes {b1:02x} {b2:02x}"

    size = Path(final).stat().st_size
    assert size < 8 * 1024 * 1024, f"FAIL size {size} >= 8 MiB MOP limit"
    print(f"AUDIT OK: {size} bytes, .bss materialized {bss_bytes} B, {len(undef)} imports, {imp_relocs} import relocs all REL32, T go present")


if __name__ == "__main__":
    main()
