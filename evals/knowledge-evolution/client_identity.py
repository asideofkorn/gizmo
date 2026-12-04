"""Pin an authenticated native client executable without starting a model.

Executable pinning does not pin provider-side model weights or service behavior.
Use a controlled local installation: hashing and execution are not an atomic CAS.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess


def binary_for(client):
    if client not in ('codex','claude'):raise ValueError('Unsupported native client.')
    found=shutil.which(client)
    fallback=(Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')
              if client=='codex' else Path.home()/'.local/bin/claude')
    path=Path(found or fallback).resolve(strict=True)
    if not path.is_file() or not os.access(path,os.X_OK):raise FileNotFoundError('Selected native client is unavailable.')
    return str(path)


def sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


def pin(client):
    path=Path(binary_for(client)).resolve(strict=True)
    before=sha(path)
    env={k:v for k,v in os.environ.items() if k not in {'OPENAI_API_KEY','ANTHROPIC_API_KEY','OPENROUTER_API_KEY'} and not k.startswith('GIT_')}
    result=subprocess.run([str(path),'--version'],capture_output=True,text=True,timeout=10,env=env,check=False)
    version=result.stdout.strip()
    if result.returncode or not version or len(version)>4096:raise ValueError('Native client version probe failed.')
    if sha(path)!=before:raise ValueError('Native client changed during version probe.')
    return {'client_binary':str(path),'client_version':version,'client_sha256':before}


def verify(state):
    path=Path(state['client_binary'])
    expected=state['client_sha256']
    if (not path.is_absolute() or path.resolve(strict=True)!=path or not path.is_file()
            or not os.access(path,os.X_OK) or not isinstance(expected,str) or sha(path)!=expected):
        raise ValueError('Frozen native client executable changed; create a separately labeled run.')
