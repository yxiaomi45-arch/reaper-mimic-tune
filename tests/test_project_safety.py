import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import project_safety as ps
import melodyne_ara as ma


class Safety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "测试.rpp"
        self.media = self.root / "Media"
        self.media.mkdir()
        self.raw = self.media / "原声 1.wav"
        self.raw.write_bytes(b"original")
        self.data = ('<REAPER_PROJECT\r\n  <TRACK {abc}\r\n    <ITEM\r\n'
                     '      POSITION 1\r\n        FILE "Media\\原声 1.wav" 1\r\n    >\r\n  >\r\n>\r\n').encode()
        self.project.write_bytes(self.data)

    def test_backup_relocation(self):
        path = self.root / "制作记录" / "melodyne_bak_0123456789ab.rpp"
        path.parent.mkdir()
        path.write_bytes(self.data)
        out, count = ps.repair_legacy(path)
        self.assertEqual(count,1)
        self.assertEqual(path.read_bytes(),self.data)
        self.assertEqual(ps.rebase(out.read_bytes(),out.parent,self.root)[0],self.data)
        self.assertEqual(ps.repair_legacy(path),(out,1))

    def prepare_candidate(self):
        candidate = self.data.replace(b"POSITION 1", b"POSITION 2")
        (self.root / "disk.bin").write_bytes(self.data)
        (self.root / "candidate.bin").write_bytes(candidate)
        self.cancel = self.root / "cancel.flag"
        (self.root / "job.json").write_text(json.dumps(dict(
            project_rpp=str(self.project), cancel_file=str(self.cancel))))
        (self.root / "result.json").write_text(json.dumps(dict(
            ok=True, track_guid="{abc}", candidate_sha256=hashlib.sha256(candidate).hexdigest())))
        return candidate

    def test_cancel_and_changed_disk(self):
        self.prepare_candidate()
        self.cancel.touch()
        with self.assertRaises(RuntimeError):
            ps.publish(self.root)
        self.assertEqual(self.project.read_bytes(),self.data)
        self.cancel.unlink()
        self.project.write_bytes(b"new user save")
        with self.assertRaises(RuntimeError):
            ps.publish(self.root)
        self.assertEqual(self.project.read_bytes(),b"new user save")

    def test_commit(self):
        expected = self.prepare_candidate()
        ps.publish(self.root)
        self.assertEqual(self.project.read_bytes(),expected)

    def test_selection_and_manual_edits(self):
        class Archive:
            obj_meta = {1: ("MUAraAudioSource", None)}
            def elements(self,name): return [2,3,4,5]
            def has_field(self,oid,name): return name == "persistentID"
            def read_gnstring(self,oid): return "Media\\v.wav"
            def source_pitch_center(self,oid): return 6000
            def get(self,oid,name):
                return dict(startTime=oid, duration=1, persistentID=1, pitchCenter=6020 if oid == 4 else 6000)[name]
        s = dict(source_name="v.wav", pos=10, soffs=2, playrate=2, item_pitch=1,
                 left=10.1, right=11.9, existing_fx=True)
        self.assertEqual(ma.selected_note_times(Archive(),[s],10),{3:(.5,.5,100)})
        with self.assertRaises(ValueError):
            ma.selected_note_times(Archive(),[s,s],10)
