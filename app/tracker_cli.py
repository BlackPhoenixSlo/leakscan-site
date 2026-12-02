#!/usr/bin/env python3
"""Leak tracker owner CLI (spec "Measures"): tenants, keys, caps, purge, report, daily pass. Uses TRACKER_DB.

  python3 app/tracker_cli.py tenant add <label> [--max N] | tenant cap <tenant_id> <n> | tenant list
  python3 app/tracker_cli.py tenant bb <tenant_id> --key-file PATH --project ID   (the tenant's own Browserbase creds)
  python3 app/tracker_cli.py key issue <tenant_id> | key revoke <tenant_id>
  python3 app/tracker_cli.py caps global [--daily-loads N] [--daily-judge N] (no flag: caps + today's spend) | caps tenant <tenant_id> --month-loads N
  python3 app/tracker_cli.py purge [--dry-run] | report | daily [--at ISO]
  python3 app/tracker_cli.py scan --tenant T [--watch W ...]   (a full scan now, past the slot and the cooldown, caps kept)
  python3 app/tracker_cli.py deep [--force] [--watch W ...] [--budget-s S]   (the night's registry_crawl pass; --force: outside the window)
"""
import argparse
import json
import sys

import tracker_budget
import tracker_db


def _tenant(c, tenant_id):
    if not c.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone():
        sys.exit(f"unknown tenant {tenant_id}")


def tenant_add(a):
    tid = tracker_db.new_id("tn_")
    with tracker_db.db() as c:
        c.execute("INSERT INTO tenants (tenant_id, label, creators_max, created_at) VALUES (?,?,?,?)",
                  (tid, a.label, a.max, tracker_db.now()))
    print(tid)


def tenant_cap(a):
    with tracker_db.db() as c:
        _tenant(c, a.tenant_id)
        c.execute("UPDATE tenants SET creators_max = ? WHERE tenant_id = ?", (a.n, a.tenant_id))


def tenant_bb(a):
    with open(a.key_file, encoding="utf-8") as fh:
        key = fh.read().strip()
    if not key or not a.project.strip():
        sys.exit("empty key or project")
    with tracker_db.db() as c:
        _tenant(c, a.tenant_id)
        c.execute("UPDATE tenants SET bb_key = ?, bb_project = ? WHERE tenant_id = ?", (key, a.project.strip(), a.tenant_id))
    print(f"browserbase creds set for {a.tenant_id}")


def tenant_list(a):
    month = tracker_db.day()[:7]
    with tracker_db.db() as c:
        for r in c.execute("SELECT t.tenant_id, t.label, t.creators_max, "
                           "(SELECT COUNT(*) FROM watches w WHERE w.tenant_id = t.tenant_id AND w.deleted_at IS NULL), "
                           "(SELECT COUNT(*) FROM tenant_keys k WHERE k.tenant_id = t.tenant_id AND k.revoked_at IS NULL), "
                           "t.month_loads FROM tenants t ORDER BY t.created_at, t.tenant_id").fetchall():
            print(f"{r[0]}\t{r[1]}\tmax={r[2]}\tused={r[3]}\tkeys={r[4]}\tmonth_loads={r[5]}"
                  f"\tloads_month={tracker_budget.month_loads_spent(c, r[0], month)}")


def key_issue(a):
    key = tracker_db.new_key()
    with tracker_db.db() as c:
        _tenant(c, a.tenant_id)
        c.execute("INSERT INTO tenant_keys (key_hash, tenant_id, issued_at) VALUES (?,?,?)",
                  (tracker_db.key_hash(key), a.tenant_id, tracker_db.now()))
    print(key)


def key_revoke(a):
    with tracker_db.db() as c:
        _tenant(c, a.tenant_id)
        n = c.execute("UPDATE tenant_keys SET revoked_at = ? WHERE tenant_id = ? AND revoked_at IS NULL",
                      (tracker_db.now(), a.tenant_id)).rowcount
    print(f"revoked {n}")


def caps_global(a):
    d = tracker_db.day()
    with tracker_db.db() as c:
        if a.daily_loads is None and a.daily_judge is None:
            loads, judge = c.execute("SELECT daily_loads, daily_judge FROM tracker_limits WHERE id = 1").fetchone()
            print(f"global\tdaily_loads={loads}\tdaily_judge={judge}\tloads_today={tracker_budget.day_spent(c, 'load', d)}"
                  f"\tjudge_today={tracker_budget.day_spent(c, 'judge_call', d)}")
            return
        c.execute("UPDATE tracker_limits SET daily_loads = COALESCE(?, daily_loads), "
                  "daily_judge = COALESCE(?, daily_judge) WHERE id = 1", (a.daily_loads, a.daily_judge))


def caps_tenant(a):
    with tracker_db.db() as c:
        _tenant(c, a.tenant_id)
        c.execute("UPDATE tenants SET month_loads = ? WHERE tenant_id = ?", (a.month_loads, a.tenant_id))


def _count(s):
    n = int(s)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def purge(a):
    import tracker_purge
    print(json.dumps(tracker_purge.run(tracker_db.now(), dry_run=a.dry_run), indent=2, sort_keys=True))


def report(a):
    import tracker_report
    print(tracker_report.text())


