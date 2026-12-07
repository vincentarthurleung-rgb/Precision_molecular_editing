"""Exact-hash policy alias for import-only relocation; later edits invalidate it."""
from pathlib import Path
import hashlib,json

def model_policy_source(path):
    current=Path(path).read_text()
    root=Path(__file__).resolve().parents[1]
    spec=json.loads((root/"_policy_sources/relocation.json").read_text())
    if hashlib.sha256(current.encode()).hexdigest()!=spec["relocated_model_sha256"]:
        return current
    prior=(root/"_policy_sources/model_v1.source.txt").read_text()
    if hashlib.sha256(prior.encode()).hexdigest()!=spec["original_model_sha256"]:
        raise ValueError("archived model policy integrity failure")
    return prior
