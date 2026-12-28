"""Generate the version-specific patch diffs used by NVIDIA-Driver-Merger.

    make_version_diff.py [-o OUTPUT_DIR] PATH_TO_BINARY

PATH_TO_BINARY is `nv-kernel.o_binary` or `libnvidia-ml.so.<ver>`, located
inside a directory named `NVIDIA-Linux-x86_64-<ver>...`.

The patch set is picked from the driver's major version: each PatchSet in
TARGETS lists the majors it applies to (anything else is rejected).
"""

import argparse
import hashlib
import mmap
import re
import struct
import sys

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Callable


Pattern = tuple[int | None, ...]  # None = wildcard byte

VERSION_RE      = re.compile(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.])")

MAX_FUNC_SIZE   = 0x2000                # 8 KB
ENDBR64         = b"\xF3\x0F\x1E\xFA"
ANCHOR_VALUE    = b"\xCE\x59\xBA\x0E"   # only used to locate the functions holding some of the patterns below

# nv-kernel.o_binary
DEVID_ALLOWLIST_PATTERN = (0xF3, 0x0F, 0x1E, 0xFA, 0x41, 0x56, 0x41, 0x55, 0x53, 0x48, 0x83, 0xED, None)
#   vGPU 19 - 20 (major 580 - 595)
SKIP_CHECK_PATTERN_580  = (0x85, 0xC0, 0x0F, 0x85, 0x9D, 0x00, 0x00, 0x00)
FORCE_FLAG_PATTERN_580  = (0xC7, 0x45, 0x0C, 0x00, 0x00, 0x00, 0x00, 0xE9)
#   vGPU 21 (major 620)
FORCE_FLAG_PATTERN_620                      = (0x85, 0xC0, 0x74, 0x07, 0xC7, 0x45, 0x0C, 0x00, 0x00, 0x00, 0x00)
SKIP_VGPU_PROFILE_DEVID_CHECK_PATTERN_620   = (0x39, 0xC8, 0x0F, 0x85, 0x18, 0x05, 0x00, 0x00)

# libnvidia-ml.so.<ver>
#   major 580 -> 595
NVML_VERSION_PATTERN_580    = (0x48, 0x8B, 0xB5, 0xC8, 0xFE, 0xFF, 0xFF)
NVML_DEBUG_PATTERN_580      = (0x4C, 0x8B, 0xAD, 0xC8, 0xFE, 0xFF, 0xFF)
PROCINFO_JUMP_PATTERN_580   = (0x74, 0x27, 0xC7, 0x03, 0x01, 0x00, 0x00, 0x00, 0x41, 0xC7, 0x45, 0x00, 0x82, 0xA0, 0x00, 0x00)
#   major 620+
NVML_VERSION_PATTERN_620    = (0x48, 0x8B, 0xB5, 0xB8, 0xFE, 0xFF, 0xFF, 0xBA)
NVML_DEBUG_PATTERN_620      = (0x4C, 0x8B, 0xAD, 0xB8, 0xFE, 0xFF, 0xFF)
PROCINFO_JUMP_PATTERN_620   = (0x74, 0x37, 0x41, 0xC7, 0x45, 0x00, 0x01, 0x00, 0x00, 0x00, 0x41, 0xC7, 0x06, 0x82, 0xA0, 0x00, 0x00)


def sha256_hex(mm: mmap.mmap) -> str:
    return hashlib.sha256(mm).hexdigest()

def extract_driver_version(path: Path) -> str:
    versions = {
        v
        for part in path.parts
        if part.startswith("NVIDIA-Linux-x86_64-")
        for v in VERSION_RE.findall(part)
    }

    if len(versions) != 1:
        raise ValueError(f"unable to get the driver version from the path (expected 1, found {sorted(versions) or 'none'})")
    return versions.pop()

def fmt_pattern(pattern: Pattern) -> str:
    return " ".join("??" if byte is None else f"{byte:02X}" for byte in pattern)

def compile_pattern(pattern: Pattern) -> re.Pattern[bytes]:
    if not pattern:
        raise ValueError("empty pattern")

    return re.compile(
        b"".join(b"." if byte is None else re.escape(bytes([byte])) for byte in pattern),
        re.DOTALL
    )

