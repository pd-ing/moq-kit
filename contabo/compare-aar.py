#!/usr/bin/env python3
"""Compare AAR contents without extracting either archive."""

import argparse
from bisect import bisect_left
import csv
import hashlib
import io
import json
from pathlib import Path
import stat
import struct
from typing import NamedTuple, Optional
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib


MAX_AAR_BYTES = 128 * 1024**2
MAX_CLASSES_JAR_BYTES = 64 * 1024**2
MAX_EXPANDED_BYTES = 256 * 1024**2
MAX_DIRECTORY_BYTES = 16 * 1024**2
MAX_ENTRIES = 16_384
READ_SIZE = 32 * 1024
END_RECORD = struct.Struct("<4s4H2LH")
LOCAL_HEADER = struct.Struct("<4s5H3L2H")
DATA_DESCRIPTOR = struct.Struct("<3L")


class Entry(NamedTuple):
    size: int
    crc: int
    sha256: str
    compressed_sha256: str
    attributes: tuple
    packing: tuple


class Archive(NamedTuple):
    entries: dict
    classes: Optional["Archive"]
    local_order: tuple
    comment: bytes


def quoted(name):
    return json.dumps(name, ensure_ascii=True)


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise BadZipFile("truncated ZIP record")
    return data


def central_directory(stream, archive_limit):
    file_size = stream.seek(0, io.SEEK_END)
    if file_size > archive_limit:
        raise BadZipFile("archive exceeds its size limit")

    tail_start = max(0, file_size - END_RECORD.size - 65535)
    stream.seek(tail_start)
    tail = stream.read()
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < END_RECORD.size:
        raise BadZipFile("missing ZIP end record")
    _, disk, central_disk, disk_entries, count, size, start, comment_size = (
        END_RECORD.unpack_from(tail, end)
    )
    if (
        disk or central_disk or disk_entries != count
        or count > MAX_ENTRIES or size > MAX_DIRECTORY_BYTES
        or end + END_RECORD.size + comment_size != len(tail)
        or start + size != tail_start + end
    ):
        raise BadZipFile("unsupported or inconsistent ZIP directory layout")

    # Count the physical directory records before handing them to ZipFile.
    stream.seek(start)
    for _ in range(count):
        header = read_exact(stream, 46)
        name_size, extra_size, entry_comment_size, entry_disk = struct.unpack_from(
            "<4H", header, 28
        )
        record_end = stream.tell() + name_size + extra_size + entry_comment_size
        if header[:4] != b"PK\x01\x02" or entry_disk or record_end > start + size:
            raise BadZipFile("invalid ZIP directory record")
        stream.seek(record_end)
    if stream.tell() != start + size:
        raise BadZipFile("inconsistent ZIP directory record count")
    return start, count


def validate_extra_paths(extra, name):
    # Some ZIP readers use the Unicode Path extra field as the entry name.
    offset = 0
    while offset + 4 <= len(extra):
        tag, size = struct.unpack_from("<2H", extra, offset)
        offset += 4
        field = extra[offset:offset + size]
        if len(field) != size:
            raise BadZipFile(f"invalid ZIP extra field for {quoted(name)}")
        if tag == 0x7075 and (
            len(field) < 5 or field[0] != 1 or field[5:].decode("utf-8") != name
        ):
            raise BadZipFile(f"conflicting ZIP Unicode path for {quoted(name)}")
        offset += size


