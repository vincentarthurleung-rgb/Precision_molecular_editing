"""Copied exact-input cache key algorithm."""
import hashlib

def compute_llm_cache_key(
    paper_id: str,
    chunk_hash: str,
    prompt_version: str,
    model_name: str,
    extraction_schema_version: str,
    *,
    domain_id: str = "",
    prompt_profile_id: str = "",
    extraction_policy_version: str = "",
    chunk_id: str = "",
    model_family: str = "",
) -> str:
    components = (
        paper_id, chunk_id, chunk_hash, domain_id, prompt_profile_id, prompt_version,
        extraction_schema_version, extraction_policy_version, model_name, model_family,
    )
    return hashlib.sha256("\x1f".join(str(item) for item in components).encode("utf-8")).hexdigest()
