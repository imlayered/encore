"""Image generation through a ComfyUI server running Z-Image Turbo."""
import asyncio
import base64
import random
import re
import secrets
import time
from urllib.parse import urlsplit

import httpx

from . import db, providers

IMAGE_DIR = db.ROOT / "data" / "images"
NAME = re.compile(r"[A-Za-z0-9_-]{8,40}\.png")

# Comfy-Org/Z-Image-Turbo files; the first file of each kind that the server has is used.
MODELS = ("z_image_turbo_nvfp4.safetensors", "z_image_turbo_int8_convrot.safetensors", "z_image_turbo_bf16.safetensors")
TEXT_ENCODERS = ("qwen_3_4b_fp8_mixed.safetensors", "qwen_3_4b_fp4_mixed.safetensors", "qwen_3_4b.safetensors")
VAES = ("ae.safetensors",)
SIZES = {"square": (1024, 1024), "portrait": (832, 1216), "landscape": (1216, 832), "wide": (1344, 768), "tall": (768, 1344)}
STEPS = 8

TOOL = {"type": "function", "function": {
    "name": "generate_image",
    "description": "Create an image from a text description. The image is shown to the user under your reply.",
    "parameters": {"type": "object", "properties": {
        "prompt": {"type": "string", "description": "Detailed English description: subject, setting, style, lighting, composition. "
                                                    "Put any text that should appear in the image in quotes."},
        "shape": {"type": "string", "enum": list(SIZES), "description": "Image shape. Default square."}},
        "required": ["prompt"]}}}


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Enter the ComfyUI address as http(s)://host:port, without credentials, query or fragment")
    return url


def _workflow(prompt: str, width: int, height: int, seed: int, files: dict) -> dict:
    """ComfyUI's Z-Image Turbo graph in API format."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": files["model"], "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": files["text_encoder"], "type": "lumina2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": files["vae"]}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": 3}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "6": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["5", 0]}},
        "7": {"class_type": "EmptySD3LatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "8": {"class_type": "KSampler", "inputs": {"model": ["4", 0], "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["7", 0],
                                                    "seed": seed, "steps": STEPS, "cfg": 1.0, "sampler_name": "res_multistep",
                                                    "scheduler": "simple", "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "PreviewImage", "inputs": {"images": ["9", 0]}},
    }


async def _options(client, base, node, field):
    r = await client.get(f"{base}/object_info/{node}")
    r.raise_for_status()
    spec = r.json()[node]["input"]["required"][field][0]
    return spec if isinstance(spec, list) else []


async def find_files(client, base) -> dict:
    """Pick the Z-Image files present on the ComfyUI server, or raise a ValueError naming what's missing."""
    found = {}
    for key, node, field, wanted in (("model", "UNETLoader", "unet_name", MODELS), ("text_encoder", "CLIPLoader", "clip_name", TEXT_ENCODERS),
                                     ("vae", "VAELoader", "vae_name", VAES)):
        have = await _options(client, base, node, field)
        pick = next((w for w in wanted if w in have), None)
        if not pick:
            raise ValueError(f"ComfyUI has none of {', '.join(wanted)} (needed for Z-Image Turbo).")
        found[key] = pick
    return found


async def check(base: str) -> dict:
    """What the Test button reports."""
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            stats = (await client.get(f"{base}/system_stats")).json()
            files = await find_files(client, base)
        except httpx.HTTPError as exc:
            raise ValueError(f"Couldn't reach ComfyUI at {base}") from exc
    gpu = (stats.get("devices") or [{}])[0].get("name", "")
    # "cuda:0 NVIDIA GeForce RTX 5070 : cudaMallocAsync" → "NVIDIA GeForce RTX 5070"
    device = re.sub(r"^\S+:\d+\s+", "", gpu.split(" : ")[0]).strip()
    return {"files": files, "device": device}


