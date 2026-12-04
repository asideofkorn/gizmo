"""Portable worker guidance, retrievable over MCP and pinned into queued work."""
import copy
import hashlib
from pathlib import Path

ASSET='skills/gizmo-worker/SKILL.md'


def get_skill(expected_sha256=None):
    root=Path(__file__).resolve().parent
    path=root/ASSET
    if not path.is_file():path=root.parents[1]/ASSET
    content=path.read_text()
    sha=hashlib.sha256(content.encode()).hexdigest()
    if expected_sha256 is not None and expected_sha256!=sha:
        raise ValueError('Worker skill version differs; use the skill pinned in the existing assignment.')
    return {'name':'gizmo-worker','version':1,'sha256':sha,'format':'SKILL.md',
            'content':content,'capability':'guidance_only','repo_path':ASSET}


def pinned(skill):
    if not isinstance(skill,dict) or skill.get('format')!='SKILL.md' or not isinstance(skill.get('content'),str):
        raise ValueError('Invalid pinned worker skill.')
    if hashlib.sha256(skill['content'].encode()).hexdigest()!=skill.get('sha256'):
        raise ValueError('Pinned worker skill digest mismatch.')
    return copy.deepcopy(skill)
