"""Builds a CIRCUITPY drive image (FAT12) from a dict of {path: bytes}.

Standard library only, so it runs on any computer with Python 3. The layout
copies what CircuitPython creates when it formats its own drive.
"""
import struct

SECTOR = 512
ROOT_ENTRIES = 512
STAMP = ((0 << 11) | (0 << 5) | 0, ((2026 - 1980) << 9) | (1 << 5) | 1)  # fixed, so builds repeat
EOC = 0xFFF


def _checksum(short):
    total = 0
    for byte in short:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def _short_name(name, taken):
    """The 8.3 name stored beside the long one."""
    def clean(text):
        return "".join(c if c.isascii() and (c.isalnum() or c in "_-") else "_" for c in text.upper())

    stem, dot, ext = name.lstrip(".").rpartition(".")
    if not dot:
        stem, ext = ext, ""
    base, ext3 = clean(stem), clean(ext)[:3]
    exact = f"{base}.{ext}".rstrip(".").upper() == name.upper() and len(base) <= 8 and len(ext) <= 3
    for n in range(0 if exact else 1, 1000):
        tail = f"~{n}" if n else ""
        short = (base[: 8 - len(tail)] + tail).ljust(8).encode() + ext3.ljust(3).encode()
        if short not in taken:
            taken.add(short)
            return short
    raise ValueError(f"too many similar names: {name}")


def _entry(short, attr, cluster, size):
    return struct.pack("<11sBBBHHHHHHHI", short, attr, 0, 0, *STAMP, STAMP[1], 0, *STAMP, cluster, size)


def _entries(name, short, attr, cluster, size):
    """Long-name entries (last part first) followed by the short entry."""
    chars = name.encode("utf-16-le")
    if len(chars) % 26:
        chars += b"\0\0"
        chars += b"\xff" * (-len(chars) % 26)
    parts = [chars[i : i + 26] for i in range(0, len(chars), 26)]
    out = b""
    for number in range(len(parts), 0, -1):
        part = parts[number - 1]
        order = number | (0x40 if number == len(parts) else 0)
        out += struct.pack("<B10sBBB12sH4s", order, part[:10], 0x0F, 0, _checksum(short), part[10:22], 0, part[22:])
    return out + _entry(short, attr, cluster, size)


def build(files, size, label="CIRCUITPY"):
    """Return the bytes of a FAT drive of `size` bytes holding `files`.

    Paths use "/". A path ending in "/" makes an empty folder. The result stops
    after the last used cluster; the rest of the drive is free space.
    """
    total = size // SECTOR
    per_cluster = 1
    while total // per_cluster > 4085 - 32:  # FAT12 holds at most 4084 clusters
        per_cluster *= 2
    cluster_bytes = per_cluster * SECTOR
    root_sectors = ROOT_ENTRIES * 32 // SECTOR
    fat_sectors = -(-((total // per_cluster + 2) * 3 // 2 + 1) // SECTOR)
    data_start = 1 + fat_sectors + root_sectors
    clusters = (total - data_start) // per_cluster

    fat = {0: 0xFF8, 1: EOC}
    data = bytearray()

    def store(blob):
        if not blob:
            return 0
        count = -(-len(blob) // cluster_bytes)
        first = len(data) // cluster_bytes + 2
        if first + count > clusters + 2:
            raise ValueError("the files don't fit on the drive")
        data.extend(blob.ljust(count * cluster_bytes, b"\0"))
        for i in range(count):
            fat[first + i] = first + i + 1 if i + 1 < count else EOC
        return first

    tree = {}
    for path, blob in sorted(files.items()):
        *folders, leaf = path.split("/")
        node = tree
        for folder in folders:
            node = node.setdefault(folder, {})
        if leaf:
            node[leaf] = blob

    def write_folder(node, own, parent):
        """Return the folder's entries. Its own cluster number is needed for "."."""
        out = b""
        if parent is not None:
            out += _entry(b".".ljust(11), 0x10, own, 0) + _entry(b"..".ljust(11), 0x10, parent, 0)
        taken = set()
        for name, item in node.items():
            short = _short_name(name, taken)
            if isinstance(item, dict):
                # Reserve room first: children need this folder's cluster number.
                length = 64 + sum(32 * (1 + -(-len(n.encode("utf-16-le")) // 26)) for n in item)
                first = store(b"\0" * length)
                body = write_folder(item, first, own)
                start = (first - 2) * cluster_bytes
                data[start : start + len(body)] = body
                out += _entries(name, short, 0x10, first, 0)
            else:
                out += _entries(name, short, 0x20, store(item), len(item))
        return out

    root = _entry(label.encode().ljust(11), 0x08, 0, 0) + write_folder(tree, 0, None)
    if len(root) > ROOT_ENTRIES * 32:
        raise ValueError("too many files in the top folder")

    boot = struct.pack(
        "<3s8sHBHBHHBHHHIIBBBI11s8s",
        b"\xeb\xfe\x90", b"MSDOS5.0", SECTOR, per_cluster, 1, 1, ROOT_ENTRIES, total, 0xF8,
        fat_sectors, 63, 255, 1, 0, 0x80, 0, 0x29, 0x20261230, b"NO NAME    ", b"FAT12   ",
    ).ljust(510, b"\0") + b"\x55\xaa"

    table = bytearray(fat_sectors * SECTOR)
    for cluster, value in fat.items():
        at = cluster * 3 // 2
        pair = table[at] | table[at + 1] << 8
        pair = (pair & 0x000F) | value << 4 if cluster & 1 else (pair & 0xF000) | value
        table[at : at + 2] = pair.to_bytes(2, "little")

    return boot + bytes(table) + root.ljust(ROOT_ENTRIES * 32, b"\0") + bytes(data)
