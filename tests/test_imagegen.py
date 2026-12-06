import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import imagegen


class ImageGenTests(unittest.TestCase):
    def test_normalize_url(self):
        self.assertEqual(imagegen.normalize_url(" http://pc:8188/ "), "http://pc:8188")
        self.assertEqual(imagegen.normalize_url(""), "")
        for bad in ("pc:8188", "ftp://pc", "http://u:p@pc:8188", "http://pc:8188/?x=1"):
            with self.assertRaises(ValueError):
                imagegen.normalize_url(bad)

    def test_path_for_stays_in_the_users_folder(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(imagegen, "IMAGE_DIR", Path(d)):
            (Path(d) / "1").mkdir()
            (Path(d) / "1" / "abcdefghijkl.png").write_bytes(b"x")
            self.assertIsNotNone(imagegen.path_for(1, "abcdefghijkl.png"))
            self.assertIsNone(imagegen.path_for(2, "abcdefghijkl.png"))
            self.assertIsNone(imagegen.path_for(1, "../1/abcdefghijkl.png"))
            self.assertIsNone(imagegen.path_for(1, "missing12345.png"))

    def test_workflow_wires_the_prompt_and_size(self):
        wf = imagegen._workflow("a fox", 832, 1216, 7, {"model": "m", "text_encoder": "t", "vae": "v"})
        self.assertEqual(wf["5"]["inputs"]["text"], "a fox")
        self.assertEqual((wf["7"]["inputs"]["width"], wf["7"]["inputs"]["height"]), (832, 1216))
        self.assertEqual(wf["8"]["inputs"]["seed"], 7)
        self.assertEqual(wf["10"]["class_type"], "PreviewImage")


if __name__ == "__main__":
    unittest.main()
