"""Install user units without starting or enabling remote access."""
from pathlib import Path
import subprocess

root = Path(__file__).resolve().parents[1]
if any(c in str(root) for c in (' ', '\n', '%')):
    raise SystemExit('systemd unit installer requires a path without whitespace or %')
if not (root / 'deploy/cloudflare.local.env').is_file() or not (root / 'work/cloudflare/config.yml').is_file():
    raise SystemExit('Prepare Cloudflare Access and tunnel configuration first')
directory = Path.home() / '.config/systemd/user'
directory.mkdir(parents=True, exist_ok=True)
for name in ('pme-web', 'pme-tunnel'):
    dest = directory / (name + '.service')
    content = (root / 'deploy' / (name + '.service.in')).read_text().replace('@PROJECT@', str(root))
    if dest.exists() and dest.read_text() != content:
        raise SystemExit('Existing unit differs; inspect it before replacement: ' + str(dest))
    dest.write_text(content)
subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
print('Units installed but NOT enabled or started.')
