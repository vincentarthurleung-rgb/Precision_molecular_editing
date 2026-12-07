"""Install a pinned official Linux binary into ignored project work/bin."""
from pathlib import Path
import hashlib
import platform
import subprocess
import urllib.request

VERSION = '2026.12.0'
SHA256 = '55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef'
URL = f'https://github.com/cloudflare/cloudflared/releases/download/{VERSION}/cloudflared-linux-amd64'
if platform.system() != 'Linux' or platform.machine() not in ('x86_64', 'amd64'):
    raise SystemExit('This pinned installer supports Linux amd64 only; use the official Cloudflare downloads for your architecture.')
root = Path(__file__).resolve().parents[1]
dest = root / 'work/bin/cloudflared'
dest.parent.mkdir(parents=True, exist_ok=True)
if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != SHA256:
    temporary = dest.with_suffix('.part')
    try:
        with urllib.request.urlopen(URL, timeout=60) as response, temporary.open('wb') as output:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > 150 * 1024 * 1024:
                    raise ValueError('binary exceeds expected size bound')
                output.write(chunk)
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != SHA256:
            raise ValueError('official release SHA256 mismatch')
        temporary.chmod(0o700)
        temporary.replace(dest)
    finally:
        temporary.unlink(missing_ok=True)
subprocess.run([str(dest), '--version'], check=True)
