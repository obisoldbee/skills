"""Regression cases for the effective PDF document information dictionary."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import manifest_contract as contract


def first_revision():
    data = bytearray(b"%PDF-1.4\n%" + b"x" * 5300 + b"\n")
    offsets = [0]
    for number, body in enumerate((
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] >>",
        b"<< /Title (First title) /DOI (10.1000/first) >>",
    ), 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size 5 /Root 1 0 R /Info 4 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(data), xref


def append_revision(data, previous, body, *, use_object=4, include_info=True, free=False):
    offset = len(data)
    obj = f"{use_object} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = offset + len(obj)
    entry = b"0000000000 00001 f \n" if free else f"{offset:010d} 00000 n \n".encode()
    info = " /Info 4 0 R" if include_info else ""
    trailer = f"trailer\n<< /Size 6 /Root 1 0 R{info} /Prev {previous} >>\nstartxref\n{xref}\n%%EOF\n"
    return data + obj + f"xref\n{use_object} 1\n".encode() + entry + trailer.encode(), xref


def matches(data, **row):
    return contract._identity_matches(row, data)[0]


class DocumentInfoRevisionsTest(unittest.TestCase):
    def test_incremental_save_resolves_active_object_even_across_sparse_xref(self):
        original, xref = first_revision()
        revised, xref = append_revision(
            original, xref, b"<< /Title (Current title) /DOI (10.1000/current) >>")
        last, _ = append_revision(revised, xref, b"<< /Unrelated true >>", use_object=5)
        self.assertTrue(matches(original, title="First title", doi="10.1000/first"))
        for data in (revised, last):
            self.assertTrue(matches(data, title="Current title", doi="10.1000/current"))
            self.assertFalse(matches(data, title="First title", doi="10.1000/first"))
            self.assertFalse(matches(data, title="Current title", doi="10.1000/first"))

    def test_inherited_reference_and_inactive_or_unresolvable_entries(self):
        original, xref = first_revision()
        revised, _ = append_revision(original, xref, b"<< /Title (New title) >>", include_info=False)
        self.assertTrue(matches(revised, title="New title"))
        deleted, _ = append_revision(original, xref, b"<< >>", free=True)
        self.assertFalse(matches(deleted, title="First title"))
        invalid = re.sub(rb"startxref\n\d+\n%%EOF\n\Z", b"startxref\n1\n%%EOF\n", original)
        self.assertFalse(matches(invalid, doi="10.1000/first"))