def expect_one(offsets, pattern: Pattern, max_reported: int = 10) -> int:
    offsets = sorted(set(offsets))
    if len(offsets) != 1:
        shown = ", ".join(f"0x{o:X}" for o in offsets[:max_reported])
        more = " ..." if len(offsets) > max_reported else ""
        raise ValueError(
            f"expected exactly 1 match for [{fmt_pattern(pattern)}], got {len(offsets)}"
            + (f": {shown}{more}" if offsets else "")
        )
    return offsets[0]

def find_unique_pattern(mm: mmap.mmap, pattern: Pattern, max_reported: int = 10) -> int:
    """Search the whole file; `None` in the pattern is a wildcard."""
    regex = compile_pattern(pattern)

    offsets = []
    pos = 0
    while len(offsets) <= max_reported and (match := regex.search(mm, pos)):
        offsets.append(match.start())
        pos = match.start() + 1
    return expect_one(offsets, pattern, max_reported)

def find_func_bounds(mm: mmap.mmap, offset: int) -> tuple[int, int] | None:
    start = mm.rfind(ENDBR64, max(0, offset - MAX_FUNC_SIZE), offset)
    if start < 0:
        return None

    end = mm.find(ENDBR64, start + 4, start + MAX_FUNC_SIZE)
    return (start, end) if end >= 0 else None

def find_in_anchored_funcs(mm: mmap.mmap, pattern: Pattern) -> int:
    """Search only inside the functions that contain ANCHOR_VALUE; `None` is a wildcard."""
    regex = compile_pattern(pattern)

    funcs = set()
    pos = mm.find(ANCHOR_VALUE)
    while pos != -1:
        if (bounds := find_func_bounds(mm, pos)):
            funcs.add(bounds)
        pos = mm.find(ANCHOR_VALUE, pos + 1)

    hits = set()
    for start, end in funcs:
        pos = start
        while (match := regex.search(mm, pos, end)):
            hits.add(match.start())
            pos = match.start() + 1

    return expect_one(hits, pattern)

@dataclass
class Context:
    mm: mmap.mmap
    version: str

    @cached_property
    def load_segments(self) -> list[tuple[int, int, int]]:
        """PT_LOAD segments as (p_offset, p_filesz, p_vaddr)."""
        mm = self.mm
        if len(mm) < 0x40:
            raise ValueError("file too small to contain an ELF64 header")
        if mm[:4] != b"\x7fELF" or mm[4] != 2 or mm[5] != 1:
            raise ValueError("expected an ELF64 little-endian file")

        (e_phoff,) = struct.unpack_from("<Q", mm, 0x20)
        e_phentsize, e_phnum = struct.unpack_from("<HH", mm, 0x36)
        if e_phentsize != 56:
            raise ValueError("invalid ELF64 program header entry size")

        segments = []
        for i in range(e_phnum):
            p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from("<IIQQQQ", mm, e_phoff + i * e_phentsize)
            if p_type == 1: # PT_LOAD
                segments.append((p_offset, p_filesz, p_vaddr))
        return segments

    def vaddr(self, offset: int) -> int:
        for p_offset, p_filesz, p_vaddr in self.load_segments:
            if p_offset <= offset < p_offset + p_filesz:
                return p_vaddr + (offset - p_offset)
        raise ValueError(f"file offset 0x{offset:X} is not inside any PT_LOAD segment")

    @cached_property
    def version_str_offset(self) -> int:
        # leading \x00 excludes the "<NVML_API_VERSION>.<ver>" string
        needle = b"\x00" + self.version.encode("ascii") + b"\x00"

        offset = self.mm.find(needle)
        if offset < 0:
            raise ValueError(f"string {self.version!r} not found inside the binary")

        if self.mm.find(needle, offset + 1) != -1:
            raise ValueError(f"string {self.version!r} is not unique inside the binary")

        return offset + 1   # skip the first 0x00

