"""Portable capture guidance, served over MCP so clients without a checkout can read it."""
import hashlib
from pathlib import Path

ASSET = 'skills/capture/SKILL.md'


def get_skill(expected_sha256=None):
    root = Path(__file__).resolve().parent
    path = root / ASSET
    if not path.is_file():
        path = root.parents[2] / ASSET
    content = path.read_text()
    sha = hashlib.sha256(content.encode()).hexdigest()
    if expected_sha256 is not None and expected_sha256 != sha:
        raise ValueError('Capture skill version differs from expected_sha256; read it again without one.')
    return {'name': 'capture', 'version': 1, 'sha256': sha, 'format': 'SKILL.md',
            'content': content, 'capability': 'guidance_only', 'repo_path': ASSET}
