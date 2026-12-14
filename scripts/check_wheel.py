"""Ensure built wheels contain the UI and native ChemIR schema/tools."""
from pathlib import Path
import zipfile

wheel = max((Path(__file__).resolve().parents[1] / 'dist').glob('*.whl'), key=lambda p: p.stat().st_mtime)
required = ('desktop.py', 'updater.py', 'assets/pme-icon.svg', 'extraction_v2/pipeline.py', 'chemistry_ml/ocsr.py', 'export_editpredict.py',
            'downloads/ui.html', 'downloads/workbench.css', 'downloads/workbench.js', '_vendor/chemir/manage.py', '_vendor/chemir/schema.sql',
            '_vendor/chemir/method_registry.sql', '_vendor/chemir/method_policy_v1.json',
            '_vendor/chemir/chemir_v3/reaction.schema.json', '_policy_sources/relocation.json')
with zipfile.ZipFile(wheel) as archive:
    names = set(archive.namelist())
    for name in required:
        if 'precision_molecular_editing/' + name not in names:
            raise SystemExit('Wheel missing: ' + name)
    if any(n.endswith(('.sqlite3', '.pdf', '.pem', '.env', '.pt', '.pth', '.ckpt', '.safetensors', '.onnx', '.bin')) for n in names):
        raise SystemExit('Runtime data unexpectedly packaged')
print('Wheel includes UI and standalone ChemIR dependencies:', wheel.name)