def mov_to_lea_version(ctx: Context, offset: int) -> Pattern:
    """`mov r64, [reg+disp32]` -> `lea r64, [rip+disp32]` pointing at the version string."""
    insn = bytes(ctx.mm[offset:offset + 7])
    if len(insn) != 7 or insn[1] != 0x8B or not (0x40 <= insn[0] <= 0x4F):
        raise ValueError(f"offset 0x{offset:X}: expected 'mov r64, [reg+disp32]' (7 bytes), got {insn.hex(' ')}")
    modrm = insn[2]
    if (modrm >> 6) != 0b10 or (modrm & 0b111) == 0b100:
        raise ValueError(f"offset 0x{offset:X}: expected ModRM mod=10 without SIB (simple disp32)")

    # RIP-relative displacement is computed in virtual addresses, not file offsets
    disp = ctx.vaddr(ctx.version_str_offset) - (ctx.vaddr(offset) + 7)
    rex = insn[0] & 0xFC
    modrm = (modrm & 0x38) | 0x05
    return (rex, 0x8D, modrm, *disp.to_bytes(4, "little", signed=True))

@dataclass(frozen=True)
class Patch:
    pattern: Pattern
    replacement: Pattern | Callable[[Context, int], Pattern]    # bytes or a builder
    comment: str = ""
    locate: Callable[[mmap.mmap, Pattern], int] = find_unique_pattern

@dataclass(frozen=True)
class PatchSet:
    majors: tuple[int, ...]
    patches: tuple[Patch, ...]

@dataclass(frozen=True)
class Target:
    filename: str   # input file name
    output: str     # output diff name
    patch_sets: tuple[PatchSet, ...]

    def patches_for(self, version: str) -> tuple[Patch, ...]:
        major = int(version.split(".", 1)[0])
        for ps in self.patch_sets:
            if major in ps.majors:
                return ps.patches
        supported = sorted(m for ps in self.patch_sets for m in ps.majors)
        raise ValueError(f"unsupported driver major {major} (supported: {', '.join(map(str, supported))})")

DEVID_ALLOWLIST_PATCH = Patch(
    DEVID_ALLOWLIST_PATTERN,
    (None, None, None, None, 0xB8, 0x01, 0x00, 0x00, 0x00, 0xC3, 0x90, 0x90, 0x90),
    comment=(
        "# The function with the signature \"F3 0F 1E FA 41 56 41 55 53 48 83 ED ??\"\n"
        "# white-lists device IDs to support. Unconditionally return TRUE instead."
    )
)

def nvml_patches(version_pattern: Pattern, debug_pattern: Pattern, procinfo_pattern: Pattern) -> tuple[Patch, ...]:
    return (
        Patch(
            version_pattern,
            mov_to_lea_version,
            comment=(
                "# Unconditionally return the NVML's version as the driver version, making merged builds work.\n"
                "# Patch: make `strncpy(g_driverVersion, ..., 31)` copy the hardcoded\n"
                "# version string instead of the one returned by the RM."
            )
        ),
        Patch(
            debug_pattern,
            mov_to_lea_version,
            comment=(
                "# Cosmetic: make the DEBUG log print the same hardcoded version string.\n"
                "# Only visible when running with `__NVML_DBG_LVL=DEBUG`."
            )
        ),
        Patch(
            procinfo_pattern,
            (0xEB,),
            comment=(
                "# From: NULLderef <NULLderef@localhost.localdomain>\n"
                "# Subject: [PATCH] fix nvidia-smi process list in merged driver\n"
                "#\n"
                "# Identify `cConvertNvmlProcessInfoModeToRmId` using the debug strings,\n"
                "# and skip the code block that returns `*a5 = 1`, `*a4 = 0xA082`."
            )
        )
    )

