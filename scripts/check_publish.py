"""Check tracked publication content without printing matched secret values."""
from pathlib import Path
import re
import subprocess

root = Path(__file__).resolve().parents[1]
paths = subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).decode().split('\0')
forbidden = {'work', 'outputs', 'data', '.venv', '.cloudflared', '.wrangler'}
patterns = [re.compile(r'(?:ghp_|github_pat_|sk-)[A-Za-z0-9_]{20,}'),
            re.compile(r'-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----'),
            re.compile(r'eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}')]
errors = []
for rel in filter(None, paths):
    p = root / rel
    if Path(rel).parts[0] in forbidden or ('.env' in p.name and not p.name.endswith('.example')) or 'weights' in Path(rel).parts or p.suffix.lower() in {'.pt', '.pth', '.ckpt', '.safetensors', '.onnx', '.bin', '.pem', '.key', '.sqlite3', '.pdf', '.zip'}:
        errors.append(rel + ': runtime data or credential filename')
        continue
    if p.is_symlink() or not p.is_file() or p.stat().st_size > 2_000_000:
        errors.append(rel + ': symlink, missing, or oversized file')
        continue
    try:
        staged = subprocess.check_output(['git', 'show', ':' + rel], cwd=root)
        if staged != p.read_bytes():
            errors.append(rel + ': unstaged content differs from reviewed publication')
        text = staged.decode('utf-8')
    except UnicodeError:
        errors.append(rel + ': binary file')
        continue
    if any(pattern.search(text) for pattern in patterns):
        errors.append(rel + ': possible embedded credential (value suppressed)')
if errors:
    raise SystemExit('\n'.join(errors))
print('Publication boundary check passed:', len(list(filter(None, paths))), 'text source files; no runtime datasets or detected credentials.')
