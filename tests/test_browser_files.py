import asyncio
import tempfile
import time
import unittest
from pathlib import Path

import pymupdf

from researchpilot.browser_files import matching_paths, find_native_pdf


class NativeChromeDownloadTest(unittest.TestCase):
    def make_pdf(self, path, title):
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((60, 80), title)
            pdf.save(path)

    def test_only_new_matching_verified_pdf(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            title = "Electrocoagulation fixture paper"
            self.make_pdf(directory / (title + ".pdf"), title)
            before = matching_paths(directory, title)
            started = time.time_ns()
            self.make_pdf(directory / "Unrelated.pdf", "Other paper")
            (directory / (title + " (1).pdf")).write_text("not a PDF")
            self.make_pdf(directory / (title + " (2).pdf"), "Different title")
            self.assertIsNone(asyncio.run(find_native_pdf(directory, title, before, started, timeout=0)))
            path = directory / (title + " (3).pdf")
            self.make_pdf(path, title)
            self.assertEqual(asyncio.run(find_native_pdf(directory, title, before, started, timeout=0)), path.read_bytes())
            self.make_pdf(directory / (title + " (4).pdf"), title)
            self.assertIsNone(asyncio.run(find_native_pdf(directory, title, before, started, timeout=0)))
            self.assertTrue(all(path.is_file() for path in before))
