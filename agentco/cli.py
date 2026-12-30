"""`python3 -m agentco <command>` — serve, digest, pulse, gate1, metrics, keygen.

Dry-run by default everywhere it matters. `digest` prints and does not deliver
unless asked, and does not send anywhere unless asked twice
(`--deliver --post`).

That second gate is not ceremony. Delivery reaches other people, and the
difference between a tool you can hand a colleague and one you cannot is
whether running it by mistake can message somebody.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from agentco import ado, routing, umbrella
from agentco import db, divergence, hook, inject, leases, metrics
from agentco.publish import Registry
from agentco.sop import SopLibrary, resolve_sop_store
from agentco.stores import open_queue, open_sop_library, resolve_db_path, resolve_operator
from agentco.work import Queue, resolve_work_store


def _conn(args):
    return db.connect(resolve_db_path(args.db))


def cmd_serve(args) -> int:
    # Imported here, not at the top: the server needs the `server` extra (FastAPI,
    # uvicorn) and every other command, `--help` included, must run without it (#114).
    import uvicorn

    from agentco import app as app_module

    application = app_module.create_app(db_path=args.db, operator=args.operator)
    # Loopback by default. Binding 0.0.0.0 on a service holding a company's
    # scope claims should be a deliberate act, not the default a copy-pasted
    # command inherits.
    uvicorn.run(application, host=args.host, port=args.port, log_level="info")
    return 0


def cmd_serve_mcp(args) -> int:
    """Run the MCP surface over stdio.

    Separate from `serve` because the transports are not interchangeable: HTTP
    listens on a port and several clients share it, while stdio is one process
    per client, launched BY the harness and speaking JSON-RPC on its own
    stdout. Anything else printed to that stdout corrupts the channel, which is
    why this command takes no `--verbose` and prints nothing itself.
    """
    from agentco.mcp_server import create_server

    server = create_server(
        db_path=args.db,
        work_store=args.work_store,
        sop_store=args.sop_store,
        actor=args.actor,
    )
    server.run()
    return 0


def cmd_digest(args) -> int:
    conn = _conn(args)
    collected = divergence.collect(conn)
    text = divergence.render_text(collected)

    # Stuck gates ride the digest that already exists rather than getting a
    # surface of their own. A second periodic report is a second thing to
    # remember to read, and the failure mode of an abandoned gate is precisely
    # that nobody is looking.
    if args.work_store is not None:
        from agentco import verifiers
        from agentco.work import Queue, resolve_work_store

        stuck = verifiers.quarantine_digest(Queue(resolve_work_store(args.work_store)))
        collected["stuckGates"] = stuck["stuckGates"]
        text = f"{text}\n\n{verifiers.render_quarantine(stuck)}"
    print(text)

    if not args.deliver:
        print(
            "\n(dry run — nothing delivered, nothing marked. "
            "Re-run with --deliver at the cadence boundary.)",
            file=sys.stderr,
        )
        return 0

    # External delivery happens BEFORE `divergence.deliver` marks these
    # pointers reported. Found in review: the reverse order meant a failed
    # `--post` (parent hub down, webhook unreachable) still marked every
    # moved pointer as said-once, so it silently never appeared in any later
    # digest either — "eventually consistent" was actually "at most once."
    # `--deliver` with no `--post` is unaffected: there is nothing external
    # to fail on, so marking immediately is correct, same as before.
    if args.post:
        from agentco import delivery

        try:
            delivery.send(text, collected, via=args.via)
        except (delivery.DeliveryNotConfigured, delivery.DeliveryFailed) as exc:
            print(f"digest delivery failed, nothing marked delivered: {exc}", file=sys.stderr)
            return 1
        print(f"Delivered via {args.via}.", file=sys.stderr)

    delivered = divergence.deliver(conn, collected)
    print(f"\nDelivered {delivered} DivergenceObserved event(s).", file=sys.stderr)
    return 0


def cmd_inject(args) -> int:
    """Tier-1 context injection — splice AgentCo status into `CLAUDE.md`/`AGENTS.md`.

    Dry-run by default, same posture as `digest`: a diff is always printed,
    and nothing on disk changes unless `--write` is passed. This is the
    command a scheduled job runs with `--write`; a human runs it bare first
    to see exactly what would change.

    The content is deliberately repo-scoped — live scope claims, which are
    meant to be public. Per-person state (divergence on your own snapshots)
    belongs in a session hook, not in a shared file; see
    `inject.render_session_block`.
    """
    conn = _conn(args)
    # REPO-scoped, and `--repo` is required rather than defaulted. The target is
    # a file the whole team reads and most repos commit, so the content must be
    # about the repo, not about whoever happens to run the scheduled job. An
    # actor default here would quietly publish one person's snapshots and claims
    # to everybody, permanently, via version control.
    live = leases.live_leases(conn, args.repo)
    block = inject.render_repo_block(live, repo=args.repo)

    results = inject.run([Path(t) for t in args.targets], block, write=args.write)
    exit_code = 0
    for result in results:
        print(f"{result.path}: {result.status} — {result.reason}")
        if result.diff:
            print(result.diff)
        if result.status == "error":
            exit_code = 1

    if not args.write and any(r.status == "would_write" for r in results):
        print("\n(dry run — nothing written. Re-run with --write to apply.)", file=sys.stderr)
    return exit_code


def cmd_sync(args) -> int:
    """One pass of the feed into the local procedure cache.

    Exits non-zero on a transport or configuration failure, because the caller
    decides what to do about it. The `SessionStart` hook wraps this; a cron or a
    person wants to know.
    """
    from agentco.sync import AsopCache, Sync, registry_from_env

    try:
        registry = registry_from_env()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    cache = AsopCache(args.root) if args.root else AsopCache()
    try:
        report = Sync(registry, cache, limit=args.limit).once()
    except Exception as exc:  # noqa: BLE001 - reported with its type, not swallowed
        print(f"sync failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(report.summary())
    for label, ids in (("activated", report.activated), ("updated", report.updated),
                       ("retired", report.retired)):
        for asop_id in ids:
            print(f"  {label}: {asop_id}")
    for asop_id in report.unreadable:
        print(f"  UNREADABLE (skipped, cursor advanced): {asop_id}", file=sys.stderr)
    print(f"holding {len(cache.held())} procedure(s) in {cache.dir}")
    return 0


def cmd_prune(args) -> int:
    """Roll poll traffic older than the window into a daily summary, then delete it.

    Dry by default. A command that deletes rows the first time somebody types it
    to see what it does is a command that teaches people not to type it.
    """
    from datetime import datetime, timedelta, timezone

    from agentco import db, metrics

    # `resolve_db_path`, as `_conn` uses: it is not in agentco.stores,
    # and importing it from there made every `agentco prune` an ImportError.
    conn = db.connect(resolve_db_path(args.db))
    before = datetime.now(timezone.utc) - timedelta(days=args.days)

    kept = conn.execute(
        "SELECT COUNT(*) AS n FROM calls WHERE verb IN "
        f"({','.join('?' for _ in metrics.RETAINED_VERBS)})",
        metrics.RETAINED_VERBS,
    ).fetchone()["n"]  # pyright: ignore[reportOptionalSubscript] -- COUNT(*) always yields a row
    doomed = conn.execute(
        "SELECT COUNT(*) AS n FROM calls WHERE at < ? AND verb NOT IN "
        f"({','.join('?' for _ in metrics.RETAINED_VERBS)})",
        (before.isoformat(), *metrics.RETAINED_VERBS),
    ).fetchone()["n"]  # pyright: ignore[reportOptionalSubscript] -- COUNT(*) always yields a row

    print(f"retention window: {args.days} days (before {before.date().isoformat()})")
    print(f"publishing rows kept at any age: {kept}  (verbs: {', '.join(metrics.RETAINED_VERBS)})")
    print(f"older poll rows in scope:        {doomed}")

    if not args.apply:
        print("\n(dry run — nothing written. Re-run with --apply.)", file=sys.stderr)
        return 0

    report = metrics.roll_up_and_prune_calls(conn, before=before)
    print(f"summarised into {report['summarisedRows']} daily row(s) "
          f"across {report['rolledUpDays']} day(s); deleted {report['deleted']}")
    return 0


def cmd_prune_events(args) -> int:
    """Delete change-feed events older than the window, recording the retention floor.

    Dry by default, as `prune` is. A cursor older than the new floor will be
    refused `cursor_expired` from then on — loudly, never as a silent gap.
    """
    from datetime import datetime, timedelta, timezone

    from agentco import db, events

    conn = db.connect(resolve_db_path(args.db))
    before = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
    report = events.prune(conn, before=before, dry_run=not args.apply)
    print(f"retention window: {args.days} days (events before {before[:10]})")
    print(f"floor: {report['previousFloor']} -> {report['retainedFrom']}; events in scope: {report['deleted']}")
    if not args.apply:
        print("\n(dry run — nothing written. Re-run with --apply.)", file=sys.stderr)
    return 0


def cmd_revoke(args) -> int:
    """Remove one actor from the key table. Dry by default.

    `keygen` deliberately never writes the file — "a tool that writes secrets to
    a path it guessed is how a secret ends up in a git repo". The risk here is
    the other one: a revocation that did not happen because somebody edited the
    wrong copy. So this writes, and the path is explicit or comes from the
    environment the server itself reads, never guessed.

    Revocation takes effect on the NEXT REQUEST, with no restart. `auth.load_keys`
    caches on the file's stamp rather than on a clock, precisely so that "how
    long until the key I revoked stops working" has an answer an operator can
    state out loud: it already has.
    """
    import json as _json
    import os as _os
    from pathlib import Path as _Path

    from agentco.auth import KEYS_ENV_VAR

    target = args.keys or _os.environ.get(KEYS_ENV_VAR)
    if not target:
        print(f"no key file named: pass one, or set {KEYS_ENV_VAR}", file=sys.stderr)
        return 2
    path = _Path(target)
    try:
        table = _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(table, dict):
        print(f"{path} is not an actor -> secret object", file=sys.stderr)
        return 1

    if args.owner:
        # The whole point of recording an owner: offboarding is ONE act per
        # person, not a hunt for the two or three keys they happened to run.
        from agentco.auth import load_identities

        identities = load_identities(path)
        doomed = sorted(name for name, ident in identities.items()
                        if ident.owner == args.actor or name == args.actor)
        if not doomed:
            print(f"nothing answers to {args.actor!r} in {path}, and it holds no key itself. "
                  f"Nothing to revoke.")
            return 0
        remaining = {k: v for k, v in table.items() if k not in doomed}
        print(f"{path}: revoking {len(doomed)} identit(y/ies) answering to {args.actor!r}:")
        for name in doomed:
            owned_by = identities[name].owner
            print(f"  {name}" + (f"  (owned by {owned_by})" if owned_by else "  (the person's own key)"))
        if not args.apply:
            print("\n(dry run — nothing written. Re-run with --apply.)", file=sys.stderr)
            return 0
        _write_table(path, remaining)
        print(f"revoked {len(doomed)}. They stop working on the next request — no restart.")
        return 0

    if args.actor not in table:
        # Not an error worth failing a script over, and worth SAYING: an
        # operator who typed a name that is not there has not revoked anybody,
        # and silence would read as success.
        print(f"{args.actor!r} is not in {path} — nothing to revoke. "
              f"Present: {', '.join(sorted(table)) or '(none)'}")
        return 0

    remaining = {k: v for k, v in table.items() if k != args.actor}
    print(f"{path}: revoking {args.actor!r}, leaving {len(remaining)} actor(s)")
    if not args.apply:
        print("\n(dry run — nothing written. Re-run with --apply.)", file=sys.stderr)
        return 0

    # Atomic, and the mode is carried over rather than recreated at whatever
    # umask happens to be set: a key table that lands world-readable during a
    # revocation is a worse outcome than the access being revoked slowly.
    _write_table(path, remaining)
    print(f"revoked. It stops working on the next request — no restart.")
    return 0


def _write_table(path, table) -> None:
    """Atomic, and carrying the file's mode rather than recreating it.

    A key table that lands world-readable DURING a revocation is a worse
    outcome than the access being revoked slowly.
    """
    import json as _json
    import os as _os

    mode = path.stat().st_mode & 0o777
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(_json.dumps(table, indent=2, sort_keys=True), encoding="utf-8")
    _os.chmod(tmp, mode)
    tmp.replace(path)


def cmd_hook_install(args) -> int:
    result = hook.install(args.settings, command=args.command, write=args.write)
    print(f"{result.path}: {result.status} — {result.reason}")
    if result.diff:
        print(result.diff)
    if not args.write and result.status == "would_install":
        print("\n(dry run — nothing written. Re-run with --write to apply.)", file=sys.stderr)
    return 1 if result.status == "error" else 0


def cmd_hook_uninstall(args) -> int:
    result = hook.uninstall(args.settings, write=args.write)
    print(f"{result.path}: {result.status} — {result.reason}")
    if result.diff:
        print(result.diff)
    if not args.write and result.status == "would_uninstall":
        print("\n(dry run — nothing written. Re-run with --write to apply.)", file=sys.stderr)
    return 1 if result.status == "error" else 0


def cmd_gate1(args) -> int:
    conn = _conn(args)
    status = metrics.gate1_status(conn, operator=resolve_operator(args.operator))
    if args.json:
        print(json.dumps(status, indent=2))
        return 0 if status["met"] else 1

    print(f"{status['gate']}: {'MET' if status['met'] else 'NOT MET'}")
    print(f"  criterion: {status['criterion']}")
    print(
        f"  streak: {status['currentStreakWeeks']}/{status['weeksRequired']} "
        f"consecutive weeks (longest ever: {status['longestStreakWeeks']})"
    )
    print(f"  week in progress (excluded): {status['weekInProgress']}")
    print("  by completed week:")
    for week, publishers in status["byWeek"].items():
        marker = "✓" if len(publishers) >= 2 else " "
        names = ", ".join(publishers) if publishers else "—"
        print(f"    {marker} {week}: {len(publishers)} publisher(s)  {names}")
    return 0 if status["met"] else 1


def cmd_metrics(args) -> int:
    conn = _conn(args)
    report = {
        "gate1": metrics.gate1_status(conn, operator=resolve_operator(args.operator)),
        "latency": metrics.verb_latency(conn),
        "timeToFirstEvent": metrics.time_to_first_event(conn),
        "conflictPrecision": metrics.conflict_precision(conn),
        "l1Conversion": metrics.l1_conversion(conn),
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    g = report["gate1"]
    print(f"GATE 1: {'MET' if g['met'] else 'NOT MET'} — streak {g['currentStreakWeeks']}/{g['weeksRequired']}")
    print("\nPer-verb latency (SLO: submit p99 ≤ 300ms, query p99 ≤ 500ms):")
    for row in report["latency"]:
        p99 = f"{row['p99Ms']}ms" if row["p99Ms"] is not None else "—"
        flag = "  ⚠ SLO BREACH" if row["breach"] else ""
        print(f"  {row['verb']:<16} n={row['calls']:<5} p50={row['p50Ms']} p95={row['p95Ms']} p99={p99}{flag}")
    print("\nTime to first accepted publish:")
    for row in report["timeToFirstEvent"]:
        secs = row["secondsToFirstAccept"]
        when = f"{secs}s" if secs is not None else "NEVER PUBLISHED"
        print(f"  {row['actor']:<24} {when}   refusals before first success: {row['refusalsBeforeFirstAccept']}")
    cp = report["conflictPrecision"]
    print(f"\nConflict precision: {cp['precision']} ({cp['conflictsActedOn']}/{cp['conflictsFired']})")
    print(f"  {cp['verdict']}")

    l1 = report["l1Conversion"]
    count = l1["conversionCount"]
    # `—` and `0` are different findings and must not render the same. One says
    # nobody has arrived at L1 yet; the other says they arrived and stopped.
    shown = "—" if count is None else str(count)
    print(f"\nL1 conversion: {shown} authenticated conversion(s)")
    print(f"  L1 harnesses (last {l1['windowWeeks']}w): {', '.join(l1['l1Labels']) or '—'}")
    print(f"  L2 publishers (last {l1['windowWeeks']}w): {', '.join(l1['l2Actors']) or '—'}")
    print(f"  {l1['verdict']}")
    if l1["ladderFalsified"]:
        print("  ⚠ LADDER FALSIFIED on its own written criterion — see the ADR's alternative (a)")
    return 0


def cmd_ado_pull(args) -> int:
    """Read work items from Azure DevOps and file them onto the queue.

    Dry-run by default, the same posture as `digest` and `inject`: this writes
    into a queue that other people's agents poll, so running it by mistake
    should cost nothing but a printed table.

    Nothing here writes to Azure DevOps. The adapter issues reads only, and a
    repeat run is a no-op because every item is keyed on its ADO id.

    With `--routes`, each item is filed as an INSTANCE of the procedure its
    rule selects, and inherits that file's `assign` and `requires`. Without it,
    items are filed bare — which is fine for a queue nobody has written
    procedures for yet, and wrong the moment somebody has.
    """
    connector = _ado_connector(args)
    fetch = ado.make_fetcher(ado.resolve_pat(connector.pat_env))
    ids = [int(i) for i in args.ids.split(",")] if args.ids else None
    routes = routing.load(args.routes) if args.routes else None

    payloads, dropped = ado.pull(
        fetch,
        connector,
        ids=ids,
        assign=args.assign or (routes.assign if routes else None),
    )
    requires = list(args.requires.split(",")) if args.requires else list(routes.requires if routes else ())

    plan = []
    for payload in payloads:
        view = ado.route_view(payload)
        sop_key, sop_id, matched = routes.sop_id_for(view) if routes else (None, None, False)
        plan.append({"payload": payload, "sop_key": sop_key, "sop_id": sop_id, "matched": matched})

    for row in plan:
        meta = row["payload"]["metadata"]
        # A default hit is marked, not hidden: it is the signal that the rules
        # do not yet cover this backlog.
        tag = row["sop_key"] or "-"
        if row["sop_key"] and not row["matched"]:
            tag += " (default)"
        print(f"  {meta['adoState']:<10} {tag:<22} {row['payload']['title']}")
    if not plan:
        print("  (nothing matched)")

    # Never a silent truncation: a filter that quietly discards half the results
    # reads exactly like a query that found half as much.
    for row in dropped:
        print(f"  {'dropped':<10} {'':<22} {row['title']}  — {row['reason']}")

    assignee = args.assign or (routes.assign if routes else None)
    if not args.write:
        print(
            f"\n{len(plan)} item(s) would be filed"
            + (f", assigned to {assignee}" if assignee else "")
            + (f", requiring [{', '.join(requires)}]" if requires else "")
            + ". Re-run with --write."
        )
        if routes and any(r["sop_key"] and not r["matched"] for r in plan):
            print("(items marked (default) matched no rule — add one, or accept the default.)")
        return 0

    if args.registry_url:
        secret = os.environ.get(args.secret_env)
        if not args.actor or not secret:
            print(
                f"--registry-url needs --actor and {args.secret_env} in the environment.",
                file=sys.stderr,
            )
            return 2
        registry = Registry(args.actor, secret, args.registry_url)

        def file_one(row: dict) -> tuple[str, str, str]:
            p = row["payload"]
            common: dict[str, Any] = dict(
                title=p["title"], source=p["source"], sourceId=p["sourceId"],
                metadata=p["metadata"], requires=requires,
                **({"assignedAgent": p["assignedAgent"]} if p["assignedAgent"] else {}),
            )
            if row["sop_id"]:
                run = registry.sop_run(
                    row["sop_id"],
                    inputs=p.get("inputs") or {},
                    bindings=_bindings_for(routes, p["assignedAgent"] or assignee),
                    **{k: v for k, v in common.items() if k != "assignedAgent"},
                )["run"]
                return run["runId"], _run_assignees(run), row["sop_key"] or "-"
            title = common.pop("title")
            item = registry.work_create(title, **common)["item"]
            return item["id"], item.get("assigned_agent") or "-", row["sop_key"] or "-"
    else:
        queue = open_queue(args.work_store)
        library = open_sop_library(args.sop_store)

        def file_one(row: dict) -> tuple[str, str, str]:
            p = row["payload"]
            common: dict[str, Any] = dict(
                source=p["source"], source_id=p["sourceId"], metadata=p["metadata"],
                assigned_agent=p["assignedAgent"], requires=requires,
            )
            if row["sop_id"]:
                run = library.run(
                    row["sop_id"], queue, title=p["title"],
                    inputs=p.get("inputs") or {},
                    bindings=_bindings_for(
                        routes, p["assignedAgent"] or assignee, library, row["sop_id"]
                    ),
                    **{k: v for k, v in common.items() if k != "assigned_agent"},
                )
                return run["runId"], _run_assignees(run), row["sop_key"] or "-"
            item = queue.create(p["title"], **common)
            return item.id, item.assigned_agent or "-", row["sop_key"] or "-"

    filed = [file_one(row) for row in plan]
    print(f"\nfiled {len(filed)} item(s):")
    for item_id, who, sop_key in filed:
        print(f"  {item_id}  assigned={who:<10} sop={sop_key}")
    return 0


def _bindings_for(routes, fallback, library=None, sop_id=None) -> dict:
    """Which actor fills each ROLE of the procedure an intake item routes to.

    Since ASOP v3 a procedure names roles and the plane never invents a
    binding, so an intake pass filing runs has to say who its implementer and
    its validator are. The routes file's `bindings` map is the answer; where it
    is silent, every role the ASOP declares falls back to the assignee.

    That fallback is right for a single-role procedure and WRONG for one with
    a separation of duties — and it is wrong loudly: `run` refuses the whole
    thing with `constraint_unsatisfiable` naming the roles, rather than
    quietly binding the same agent to implementer and validator, which is the
    one outcome the constraint exists to prevent.
    """
    declared = dict(getattr(routes, "bindings", None) or {})
    if library is not None and sop_id:
        asop = library.get(sop_id)
        for role in (asop.roles if asop else {}):
            declared.setdefault(role, fallback)
    return {role: actor for role, actor in declared.items() if actor}


def _run_assignees(run: dict) -> str:
    """Every distinct binding the filed run used, for the one-line report.

    A run has one bead per step and they are not all the same actor's, so
    there is no single "assigned=" to print any more.
    """
    seen: list[str] = []
    for step in run.get("steps") or []:
        binding = step.get("binding")
        if binding and binding not in seen:
            seen.append(binding)
    return ",".join(seen) or "-"


def _ado_connector(args) -> "ado.Connector":
    """The connector file, with any CLI flag overriding one field of it.

    A file rather than a dozen flags because which project, which team area,
    which work item types and which tags count as intake are facts about one
    organisation's backlog — the same class of thing as the org URL, and the
    same reason they are not constants. The flags stay for a one-off query
    without editing config.

    Built with `dataclasses.replace` rather than by naming every field. The
    enumerated version silently dropped `exclude_title_matches` the day it was
    added — the file said to exclude a product, the CLI rebuilt the connector
    without that field, and the pull returned it anyway with nothing reporting
    a problem. Any hand-kept list of fields eventually disagrees with the
    dataclass; this cannot.
    """
    base = ado.load_connector(args.connector) if args.connector else None

    # Only what the caller actually passed. `None` here means "not overridden",
    # which is why an empty --contains cannot be expressed as a flag: clearing a
    # configured value is an edit to the file, where a reader can see it.
    overrides = {
        "org_url": args.org_url,
        "project": args.project,
        "contains": args.contains,
        "wiql": args.wiql,
        "limit": args.limit,
        "pat_env": args.pat_env,
        "area_path": args.area_path,
        "types": tuple(t.strip() for t in args.types.split(",") if t.strip()) if args.types else None,
        "tags": tuple(t.strip() for t in args.tags.split(",") if t.strip()) if args.tags else None,
    }
    overrides = {k: v for k, v in overrides.items() if v is not None}

    if base is None:
        if not overrides.get("org_url") or not overrides.get("project"):
            raise SystemExit(
                "need --connector, or both --org-url and --project. Which project, "
                "which team area and which work item types are pulled is configuration."
            )
        return ado.Connector(**overrides)
    return replace(base, **overrides)


def cmd_drain(args) -> int:
    """Publish everything in the outbox, once, and say what happened.

    This is the other half of L1: an agent appends a line with no credential
    and no package, and this signs it with the machine's. Run it on a schedule
    — a drainer nobody scheduled is a file nobody reads, and the agent that
    wrote the line has already exited by the time anyone notices.

    Exit status is about the RUN, not about the lines. A refused line is a
    successful drain that carries bad news: the line reached the registry, the
    registry declined it, and the receipt says why. Non-zero is reserved for
    "this drain could not do its job" — no credential, or nothing to sign with
    — because a cron job that exits non-zero on somebody else's malformed
    payload trains its owner to ignore the alert.
    """
    from agentco import outbox as outbox_mod
    from agentco.publish import Registry

    box = outbox_mod.Outbox(outbox_mod.resolve_node_dir(args.node_dir))

    pending = box.pending()
    if args.dry_run:
        report = {
            "state": "dry-run",
            "nodeDir": str(box.dir),
            "pending": [{"lineId": r["line_id"], "verb": r["verb"]} for r in pending],
        }
        print(json.dumps(report, indent=2) if args.json else _drain_text(report))
        return 0

    missing = [v for v in ("AGENTCO_ACTOR", "AGENTCO_SECRET", "AGENTCO_URL") if not os.environ.get(v)]
    if missing:
        print(
            f"cannot drain: {', '.join(missing)} not set. The drainer holds the "
            f"machine credential — that is the whole reason the agent side needs "
            f"none. Set these where the SCHEDULER can see them (a launchd "
            f"EnvironmentVariables block, a systemd EnvironmentFile); a shell "
            f"profile is not read by either.",
            file=sys.stderr,
        )
        return 2

    registry = Registry(
        os.environ["AGENTCO_ACTOR"],
        os.environ["AGENTCO_SECRET"],
        os.environ["AGENTCO_URL"],
        # Every line this run publishes came from the outbox, which is the one
        # fact the registry cannot work out for itself: the signature says this
        # machine, and the machine is the drainer either way.
        via="outbox",
    )
    result = outbox_mod.drain(box, outbox_mod.registry_publisher(registry))
    result["nodeDir"] = str(box.dir)
    print(json.dumps(result, indent=2) if args.json else _drain_text(result))
    return 0


def _drain_text(result: dict) -> str:
    lines = [f"outbox: {result['nodeDir']}"]
    if result["state"] == "dry-run":
        lines.append(f"  {len(result['pending'])} line(s) pending, nothing sent")
        for row in result["pending"]:
            lines.append(f"    {row['lineId']}  {row['verb']}")
        return "\n".join(lines)
    if result["state"] == "skipped":
        lines.append(f"  skipped: {result['detail']}")
        return "\n".join(lines)
    lines.append(
        f"  published {result['published']}, refused {result['refused']}, "
        f"retryable {result['retryable']}, quarantined {result['quarantined']}"
    )
    for receipt in result.get("receipts", []):
        state = receipt["state"]
        if state == "published":
            continue
        detail = receipt.get("remediation") or receipt.get("detail") or ""
        lines.append(f"    {state}: {receipt.get('verb') or '?'} — {detail}")
    return "\n".join(lines)


def cmd_hub_id(args) -> int:
    """Print this hub's generated id and its configured label.

    The id (128 bits, generated at first start, stored in the registry database)
    is what an envelope will name; the label (`AGENTCO_HUB_ID`) is only a name
    for people. Generating on first call is deliberate: the same function
    `serve` runs, so the printed id is the one the hub will have.
    """
    from agentco import hubid
    from agentco.memory import resolve_hub_id

    conn = _conn(args)
    uid, label = hubid.ensure(conn), resolve_hub_id(None)
    if args.json:
        print(json.dumps({"hubId": uid, "label": label}))
    else:
        print(f"id:    {uid}")
        print(f"label: {label}")
    return 0


def cmd_umbrella(args) -> int:
    """`agentco umbrella view`: read this umbrella hub's `GET /views/umbrella` (ADR 0017).

    The fan-out runs on the umbrella hub, which holds the member credentials;
    this command only needs a credential the umbrella lists as a viewer.
    Nothing is written locally.
    """
    from agentco.publish import RegistryError

    missing = [v for v in ("AGENTCO_ACTOR", "AGENTCO_SECRET", "AGENTCO_URL") if not os.environ.get(v)]
    if missing:
        print(f"cannot read the umbrella: {', '.join(missing)} not set.", file=sys.stderr)
        return 2
    registry = Registry(os.environ["AGENTCO_ACTOR"], os.environ["AGENTCO_SECRET"], os.environ["AGENTCO_URL"])
    try:
        body = registry._call("GET", "/views/umbrella")
    except RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(body, indent=2))
        return 0
    print(_umbrella_text(body))
    return 0


def cmd_umbrella_ritual(args) -> int:
    """`agentco umbrella ritual`: ONE concatenated ritual summary over every member (ADR 0018).

    Reads `GET /views/umbrella/ritual` on the umbrella hub. Markdown by default;
    `--json` prints the body as returned. Nothing is written locally.
    """
    import urllib.parse
    from datetime import datetime, timedelta, timezone

    from agentco import umbrella as umbrella_module, views
    from agentco.publish import RegistryError

    if args.since and args.since_hours is not None:
        print("give --since or --since-hours, not both.", file=sys.stderr)
        return 2
    try:
        if args.since:
            since = views.parse_since(args.since)
        else:
            hours = 24.0 if args.since_hours is None else args.since_hours
            if not 0 < hours <= 24 * 90:
                raise ValueError("--since-hours must be above 0 and at most 2160")
            since = datetime.now(timezone.utc) - timedelta(hours=hours)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    missing = [v for v in ("AGENTCO_ACTOR", "AGENTCO_SECRET", "AGENTCO_URL") if not os.environ.get(v)]
    if missing:
        print(f"cannot read the umbrella: {', '.join(missing)} not set.", file=sys.stderr)
        return 2
    registry = Registry(os.environ["AGENTCO_ACTOR"], os.environ["AGENTCO_SECRET"], os.environ["AGENTCO_URL"])
    query = "?since=" + urllib.parse.quote(since.isoformat(), safe="")
    try:
        body = registry._call("GET", "/views/umbrella/ritual", query=query)
    except RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(body, indent=2))
    else:
        print(umbrella_module.render_ritual_markdown(body), end="")
    return 0


def cmd_umbrella_file(args) -> int:
    """`agentco umbrella file <member> "title"`: send a decision or task down to a member (ADR 0019).

    Signs with the credential that member issued, read from this umbrella's
    members file. `--as` names who is acting for the umbrella and must be a
    viewer the file lists; the member records it beside the signing actor.
    """
    from agentco.publish import RegistryError

    try:
        config = umbrella.load_config(args.members)
        if config is None:
            print(f"this hub is not an umbrella: {umbrella.MEMBERS_ENV_VAR} is not set (or pass --members).", file=sys.stderr)
            return 2
        body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else None
        result = umbrella.file_to_member(
            config, args.member, args.title, viewer=args.as_viewer, kind=args.kind, assign=args.assign,
            body=body.strip() if body else None, natural_key=args.natural_key)
    except (umbrella.UmbrellaConfigError, ValueError, OSError) as exc:
        print(f"not filed: {exc}", file=sys.stderr)
        return 2
    except RegistryError as exc:
        print(f"the member refused: {exc}", file=sys.stderr)
        return 1
    item = result.get("item", {})
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"filed {item.get('id')} on {args.member}: {item.get('title')}"
              + (f" (assigned to {item['assigned_agent']})" if item.get("assigned_agent") else ""))
    return 0


def _umbrella_text(body: dict) -> str:
    def rows(view: dict) -> list[str]:
        out = []
        for panel in ("askedOfMe", "mine"):
            for r in view.get(panel, []):
                out.append(f"    [{panel}] {r['title']}  ({r['status']}, {r['ageSeconds']}s)")
        return out or ["    (nothing open)"]

    head = body.get("umbrella", {})
    lines = [f"umbrella: {head.get('label')}", "  self"]
    lines += rows(body.get("self", {}))
    for m in body.get("members", []):
        suffix = f"  ({m['error']})" if m.get("error") else f"  age {m.get('ageSeconds', '?')}s"
        lines.append(f"  member {m['label']}: {m['status']}{suffix}")
        if m["status"] == "ok":
            lines += rows(m["view"])
    return "\n".join(lines)


def cmd_human_key(args) -> int:
    """Enrol, revoke and list people's signing keys (ADR 0008 §3.2).

    Local only, on purpose: there is no enrolment verb on the wire. Refusals
    print their code and remediation and exit 1; nothing is written.
    """
    from asop.revision import humans_from_env

    from agentco import humankeys
    from agentco.errors import Refusal
    from agentco.memory import resolve_hub_id

    conn = _conn(args)
    by = resolve_operator(getattr(args, "by", None))
    try:
        if args.action == "enrol":
            with open(args.public_key, "rb") as handle:
                data = handle.read()
            keys = [humankeys.enrol(conn, human=args.human, public_key=data,
                                    fingerprint=args.fingerprint, by=by,
                                    humans=humans_from_env(), label=resolve_hub_id(None))]
        elif args.action == "revoke":
            if bool(args.key_id) == bool(args.human):
                print("revoke takes a key id, or --human to revoke every key of one person",
                      file=sys.stderr)
                return 2
            if args.key_id:
                key, changed = humankeys.revoke(conn, key_id=args.key_id, by=by, reason=args.reason)
                keys = [key] if changed else []
                if not changed:
                    print(f"{key.key_id} was already revoked at {key.revoked_at}; nothing changed",
                          file=sys.stderr)
            else:
                keys = humankeys.revoke_all(conn, human=args.human, by=by, reason=args.reason)
        else:
            keys = humankeys.list_keys(conn, human=args.human)
    except Refusal as refusal:
        print(f"refused: {refusal.code}: {refusal.message}\n  {refusal.remediation}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([k.to_dict() for k in keys], indent=2))
    else:
        for k in keys:
            state = f"revoked {k.revoked_at} by {k.revoked_by}" if k.revoked else "active"
            print(f"{k.key_id}  {k.human}  {k.alg}  {state}\n  fingerprint {k.fingerprint}")
    return 0


def cmd_partition(args) -> int:
    """The person's side of the control loop (ADR 0008): keygen, pin, pending, answer.

    Configured from the environment, so a secret never sits in argv:
    AGENTCO_PARTITION_{LABEL,URL,ACTOR,SECRET,SIGNER,KEY,STATE}. Only ever calls
    out to the company hub. Refusals print their code and exit 1.
    """
    from agentco import partition as part
    from agentco.errors import Refusal
    from agentco.publish import RegistryError

    def out(value) -> None:
        print(json.dumps(value, indent=2))

    try:
        if args.action == "keygen":
            out(part.generate_key(Path(args.dir), args.alg))
            return 0
        env = os.environ
        need = ["URL", "ACTOR", "SECRET", "SIGNER", "KEY", "STATE"]
        missing = [f"AGENTCO_PARTITION_{n}" for n in need if not env.get(f"AGENTCO_PARTITION_{n}")]
        if missing:
            print(f"set {', '.join(missing)}", file=sys.stderr)
            return 2
        p = part.Partition(label=env.get("AGENTCO_PARTITION_LABEL", "company"), url=env["AGENTCO_PARTITION_URL"],
                           actor=env["AGENTCO_PARTITION_ACTOR"], secret=env["AGENTCO_PARTITION_SECRET"],
                           signer=env["AGENTCO_PARTITION_SIGNER"], key_path=Path(env["AGENTCO_PARTITION_KEY"]),
                           state_dir=Path(env["AGENTCO_PARTITION_STATE"]),
                           show_titles=env.get("AGENTCO_PARTITION_TITLES", "1") != "0")
        if args.action == "hub-id":
            out({"hubId": p.hub_id(), "pinned": p.pinned_hub_id()})
        elif args.action == "pin":
            out({"hubId": p.pin(args.hub_id, replace=args.replace)})
        elif args.action == "pending":
            out(p.pending())
        elif args.action == "sent":
            out(p.sent())
        elif args.action == "receipt":
            out(p.receipt(args.key_id, args.nonce))
        else:
            result = p.answer(args.ref, passed=args.verdict == "pass", reason=args.reason,
                              choice=args.choice, stage=args.stage, epoch=args.epoch)
            out({"status": result["status"], "keyId": result["payload"]["key_id"],
                 "nonce": result["payload"]["nonce"], "body": result["body"]})
            return 0 if result["status"] in (200, 202) else 1
    except Refusal as refusal:
        print(f"refused: {refusal.code}: {refusal.message}\n  {refusal.remediation}", file=sys.stderr)
        return 1
    except RegistryError as exc:
        print(f"hub: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_verifiers(args) -> int:
    """The L3 operator surface: who is answering gates, and what is overdue.

    Read-only unless asked. `--route` gives parked judged gates a claimable
    vehicle and `--sweep` resolves gates whose clock has run out — both are
    passes rather than side effects of anything else, so something has to run
    them, and this is that something.

    Exit status carries the one finding worth waking up for: a queue resolving
    gates on the clock with NO verdicts behind any of them is approving its own
    work on a timer. Everything else is information and exits 0, because a
    monitor that goes red on ordinary state is a monitor people mute.
    """
    from agentco import verifiers
    from agentco.work import Queue, resolve_work_store

    queue = Queue(resolve_work_store(args.work_store))
    # The registry connection is what lets the passes emit onto the change feed,
    # which is the only way a parked gate reaches anything downstream. Opened
    # lazily so a read-only status call needs no database at all.
    conn = _conn(args) if (args.route or args.sweep) else None
    report = {"status": verifiers.verifier_status(queue)}
    if args.route:
        report["routing"] = verifiers.route_open_gates(queue, conn=conn, dry_run=args.dry_run)
    if args.sweep:
        report["sweep"] = verifiers.sweep_park_clocks(queue, conn=conn, dry_run=args.dry_run)
    if args.quarantine:
        report["quarantine"] = verifiers.sweep_quarantine(queue, dry_run=args.dry_run)
    report["stuck"] = verifiers.quarantine_digest(queue)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        st = report["status"]
        # `—` and `no` are different findings: nothing routed yet, versus routed
        # and nobody came.
        configured = {None: "—", True: "yes", False: "NO"}[st["configured"]]
        print(f"verifier configured: {configured}")
        print(f"  routed {st['routedGates']}, claimed {st['claimedEver']}, outstanding {st['outstanding']}")
        print(f"  resolved by verdict {st['resolvedByVerdict']}, by park clock {st['resolvedByDefault']}")
        print(f"  {st['verdict']}")
        if st["warning"]:
            print(f"  ⚠ {st['warning']}")
        stuck = report["stuck"]
        if stuck["count"]:
            print()
            print(verifiers.render_quarantine(stuck))
        for key, label in (("routing", "routed"), ("sweep", "swept")):
            if key in report:
                block = report[key]
                if key == "routing":
                    print(f"  {label}: {len(block['created'])} new vehicle(s), "
                          f"{len(block['retired'])} retired")
                else:
                    print(f"  {label}: {len(block['resolved'])} resolved by default, "
                          f"{len(block['escalated'])} escalated")

    return 1 if report["status"]["warning"] else 0


def cmd_lessons(args) -> int:
    """Self-revision, as a pass: what the adjudications propose, and draft it.

    Read-only unless `--propose`. Drafting goes through `SopLibrary.propose`,
    which is an agent revision under the policy unless `AGENTCO_HUMANS` names
    the operator — so a protected procedure is refused here exactly as it
    would be anywhere else, and nothing is ever activated by this command.
    """
    from agentco import policy
    from agentco.sop import SopError, SopLibrary, resolve_sop_store
    from agentco.work import Queue, resolve_work_store

    queue = Queue(resolve_work_store(args.work_store))
    library = SopLibrary(resolve_sop_store(args.sop_store))
    targets = [args.sop] if args.sop else sorted({a.asop_id for a in library.list_active()})
    actor = os.environ.get("AGENTCO_ACTOR") or "agentco-lessons"
    report: dict = {"sops": []}
    status = 0
    for sop_id in targets:
        try:
            view = library.proposals(sop_id, queue)
        except SopError as exc:
            print(f"{sop_id}: {exc}", file=sys.stderr)
            status = 2
            continue
        entry: dict[str, Any] = {"proposals": view}
        if args.propose and view["pending"]:
            try:
                draft = library.propose(
                    sop_id, queue, author=actor,
                    author_kind=policy.kind_of(actor, policy.humans_from_env()),
                )
                entry["drafted"] = json.loads(draft.to_json()) if draft else None
            except (SopError, ValueError) as exc:
                entry["refused"] = str(exc)
                status = 1
        report["sops"].append(entry)

    if args.json:
        print(json.dumps(report, indent=2))
        return status
    for entry in report["sops"]:
        view = entry["proposals"]
        print(f"{view['asopId']}: active v{view['activeVersion']}, latest v{view['latestVersion']} "
              f"({view['latestStatus']}); {view['pending']} adjudication(s) pending")
        flagged = 0
        for verdict, entries in (("good", view["revisions"]), ("bad ", view["rootCause"])):
            for e in entries:
                mark = f"→ v{e['proposedIn']}" if e["proposedIn"] else "pending"
                warn = " [READS LIKE AN INSTRUCTION]" if e.get("readsLikeInstruction") else ""
                flagged += bool(warn)
                print(f"  {verdict}  {e['itemId']} v{e['pinnedVersion']} step {e['step']} [{mark}]{warn} {e['evidence']}")
        if flagged:
            print(f"  {flagged} entry(ies) read like an instruction to a model. A lesson is shown to "
                  f"every later executor of its step: read these before activating a draft. "
                  f"No flag does not mean safe.")
        for line in view["openProposals"]:
            print(f"  open proposal: {line}")
        if "drafted" in entry and entry["drafted"]:
            print(f"  drafted v{entry['drafted']['version']} (draft — activate deliberately)")
        if "refused" in entry:
            print(f"  refused: {entry['refused']}")
    return status


def cmd_conform(args) -> int:
    """Per-level conformance a harness owner runs themselves. Exit non-zero with what is missing.

    Runs the conformance scenarios (agentco/conformance.py) for the transports a
    level relies on and names every place a transport departs from the core.
    L2 also holds the MCP surface to its published budget — fourteen tools,
    14,000 schema bytes — because a roster that grew past what every calling
    harness pays for on every turn is a conformance failure too, just a quieter
    one. Nothing here touches a live registry: every variable the plane reads
    to find a store or a registry (AGENTCO_DB, AGENTCO_REGISTRY_URL, ...) is
    unset for the duration of the run — the second party proved the earlier
    wording false by running this with AGENTCO_DB set and watching it write
    into the live database — and the scenarios run against fresh temporary
    stores, so this can be run anywhere the package is installed.
    """
    from agentco import conformance

    level = args.level.upper()
    if level not in LEVELS:
        print(f"unknown level {args.level!r}; choose one of {', '.join(LEVELS)}", file=sys.stderr)
        return 2
    spec = LEVELS[level]
    report = conformance.conformance_report(names=spec["scenarios"], transports=spec["transports"])
    missing = list(report["failures"])
    budget = None
    if spec.get("budget"):
        budget = _mcp_budget()
        if budget["tools"] > budget["toolCeiling"]:
            missing.append(f"L2: {budget['tools']} MCP tools registered; the ceiling is {budget['toolCeiling']}")
        if budget["schemaBytes"] > budget["byteBudget"]:
            missing.append(f"L2: MCP tool schemas measure {budget['schemaBytes']} bytes; the budget is {budget['byteBudget']}")
    out = {
        "level": level, "means": spec["means"], "transports": list(spec["transports"]),
        "scenarios": spec["scenarios"], "conforms": not missing, "missing": missing,
        **({"budget": budget} if budget else {}),
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"{level} — {spec['means']}")
        print(f"  transports: {', '.join(spec['transports'])}; scenarios: {', '.join(spec['scenarios'])}")
        if budget:
            print(f"  MCP surface: {budget['tools']}/{budget['toolCeiling']} tools, "
                  f"{budget['schemaBytes']}/{budget['byteBudget']} schema bytes")
        if missing:
            print(f"  NOT CONFORMANT — {len(missing)} finding(s):")
            for line in missing:
                print(f"    - {line}")
        else:
            print("  conformant: every transport this level relies on is the core")
    return 0 if not missing else 1


#: What each level of the participation ladder relies on, and therefore what
#: `agentco conform --level` has to prove. The scenario names are
#: agentco/conformance.SCENARIOS.
LEVELS: dict[str, dict] = {
    "L1": {
        "means": "publisher — the outbox push set means what the core means",
        "transports": ("outbox",),
        "scenarios": ["scope", "work", "judged-gate", "deterministic-gate", "adjudication", "procedure",
                      "verifier-binding", "lessons", "run-tree", "run-refusals", "nesting",
                      "promotion"],
    },
    "L2": {
        "means": "worker — the MCP roster and the HTTP surface are the core, within the published budget",
        "transports": ("mcp", "mcp-remote", "http"),
        "scenarios": ["scope", "work", "judged-gate", "deterministic-gate", "adjudication", "procedure",
                      "decomposition", "verifier-binding", "lessons", "run-tree", "run-refusals",
                      "nesting", "promotion"],
        "budget": True,
    },
    "L3": {
        "means": "verifier — gates park, route, and close identically on every transport",
        "transports": ("http", "mcp", "mcp-remote", "outbox"),
        "scenarios": ["judged-gate", "deterministic-gate", "adjudication", "verifier-binding",
                      "run-tree", "run-refusals"],
    },
}


def _mcp_budget() -> dict:
    """The two numbers the ADR publishes, measured the way tests/test_mcp_server.py measures them."""
    import tempfile

    from agentco.mcp_server import create_server

    from agentco.conformance import STORE_ENV_VARS, _environment

    # Pinned like the scenarios: `create_server` honours AGENTCO_REGISTRY_URL and
    # AGENTCO_DB before its arguments, and the second party watched this probe
    # migrate the operator's database while every scenario stayed in /tmp.
    with tempfile.TemporaryDirectory(prefix="agentco-conform-budget-") as tmp, \
            _environment(**{k: None for k in STORE_ENV_VARS}):
        server = create_server(db_path=f"{tmp}/r.sqlite3", work_store=f"{tmp}/work.jsonl",
                               sop_store=f"{tmp}/sops.jsonl", actor="conform")
        tools = list(server._tool_manager.list_tools())
        total = 0
        for t in sorted(tools, key=lambda t: t.name):
            payload = {"name": t.name, "description": t.description, "parameters": t.parameters}
            total += len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return {"tools": len(tools), "toolCeiling": 14, "schemaBytes": total, "byteBudget": 14_000}


def cmd_writeback(args) -> int:
    """Tell each origin its gate is parked. Off unless configured, and says so.

    Exit 0 when there is nothing configured: this is an optional path, and a
    cron that goes red because a feature is switched off teaches its owner to
    ignore the alert. Non-zero is for a delivery that was attempted and failed.
    """
    from agentco import writeback

    conn = _conn(args)
    try:
        report = writeback.run(conn, via=args.via, dry_run=args.dry_run)
    except writeback.WritebackFailed as exc:
        print(f"write-back failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    if report["state"] == "not-configured":
        print(f"write-back: off — {report['detail']}")
        return 0
    print(f"write-back ({report['via']}): {report['sent']} notice(s), {report['skipped']} skipped")
    for notice in report["notices"]:
        print(f"  {notice['kind']:<15} {notice['source']}:{notice['sourceId']}  {notice['title']}")
    return 0


def cmd_pulse(args) -> int:
    """The plane checks itself and everything wired to it. Dry-run unless `--apply`.

    Exit status is the worst consequence class — 0 ok, 1 attention, 2 fatal —
    never a count, so a scheduler alerts on non-zero and a human reads the
    report for what. `--apply` runs the sweeps (expired leases, park clocks,
    quarantine) and records the run as a `PulseObserved` event; the next run
    and the session hook judge the gap against `--every`, which is the
    silent-schedule audit applied first to the auditor. See `pulse.py`.

    Opens the queue through `stores.open_queue` so `AGENTCO_DB` is honoured:
    a sweep against the JSONL store of a SQLite deployment reports an empty
    queue and moves nothing, which is the wrong kind of quiet.
    """
    from agentco import pulse

    try:
        every = pulse.parse_duration(args.every) if args.every else pulse.every_from_env()
    except ValueError as exc:
        print(f"--every: {exc}", file=sys.stderr)
        return 2
    conn = _conn(args)
    queue = open_queue(args.work_store, db=args.db)
    library = open_sop_library(args.sop_store, db=args.db)
    report = pulse.run(conn, queue, library=library, apply=args.apply, every=every)
    print(json.dumps(report, indent=2) if args.json else pulse.render_text(report))
    return pulse.exit_code(report)


def cmd_keygen(args) -> int:
    """Mint a shared secret for one actor and print the key-file entry.

    Never writes the key file itself. The operator decides where secrets live
    (`~/.claude/.env` is this repo's canonical store), and a tool that writes
    secrets to a path it guessed is how a secret ends up in a git repo.

    **`--owner` exists because the documentation described a shape this command
    could not produce.** The key table has taken an object form since
    owner-binding landed, two documents explain why it matters, and `keygen`
    emitted a bare string — so the path of least resistance produced the
    pre-ownership form every time. Checked on the live registry on 2026-09-23:
    five identities, all flat strings, not one owner declared, on the only
    deployment anyone uses. That is not an operator's oversight. It is the
    only output the tool had.

    An actor with no owner is still valid and still means "this answers to
    nobody but itself" — a service identity legitimately has no person behind
    it. The flag makes the fact statable, not mandatory.
    """
    owner = (args.owner or "").strip() or None
    label = (args.label or "").strip() or None

    # Refused HERE rather than at load. `auth._parse_identities` raises on both
    # of these, and the difference between a refusal now and a refusal later is
    # that a refusal later arrives after the secret has been sent to somebody.
    if owner is not None and owner == args.actor:
        print(
            f"{args.actor!r} cannot own itself — an identity that answers for "
            f"itself is what having no owner already means. Drop --owner, or "
            f"name the person who is accountable for this actor.",
            file=sys.stderr,
        )
        return 2

    secret = secrets.token_urlsafe(32)
    if owner is None and label is None:
        entry = secret
    else:
        entry = {"secret": secret}
        if owner is not None:
            entry["owner"] = owner
        if label is not None:
            entry["label"] = label

    print(json.dumps({args.actor: entry}, indent=2))

    advice = (
        f"\nMerge that into the JSON file $AGENTCO_REGISTRY_KEYS points at "
        f"(mode 600, never committed), and give {args.actor} the secret over a "
        f"channel you would send a password over."
    )
    if owner is None:
        advice += (
            f"\n\nNo owner declared, so {args.actor!r} counts as its own party. "
            f"If a person runs this, say so with --owner <person>: it is what "
            f"makes `revoke <person> --owner` one act instead of a hunt, and what "
            f"stops the adoption gate counting one person's agents as several "
            f"publishers. A service identity with nobody behind it is the case "
            f"where leaving it out is the right answer."
        )
    else:
        advice += (
            f"\n\n{args.actor!r} answers to {owner!r}. Two consequences worth "
            f"knowing before you send it: revoking {owner!r} revokes this too, and "
            f"this actor can no longer verify work executed by anything else "
            f"answering to {owner!r} — same party, and a judged gate exists to "
            f"put a second party on the work."
        )
    print(advice, file=sys.stderr)
    return 0


def cmd_keycheck(args) -> int:
    """What will the registry ACTUALLY load from this key file?

    Written after nearly taking a live registry down. The plan was to declare
    ownership on the beta key table; the deployed image predates owner-binding,
    and its parser drops a value it does not recognise instead of refusing it.
    A test against the running image showed a two-entry table loading as one —
    no error, no warning, the agent simply gone. Installed for real, that is
    three actors getting 401s with nothing anywhere saying why.

    The parser still drops rather than raises, and that is the right trade for a
    file re-read on every request: a typo made live through `kubectl replace`
    would otherwise take the whole registry down instead of one actor. The fix
    is to make the drop VISIBLE BEFORE it is installed, which is what this is.

    Never prints a secret. It prints what an operator needs to see — who is in
    the table, who answers for them, what got dropped on the floor, and each
    secret's fingerprint, which a harness's `whoami` reports for comparison.
    """
    from agentco import auth as _auth

    path = Path(args.file)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(raw, dict):
        print(f"{path} is not an actor -> entry object", file=sys.stderr)
        return 1

    try:
        identities = _auth.load_identities(path)
    except Exception as exc:                       # AmbiguousIdentityError and friends
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1

    print(f"{path}: {len(raw)} entr(y/ies) in the file, {len(identities)} will load")
    for name in raw:
        ident = identities.get(name)
        if ident is None:
            continue
        owner = ident.owner or "— (its own party)"
        print(f"  {name:<24} owner={owner:<20} label={ident.label or '—':<16} "
              f"fingerprint={_auth.secret_fingerprint(ident.secret)}")

    dropped = [name for name in raw if name not in identities]
    for name in dropped:
        print(f"  {name:<24} DROPPED — no usable secret; this actor will not authenticate",
              file=sys.stderr)

    if dropped:
        print(
            f"\n{len(dropped)} entr(y/ies) would be silently discarded. An entry the "
            f"parser does not recognise is not an error at load — it is an actor that "
            f"quietly stops working. Fix these before installing the file.",
            file=sys.stderr,
        )
        return 1

    unowned = [n for n, i in identities.items() if not i.owner]
    if unowned and args.expect_owners:
        print(f"\n{len(unowned)} identit(y/ies) declare no owner: {', '.join(sorted(unowned))}",
              file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentco",
        description="AgentCo stage-1b scope + snapshot registry.",
    )
    parser.add_argument("--db", default=None, help="path to the registry SQLite file")
    parser.add_argument(
        "--operator",
        default=None,
        help="the identity excluded from the adoption gate's publisher count (default: $AGENTCO_REGISTRY_OPERATOR)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="run the HTTP service")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8787)
    p_serve.set_defaults(func=cmd_serve)

    p_mcp = sub.add_parser("serve-mcp", help="run the MCP surface over stdio")
    p_mcp.add_argument("--work-store", default=None)
    p_mcp.add_argument("--sop-store", default=None)
    p_mcp.add_argument("--actor", default=None, help="identity this harness asserts")
    p_mcp.set_defaults(func=cmd_serve_mcp)

    p_digest = sub.add_parser("digest", help="the cadence-boundary divergence digest")
    p_digest.add_argument(
        "--work-store",
        default=None,
        help="include abandoned gates from this work store in the digest",
    )
    p_digest.add_argument("--deliver", action="store_true", help="emit events and mark reported")
    p_digest.add_argument("--post", action="store_true", help="also deliver the digest (needs --deliver)")
    p_digest.add_argument("--via", default="webhook", help="delivery sender to use (default: webhook)")
    p_digest.set_defaults(func=cmd_digest)

    p_inject = sub.add_parser(
        "inject", help="tier-1 context injection — splice AgentCo status into CLAUDE.md/AGENTS.md"
    )
    p_inject.add_argument("targets", nargs="+", help="file(s) to splice into, e.g. CLAUDE.md AGENTS.md")
    p_inject.add_argument(
        "--repo", required=True, help="repo whose live scope claims to render into the block"
    )
    p_inject.add_argument("--write", action="store_true", help="apply the splice (default: dry run)")
    p_inject.set_defaults(func=cmd_inject)

    p_revoke = sub.add_parser("revoke", help="remove one actor from the key table")
    p_revoke.add_argument("actor")
    p_revoke.add_argument("--keys", default=None,
                          help="path to the key file (default: $AGENTCO_REGISTRY_KEYS)")
    p_revoke.add_argument("--owner", action="store_true",
                          help="treat the name as a PERSON and revoke everything answering to "
                               "them, including their own key — offboarding in one act")
    p_revoke.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    p_revoke.set_defaults(func=cmd_revoke)

    p_prune = sub.add_parser(
        "prune", help="roll old poll traffic into a daily summary and delete it"
    )
    p_prune.add_argument("--days", type=int, default=30,
                         help="keep raw rows newer than this (default 30)")
    p_prune.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    p_prune.set_defaults(func=cmd_prune)

    p_prune_events = sub.add_parser(
        "prune-events", help="delete old change-feed events, recording the retention floor"
    )
    p_prune_events.add_argument("--days", type=int, default=90,
                                help="keep events newer than this (default 90)")
    p_prune_events.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    p_prune_events.add_argument("--db", default=None, help="registry database (default: $AGENTCO_REGISTRY_DB)")
    p_prune_events.set_defaults(func=cmd_prune_events)

    p_sync = sub.add_parser(
        "sync", help="pull the hub's active procedures into this harness's local cache"
    )
    p_sync.add_argument("--root", default=None,
                        help="where the cache lives (default: .agentco in the working directory)")
    p_sync.add_argument("--limit", type=int, default=200, help="events per pass")
    p_sync.set_defaults(func=cmd_sync)

    p_hook = sub.add_parser(
        "hook", help="tier-3 SessionStart hook — install/uninstall in a harness's settings file"
    )
    hook_sub = p_hook.add_subparsers(dest="hook_command", required=True)

    p_hook_install = hook_sub.add_parser("install", help="register the hook")
    p_hook_install.add_argument("settings", help="path to the harness's settings.json")
    p_hook_install.add_argument(
        "--command", default=None, help="override the hook command (default: this interpreter -m agentco.hook)"
    )
    p_hook_install.add_argument("--write", action="store_true", help="apply the change (default: dry run)")
    p_hook_install.set_defaults(func=cmd_hook_install)

    p_hook_uninstall = hook_sub.add_parser("uninstall", help="restore settings.json byte-identically")
    p_hook_uninstall.add_argument("settings", help="path to the harness's settings.json")
    p_hook_uninstall.add_argument("--write", action="store_true", help="apply the change (default: dry run)")
    p_hook_uninstall.set_defaults(func=cmd_hook_uninstall)

    p_gate = sub.add_parser("gate1", help="is the adoption gate met?")
    p_gate.add_argument("--json", action="store_true")
    p_gate.set_defaults(func=cmd_gate1)

    p_metrics = sub.add_parser("metrics", help="stage-1d report")
    p_metrics.add_argument("--json", action="store_true")
    p_metrics.set_defaults(func=cmd_metrics)

    p_ado = sub.add_parser(
        "ado-pull",
        help="file open Azure DevOps work items onto the queue (dry-run by default)",
    )
    p_ado.add_argument("--connector", help="JSON connector config: org, project, types, states")
    p_ado.add_argument("--org-url", help="https://dev.azure.com/<org> (overrides the connector)")
    p_ado.add_argument("--project", help="overrides the connector")
    p_ado.add_argument("--contains", help="filter on words in the title")
    p_ado.add_argument(
        "--types",
        help="comma-separated work item types to pull, e.g. Feature. "
             "Picking a level is picking the size of the thing an agent is handed.",
    )
    p_ado.add_argument("--area-path", help=r"e.g. PROJECT\Team — an ADO team is an area path, not a project")
    p_ado.add_argument("--tags", help="comma-separated tags every item must carry")
    p_ado.add_argument("--ids", help="comma-separated work item ids, instead of a query")
    p_ado.add_argument("--wiql", help="a raw WIQL query, instead of the built one")
    p_ado.add_argument("--assign", help="the agent to assign every filed item to")
    p_ado.add_argument("--routes", help="JSON rules deciding which SOP each item triggers")
    p_ado.add_argument("--requires", help="comma-separated capabilities a worker must declare")
    p_ado.add_argument("--sop-store", help="path to the local SOP library (local only)")
    p_ado.add_argument("--limit", type=int, default=None)
    p_ado.add_argument("--pat-env", default=None)
    # Where the work is filed. Absent, the local store; present, the shared
    # registry over HTTP — the same switch the MCP server takes.
    p_ado.add_argument("--registry-url", help="file into a remote registry instead of local files")
    p_ado.add_argument("--actor", help="the identity filing the work (remote only)")
    p_ado.add_argument("--secret-env", default="AGENTCO_SECRET")
    p_ado.add_argument("--work-store", help="path to the local queue (local only)")
    p_ado.add_argument(
        "--write",
        action="store_true",
        help="actually file the items; without this, print what would be filed",
    )
    p_ado.set_defaults(func=cmd_ado_pull)

    p_drain = sub.add_parser(
        "drain",
        help="publish the outbox and write receipts (L1)",
    )
    p_drain.add_argument(
        "--node-dir",
        default=None,
        help="the .agentco directory to drain (default: $AGENTCO_NODE_DIR, then ./.agentco)",
    )
    p_drain.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be published, send nothing, and touch no file",
    )
    p_drain.add_argument("--json", action="store_true", help="machine-readable output")
    p_drain.set_defaults(func=cmd_drain)

    p_hub = sub.add_parser(
        "hub-id", help="print this hub's generated id (what envelopes name) and its configured label"
    )
    p_hub.add_argument("--db", default=None, help="registry database (default: $AGENTCO_REGISTRY_DB)")
    p_hub.add_argument("--json", action="store_true", help="machine-readable output")
    p_hub.set_defaults(func=cmd_hub_id)

    p_um = sub.add_parser(
        "umbrella",
        help="read an umbrella hub's picture: its own lens plus each member hub's, live, never stored",
    )
    um_sub = p_um.add_subparsers(dest="action", required=True)
    um_view = um_sub.add_parser(
        "view", help="GET /views/umbrella (needs AGENTCO_ACTOR, AGENTCO_SECRET, AGENTCO_URL)"
    )
    um_view.add_argument("--json", action="store_true", help="machine-readable output")
    um_ritual = um_sub.add_parser(
        "ritual",
        help="GET /views/umbrella/ritual: one summary across members (decisions, done since, open, counts)",
    )
    um_ritual.add_argument("--since", default=None, help="ISO 8601 start of the window (default: 24 hours ago)")
    um_ritual.add_argument("--since-hours", type=float, default=None, help="window length in hours")
    um_fmt = um_ritual.add_mutually_exclusive_group()
    um_fmt.add_argument("--json", action="store_true", help="machine-readable output")
    um_fmt.add_argument("--markdown", action="store_true", help="markdown summary (the default)")
    um_ritual.set_defaults(func=cmd_umbrella_ritual)
    p_um.set_defaults(func=cmd_umbrella)
    um_file = um_sub.add_parser(
        "file", help="send a decision or task down to a member hub, signed with the credential it issued")
    um_file.add_argument("member", help="the member's label in the members file")
    um_file.add_argument("title")
    um_file.add_argument("--kind", choices=("decision", "task"), default="decision")
    um_file.add_argument("--as", dest="as_viewer", required=True, metavar="VIEWER",
                         help="who is acting for the umbrella; must be a viewer in the members file")
    um_file.add_argument("--assign", default=None, help="the member-side actor the item is for")
    um_file.add_argument("--body-file", default=None, help="a text file whose content is the item's description")
    um_file.add_argument("--natural-key", default=None,
                         help="override the content-derived key (the same key twice is one item)")
    um_file.add_argument("--members", default=None, help=f"members file (default: ${umbrella.MEMBERS_ENV_VAR})")
    um_file.add_argument("--json", action="store_true", help="machine-readable output")
    um_file.set_defaults(func=cmd_umbrella_file)

    p_hk = sub.add_parser(
        "human-key",
        help="enrol, revoke and list people's public signing keys (local only; no wire verb)",
    )
    hk_sub = p_hk.add_subparsers(dest="action", required=True)
    hk_en = hk_sub.add_parser("enrol", help="enrol a person's public key, handed over out of band")
    hk_en.add_argument("human", help="the person, exactly as declared in ASOP_HUMANS")
    hk_en.add_argument("public_key", help="their PUBLIC key file (PEM or DER SubjectPublicKeyInfo)")
    hk_en.add_argument("--fingerprint", required=True,
                       help="the key's SHA-256 fingerprint as the person read it on a SECOND channel")
    hk_rv = hk_sub.add_parser("revoke", help="revoke one key, or every key of one person")
    hk_rv.add_argument("key_id", nargs="?", default=None)
    hk_rv.add_argument("--human", default=None, help="revoke every live key of this person")
    hk_rv.add_argument("--reason", default=None)
    hk_ls = hk_sub.add_parser("list", help="the keys this hub holds, revoked ones included")
    hk_ls.add_argument("--human", default=None)
    for p in (hk_en, hk_rv, hk_ls):
        p.add_argument("--db", default=None, help="registry database (default: $AGENTCO_REGISTRY_DB)")
        p.add_argument("--json", action="store_true", help="machine-readable output")
    for p in (hk_en, hk_rv):
        p.add_argument("--by", default=None,
                       help="the operator acting (default: $AGENTCO_REGISTRY_OPERATOR)")
    p_hk.set_defaults(func=cmd_human_key)

    p_part = sub.add_parser(
        "partition",
        help="a person's side of the control loop: keygen, pin the hub id, pull pending gates, answer signed",
    )
    pt = p_part.add_subparsers(dest="action", required=True)
    pk = pt.add_parser("keygen", help="create this person's signing key for ONE company hub")
    pk.add_argument("dir", help="directory for signing-key.pem (mode 600) and signing-key.pub.pem")
    pk.add_argument("--alg", choices=["ed25519", "p256"], default="ed25519")
    pt.add_parser("hub-id", help="the hub's generated id, and the one pinned")
    pp = pt.add_parser("pin", help="pin the hub id to sign for (compare it on a second channel first)")
    pp.add_argument("hub_id", nargs="?", default=None, help="the id to pin (default: what the hub reports)")
    pp.add_argument("--replace", action="store_true",
                    help="replace an existing, different pin: only after the operator confirmed on a second channel")
    pt.add_parser("pending", help="pull the gates assigned to this person")
    pt.add_parser("sent", help="every envelope this partition signed")
    pr = pt.add_parser("receipt", help="the hub's receipt for one envelope this partition carried")
    pr.add_argument("key_id")
    pr.add_argument("nonce")
    pa = pt.add_parser("answer", help="sign and send a verdict for a pending gate")
    pa.add_argument("ref", help="the pending row's ref (verify:<item>:<attempt>), or the item id")
    pa.add_argument("verdict", choices=["pass", "fail"])
    pa.add_argument("--reason", required=True)
    pa.add_argument("--choice", default=None)
    pa.add_argument("--stage", type=int, default=None)
    pa.add_argument("--epoch", type=int, default=0,
                    help="the run's ownership epoch; 0 outside a run or never transferred")
    p_part.set_defaults(func=cmd_partition)

    p_ver = sub.add_parser(
        "verifiers",
        help="L3: who is answering gates, what is overdue, and route/sweep them",
    )
    p_ver.add_argument("--work-store", default=None, help="path to the work store")
    p_ver.add_argument("--route", action="store_true", help="give parked judged gates a vehicle")
    p_ver.add_argument("--sweep", action="store_true", help="resolve gates whose park clock expired")
    p_ver.add_argument(
        "--quarantine",
        action="store_true",
        help="stop offering escalated gates nobody has answered (they stay blocking)",
    )
    p_ver.add_argument("--dry-run", action="store_true", help="report what would change, change nothing")
    p_ver.add_argument("--json", action="store_true", help="machine-readable output")
    p_ver.set_defaults(func=cmd_verifiers)

    p_les = sub.add_parser(
        "lessons",
        help="self-revision: what the adjudications propose for each procedure, and draft it",
    )
    p_les.add_argument("--sop", default=None, help="one SOP id (default: every active procedure)")
    p_les.add_argument("--work-store", default=None, help="path to the work store")
    p_les.add_argument("--sop-store", default=None, help="path to the SOP store")
    p_les.add_argument("--propose", action="store_true", help="draft the next version from pending adjudications")
    p_les.add_argument("--json", action="store_true", help="machine-readable output")
    p_les.set_defaults(func=cmd_lessons)

    p_conf = sub.add_parser(
        "conform",
        help="per-level conformance: prove the transports a level relies on are the core; exit non-zero with what is missing",
    )
    p_conf.add_argument("--level", required=True, help="L1 (publisher), L2 (worker), or L3 (verifier)")
    p_conf.add_argument("--json", action="store_true", help="machine-readable output")
    p_conf.set_defaults(func=cmd_conform)

    p_wb = sub.add_parser("writeback", help="notify originating records that a gate is parked")
    p_wb.add_argument("--via", default="webhook", help="registered writer name (default: webhook)")
    p_wb.add_argument("--dry-run", action="store_true", help="print notices, send nothing")
    p_wb.add_argument("--json", action="store_true", help="machine-readable output")
    p_wb.set_defaults(func=cmd_writeback)

    p_pulse = sub.add_parser(
        "pulse",
        help="the plane checks itself and every actor wired to it; exit code is the worst consequence class",
    )
    p_pulse.add_argument("--work-store", default=None, help="path to the work store")
    p_pulse.add_argument("--sop-store", default=None, help="path to the SOP store")
    p_pulse.add_argument(
        "--apply",
        action="store_true",
        help="run the sweeps (expired leases, park clocks, quarantine) and record the run; default is dry-run",
    )
    p_pulse.add_argument(
        "--every",
        default=None,
        help="the interval this pulse is scheduled at (e.g. 15m, 1h); a gap over twice it is a finding. Default: $AGENTCO_PULSE_EVERY",
    )
    p_pulse.add_argument("--json", action="store_true", help="machine-readable output")
    p_pulse.set_defaults(func=cmd_pulse)

    p_check = sub.add_parser("keycheck",
                             help="what the registry will actually load from a key file")
    p_check.add_argument("file")
    p_check.add_argument("--expect-owners", action="store_true",
                         help="also fail if any identity declares no owner")
    p_check.set_defaults(func=cmd_keycheck)

    p_key = sub.add_parser("keygen", help="mint a shared secret for one actor")
    p_key.add_argument("actor")
    p_key.add_argument("--owner", default=None,
                       help="the PERSON accountable for this actor. Makes offboarding one act "
                            "and makes the adoption gate count people. Omit for a service "
                            "identity that answers to nobody")
    p_key.add_argument("--label", default=None,
                       help="which tool this is (codex, claude-code, laptop) — for whoever "
                            "reads the table later")
    p_key.set_defaults(func=cmd_keygen)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "post", False) and not getattr(args, "deliver", False):
        print("--post requires --deliver.", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
