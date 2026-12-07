import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import imagegen


def sdxl_like(text="a photo of a fox"):
    """A workflow as ComfyUI exports it: no placeholders, a negative prompt, SaveImage output."""
    return {
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "model.safetensors"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["4", 1], "text": text}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["4", 1], "text": "blurry"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 832, "height": 1216, "batch_size": 1}},
        "3": {"class_type": "KSampler", "inputs": {"model": ["4", 0], "positive": ["6", 0], "negative": ["7", 0],
                                                    "latent_image": ["5", 0], "seed": 1, "steps": 20}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "x"}},
    }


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

    def test_parse_rejects_editor_format_with_a_fix(self):
        with self.assertRaisesRegex(ValueError, "Export \\(API\\)"):
            imagegen.parse_workflow({"nodes": [], "links": []})
        with self.assertRaises(ValueError):
            imagegen.parse_workflow("not json")
        self.assertEqual(imagegen.parse_workflow(json.dumps(sdxl_like())), sdxl_like())

    def test_finds_the_positive_prompt_without_a_placeholder(self):
        wf = sdxl_like()
        self.assertEqual(imagegen.prompt_targets(wf), [("6", "text")])
        graph, w, h = imagegen.fill(wf, "a cat", None, 42)
        self.assertEqual(graph["6"]["inputs"]["text"], "a cat")
        self.assertEqual(graph["7"]["inputs"]["text"], "blurry")      # negative untouched
        self.assertEqual(graph["3"]["inputs"]["seed"], 42)
        self.assertEqual((w, h), (832, 1216))                         # no shape: the workflow's own size
        self.assertEqual(wf["6"]["inputs"]["text"], "a photo of a fox")   # original not modified

    def test_placeholder_wins_and_keeps_surrounding_text(self):
        wf = sdxl_like("masterpiece, {{prompt}}, detailed")
        graph, _, _ = imagegen.fill(wf, "a cat", None, 1)
        self.assertEqual(graph["6"]["inputs"]["text"], "masterpiece, a cat, detailed")

    def test_shape_keeps_the_workflows_pixel_count(self):
        graph, w, h = imagegen.fill(sdxl_like(), "x", "landscape", 1)
        self.assertGreater(w, h)
        self.assertEqual((graph["5"]["inputs"]["width"], graph["5"]["inputs"]["height"]), (w, h))
        self.assertLess(abs(w * h - 832 * 1216) / (832 * 1216), 0.1)
        self.assertIn("shape", imagegen.tool_for(sdxl_like())["function"]["parameters"]["properties"])

    def test_no_prompt_found_explains_the_placeholder(self):
        wf = {"1": {"class_type": "Foo", "inputs": {"a": "x", "b": "y"}}}
        with self.assertRaisesRegex(ValueError, "\\{\\{prompt\\}\\}"):
            imagegen.fill(wf, "x", None, 1)
        self.assertNotIn("shape", imagegen.tool_for(wf)["function"]["parameters"]["properties"])

    def test_shipped_templates_are_valid(self):
        names = {t["id"] for t in imagegen.templates()}
        self.assertTrue(names)
        for t in imagegen.templates():
            self.assertTrue(imagegen.prompt_targets(t["workflow"]), t["id"])

    def test_file_inputs_list_installed_files(self):
        info = {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["a.safetensors", "b.ckpt"]]}}},
                "KSampler": {"input": {"required": {"sampler_name": [["euler", "dpmpp_2m"]]}}}}
        files = imagegen._file_inputs(sdxl_like(), info)
        self.assertEqual([(f["node"], f["input"], f["missing"]) for f in files], [("4", "ckpt_name", True)])


if __name__ == "__main__":
    unittest.main()