def validate_entries(infos, allow_classes):
    names = set()
    files = set()
    expanded = 0
    for info in infos:
        name = info.orig_filename
        parts = name.removesuffix("/").split("/")
        if (
            name != info.filename or "\\" in name or ":" in name
            or any(not part or part.endswith((".", " ")) for part in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise BadZipFile(f"unsafe entry name {quoted(name)}")
        if name in names:
            raise BadZipFile(f"duplicate entry {quoted(name)}")
        names.add(name)
        validate_extra_paths(info.extra, name)

        kind = stat.S_IFMT(info.external_attr >> 16)
        directory = info.is_dir()
        if kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
            raise BadZipFile(f"unsafe entry type {quoted(name)}")
        if directory and info.file_size:
            raise BadZipFile(f"directory has data {quoted(name)}")
        if not directory:
            files.add(name)

        expanded += info.file_size
        if expanded > MAX_EXPANDED_BYTES:
            raise BadZipFile("archive exceeds its expanded size limit")
        if allow_classes and name == "classes.jar" and info.file_size > MAX_CLASSES_JAR_BYTES:
            raise BadZipFile("classes.jar exceeds its size limit")

    ordered_names = sorted(names)
    for name in sorted(files):
        prefix = name + "/"
        index = bisect_left(ordered_names, prefix)
        if index < len(ordered_names) and ordered_names[index].startswith(prefix):
            raise BadZipFile(f"entry is both file and directory {quoted(name)}")


def read_entry(stream, info, end, jar):
    if stream.tell() != info.header_offset:
        raise BadZipFile("unlisted data or overlapping ZIP entries")

    local = LOCAL_HEADER.unpack(read_exact(stream, LOCAL_HEADER.size))
    magic, version, flags, method, time, date, crc, compressed, size, name_size, extra_size = local
    encoding = "utf-8" if flags & 0x800 else "cp437"
    name = read_exact(stream, name_size).decode(encoding)
    extra = read_exact(stream, extra_size)
    descriptor = bool(flags & 8)
    allowed_flags = 0x808 | (6 if method == ZIP_DEFLATED else 0)
    if (
        magic != b"PK\x03\x04" or name != info.orig_filename or flags != info.flag_bits
        or flags & ~allowed_flags or method != info.compress_type
        or method not in (ZIP_STORED, ZIP_DEFLATED)
    ):
        raise BadZipFile(f"unsupported or inconsistent local header for {quoted(info.filename)}")
    validate_extra_paths(extra, name)

    central_values = (info.CRC, info.compress_size, info.file_size)
    for local_value, central_value in zip((crc, compressed, size), central_values):
        if local_value != central_value and (not descriptor or local_value != 0):
            raise BadZipFile(f"inconsistent local sizes or CRC for {quoted(info.filename)}")
    payload_end = stream.tell() + info.compress_size
    if payload_end > end:
        raise BadZipFile(f"overlapping ZIP data for {quoted(info.filename)}")

    content = hashlib.sha256()
    packed = hashlib.sha256()
    checksum = 0
    size_read = 0
    decompressor = zlib.decompressobj(-15) if method == ZIP_DEFLATED else None
    while stream.tell() < payload_end:
        block = read_exact(stream, min(READ_SIZE, payload_end - stream.tell()))
        packed.update(block)
        if decompressor is not None:
            block = decompressor.decompress(block, info.file_size - size_read + 1)
            if decompressor.unused_data:
                raise BadZipFile(f"unused compressed data for {quoted(info.filename)}")
        size_read += len(block)
        if size_read > info.file_size:
            raise BadZipFile(f"entry exceeds its declared size {quoted(info.filename)}")
        checksum = zlib.crc32(block, checksum)
        content.update(block)
        if jar is not None:
            jar.write(block)

    if (
        size_read != info.file_size or checksum != info.CRC
        or (decompressor is not None and not decompressor.eof)
    ):
        raise BadZipFile(f"entry size, CRC, or compression mismatch for {quoted(info.filename)}")

    remaining = end - stream.tell()
    descriptor_signature = b""
    if descriptor and remaining == DATA_DESCRIPTOR.size + 4:
        descriptor_signature = b"PK\x07\x08"
    expected = descriptor_signature + DATA_DESCRIPTOR.pack(*central_values) if descriptor else b""
    if remaining != len(expected) or read_exact(stream, remaining) != expected:
        raise BadZipFile(f"unlisted data or invalid ZIP descriptor for {quoted(info.filename)}")

    return Entry(
        size_read, checksum, content.hexdigest(), packed.hexdigest(),
        (info.external_attr, info.internal_attr, info.comment),
        (method, flags, version, time, date, extra, info.date_time, info.extra,
         info.create_system, info.create_version, info.extract_version, info.reserved,
         descriptor_signature),
    )


def inspect_zip(stream, archive_limit, allow_classes=False):
    start, count = central_directory(stream, archive_limit)
    with ZipFile(stream) as archive:
        infos = archive.infolist()
        if len(infos) != count:
            raise BadZipFile("inconsistent ZIP entry count")
        validate_entries(infos, allow_classes)
        local_order = sorted(infos, key=lambda info: info.header_offset)
        offsets = [info.header_offset for info in local_order] + [start]
        entries = {}
        classes = None
        stream.seek(0)
        for info, end in zip(local_order, offsets[1:]):
            if allow_classes and info.filename == "classes.jar":
                with io.BytesIO() as jar:
                    entries[info.filename] = read_entry(stream, info, end, jar)
                    try:
                        classes = inspect_zip(jar, MAX_CLASSES_JAR_BYTES)
                    except (BadZipFile, UnicodeError, zlib.error) as error:
                        raise BadZipFile(f"invalid classes.jar: {error}") from error
            else:
                entries[info.filename] = read_entry(stream, info, end, None)
        if stream.tell() != start:
            raise BadZipFile("unlisted ZIP data before the central directory")
        return Archive(
            {info.filename: entries[info.filename] for info in infos},
            classes,
            tuple(entries),
            archive.comment,
        )


def inspect_aar(path: Path) -> Archive:
    with path.open("rb") as stream:
        return inspect_zip(stream, MAX_AAR_BYTES, allow_classes=True)


def write_listing(aar_path: Path, output: Path) -> None:
    archive = inspect_aar(aar_path)
    if archive.classes is None:
        raise BadZipFile("missing classes.jar in rebuilt AAR")
    classes = [name for name in sorted(archive.classes.entries) if name.endswith(".class")]
    if not classes:
        raise BadZipFile("missing .class entries in rebuilt classes.jar")
    with output.open("w", encoding="utf-8", newline="") as stream:
        rows = csv.writer(stream, delimiter="\t", lineterminator="\n")
        rows.writerow(("scope", "name", "size", "crc32", "sha256"))
        for name, entry in sorted(archive.entries.items()):
            rows.writerow(("aar", name, entry.size, f"{entry.crc:08x}", entry.sha256))
        for name in classes:
            rows.writerow(("class", name, "", "", archive.classes.entries[name].sha256))


def compare(reference, rebuilt, scope):
    count = 0
    old_names = reference.entries.keys()
    new_names = rebuilt.entries.keys()
    common = old_names & new_names
    for name in sorted(old_names - new_names):
        print(f"{scope} missing entry {quoted(name)}")
        count += 1
    for name in sorted(new_names - old_names):
        print(f"{scope} extra entry {quoted(name)}")
        count += 1

    if reference.comment != rebuilt.comment:
        print(f"{scope} changed ZIP comment")
        count += 1

    for old_order, new_order in (
        (old_names, new_names), (reference.local_order, rebuilt.local_order),
    ):
        if [name for name in old_order if name in common] != [name for name in new_order if name in common]:
            print(f"cosmetic {scope} ZIP entry order")
            break

    for name in sorted(common):
        old = reference.entries[name]
        new = rebuilt.entries[name]
        changed = []
        is_classes = name == "classes.jar" and reference.classes is not None
        if is_classes:
            count += compare(reference.classes, rebuilt.classes, "classes.jar")
        elif old.sha256 != new.sha256:
            changed.append(f"content ({old.sha256} -> {new.sha256})")
        if old.attributes != new.attributes:
            changed.append("ZIP attributes or entry comment")
        if changed:
            print(f"{scope} changed {quoted(name)}: {', '.join(changed)}")
            count += 1
        if old.packing != new.packing or (
            old.sha256 == new.sha256 and old.compressed_sha256 != new.compressed_sha256
        ):
            print(f"cosmetic {scope} ZIP packing for {quoted(name)}")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("rebuilt", type=Path)
    args = parser.parse_args()

    archives = []
    for label, path in (("reference", args.reference), ("rebuilt", args.rebuilt)):
        try:
            archives.append(inspect_aar(path))
        except (BadZipFile, OSError, UnicodeError, zlib.error) as error:
            print(f"invalid {label} AAR: {quoted(str(error))}")
            print("AAR_DIFFERENT n=1")
            return 2

    count = compare(*archives, "AAR")
    if count:
        print(f"AAR_DIFFERENT n={count}")
        return 1
    print("AAR_SAME")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
