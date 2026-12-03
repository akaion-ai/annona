"""What a team did through the perimeter, as numbers one page can hold.

The ledger answers "why did *this* step end up there". This answers the question
a team asks on Friday: who used it, how much stayed in, how much went out, what
was stopped, and what it cost in tokens. It is a reading of the ledger and adds
nothing to it — so every figure here can be re-derived from the chain, and the
report carries whether that chain still verifies.

Numbers and names only. The ledger never held what crossed, so neither can this.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime
from html import escape
from typing import Any

from runner.audit.ledger import LedgerEntry
from runner.audit.metrics import hold_reason

__all__ = ["render_html", "team_report"]


def team_report(
    entries: Iterable[LedgerEntry],
    *,
    local: Collection[str],
    since: datetime | None = None,
    chain_ok: bool = True,
) -> dict[str, Any]:
    """Aggregate ledger entries into the team's report.

    Args:
        local: Ids of the substrates inside the perimeter. A step placed on any
            other substrate left the organisation, and is counted as such.
        since: Only entries at or after this instant.
        chain_ok: Whether the ledger these entries came from verifies.
    """
    people: dict[str, dict[str, Any]] = {}
    substrates: dict[str, dict[str, Any]] = {}
    days: dict[str, dict[str, int]] = {}
    holds: dict[str, int] = {}
    refused_logins = 0
    first = last = ""

    def person(entry: LedgerEntry) -> dict[str, Any]:
        return people.setdefault(
            entry.subject or "anonymous",
            {
                "subject": entry.subject or "anonymous",
                "groups": list(entry.groups),
                "requests": 0,
                "outside": 0,
                "kept_in": 0,
                "held": 0,
                "restricted": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "sessions": set(),
                "last_seen": "",
            },
        )

    for entry in entries:
        if since is not None and datetime.fromisoformat(entry.ts) < since:
            continue
        first, last = first or entry.ts, entry.ts
        if entry.kind == "identity" and entry.outcome == "refused":
            refused_logins += 1
        elif entry.kind == "usage":
            who = person(entry)
            where = substrates.setdefault(entry.substrate, _substrate(entry.substrate, local))
            for row in (who, where):
                row["tokens_in"] += int(entry.detail.get("tokens_in", 0) or 0)
                row["tokens_out"] += int(entry.detail.get("tokens_out", 0) or 0)
        elif entry.kind == "inference" and "retry_of" not in entry.detail:
            # A retry is the same request again, not another one.
            who = person(entry)
            day = days.setdefault(entry.ts[:10], {"outside": 0, "kept_in": 0, "held": 0})
            who["requests"] += 1
            who["sessions"].add(entry.run_id)
            who["last_seen"] = entry.ts
            who["restricted"] += entry.klass == "restricted"
            if entry.outcome == "held":
                bucket = "held"
                reason = hold_reason(str(entry.detail.get("reason", "")))
                holds[reason] = holds.get(reason, 0) + 1
            else:
                bucket = "kept_in" if entry.substrate in local else "outside"
                where = substrates.setdefault(entry.substrate, _substrate(entry.substrate, local))
                where["requests"] += 1
            who[bucket] += 1
            day[bucket] += 1

    rows = sorted(people.values(), key=lambda p: -p["requests"])
    for row in rows:
        row["sessions"] = len(row["sessions"])
    keys = ("requests", "outside", "kept_in", "held", "restricted", "tokens_in", "tokens_out")
    return {
        "period": {"from": first, "to": last},
        "chain_ok": chain_ok,
        "totals": {**{k: sum(p[k] for p in rows) for k in keys}, "refused_logins": refused_logins},
        "people": rows,
        "substrates": sorted(substrates.values(), key=lambda s: -s["requests"]),
        "holds": [{"reason": r, "count": c} for r, c in sorted(holds.items(), key=lambda i: -i[1])],
        "days": [{"date": d, **v} for d, v in sorted(days.items())],
    }


def _substrate(substrate_id: str, local: Collection[str]) -> dict[str, Any]:
    return {
        "id": substrate_id,
        "inside": substrate_id in local,
        "requests": 0,
        "tokens_in": 0,
        "tokens_out": 0,
    }


def render_html(report: dict[str, Any], *, title: str = "Annona — team report") -> str:
    """The report as one self-contained page: no script, no network, host it anywhere."""

    def table(head: list[str], rows: list[list[Any]]) -> str:
        cells = "".join(f"<th>{escape(h)}</th>" for h in head)
        body = "".join(
            "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>" for row in rows
        )
        return f"<table><thead><tr>{cells}</tr></thead><tbody>{body}</tbody></table>"

    def n(value: int) -> str:
        return f"{value:,}".replace(",", ".")

    totals, period = report["totals"], report["period"]
    chain = (
        "chain intact" if report["chain_ok"] else "CHAIN BROKEN — treat every number as unproven"
    )
    tiles = "".join(
        f"<div><b>{n(totals[key])}</b><span>{label}</span></div>"
        for key, label in (
            ("requests", "requests"),
            ("outside", "went outside"),
            ("kept_in", "kept inside"),
            ("held", "held"),
            ("tokens_in", "tokens in"),
            ("tokens_out", "tokens out"),
        )
    )
    people = table(
        ["who", "requests", "outside", "kept in", "held", "restricted", "tokens in", "tokens out", "last seen"],
        [
            [p["subject"], n(p["requests"]), n(p["outside"]), n(p["kept_in"]), n(p["held"]),
             n(p["restricted"]), n(p["tokens_in"]), n(p["tokens_out"]), p["last_seen"][:16].replace("T", " ")]
            for p in report["people"]
        ],
    )  # fmt: skip
    substrates = table(
        ["substrate", "where", "requests", "tokens in", "tokens out"],
        [
            [s["id"], "inside" if s["inside"] else "outside", n(s["requests"]),
             n(s["tokens_in"]), n(s["tokens_out"])]
            for s in report["substrates"]
        ],
    )  # fmt: skip
    holds = table(
        ["held because", "times"], [[h["reason"], n(h["count"])] for h in report["holds"]]
    )
    days = table(
        ["day", "outside", "kept in", "held"],
        [[d["date"], n(d["outside"]), n(d["kept_in"]), n(d["held"])] for d in report["days"]],
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>
body{{font:15px/1.5 system-ui,sans-serif;margin:0;padding:32px 20px;background:#f3f6f5;color:#12211f}}
main{{max-width:980px;margin:0 auto;display:flex;flex-direction:column;gap:24px}}
h1{{margin:0;font-size:26px}} h2{{margin:0 0 8px;font-size:16px}} .sub{{color:#56706c}}
.bad{{color:#a3352b;font-weight:600}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}}
.tiles div{{background:#fff;border:1px solid #d3dedc;border-radius:8px;padding:12px 14px}}
.tiles b{{display:block;font-size:24px;font-variant-numeric:tabular-nums}} .tiles span{{color:#56706c;font-size:13px}}
.box{{overflow-x:auto;background:#fff;border:1px solid #d3dedc;border-radius:8px}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}
th,td{{text-align:left;padding:8px 12px;border-bottom:1px solid #d3dedc;white-space:nowrap}}
th{{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#56706c}} tr:last-child td{{border-bottom:0}}
</style></head><body><main>
<div><h1>{escape(title)}</h1>
<div class="sub">{escape(period["from"][:10])} → {escape(period["to"][:10])} ·
<span class="{"" if report["chain_ok"] else "bad"}">{chain}</span> ·
{n(totals["refused_logins"])} refused logins</div></div>
<div class="tiles">{tiles}</div>
<section><h2>People</h2><div class="box">{people}</div></section>
<section><h2>Where it ran</h2><div class="box">{substrates}</div></section>
<section><h2>What was stopped</h2><div class="box">{holds}</div></section>
<section><h2>Day by day</h2><div class="box">{days}</div></section>
</main></body></html>
"""
