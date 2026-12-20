"""python -m precision_molecular_editing --config /absolute/config.json ..."""
import argparse
import json

from .runtime import doctor, port_number


def main():
    parser = argparse.ArgumentParser(description="Precision Molecular Editing: source-bounded ChemIR extraction and repair")
    parser.add_argument("--config")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("doctor", help="检查本地工作台运行环境")
    check.add_argument("--config", default=argparse.SUPPRESS)
    check.add_argument("--port", type=port_number)
    check.add_argument("--json", action="store_true")
    inst = sub.add_parser("install-desktop", help="注册 Ubuntu 桌面图标与快捷方式")
    inst.add_argument("--no-shortcut", action="store_true")
    sub.add_parser("dry-run")
    sub.add_parser("run")
    for name in ("v2-dry-run", "v2-run", "v2-export", "v2-ml-serve"):
        sub.add_parser(name)
    exp = sub.add_parser("v2-export-dataset")
    exp.add_argument("--tier", choices=("cross-verified", "human-reviewed"), default="cross-verified")
    exp.add_argument("--classes", help="逗号分隔的目标 primary_class 白名单，如 skeletal_editing")
    sub.add_parser("download-ui").add_argument("--port", type=port_number)
    desk = sub.add_parser("desktop", help="以独立桌面软件窗口运行")
    desk.add_argument("--port", type=port_number)
    desk.add_argument("--backend", choices=("auto", "chromium", "pywebview"), default="auto")
    sub.add_parser("download-dry-run")
    dl_run = sub.add_parser("download-run")
    dl_run.add_argument("--job-id", help="指定已有下载任务 ID 直接续跑")
    for name in ("source-dry-run", "source-index", "source-extract", "source-export", "source-integrate", "source-run"):
        sub.add_parser(name)
    for name in ("workflow-dry-run", "workflow-index", "workflow-extract", "workflow-export", "workflow-integrate", "workflow-run", "workflow-catalog-gaps", "workflow-production-run", "workflow-production-dry-run", "workflow-track-gaps"):
        sub.add_parser(name)
    integrate = sub.add_parser("integrate-snapshot")
    integrate.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "doctor":
        return doctor(args.config, args.port, args.json)
    if args.command == "install-desktop":
        from pathlib import Path
        import importlib.util
        script = Path(__file__).resolve().parents[2] / "scripts/install_desktop.py"
        spec = importlib.util.spec_from_file_location("pme_install_desktop", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        result = mod.install_desktop(create_shortcut=not args.no_shortcut)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if not args.config:
        parser.error("该命令需要 --config <path>")
    if args.command.startswith("v2-"):
        from pathlib import Path
        import httpx
        try:
            cfg = json.loads(Path(args.config).read_text())
            if args.command == "v2-ml-serve":
                from .chemistry_ml.ocsr import serve
                serve(cfg)
                return 0
            from .extraction_v2.pipeline import run
            if getattr(args, "classes", None):
                cfg["allowed_primary_classes"] = [x.strip() for x in args.classes.split(",") if x.strip()]
            result = run(cfg, args.command, getattr(args, "tier", "cross-verified"))
        except (ValueError, KeyError, OSError, ImportError, RuntimeError, httpx.HTTPError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "desktop":
        from .desktop import run_desktop
        return run_desktop(args.config, port=args.port, backend=args.backend)
    if args.command.startswith("download-"):
        from .downloads.config import load
        from .downloads.service import Service, preview
        cfg = load(args.config)
        if args.command == "download-ui":
            from .downloads.web import serve
            serve(args.config, port=args.port)
            return 0
        if args.command == "download-dry-run":
            result = preview(cfg)
        else:
            from pathlib import Path
            from . import updater
            from .downloads import config as dl_config
            from .downloads.store import encode, now
            raw_cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
            mp_omitted = "max_papers" not in raw_cfg
            mr_omitted = "max_results" not in raw_cfg
            legacy_pairs = []
            if mp_omitted or mr_omitted:
                mp_vals = (200, 5) if mp_omitted else (cfg["max_papers"],)
                mr_vals = (200, 20) if mr_omitted else (cfg["max_results"],)
                for mp in mp_vals:
                    for mr in mr_vals:
                        if (mp, mr) != (cfg["max_papers"], cfg["max_results"]) and (mp, mr) not in legacy_pairs:
                            legacy_pairs.append((mp, mr))
            try:
                with updater.operation_lock(dl_config.PROJECT):
                    service = Service(cfg)
                    if getattr(args, "job_id", None):
                        jid = args.job_id
                        existing_job = service.store.job(jid)
                        updated_cfg = dict(existing_job["config"])
                        for key in dl_config.public_settings(cfg):
                            updated_cfg[key] = cfg[key]
                        if updated_cfg != existing_job["config"]:
                            service.store.execute(
                                "UPDATE jobs SET config=?,updated_at=? WHERE id=?",
                                (encode(updated_cfg), now(), jid),
                            )
                            service.store.event(jid, "resume_settings", {
                                "max_papers": updated_cfg["max_papers"],
                                "max_results": updated_cfg["max_results"],
                                "max_calls": updated_cfg["max_calls"],
                                "max_total_tokens": updated_cfg["max_total_tokens"],
                                "agent_enabled": updated_cfg["agent_enabled"],
                            })
                    else:
                        jid = service.create(legacy_default_pairs=tuple(legacy_pairs))
                    if service.store.job(jid)["control"]:
                        service.control(jid, "resume")
                    result = service.run(jid)
            except (KeyError, ValueError, updater.UpdateBlockedError) as exc:
                parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if args.command == "download-dry-run" or result.get("status") in ("complete", "awaiting_selection") else 2
    if args.command.startswith("workflow-"):
        from pathlib import Path
        from precision_molecular_editing.incremental import run as incremental_run
        result=incremental_run(json.loads(Path(args.config).read_text()),args.command)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 2 if result.get('stopped') or result.get('failed_tasks') else 0
    if args.command.startswith("source-"):
        from pathlib import Path
        from precision_molecular_editing.source_trial import run as source_run
        result = source_run(json.loads(Path(args.config).read_text()), args.command)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    from .pipeline import integrate_snapshot, load_config, run
    cfg = load_config(args.config)
    result = integrate_snapshot(cfg, target=args.output) if args.command == "integrate-snapshot" else run(cfg, dry_run=args.command == "dry-run")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get("failed_tasks") else 0


if __name__ == "__main__":
    raise SystemExit(main())
