import contextlib
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import validate_mods  # noqa: E402


def write_pack(root, rows):
    os.makedirs(os.path.join(root, "remap"))
    rp = os.path.join(root, "remap", "windows-6.1.4__macos-6.1.7.tsv.gz")
    with gzip.open(rp, "wt") as f:
        f.write("".join("\t".join(r) + "\n" for r in rows))
    json.dump({"builds": [{"build_key": k, "bitwig_version": v, "platform": p, "architecture": "x86_64"}
                          for k, p, v in (("windows-6.1.4", "windows", "6.1.4"), ("macos-6.1.7", "macos", "6.1.7"))]},
              open(os.path.join(root, "builds.json"), "w"))
    json.dump({"id": "t", "target_build_key": "macos-6.1.7",
               "file_sha256": {"remap/" + os.path.basename(rp): hashlib.sha256(open(rp, "rb").read()).hexdigest()}},
              open(os.path.join(root, "map.json"), "w"))


def write_mod(root, mid):
    d = os.path.join(root, mid)
    os.makedirs(d)
    json.dump({"mod": {"id": mid}, "built_against": {"bitwig_version": "6.1.4", "platform": "Windows", "architecture": "x86_64"},
               "targets": {"t1": {"kind": "method", "owner": "abc", "name": "a", "descriptor": "()V"}},
               "hooks": [{"target": "t1"}]}, open(os.path.join(d, "mod.json"), "w"))
    open(os.path.join(d, "uses.tsv"), "w").write("C\tabc\nF\tsub\tf\tI\tabc\n")


class ValidateModsTest(unittest.TestCase):
    def run_on(self, rows):
        tmp = tempfile.mkdtemp()
        write_pack(os.path.join(tmp, "pack"), rows)
        write_mod(os.path.join(tmp, "mods"), "m")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = validate_mods.main([os.path.join(tmp, "pack"), os.path.join(tmp, "mods")])
        return code, out.getvalue()

    def test_all_rows_present(self):
        code, out = self.run_on([("C", "abc", "xyz"), ("M", "abc", "a", "()V", "xyz", "b", "()V"),
                                 ("F", "abc", "f", "I", "xyz", "g", "I")])
        self.assertEqual(code, 0, out)

    def test_member_looked_up_under_declaring_class(self):
        code, out = self.run_on([("C", "abc", "xyz"), ("M", "abc", "a", "()V", "xyz", "b", "()V"),
                                 ("F", "sub", "f", "I", "xyz", "g", "I")])
        self.assertEqual(code, 1)
        self.assertIn("F abc f I", out)


if __name__ == "__main__":
    unittest.main()
