"""Render ignored deployment files only; does not create or expose a tunnel."""
import argparse
import json
import re
from pathlib import Path

from precision_molecular_editing.downloads.access import AccessGate


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--hostname', required=True)
    p.add_argument('--team', required=True)
    p.add_argument('--audience', required=True)
    p.add_argument('--email', required=True)
    p.add_argument('--tunnel-id', required=True)
    p.add_argument('--credentials-file', required=True)
    args = p.parse_args()
    root = Path(__file__).resolve().parents[1]
    if not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', args.tunnel_id):
        p.error('invalid tunnel UUID')
    settings = {'PME_PUBLIC_ORIGIN': 'https://' + args.hostname,
                'CF_ACCESS_TEAM_DOMAIN': 'https://' + args.team + '.cloudflareaccess.com',
                'CF_ACCESS_AUD': args.audience, 'PME_ALLOWED_EMAILS': args.email}
    if any('\n' in value or '\r' in value or '"' in value or '\\' in value for value in settings.values()):
        p.error('invalid deployment values')
    AccessGate(settings)
    creds = Path(args.credentials_file).resolve()
    if not creds.is_file():
        p.error('tunnel credential file does not exist')
    identity = json.loads(creds.read_text())
    if str(identity.get('TunnelID', '')).lower() != args.tunnel_id.lower():
        p.error('credential TunnelID mismatch')
    directory = root / 'work/cloudflare'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    credentials = directory / 'tunnel.json'
    credentials.write_bytes(creds.read_bytes())
    credentials.chmod(0o600)
    (root / 'deploy/cloudflare.local.env').write_text(''.join(f'{k}="{v}"\n' for k, v in settings.items()))
    (root / 'deploy/cloudflare.local.env').chmod(0o600)
    config = directory / 'config.yml'
    config.write_text('tunnel: ' + args.tunnel_id + '\ncredentials-file: ' + json.dumps(str(credentials)) + '\ningress:\n  - hostname: ' + args.hostname + '\n    service: http://127.0.0.1:8765\n    originRequest:\n      httpHostHeader: ' + args.hostname + '\n      access:\n        required: true\n        teamName: ' + args.team + '\n        audTag:\n          - ' + json.dumps(args.audience) + '\n  - service: http_status:404\n')
    config.chmod(0o600)
    print('Deployment files prepared. Tunnel has NOT been started.')


if __name__ == '__main__':
    main()
