"""Check jersey and pants mips in Show 23/24 GeneratedUniform.bin from a colored editor kit."""

import argparse
import struct
from pathlib import Path


def check(path: Path) -> bool:
    blob = path.read_bytes()
    for magic, slots, count_at, size_at, table, stride in (
        (b"IFF0TX00", 41, 28, 0x8C, 0xD0, 40),
        (b"TXSTPS4\0", 43, 24, 0x80, 0x100, 32),
    ):
        offset = blob.find(magic, 0x160, 0x180)
        if offset != -1:
            break
    else:
        raise ValueError("unknown generated uniform format")

    sizes = struct.unpack_from(f"<{slots}I", blob, len(blob) - 4 * slots)
    if offset + sum(sizes) != len(blob) - 4 * slots:
        raise ValueError("incomplete record area")
    expected = {b"jersey-color", b"pants-color"}
    seen = set()
    passed = True
    for size in sizes:
        if not size:
            continue
        rec = memoryview(blob)[offset:offset + size]
        offset += size
        if bytes(rec[:8]) != magic:
            raise ValueError("incorrect texture record signature")
        name = bytes(rec[48:112]).split(b"\0", 1)[0]
        if name not in expected:
            continue
        count, = struct.unpack_from("<I", rec, count_at)
        payload_size, = struct.unpack_from("<I", rec, size_at)
        start = len(rec) - payload_size
        if name in seen or count != 7 or start != table + count * stride:
            raise ValueError(f"unexpected mip table for {name!r}")
        seen.add(name)
        counts = []
        for level in range(count):
            begin, length = struct.unpack_from("<II", rec, table + level * stride)
            if not length or begin + length > payload_size:
                raise ValueError(f"invalid mip {level} for {name!r}")
            data = bytes(rec[start + begin:start + begin + length])
            counts.append(length - data.count(0))
        print(path, name.decode(), counts)
        passed &= all(counts)
    if seen != expected:
        raise ValueError("missing jersey or pants")
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    results = [check(path) for path in args.files]
    raise SystemExit(0 if all(results) else 1)
