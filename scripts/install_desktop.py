"""Register Ubuntu/Linux desktop entry and optional Desktop shortcut."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess


DESKTOP_ID = "precision-molecular-editing.desktop"


def desktop_dir() -> Path:
    if shutil.which("xdg-user-dir"):
        out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, check=False)
        path = Path(out.stdout.strip())
        if out.returncode == 0 and path.is_dir():
            return path
    for candidate in (Path.home() / "Desktop", Path.home() / "桌面"):
        if candidate.is_dir():
            return candidate
    return Path.home() / "Desktop"


def render_desktop_entry(project_root: Path) -> str:
    root = Path(project_root).resolve()
    launcher = root / "scripts/launch_desktop.sh"
    icon = root / "src/precision_molecular_editing/assets/pme-icon.svg"
    return (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=Precision Molecular Editing\n"
        "Name[zh_CN]=分子精准编辑工作台\n"
        "Comment=Drug-Oriented Molecular Editing Literature & Dataset Workbench\n"
        "Comment[zh_CN]=药物导向的分子精准编辑文献与数据集工作台\n"
        f'Exec=/bin/bash "{launcher}"\n'
        f"Path={root}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Science;Chemistry;Education;\n"
        "StartupWMClass=PrecisionMolecularEditing\n"
        "StartupNotify=true\n"
    )


def install_desktop(
    project_root: Path | None = None,
    *,
    applications_dir: Path | None = None,
    shortcut_dir: Path | None = None,
    create_shortcut: bool = True,
) -> dict:
    root = Path(project_root or Path(__file__).resolve().parents[1]).resolve()
    launcher = root / "scripts/launch_desktop.sh"
    if launcher.is_file():
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    apps = Path(applications_dir or (Path.home() / ".local/share/applications")).resolve()
    apps.mkdir(parents=True, exist_ok=True)
    content = render_desktop_entry(root)
    app_entry = apps / DESKTOP_ID
    app_entry.write_text(content, encoding="utf-8")
    app_entry.chmod(0o755)

    shortcut_path = None
    if create_shortcut:
        target_dir = Path(shortcut_dir) if shortcut_dir else desktop_dir()
        if target_dir.is_dir():
            shortcut_path = target_dir / DESKTOP_ID
            shortcut_path.write_text(content, encoding="utf-8")
            shortcut_path.chmod(0o755)
            if shutil.which("gio"):
                subprocess.run(["gio", "set", str(shortcut_path), "metadata::trusted", "true"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "installed": True,
        "desktop_entry": str(app_entry),
        "desktop_shortcut": str(shortcut_path) if shortcut_path else None,
    }


def main():
    parser = argparse.ArgumentParser(description="注册 Ubuntu 桌面图标与快捷方式")
    parser.add_argument("--no-shortcut", action="store_true", help="仅注册到应用菜单，不在桌面生成快捷方式")
    args = parser.parse_args()
    result = install_desktop(create_shortcut=not args.no_shortcut)
    print("桌面图标注册完成:", result["desktop_entry"])
    if result["desktop_shortcut"]:
        print("桌面快捷方式已创建:", result["desktop_shortcut"])


if __name__ == "__main__":
    main()