TARGETS = (
    Target(
        filename="nv-kernel.o_binary",
        output="blob-{ver}.diff",
        patch_sets=(
            PatchSet((580, 595), (
                DEVID_ALLOWLIST_PATCH,
                Patch(
                    SKIP_CHECK_PATTERN_580,
                    (0xE9, 0xA0, 0x00, 0x00, 0x00, 0x90, 0x90, 0x90),
                    locate=find_in_anchored_funcs
                ),
                Patch(
                    FORCE_FLAG_PATTERN_580,
                    (None, None, None, 0x01, None, None, None),
                    locate=find_in_anchored_funcs
                )
            )),
            PatchSet((620,), (
                DEVID_ALLOWLIST_PATCH,
                Patch(
                    FORCE_FLAG_PATTERN_620,
                    (None, None, 0x90, 0x90, None, None, None, 0x01, None, None, None),
                    locate=find_in_anchored_funcs
                ),
                Patch(
                    SKIP_VGPU_PROFILE_DEVID_CHECK_PATTERN_620,
                    (None, None, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90),
                    comment=(
                        "# `nvidia-vgpud` lists the vGPU profiles compatible with the GPU and passes them to the\n"
                        "# kernel driver. Starting from driver 620 the kernel driver also checks the GPU's device ID\n"
                        "# against the profile being loaded (`cmp eax, ecx; jnz`).\n"
                        "# NOP the `jnz` so the check always passes and profiles listed for a spoofed device ID work."
                    )
                )
            ))
        )
    ),
    Target(
        filename="libnvidia-ml.so.{ver}",
        output="libnvidia-ml.so.{ver}.diff",
        patch_sets=(
            PatchSet((580, 595), nvml_patches(NVML_VERSION_PATTERN_580, NVML_DEBUG_PATTERN_580, PROCINFO_JUMP_PATTERN_580)),
            PatchSet((620,), nvml_patches(NVML_VERSION_PATTERN_620, NVML_DEBUG_PATTERN_620, PROCINFO_JUMP_PATTERN_620))
        )
    )
)

def pick_target(filename: str, version: str) -> Target:
    for target in TARGETS:
        if target.filename.format(ver=version) == filename:
            return target
    raise ValueError(f"unknown file to patch: {filename}")

@dataclass
class Resolved:
    patch: Patch
    offset: int
    old: bytes
    new: Pattern

    def lines(self) -> str:
        return "\n".join(
            f"{self.offset + index:08X}: {old:02X} {new:02X}"
            for index, (old, new) in enumerate(zip(self.old, self.new))
            if new is not None
        )

def resolve(ctx: Context, patch: Patch) -> Resolved:
    offset = patch.locate(ctx.mm, patch.pattern)

    new = patch.replacement(ctx, offset) if callable(patch.replacement) else patch.replacement
    if not new:
        raise ValueError(f"offset 0x{offset:X}: empty replacement")
    if any(byte is not None and not 0 <= byte <= 0xFF for byte in new):
        raise ValueError(f"offset 0x{offset:X}: replacement byte out of range")

    old = bytes(ctx.mm[offset:offset + len(new)])
    if len(old) != len(new):
        raise ValueError(f"offset 0x{offset:X}: replacement exceeds file size")

    return Resolved(patch, offset, old, new)

def check_no_overlap(items: tuple[Resolved, ...]) -> None:
    # only the bytes a patch really changes count: `None` positions are left untouched
    written: set[int] = set()
    for i in items:
        offsets = {i.offset + index for index, byte in enumerate(i.new) if byte is not None}
        if (clash := written & offsets):
            raise ValueError(f"overlapping patches at 0x{min(clash):X}")
        written |= offsets

def apply(mm: mmap.mmap, r: Resolved) -> None:
    for index, byte in enumerate(r.new):
        if byte is not None:
            mm[r.offset + index] = byte

def generate_diff(mm: mmap.mmap, target: Target, version: str) -> str:
    ctx = Context(mm, version)
    hash_before = sha256_hex(mm)

    # phase 1: every search runs on the original file, so patch order never matters
    resolved = tuple(resolve(ctx, p) for p in target.patches_for(version))
    check_no_overlap(resolved)

    # phase 2: apply on the in-memory copy
    for r in resolved:
        apply(mm, r)

    out = [f"{hash_before}\n"]
    for r in resolved:
        out.append("\n" + (r.patch.comment + "\n" if r.patch.comment else "") + r.lines() + "\n")
    out.append(f"\n{sha256_hex(mm)}\n")

    return "".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", type=Path, help="nv-kernel.o_binary or libnvidia-ml.so.<ver>")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path.cwd(), help="where to write the diff (default: current directory)")

    args = parser.parse_args()
    binary = args.binary.absolute()
    if not binary.is_file():
        parser.error(f"no such file: {binary}")

    try:
        version = extract_driver_version(binary)
        target = pick_target(binary.name, version)
        with open(binary, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY) as mm:
            text = generate_diff(mm, target, version)
    except (ValueError, struct.error, OverflowError) as e:
        sys.exit(f"[ERROR] {e}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.output_dir / target.output.format(ver=version)
    out_path.write_text(text)
    print(f"DONE -> {out_path}")

if __name__ == "__main__":
    main()