def daily(a):
    import tracker_scheduler
    at = tracker_db.parse(a.at) if a.at else None
    if a.at and at is None:
        sys.exit(f"bad --at {a.at}")
    out = tracker_scheduler.daily_pass(at)
    if out is not None:
        print(json.dumps(out, indent=2, sort_keys=True, default=str))


def scan(a):
    """One watch at a time (tracker_scheduler.scan_now); one line each: ids and counts, never a handle."""
    import tracker_scheduler
    import tracker_view
    with tracker_db.db() as c:
        _tenant(c, a.tenant)
        ws = {r[0]: r for r in c.execute("SELECT watch_id, paused, deleted_at, seeded_at FROM watches WHERE tenant_id = ? "
                                         "ORDER BY created_at, watch_id", (a.tenant,))}
    serps, total = {}, {}
    for wid in a.watch or ws:
        w = ws.get(wid)
        why = "unknown" if not w else "deleted" if w[2] else "paused" if w[1] else "unseeded" if not w[3] else None
        at = None if why else tracker_scheduler.scan_now(wid, serps)
        if not at:
            print(f"{wid}\tskipped={why or 'in_flight'}", flush=True)
            continue
        with tracker_db.db() as c:
            outcome = c.execute("SELECT outcome FROM daily_scans WHERE watch_id = ? AND started_at = ?",
                                (wid, at)).fetchone()
            lanes = dict(c.execute("SELECT lane, state FROM lane_state WHERE watch_id = ? AND last_attempt_at >= ?",
                                   (wid, at)).fetchall())
            loads = c.execute("SELECT COALESCE(SUM(used), 0) FROM load_reservation WHERE watch_id = ? AND unit = 'load' "
                              "AND created_at >= ?", (wid, at)).fetchone()[0]
            media, thumbs = c.execute("SELECT COALESCE(SUM(created_at >= ?), 0), COALESCE(SUM(thumb_seen_at >= ?), 0) "
                                      "FROM leaks WHERE watch_id = ? AND kind = 'media'", (at, at, wid)).fetchone()
        lane = {k: lanes.get(k, "not_run") for k, _ in tracker_view.LANES if k != "registry_crawl"}
        for k, v in lane.items():
            total[f"{k}={v}"] = total.get(f"{k}={v}", 0) + 1
        print("\t".join([wid, f"scan={outcome[0] if outcome else None}", *(f"{k}={v}" for k, v in lane.items()),
                         f"loads={loads}", f"media_new={media}", f"thumbs={thumbs}"]), flush=True)
    print("total\t" + "\t".join(f"{k}:{n}" for k, n in sorted(total.items())))


def deep(a):
    import tracker_deep
    out = tracker_deep.run(a.watch or None, force=a.force, budget_s=a.budget_s)
    print(json.dumps(out))
    return 3 if out.get("incomplete") or out.get("locked") else 0


def sitethumbs(a):
    import tracker_sitethumb
    print(json.dumps(tracker_sitethumb.run(a.watch, cap=a.cap), sort_keys=True))


def main(argv=None):
    p = argparse.ArgumentParser(prog="tracker_cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tenant").add_subparsers(dest="sub", required=True)
    x = t.add_parser("add")
    x.add_argument("label")
    x.add_argument("--max", type=int, default=5)
    x.set_defaults(fn=tenant_add)
    x = t.add_parser("cap")
    x.add_argument("tenant_id")
    x.add_argument("n", type=int)
    x.set_defaults(fn=tenant_cap)
    t.add_parser("list").set_defaults(fn=tenant_list)
    x = t.add_parser("bb")
    x.add_argument("tenant_id")
    x.add_argument("--key-file", required=True)
    x.add_argument("--project", required=True)
    x.set_defaults(fn=tenant_bb)
    k = sub.add_parser("key").add_subparsers(dest="sub", required=True)
    for name, fn in (("issue", key_issue), ("revoke", key_revoke)):
        x = k.add_parser(name)
        x.add_argument("tenant_id")
        x.set_defaults(fn=fn)
    k = sub.add_parser("caps").add_subparsers(dest="sub", required=True)
    x = k.add_parser("global")
    x.add_argument("--daily-loads", type=_count)
    x.add_argument("--daily-judge", type=_count)
    x.set_defaults(fn=caps_global)
    x = k.add_parser("tenant")
    x.add_argument("tenant_id")
    x.add_argument("--month-loads", type=_count, required=True)
    x.set_defaults(fn=caps_tenant)
    x = sub.add_parser("purge")
    x.add_argument("--dry-run", action="store_true")
    x.set_defaults(fn=purge)
    sub.add_parser("report").set_defaults(fn=report)
    x = sub.add_parser("daily")
    x.add_argument("--at")
    x.set_defaults(fn=daily)
    x = sub.add_parser("scan")
    x.add_argument("--tenant", required=True)
    x.add_argument("--watch", action="append")
    x.set_defaults(fn=scan)
    x = sub.add_parser("deep")
    x.add_argument("--force", action="store_true")
    x.add_argument("--watch", action="append")
    x.add_argument("--budget-s", type=int)
    x.set_defaults(fn=deep)
    x = sub.add_parser("sitethumbs")
    x.add_argument("--watch", action="append")
    x.add_argument("--cap", type=int, default=400)
    x.set_defaults(fn=sitethumbs)
    a = p.parse_args(argv)
    tracker_db.init()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
