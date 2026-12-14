"""Lazy, batched ML adapters. No torch imports on download, dry-run or export."""
import base64
from io import BytesIO
from pathlib import Path
from typing import Protocol
import math
from urllib.parse import urlsplit

import httpx


class OCSRBackend(Protocol):
    def recognize(self, images: list[bytes]) -> list[dict]: ...


class AtomMapperBackend(Protocol):
    def map_reactions(self, reactions: list[str]) -> list[str]: ...


def device(name):
    import torch
    if name not in ("auto", "cpu", "cuda:0"):
        raise ValueError("device must be auto, cpu or cuda:0")
    if name == "auto":
        name = "cuda:0" if torch.cuda.is_available() else "cpu"
    if name == "cuda:0" and not torch.cuda.is_available():
        raise RuntimeError("CUDA unavailable")
    return torch.device(name)


class LocalML:
    def __init__(self, checkpoint=None, device_name="auto"):
        self.checkpoint = checkpoint
        self.device_name = device_name
        self.ocr = self.mapper = None

    def preflight(self):
        from importlib.util import find_spec
        if not self.checkpoint or not Path(self.checkpoint).is_file():
            raise ValueError("未配置 MolScribe 权重 molscribe_checkpoint")
        if any(find_spec(name) is None for name in ("torch", "molscribe", "rxnmapper")):
            raise RuntimeError("需要独立 [ml] 环境或 ml_service_url")
        device(self.device_name)

    def recognize(self, images):
        import numpy as np
        from PIL import Image
        if not self.checkpoint or not Path(self.checkpoint).is_file():
            raise ValueError("未配置 MolScribe 权重 molscribe_checkpoint")
        if self.ocr is None:
            from molscribe import MolScribe
            self.ocr = MolScribe(str(self.checkpoint), device=device(self.device_name))
        inputs = [np.asarray(Image.open(BytesIO(data)).convert("RGB")) for data in images]
        raw = self.ocr.predict_images(inputs, return_atoms_bonds=True, return_confidence=True, batch_size=8)
        results = []
        for item in raw:
            confidence = item.get("confidence")
            atoms = [{"symbol": a.get("atom_symbol"), **{k: float(a[k]) for k in ("x", "y") if k in a}}
                     for a in item.get("atoms", [])]
            results.append({"raw_smiles": item.get("smiles"), "atoms": atoms,
                            "confidence": float(confidence) if confidence is not None and math.isfinite(confidence) else None})
        return results

    def map_reactions(self, reactions):
        if self.mapper is None:
            from rxnmapper import RXNMapper
            self.mapper = RXNMapper()
            self.mapper.device = device(self.device_name)
            self.mapper.model.to(self.mapper.device)
        return [row["mapped_rxn"] for row in self.mapper.get_attention_guided_atom_maps(reactions)]


class LoopbackML:
    def __init__(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username is not None
                or not parsed.port or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("推理服务只允许 http://127.0.0.1:端口")
        self.url = f"http://127.0.0.1:{parsed.port}"

    def preflight(self):
        self.post("/health", [])

    def post(self, endpoint, items):
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=180) as client:
            response = client.post(self.url + endpoint, json=items)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, list) or len(result) != len(items):
                raise ValueError("推理服务返回数量不匹配")
            return result

    def recognize(self, images):
        return self.post("/recognize", [base64.b64encode(data).decode() for data in images])

    def map_reactions(self, reactions):
        return self.post("/map", reactions)


def backend(cfg):
    if cfg.get("ml_service_url"):
        return LoopbackML(cfg["ml_service_url"])
    return LocalML(cfg.get("molscribe_checkpoint"), cfg.get("device", "auto"))


def serve(cfg):
    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from threading import Lock

    model = LocalML(cfg.get("molscribe_checkpoint"), cfg.get("device", "auto"))
    model.preflight()
    lock = Lock()
    app = FastAPI(docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def local(request: Request, call_next):
        if request.url.hostname != "127.0.0.1" or request.headers.get("origin"):
            return JSONResponse({}, status_code=403)
        return await call_next(request)

    @app.post("/health")
    def health():
        return []

    @app.post("/recognize")
    def recognize(items: list[str]):
        with lock:
            return model.recognize([base64.b64decode(x, validate=True) for x in items])

    @app.post("/map")
    def mapping(items: list[str]):
        with lock:
            return model.map_reactions(items)

    uvicorn.run(app, host="127.0.0.1", port=int(cfg.get("ml_port", 8766)))
