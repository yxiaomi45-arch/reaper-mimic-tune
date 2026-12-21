"""Synthetic checks for the two editable workflows. No DAW or VST required."""
import base64
import re
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from test_mimic_tune import make_melody_pair, mt, np
import melodyne_ara as ma


class EditableTest(unittest.TestCase):
    def test_open_project(self):
        target, ref, *_ = make_melody_pair()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "试听片段.rpp"
            mt.build_editable_opentune_project(target, ref, mt.FS, path)
            data = path.read_text(encoding="utf-8")
            self.assertEqual(data.count("  <TRACK "), 3)
            self.assertNotIn("__source__", data)
            payload = base64.b64decode(re.search(r"<BIN\n(.*?)    >", data, re.S)[1])
            xml = ElementTree.fromstring(payload[payload.index(b"<?xml"):].rstrip(b"\0"))
            self.assertEqual(xml.find("SourceWindow").get("sourcePersistentId"), "Media\\试听片段_干声.wav")
            self.assertTrue(xml.findall("EditableContent/PitchCorrectionSegment"))
            self.assertTrue(xml.findall("EditableContent/Note"))

    def test_melodyne_template(self):
        shell = ma.build_melodyne_shell_rpp("Media\\source.wav", 2)
        self.assertIn("Melodyne.vst3", shell)
        self.assertIn("<TAKEFX", shell)

    def test_melodyne_pitch(self):
        class Archive:
            def elements(self, source_name=None):
                return [1]

            def get(self, oid, name):
                return {"startTime": 0.1, "duration": 0.8}[name]

            def source_pitch_center(self, oid):
                return 5950

            def set_note_pitch(self, oid, pitch, drift_factor):
                self.pitch = pitch

        archive = Archive()
        stats = ma.apply_imitation_to_melodyne_archive(
            archive, np.arange(100) / 100, np.full(100, 60.0),
            np.ones(100, dtype=bool), strength=0.8,
        )
        self.assertEqual(archive.pitch, 5990)
        self.assertEqual(stats["melodyne_ref_edited"], 1)
