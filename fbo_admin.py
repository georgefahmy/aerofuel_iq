#!/usr/bin/env python3
"""
fbo_admin.py
Standalone CLI for managing AeroFuel IQ's FBO Directory, sending outreach emails
to request current fuel pricing, and applying direct price updates to SQLite.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional


def _load_local_env() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as env_f:
            for raw_line in env_f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, _, v = line.partition("=")
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AeroFuel IQ — FBO Directory, Outreach & Direct Price Admin CLI"
    )
    parser.add_argument(
        "--data-dir",
        help="Override AeroFuel data directory (defaults to AEROFUEL_DATA_DIR or ./data)",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("stats", help="Show FBO directory & outreach summary stats")
    sub.add_parser("backfill", help="Sync FBO directory entries from cached airport data")

    p_list = sub.add_parser("list", help="Search and list FBO records")
    p_list.add_argument("--icao", default="", help="Filter by airport ICAO (e.g. KSQL)")
    p_list.add_argument("--q", default="", help="Free-text search across name, email, phone, brand")
    p_list.add_argument("--has-email", action="store_true", help="Only show FBOs with an email on file")
    p_list.add_argument("--missing-email", action="store_true", help="Only show FBOs missing an email")
    p_list.add_argument("--stale-days", type=int, default=None, help="Only show FBOs older than N days")
    p_list.add_argument("--limit", type=int, default=50, help="Max rows to display")

    p_add = sub.add_parser("add", help="Add or upsert an FBO contact record")
    p_add.add_argument("--icao", required=True, help="Airport ICAO (e.g. KSQL)")
    p_add.add_argument("--name", required=True, help="FBO name")
    p_add.add_argument("--email", default="", help="FBO contact email")
    p_add.add_argument("--phone", default="", help="FBO phone")
    p_add.add_argument("--contact", default="", help="Contact person name")
    p_add.add_argument("--brand", default="", help="Fuel brand (e.g. Avfuel, Titan)")
    p_add.add_argument("--website", default="", help="FBO website URL")
    p_add.add_argument("--unicom", default="", help="UNICOM frequency")
    p_add.add_argument("--notes", default="", help="Notes")

    p_edit = sub.add_parser("edit", help="Edit FBO contact details or opt-out status")
    p_edit.add_argument("--id", type=int, required=True, help="FBO id")
    p_edit.add_argument("--name", default=None)
    p_edit.add_argument("--email", default=None)
    p_edit.add_argument("--phone", default=None)
    p_edit.add_argument("--contact", default=None)
    p_edit.add_argument("--brand", default=None)
    p_edit.add_argument("--website", default=None)
    p_edit.add_argument("--unicom", default=None)
    p_edit.add_argument("--notes", default=None)
    p_edit.add_argument("--opt-out", dest="opt_out", action="store_true", default=None)
    p_edit.add_argument("--no-opt-out", dest="opt_out", action="store_false")

    p_contact = sub.add_parser("contact", help="Preview (default) or send outreach inquiry email to FBO(s)")
    p_contact.add_argument("--id", type=int, default=None, help="Single FBO id")
    p_contact.add_argument("--batch", action="store_true", help="Target matching FBOs with emails on file")
    p_contact.add_argument("--icao", default="", help="Filter batch by ICAO")
    p_contact.add_argument("--stale-days", type=int, default=None, help="Filter batch to stale prices (>N days)")
    p_contact.add_argument("--limit", type=int, default=10, help="Max batch recipients")
    p_contact.add_argument("--send", action="store_true", help="Actually send email via SMTP (default: dry-run preview)")
    p_contact.add_argument("--with-link", action="store_true", help="Include 7-day direct update link token")
    p_contact.add_argument("--base-url", default="https://fuel.n890gf.com", help="Base URL for update links")
    p_contact.add_argument("--note", default="", help="Custom message note")
    p_contact.add_argument("--force", action="store_true", help="Bypass 14-day cooldown or opt-out flag")

    p_price = sub.add_parser("update-price", help="Directly update FBO fuel prices in SQLite & live catalog")
    p_price.add_argument("--id", type=int, required=True, help="FBO id")
    p_price.add_argument("--fuel", required=True, help="Fuel grade (e.g. 100LL, 94UL, Jet-A)")
    p_price.add_argument("--service", default="Self-Serve", help="Self-Serve or Full-Serve")
    p_price.add_argument("--price", type=float, required=True, help="Price per gallon ($2.00 - $20.00)")
    p_price.add_argument("--notes", default="", help="Optional note")

    p_log = sub.add_parser("log", help="View outreach & direct price update history")
    p_log.add_argument("--id", type=int, default=None, help="Filter by FBO id")
    p_log.add_argument("--limit", type=int, default=30, help="Max entries")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.data_dir:
        os.environ["AEROFUEL_DATA_DIR"] = os.path.abspath(args.data_dir)

    from aerofuel import core

    fbo_dir = core.fbo_directory

    if args.command == "stats":
        stats = fbo_dir.get_stats()
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            print(
                f"FBOs: {stats['total_fbos']:,} | With Phone: {stats['with_phone']:,} | "
                f"With Email: {stats['with_email']:,} | Direct Updates: {stats['direct_updated']:,} | "
                f"Outreach (30d): {stats['outreach_30d']:,} | SMTP Ready: {stats['smtp_configured']}"
            )
        return 0

    if args.command == "backfill":
        res = fbo_dir.backfill_from_airnav_cache()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Scanned {res['airports_scanned']:,} cached airports -> "
                f"synced {res['fbos_synced']:,} FBO records ({res['total_fbos']:,} active total)."
            )
        return 0

    if args.command == "list":
        has_email = True if args.has_email else (False if args.missing_email else None)
        res = fbo_dir.list_fbos(
            icao=args.icao,
            q=args.q,
            has_email=has_email,
            stale_days=args.stale_days,
            limit=args.limit,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Found {res['total']} FBO(s) (showing {len(res['fbos'])}):")
            for f in res["fbos"]:
                best = f"${f['best_price']:.2f}" if f.get("best_price") is not None else "n/a"
                print(
                    f"  [#{f['id']}] {f['icao']} | {f['name']} | Best: {best} | "
                    f"Email: {f['email'] or '-'} | Phone: {f['phone'] or '-'}"
                )
        return 0

    if args.command == "add":
        fbo = fbo_dir.upsert_fbo(
            icao=args.icao,
            name=args.name,
            email=args.email,
            phone=args.phone,
            contact_name=args.contact,
            brand=args.brand,
            website=args.website,
            unicom_freq=args.unicom,
            notes=args.notes,
        )
        if args.json:
            print(json.dumps(fbo, indent=2))
        else:
            print(f"Upserted FBO #{fbo['id']}: {fbo['icao']} — {fbo['name']} ({fbo['email'] or 'no email'})")
        return 0

    if args.command == "edit":
        updated = fbo_dir.update_fbo(
            args.id,
            name=args.name,
            email=args.email,
            phone=args.phone,
            contact_name=args.contact,
            brand=args.brand,
            website=args.website,
            unicom_freq=args.unicom,
            notes=args.notes,
            opt_out=args.opt_out,
        )
        if not updated:
            print(f"FBO #{args.id} not found.", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(updated, indent=2))
        else:
            print(f"Updated FBO #{updated['id']}: {updated['icao']} — {updated['name']} ({updated['email'] or 'no email'})")
        return 0

    if args.command == "update-price":
        res = core.apply_direct_fbo_prices(
            fbo_id=args.id,
            price_entries=[{
                "fuel_type": args.fuel,
                "service_type": args.service,
                "price": args.price,
            }],
            notes=args.notes,
            source="admin_direct",
            directory=core.DATA_DIR,
        )
        if args.json:
            print(json.dumps(res["fbo"], indent=2))
        else:
            fbo = res["fbo"]
            print(
                f"Published direct price for FBO #{fbo['id']} ({fbo['icao']} — {fbo['name']}): "
                f"{args.fuel} {args.service} ${args.price:.2f}"
            )
        return 0

    if args.command == "contact":
        target_ids: List[int] = []
        if args.id is not None:
            target_ids = [args.id]
        elif args.batch:
            batch = fbo_dir.list_fbos(
                icao=args.icao,
                has_email=True,
                stale_days=args.stale_days,
                limit=args.limit,
            )
            target_ids = [f["id"] for f in batch["fbos"] if not f.get("opt_out") or args.force]
        else:
            print("Specify either --id <FBO_ID> or --batch.", file=sys.stderr)
            return 2

        outputs = []
        for fid in target_ids:
            try:
                out = fbo_dir.send_outreach_email(
                    fbo_id=fid,
                    send=args.send,
                    include_update_link=args.with_link,
                    base_url=args.base_url,
                    custom_note=args.note,
                    force=args.force,
                )
                outputs.append(out)
                if not args.json:
                    mode = "SENT" if out.get("sent") else "DRY-RUN"
                    print(f"[{mode}] #{fid} {out['icao']} -> {out['recipient']} | {out['subject']}")
                    if out.get("dry_run"):
                        print("-" * 60)
                        print(out["text_body"].rstrip())
                        print("-" * 60)
            except Exception as exc:
                outputs.append({"ok": False, "fbo_id": fid, "error": str(exc)})
                print(f"[SKIP] #{fid}: {exc}", file=sys.stderr)

        if args.json:
            print(json.dumps(outputs, indent=2))
        return 0

    if args.command == "log":
        rows = fbo_dir.get_outreach_log(fbo_id=args.id, limit=args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(
                    f"{r['created_iso']} | #{r['fbo_id']} {r['icao']} | {r['fbo_name']} | "
                    f"{r['channel']} -> {r['status']} | {r['recipient_email'] or '-'} | {r['detail']}"
                )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
