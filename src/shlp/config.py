"""Loading YAML configs."""

import hashlib
import os
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_yaml(path):
    """Load a YAML file, resolving relative paths against the project root."""
    path = Path(path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def config_hash(cfg):
    """Short stable hash of a config dict, stored with results."""
    blob = yaml.safe_dump(cfg, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def ollama_url(model_cfg):
    """Ollama base URL; SHLP_OLLAMA_URL overrides the config (used in Docker)."""
    url = os.environ.get("SHLP_OLLAMA_URL") or model_cfg["ollama"]["base_url"]
    return url.rstrip("/")