async def _free_llm(client, connection):
    """Unload the chat model from a llama.cpp router so the image model fits on the same GPU.

    The router loads it again on the next request."""
    if not connection or connection.get("kind") != "llama":
        return False
    root = connection["base_url"].removesuffix("/v1")
    try:
        r = await client.get(f"{root}/models", timeout=5)
        loaded = [m["id"] for m in r.json().get("data", []) if (m.get("status") or {}).get("value") == "loaded"]
        for model in loaded:
            await client.post(f"{root}/models/unload", json={"model": model}, timeout=30)
        if loaded:
            for _ in range(40):   # wait for the GPU memory to be released
                await asyncio.sleep(0.25)
                r = await client.get(f"{root}/models", timeout=5)
                if not any((m.get("status") or {}).get("value") in ("loaded", "unloading") for m in r.json().get("data", [])):
                    break
        return bool(loaded)
    except (httpx.HTTPError, ValueError, KeyError, AttributeError):
        return False


async def generate(user_id: int | None, base: str, prompt: str, shape: str = "square", connection: dict | None = None) -> dict:
    width, height = SIZES.get(shape, SIZES["square"])
    seed = random.randrange(2**31)
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10)) as client:
        try:
            files = await find_files(client, base)
            async with providers.lend_gpu(connection if connection and connection.get("kind") == "llama" else None):
                await _free_llm(client, connection)
                data = await _run(client, base, prompt, width, height, seed, files, started)
        except httpx.HTTPError as exc:
            raise ValueError(f"Couldn't reach ComfyUI at {base}: {type(exc).__name__}") from exc
    if user_id is None:   # incognito: nothing is written to disk
        return {"url": "data:image/png;base64," + base64.b64encode(data).decode(), "width": width, "height": height, "seed": seed,
                "secs": round(time.monotonic() - started, 1)}
    folder = IMAGE_DIR / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = secrets.token_urlsafe(12) + ".png"
    (folder / name).write_bytes(data)
    return {"url": f"/api/images/{name}", "width": width, "height": height, "seed": seed,
            "secs": round(time.monotonic() - started, 1)}


async def _run(client, base, prompt, width, height, seed, files, started) -> bytes:
    """Queue the workflow, wait for it and return the PNG; always frees ComfyUI's GPU memory after."""
    try:
        r = await client.post(f"{base}/prompt", json={"prompt": _workflow(prompt, width, height, seed, files),
                                                      "client_id": secrets.token_hex(8)})
        if r.status_code != 200:
            err = r.json()
            detail = (err.get("error") or {}).get("message") or str(err)[:300]
            for node in (err.get("node_errors") or {}).values():
                detail += " " + "; ".join(e.get("details") or e.get("message", "") for e in node.get("errors", []))
            raise ValueError(f"ComfyUI rejected the request: {detail.strip()}")
        pid = r.json()["prompt_id"]
        entry = None
        while time.monotonic() - started < 600:
            await asyncio.sleep(0.5)
            h = (await client.get(f"{base}/history/{pid}")).json()
            entry = h.get(pid)
            if entry and (entry.get("status") or {}).get("completed") or (entry and (entry.get("status") or {}).get("status_str") == "error"):
                break
        else:
            raise ValueError("ComfyUI took longer than 10 minutes.")
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            msg = next((m[1].get("exception_message") for m in status.get("messages", []) if m[0] == "execution_error"), "unknown error")
            raise ValueError(f"ComfyUI failed: {msg.strip()}")
        image = entry["outputs"]["10"]["images"][0]
        r = await client.get(f"{base}/view", params={"filename": image["filename"], "subfolder": image.get("subfolder", ""),
                                                     "type": image.get("type", "temp")})
        r.raise_for_status()
        return r.content
    finally:
        # Give the GPU back to the chat model.
        try:
            await client.post(f"{base}/free", json={"unload_models": True, "free_memory": True}, timeout=10)
            await asyncio.sleep(1.5)   # ComfyUI frees on its next queue check, not before answering
        except httpx.HTTPError:
            pass


def path_for(user_id: int, name: str):
    if not NAME.fullmatch(name):
        return None
    p = IMAGE_DIR / str(user_id) / name
    return p if p.is_file() else None
