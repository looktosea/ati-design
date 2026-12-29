from __future__ import annotations
import argparse, json, os, sys
from .config import ConfigError, load_settings
from .db.store import Store

def main(argv=None):
    p=argparse.ArgumentParser(prog="ati"); sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("migrate"); sub.add_parser("foundation"); sub.add_parser("l1"); sub.add_parser("demo")
    rr = sub.add_parser("run", aliases=["picker-run"])
    rr.add_argument("--cutoff", required=True)
    rr.add_argument("--mode", choices=("LIVE", "REPLAY"), default="REPLAY")
    rr.add_argument("--scope", help="named research universe for REPLAY")
    ingest = sub.add_parser("picker-ingest", help="import verified market observations from JSONL")
    ingest.add_argument("path")
    capture = sub.add_parser("picker-collect", help="capture current market observations")
    capture.add_argument("--at", required=True, help="scheduled ISO timestamp with UTC offset")
    capture.add_argument("--index-ids", help="comma-separated index identifiers")
    rv=sub.add_parser("review"); rv.add_argument("--review-id", required=True); rv.add_argument("--reviewer", required=True); rv.add_argument("--decision", required=True); rv.add_argument("--publication-id"); rv.add_argument("--security-id"); rv.add_argument("--note")
    ap=sub.add_parser("approve-policy"); ap.add_argument("--policy-id", required=True); ap.add_argument("--reviewer", required=True); ap.add_argument("--note", default="")
    hp = sub.add_parser("history"); hp.add_argument("--codes", required=True, help="comma-separated thscode values; max 10 per request")
    hp.add_argument("--start"); hp.add_argument("--end")
    ip = sub.add_parser("index-catalog"); ip.add_argument("--kind", default="industry")
    mp = sub.add_parser("index-members"); mp.add_argument("--index-ids", required=True)
    sp = sub.add_parser("index-snapshot"); sp.add_argument("--index-ids", required=True); sp.add_argument("--at", help="UTC/ISO snapshot bucket; repeated runs in one minute are idempotent")
    ih = sub.add_parser("index-history"); ih.add_argument("--index-ids", required=True); ih.add_argument("--start"); ih.add_argument("--end")
    csi = sub.add_parser("csi-history", help="archive completed CSI All Share daily observations")
    csi.add_argument("--start", help="first Shanghai date (YYYY-MM-DD)")
    csi.add_argument("--end", help="last completed Shanghai date (YYYY-MM-DD)")
    csi.add_argument("--recent-days", type=int, default=550, help="lookback when --start is omitted")
    sub.add_parser("picker-sse-risk", help="capture current public SSE adverse stock status")
    sub.add_parser("picker-szse-halts", help="capture current public SZSE suspension evidence")
    sub.add_parser("picker-bse-halts", help="capture current public BSE suspension evidence")
    bse_ref = sub.add_parser("picker-bse-reference", help="archive official BSE daily stock price limits")
    bse_ref.add_argument("--codes", help="optional comma-separated qualified BSE A-share codes")
    bse_ref.add_argument("--trade-date", help="Shanghai trading date (YYYY-MM-DD)")
    industry = sub.add_parser("picker-industry-refresh", help="archive verified current Fuyao industry mappings")
    industry.add_argument("--codes", help="comma-separated A-share codes, or use the stored security roster")
    lp = sub.add_parser("limit-stats"); lp.add_argument("--trade-date")
    schedule = sub.add_parser("schedule")
    schedule.add_argument("--at", help="ISO timestamp; default current time")
    scheduling = schedule.add_mutually_exclusive_group()
    scheduling.add_argument("--capture-only", action="store_true", help="collect the current scheduled capture only")
    scheduling.add_argument("--signal-only", action="store_true", help="publish due signals without collecting quotes")
    ep = sub.add_parser("evaluate"); ep.add_argument("--as-of", dest="as_of") ; ep.add_argument("--cost-bps", type=float, default=30)
    rp = sub.add_parser("report"); rp.add_argument("--signal-id")
    sh = sub.add_parser("shadow"); sh.add_argument("--secids", required=True)
    sub.add_parser("quality")
    bp = sub.add_parser("backup"); bp.add_argument("--path", required=True)
    rp2 = sub.add_parser("restore"); rp2.add_argument("--from", dest="source", required=True); rp2.add_argument("--to", dest="target", required=True); rp2.add_argument("--force", action="store_true")
    ui = sub.add_parser("ui", help="open the local read-only customer dashboard")
    ui.add_argument("--demo", action="store_true", help="use isolated synthetic data")
    ui.add_argument("--port", type=int, default=8765)
    args=p.parse_args(argv)
    if args.command == "ui":
        from .web import serve
        try:
            return serve(demo=args.demo, port=args.port)
        except (ConfigError, ValueError, OSError) as exc:
            print(f"ATI UI error: {exc}", file=sys.stderr)
            return 2
    try:
        settings=load_settings(); store=Store(settings.database_url)
        # New commands are safe on a fresh checkout and keep migrations idempotent.
        store.migrate()
        if args.command == "migrate": store.migrate(); print(json.dumps({"status":"ok","database":settings.database_url}))
        elif args.command in {"run", "picker-run"}:
            from .picker import run_picker
            result = run_picker(store, args.cutoff, mode=args.mode, scope_id=args.scope)
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "picker-ingest":
            from .data.ingest import import_jsonl
            print(json.dumps(import_jsonl(store, args.path), ensure_ascii=False))
        elif args.command == "picker-collect":
            from .data.intraday_collector import collect_intraday
            ids = args.index_ids.split(",") if args.index_ids else None
            print(json.dumps(collect_intraday(settings, store, args.at, index_ids=ids), ensure_ascii=False))
        elif args.command == "review":
            from .workbench import record_review
            record_review(store,review_id=args.review_id,reviewer=args.reviewer,decision=args.decision,publication_id=args.publication_id,security_id=args.security_id,note=args.note); print(json.dumps({"status":"RECORDED"},ensure_ascii=False))
        elif args.command == "approve-policy":
            from .workbench import approve_policy
            n=approve_policy(store,args.policy_id,args.reviewer,args.note); print(json.dumps({"status":"APPROVED" if n else "NOT_FOUND_OR_ALREADY_FINAL","updated":n},ensure_ascii=False))
        elif args.command == "demo":
            from .demo import run_demo
            print(json.dumps(run_demo(),ensure_ascii=False))
        elif args.command == "foundation":
            from .pipeline import run_foundation
            result=run_foundation(settings,store); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "l1":
            from .l1 import run_l1
            from .registry import load_registry
            store.migrate(); registry=load_registry(); result=run_l1(store,max_candidates=settings.max_candidates,registry_version=registry.version,horizons=(settings.primary_horizon,)+settings.aux_horizons); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "history":
            from .pipeline import import_daily_history
            result=import_daily_history(settings,store,args.codes.split(","),args.start,args.end); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "index-catalog":
            from .pipeline import import_index_catalog
            result=import_index_catalog(settings,store,args.kind); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "index-members":
            from .pipeline import import_index_members
            result=import_index_members(settings,store,args.index_ids.split(",")); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "index-snapshot":
            from .pipeline import import_index_snapshots
            at = __import__("datetime").datetime.fromisoformat(args.at.replace("Z", "+00:00")) if args.at else None
            result=import_index_snapshots(settings,store,args.index_ids.split(","),at); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "index-history":
            from .pipeline import import_index_history
            result=import_index_history(settings,store,args.index_ids.split(","),args.start,args.end); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "csi-history":
            from .data.csi_history import refresh_csi_history
            result = refresh_csi_history(settings, store, start=args.start, end=args.end, recent_days=args.recent_days)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "SUCCESS" else 3
        elif args.command == "picker-sse-risk":
            from .data.sse_risk import capture_sse_risk
            result = capture_sse_risk(settings, store)
            print(json.dumps(result, ensure_ascii=False))
            return {"SUCCESS": 0, "PARTIAL": 3, "FAILED": 2}[result["status"]]
        elif args.command in {"picker-szse-halts", "picker-bse-halts"}:
            from datetime import datetime
            from .data.asof import SHANGHAI
            from .data.szse_bse_halt import refresh_bse_halts, refresh_szse_halts
            refresh = refresh_szse_halts if args.command == "picker-szse-halts" else refresh_bse_halts
            result = refresh(store, datetime.now(SHANGHAI).date(), raw_dir=settings.raw_data_dir)
            print(json.dumps(result, ensure_ascii=False))
            return {"SUCCESS": 0, "PARTIAL": 3, "FAILED": 2}.get(result["status"], 2)
        elif args.command == "picker-bse-reference":
            from .data.bse_reference import refresh_bse_reference
            result = refresh_bse_reference(settings, store,
                                           codes=args.codes.split(",") if args.codes else None,
                                           trade_date=args.trade_date)
            print(json.dumps(result, ensure_ascii=False))
            return {"SUCCESS": 0, "SKIPPED": 0, "PARTIAL": 3, "FAILED": 2}.get(result["status"], 2)
        elif args.command == "picker-industry-refresh":
            from .data.industry_refresh import refresh_industries
            result = refresh_industries(settings, store, codes=args.codes.split(",") if args.codes else None)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "SUCCESS" else 3
        elif args.command == "limit-stats":
            from .pipeline import import_limit_statistics
            result=import_limit_statistics(settings,store,args.trade_date); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "schedule":
            from .scheduler import run_due
            at = __import__("datetime").datetime.fromisoformat(args.at.replace("Z", "+00:00")) if args.at else None
            result = run_due(settings, store, at, capture=not args.signal_only, signals=not args.capture_only)
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "evaluate":
            from .evaluation import advance_evaluations
            result=advance_evaluations(store,as_of_date=args.as_of,cost_bps=args.cost_bps,horizons=(settings.primary_horizon,)+settings.aux_horizons); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "report":
            from .report import signal_report
            result=signal_report(store,args.signal_id); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "shadow":
            from .pipeline import collect_shadow
            result=collect_shadow(settings,store,args.secids.split(",")); print(json.dumps(result,ensure_ascii=False))
        elif args.command == "quality":
            from .quality.report import build_report
            result=build_report(store); print(json.dumps(result,ensure_ascii=False)); return 0 if result["status"]=="VALID" else 3
        elif args.command == "backup":
            import sqlite3
            from pathlib import Path
            Path(args.path).parent.mkdir(parents=True, exist_ok=True)
            target=sqlite3.connect(args.path); store.conn.backup(target); target.close(); print(json.dumps({"status":"SUCCESS","path":args.path},ensure_ascii=False))
        else:
            import sqlite3
            from pathlib import Path
            target_path=Path(args.target)
            if target_path.exists() and not args.force: raise ValueError("restore target exists; use --force only for an explicit replacement")
            target_path.parent.mkdir(parents=True,exist_ok=True)
            source=sqlite3.connect(args.source); target=sqlite3.connect(args.target); source.backup(target); target.close(); source.close(); print(json.dumps({"status":"SUCCESS","source":args.source,"target":args.target},ensure_ascii=False))
        return 0
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        print(f"ATI error: {exc}", file=sys.stderr); return 2
    finally:
        try: store.close()
        except UnboundLocalError: pass
if __name__ == "__main__": raise SystemExit(main())
