"""Offline tests using generated ZIP bytes. Run with python3 -I contabo/test_compare_aar.py."""

import io
from pathlib import Path
import runpy
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo


COMPARATOR = Path(__file__).with_name("compare-aar.py").resolve()
EARLIER = (2020, 1, 1, 0, 0, 0)
LATER = (2021, 2, 3, 4, 5, 6)
MANIFEST = ("AndroidManifest.xml", b"<manifest/>")


class StreamingBuffer(io.BytesIO):
    def seek(self, offset, whence=io.SEEK_SET):
        raise io.UnsupportedOperation("seek")


def zipped(entries, timestamp=EARLIER, compression=ZIP_DEFLATED, extra=b"", streaming=False):
    output = StreamingBuffer() if streaming else io.BytesIO()
    with ZipFile(output, "w") as archive:
        for name, data in entries:
            info = name if isinstance(name, ZipInfo) else ZipInfo(name, timestamp)
            info.extra = extra
            archive.writestr(info, data, compress_type=compression)
    return output.getvalue()


class CompareAarTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.reference = Path(directory.name, "reference.aar")
        self.rebuilt = Path(directory.name, "rebuilt.aar")

    def run_comparator(self, reference, rebuilt):
        self.reference.write_bytes(reference)
        self.rebuilt.write_bytes(rebuilt)
        result = subprocess.run(
            [sys.executable, "-I", str(COMPARATOR), str(self.reference), str(self.rebuilt)],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(result.stderr, "")
        return result.returncode, result.stdout.splitlines()

    def assert_invalid(self, invalid, message):
        code, lines = self.run_comparator(zipped([MANIFEST]), invalid)
        self.assertEqual(code, 2)
        self.assertIn(message, lines[0])
        self.assertEqual(lines[-1], "AAR_DIFFERENT n=1")

    def test_timestamps_are_cosmetic_in_both_archives(self):
        old_jar = zipped([("sample/Class.class", b"class")], EARLIER)
        new_jar = zipped([("sample/Class.class", b"class")], LATER)
        reference = zipped([MANIFEST, ("classes.jar", old_jar)], EARLIER)
        rebuilt = zipped([MANIFEST, ("classes.jar", new_jar)], LATER)
        code, lines = self.run_comparator(reference, rebuilt)
        self.assertEqual(code, 0)
        self.assertIn('cosmetic AAR ZIP packing for "AndroidManifest.xml"', lines)
        self.assertIn('cosmetic classes.jar ZIP packing for "sample/Class.class"', lines)
        self.assertEqual(lines[-1], "AAR_SAME")

    def test_compression_order_and_extra_fields_are_cosmetic(self):
        entries = [MANIFEST, ("R.txt", b"resources")]
        reference = zipped(entries)
        rebuilt = zipped(list(reversed(entries)), compression=ZIP_STORED,
                         extra=struct.pack("<HH", 0xAAAA, 1) + b"x", streaming=True)
        code, lines = self.run_comparator(reference, rebuilt)
        self.assertEqual(code, 0)
        self.assertIn("cosmetic AAR ZIP entry order", lines)
        self.assertIn('cosmetic AAR ZIP packing for "R.txt"', lines)
        self.assertEqual(lines[-1], "AAR_SAME")

    def test_changed_class(self):
        reference = zipped([("classes.jar", zipped([("sample/Class.class", b"old")]))])
        rebuilt = zipped([("classes.jar", zipped([("sample/Class.class", b"new")]))])
        code, lines = self.run_comparator(reference, rebuilt)
        self.assertEqual(code, 1)
        self.assertTrue(lines[0].startswith('classes.jar changed "sample/Class.class": content'))
        self.assertEqual(lines[1:], ["AAR_DIFFERENT n=1"])

    def test_extra_entry(self):
        code, lines = self.run_comparator(zipped([MANIFEST]), zipped([MANIFEST, ("R.txt", b"")]))
        self.assertEqual(code, 1)
        self.assertEqual(lines, ['AAR extra entry "R.txt"', "AAR_DIFFERENT n=1"])

    def test_missing_entry(self):
        code, lines = self.run_comparator(zipped([MANIFEST, ("R.txt", b"")]), zipped([MANIFEST]))
        self.assertEqual(code, 1)
        self.assertEqual(lines, ['AAR missing entry "R.txt"', "AAR_DIFFERENT n=1"])

    def test_duplicate_entry(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = zipped([MANIFEST, MANIFEST])
        self.assert_invalid(duplicate, "duplicate entry")

    def test_traversal_and_absolute_names(self):
        for name in ("../outside", "sample/../outside", "/absolute", "sample\\..\\outside"):
            with self.subTest(name=name):
                self.assert_invalid(zipped([(name, b"")]), "unsafe entry name")

    def test_symlink_in_classes_jar(self):
        symlink = ZipInfo("sample/Link.class", EARLIER)
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.assert_invalid(zipped([("classes.jar", zipped([(symlink, b"other")]))]),
                            "invalid classes.jar: unsafe entry type")

    def test_trailing_data_in_classes_jar(self):
        jar = zipped([("sample/Class.class", b"class")])
        self.assert_invalid(zipped([("classes.jar", jar + b"opaque data")]), "invalid classes.jar")

    def test_nested_expanded_size_limit(self):
        self.rebuilt.write_bytes(zipped([("classes.jar", zipped([("sample/Class.class", b"x" * 4096)]))]))
        inspect = runpy.run_path(str(COMPARATOR))["inspect_aar"]
        with patch.dict(inspect.__globals__, MAX_EXPANDED_BYTES=512):
            with self.assertRaisesRegex(BadZipFile, "invalid classes.jar: archive exceeds its expanded size limit"):
                inspect(self.rebuilt)


if __name__ == "__main__":
    unittest.main()
