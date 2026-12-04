"""CLI for the perimeter: policy, substrates, why, verify, audit (layer L4).

Kept in its own module rather than added to the 1 000-line ``runner/cli.py``,
because these five commands are the operator-facing surface of the whole
sovereignty claim and they should be readable on one screen.

The commands exist for one reason each:

``policy``      show, validate or create the document everything derives from
``substrates``  what is registered, where it is, and whether it is up
``why``         reconstruct a single decision from the ledger, months later
``verify``      check the chain, offline, without trusting this process
``audit``       count what actually happened, including what was refused
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from runner.audit.ledger import verify_file
from runner.cli_setup import choose_model, probe_runtime
from runner.kernel.errors import ConfigurationError, PolicyError
from runner.kernel.types import Requirement, SensitivityClass
from runner.placement.engine import PlacementDecisionEngine
from runner.placement.registry import SubstrateRegistry, http_prober
from runner.policy.loader import load_policy, write_default_policy
from runner.services.enforcement import policy_path

console = Console()

policy_app = typer.Typer(
    name="policy", help="📜 The policy: show, validate, create", no_args_is_help=True
)


def _load(path: Path | None = None):
    """Load the policy, or exit with the reason it could not be loaded."""
    target = Path(path) if path else policy_path()
    try:
        return load_policy(target), target
    except PolicyError as exc:
        console.print(f"❌ [red]{exc}[/red]")
        console.print("   Create one with: [cyan]annona policy init[/cyan]")
        raise typer.Exit(1) from exc


def _ledger_path() -> Path:
    return policy_path().parent / "ledger.jsonl"


# ── policy ────────────────────────────────────────────────────────────────────


@policy_app.command("init")
def policy_init(
    model: str = typer.Option(
        None, "--model", "-m", help="Local model to register (default: whichever is installed)"
    ),
    endpoint: str = typer.Option(
        "http://localhost:11434", "--endpoint", "-e", help="Local runtime endpoint"
    ),
    path: Path = typer.Option(None, "--path", "-p", help="Where to write the policy"),
):
    """Write a starting policy. Never overwrites an existing one."""
    target = Path(path) if path else policy_path()
    existed = target.exists()

    # The model used to default to a hardcoded qwen2.5:14b whatever the machine
    # had. Liveness is probed with GET /api/tags, which answers as long as the
    # *server* is up — so a runtime without that model pulled read as healthy,
    # the step was placed on it, and the failure arrived from the far side of a
    # decision already written to the ledger as `placed`. Naming what is
    # actually installed removes the common case; `annona doctor` names the rest.
    chosen, why = choose_model(probe_runtime(endpoint).models, model)
    written = write_default_policy(target, local_endpoint=endpoint, local_model=chosen)

    if existed:
        console.print(f"ℹ️  [yellow]A policy already exists at {written} — left untouched.[/yellow]")
        raise typer.Exit(0)

    console.print(f"✅ [green]Policy written to[/green] [cyan]{written}[/cyan]")
    console.print(f"   Local model: [cyan]{chosen}[/cyan] [dim]({why})[/dim]")
    console.print(
        "\nIt registers only your local runtime, so nothing can leave this machine "
        "until you add a substrate yourself."
    )


@policy_app.command("show")
def policy_show(path: Path = typer.Option(None, "--path", "-p")):
    """Print the policy as the runtime understands it, not as it is written."""
    policy, target = _load(path)

    console.print(f"\n📜 [bold]{target}[/bold]  ·  version {policy.version}  ·  default: deny\n")

    table = Table(title="Substrates", show_lines=False)
    table.add_column("id", style="cyan")
    table.add_column("kind")
    table.add_column("jurisdiction")
    table.add_column("max class", style="magenta")
    table.add_column("tools")
    table.add_column("endpoint", overflow="fold")
    for sub in policy.substrates:
        table.add_row(
            sub.id,
            sub.kind,
            sub.jurisdiction,
            sub.max_class.label,
            "yes" if sub.tools else "no",
            sub.endpoint or "—",
        )
    console.print(table)

    rules = Table(title="Rules (first match wins)")
    rules.add_column("id", style="cyan")
    rules.add_column("class", style="magenta")
    rules.add_column("allow")
    rules.add_column("on_unavailable")
    rules.add_column("prefer")
    for rule in policy.rules:
        rules.add_row(
            rule.id,
            rule.klass.label,
            ", ".join(rule.allow) or "—",
            rule.on_unavailable,
            rule.prefer,
        )
    console.print(rules)

    tools = Table(title="Tools (default-deny)")
    tools.add_column("tool", style="cyan")
    tools.add_column("may touch", overflow="fold")
    for tool, paths in sorted(policy.tools.allow.items()):
        tools.add_row(tool, ", ".join(paths) or "—")
    console.print(tools)

    if policy.tools.deny_paths:
        console.print(f"\n[red]Never, for any tool:[/red] {', '.join(policy.tools.deny_paths)}")

    for klass, spec in sorted(policy.classes.items(), reverse=True):
        if spec.markers:
            console.print(
                f"[magenta]{klass.label}[/magenta] wherever a folder holds: "
                f"{escape(', '.join(spec.markers))}"
            )


@policy_app.command("validate")
def policy_validate(path: Path = typer.Option(None, "--path", "-p")):
    """Check a policy without running anything. Exit code 1 if it is not valid."""
    policy, target = _load(path)
    console.print(f"✅ [green]{target} is valid[/green]")
    console.print(
        f"   {len(policy.classes)} classes · {len(policy.substrates)} substrates · "
        f"{len(policy.rules)} rules · default class: {policy.default_class.label}"
    )


@policy_app.command("pull")
def policy_pull(
    url: str = typer.Argument(..., help="Where the organisation publishes its policy (https)"),
    key: str = typer.Option(
        None, "--key", envvar="ANNONA_ORG_KEY", help="Organisation key (else <home>/org.key)"
    ),
    path: Path = typer.Option(None, "--path", "-p", help="Policy file to replace"),
):
    """Fetch the organisation's policy, and install it only if it is valid.

    One central file for every PC in the firm. The current policy is replaced
    atomically and kept as ``policy.yaml.prev``; a download that fails or a
    document that does not validate leaves it exactly as it was, because a PC
    with no policy is a PC that refuses everything and a PC with half of one is
    worse. ``<home>/machine.yaml`` may say ``local_model: <name>``: every Ollama
    substrate then uses it, so the same policy fits a laptop with 16 GB and a
    workstation with 64.
    """
    import os
    import tempfile

    import httpx
    import yaml

    from runner.policy.fingerprint import policy_fingerprint
    from runner.policy.models import normalise_endpoint

    home = policy_path().parent
    target = Path(path) if path else policy_path()

    def fail(message: str) -> typer.Exit:
        console.print(f"❌ [red]{escape(message)}[/red] — the current policy is unchanged.")
        return typer.Exit(1)

    try:
        normalise_endpoint(url)
    except ValueError as exc:
        raise fail(str(exc)) from exc
    if not key:
        key_file = home / "org.key"
        key = key_file.read_text(encoding="utf-8").strip() if key_file.is_file() else ""
    if not key:
        raise fail(f"no organisation key: pass --key, set ANNONA_ORG_KEY or write {home}/org.key")

    try:
        answer = httpx.get(url, headers={"X-Annona-Key": key}, timeout=30)
        answer.raise_for_status()
    except httpx.HTTPError as exc:
        raise fail(f"could not download the policy: {exc}") from exc
    text = answer.text

    machine = home / "machine.yaml"
    if machine.is_file():
        try:
            local_model = (yaml.safe_load(machine.read_text(encoding="utf-8")) or {}).get(
                "local_model"
            )
            document = yaml.safe_load(text)
        except (yaml.YAMLError, AttributeError) as exc:
            raise fail(f"{machine} or the downloaded policy is not valid YAML: {exc}") from exc
        if local_model and isinstance(document, dict):
            for sub in document.get("substrates") or []:
                if isinstance(sub, dict) and str(sub.get("kind", "")).lower() == "ollama":
                    sub["model"] = str(local_model)
            text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".policy-pull-", suffix=".yaml")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    try:
        new = policy_fingerprint(load_policy(tmp))
    except PolicyError as exc:
        os.unlink(tmp)
        raise fail(f"the downloaded policy is not valid: {exc}") from exc

    try:
        old = policy_fingerprint(load_policy(target))
    except PolicyError:
        old = ""
    if new == old:
        os.unlink(tmp)
        console.print(f"✅ policy unchanged · fingerprint {new}")
        return
    if target.exists():
        target.with_name(target.name + ".prev").write_bytes(target.read_bytes())
    os.replace(tmp, target)
    console.print(f"✅ [green]policy changed[/green] · fingerprint {new} → {target}")


@policy_app.command("test")
def policy_test(
    klass: str = typer.Argument(..., help="Class to place: public, internal, restricted"),
    tools: bool = typer.Option(True, "--tools/--no-tools", help="Does the step use tools?"),
    path: Path = typer.Option(None, "--path", "-p"),
    probe: bool = typer.Option(False, "--probe", help="Actually check substrate health"),
):
    """Ask the policy where a step of this class would run, right now.

    The command an operator runs before a deployment rather than after an
    incident: it answers "if this were restricted, where would it go?" without
    needing a restricted document to try it with.
    """
    policy, _ = _load(path)
    try:
        target_class = SensitivityClass.parse(klass)
    except ValueError as exc:
        console.print(f"❌ [red]{exc}[/red]")
        raise typer.Exit(1) from exc

    registry = SubstrateRegistry.from_substrates(
        policy.substrates, prober=http_prober() if probe else None
    )
    engine = PlacementDecisionEngine(policy, registry)
    placement = engine.place(target_class, Requirement(tools=tools))

    colour = "green" if placement.permitted else "red"
    console.print(f"\n[bold]{target_class.label}[/bold] → [{colour}]{placement.outcome}[/{colour}]")
    # Escaped: a rule id like `rules[0]` and an allow-list like `[local-gpu]`
    # are Rich markup, and Rich silently swallows what it cannot parse — which
    # would print an empty allow-list for a rule that has one.
    console.print(escape(engine.explain(target_class, Requirement(tools=tools))))
    if not probe:
        console.print("\n[dim]Health was not probed; add --probe to include liveness.[/dim]")


# ── top-level commands ────────────────────────────────────────────────────────


def substrates(
    path: Path = typer.Option(None, "--path", "-p", help="Policy file"),
    probe: bool = typer.Option(True, "--probe/--no-probe", help="Check liveness over HTTP"),
):
    """🌍 Registered substrates, their jurisdiction, and whether they are up."""
    policy, _ = _load(path)
    registry = SubstrateRegistry.from_substrates(
        policy.substrates, prober=http_prober() if probe else None
    )

    table = Table(title="Substrates")
    table.add_column("id", style="cyan")
    table.add_column("jurisdiction")
    table.add_column("max class", style="magenta")
    table.add_column("health")
    table.add_column("detail", overflow="fold")

    for sid, health in registry.snapshot().items():
        sub = registry.substrates[sid]
        state = "[green]up[/green]" if health.up else "[red]down[/red]"
        detail = health.reason or (f"{health.latency_ms:.0f} ms" if health.latency_ms else "")
        table.add_row(sid, sub.jurisdiction, sub.max_class.label, state, detail)

    console.print(table)


def skills(
    path: Path = typer.Option(None, "--path", "-p", help="Policy file"),
    show: str = typer.Option("", "--show", "-s", help="Print one skill's instructions"),
):
    """🧩 Skills: what is installed, what the policy allows, what can run here."""
    from runner.skills.loader import discover_skills, skills_dirs
    from runner.skills.registry import SkillRegistry

    policy, _ = _load(path)
    installed = discover_skills()

    if show:
        skill = installed.get(show)
        if skill is None:
            console.print(f"❌ [red]no skill named {show!r}[/red]")
            raise typer.Exit(1)
        console.print(f"\n[bold]{skill.name}[/bold] · v{skill.version} · {skill.source}\n")
        console.print(escape(skill.body))
        raise typer.Exit(0)

    registry = SkillRegistry(
        installed,
        allowed=policy.enabled_skills,
        vision=any(s.vision for s in policy.substrates),
        allowed_tools=tuple(policy.tools.allow),
        context_window=max((s.context_window for s in policy.substrates), default=0),
    )
    usable = {s.name for s in registry.available()}
    blocked = dict(registry.unusable())

    table = Table(title="Skills")
    table.add_column("skill", style="cyan")
    table.add_column("state")
    table.add_column("pins")
    table.add_column("what it does", overflow="fold")

    for name in sorted(installed):
        skill = installed[name]
        if name in usable:
            state = "[green]available[/green]"
        elif name in blocked:
            state = "[yellow]blocked[/yellow]"
        else:
            state = "[dim]not allowed[/dim]"
        detail = blocked.get(name) or skill.description
        pins = "[magenta]local only[/magenta]" if skill.pins_local else "—"
        table.add_row(name, state, pins, escape(detail))

    console.print(table)
    console.print(f"\n[dim]searched: {' · '.join(str(d) for d in skills_dirs())}[/dim]")
    console.print(
        "[dim]a skill the policy does not name is never offered to a model; "
        "one that pins local confines the run to your perimeter.[/dim]"
    )


def skills_install(
    source: str = typer.Argument(
        ...,
        help="Folder, SKILL.md, the name of a skill in ~/.claude/skills, "
        "or with --from the name of a catalog entry",
    ),
    name: str = typer.Option("", "--name", "-n", help="Install under a different name"),
    trust: bool = typer.Option(
        False, "--trust", help="Keep the skill's own pins value instead of pinning it local"
    ),
    force: bool = typer.Option(False, "--force", help="Replace an existing installation"),
    home: Path = typer.Option(None, "--home", help="Skills directory (default ~/.annona/skills)"),
    catalog: str = typer.Option(
        "", "--from", help="Fetch it from this catalog in the policy's skill_catalogs"
    ),
):
    """📥 Install a skill somebody else wrote — Claude's, or one from a catalog."""
    from dataclasses import replace

    from runner.services.catalog_http import http_fetch
    from runner.skills.catalog import install_from_catalog
    from runner.skills.install import install_skill
    from runner.skills.loader import skills_dirs

    target = Path(home) if home else skills_dirs()[-1]
    policy = None

    try:
        if catalog:
            if name:
                # The policy enables a skill by its own name; a renamed copy
                # would be a different skill as far as the policy is concerned.
                raise ConfigurationError("--name cannot rename a skill from a catalog")
            policy, _ = _load()
            chosen = next((c for c in policy.skill_catalogs if c.name == catalog), None)
            if chosen is None:
                raise ConfigurationError(f"the policy names no skill catalog {catalog!r}")
            installed, entry = install_from_catalog(
                replace(chosen, trust=chosen.trust or trust),
                source,
                target,
                fetch=http_fetch(),
                force=force,
            )
            console.print(f"\n🔏 sha256 {entry.sha256} verified against {chosen.url}")
        else:
            installed = install_skill(source, target, name=name or None, trust=trust, force=force)
    except ConfigurationError as exc:
        console.print(f"❌ [red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc

    skill = installed.skill
    console.print(
        f"\n✅ [green]installed[/green] [cyan]{skill.name}[/cyan] → {installed.destination}"
    )
    console.print(f"   [dim]{escape(skill.description)}[/dim]\n")

    if installed.pinned and not trust:
        console.print(
            "🔒 [magenta]pinned local[/magenta] — you did not write this instruction, so any run "
            "that loads it stays inside your perimeter.\n"
            "   [dim]Read it (annona skills --show "
            f"{skill.name}), then reinstall with --trust if you want it unpinned.[/dim]"
        )

    if installed.has_scripts:
        console.print(
            "\n⚠️  [yellow]this skill bundles scripts[/yellow] — they will not run unless your "
            "policy allows the `shell` tool, which by default it does not. The instructions "
            "still work; the automation in them does not."
        )

    if policy is not None and skill.name in policy.enabled_skills:
        console.print("\n🟢 [green]enabled[/green] — the policy names it.")
        return
    console.print(
        f"\n[bold]Not enabled yet.[/bold] Add it to your policy to offer it to a model:\n"
        f"  [cyan]{escape(f'skills: [{skill.name}]')}[/cyan]"
        + (f" [dim]or to skill_catalogs {catalog}'s enable[/dim]" if catalog else "")
    )


def why(
    step_id: str = typer.Argument(..., help="Step id, as printed by a run or by `annona audit`"),
    ledger: Path = typer.Option(None, "--ledger", "-l", help="Ledger file"),
):
    """🔎 Explain one decision, reconstructed from the ledger."""
    from runner.audit.ledger import read_entries

    target = Path(ledger) if ledger else _ledger_path()
    entry = None
    for candidate in read_entries(target):
        if candidate.step_id == step_id or candidate.step_id.endswith(step_id):
            entry = candidate

    if entry is None:
        console.print(f"❌ [red]no step {step_id!r} in {target}[/red]")
        raise typer.Exit(1)

    colour = "red" if entry.outcome == "held" else "green"
    console.print(
        f"\n[bold]{entry.step_id}[/bold]  {entry.kind}  [{colour}]{entry.outcome.upper()}[/{colour}]"
    )
    console.print(f"  class        {entry.klass}")
    if entry.detail.get("working_set"):
        console.print(f"  working set  {entry.detail['working_set']}")
    if entry.rule_id:
        console.print(f"  rule         {escape(entry.rule_id)}")
    if entry.substrate:
        console.print(f"  substrate    {entry.substrate}")
    if entry.detail.get("candidates"):
        console.print(f"  candidates   {escape(', '.join(entry.detail['candidates']))}")
    for rejected in entry.detail.get("rejected", []):
        console.print(f"  not chosen   {escape(str(rejected[0]))} — {escape(str(rejected[1]))}")
    console.print(f"  reason       {escape(str(entry.detail.get('reason', '')))}")
    console.print(f"  recorded     {entry.ts}")
    console.print(f"  ledger       #{entry.seq}  sha256:{entry.hash[:12]}…")


def verify(
    ledger: Path = typer.Option(None, "--ledger", "-l", help="Ledger file"),
):
    """🔐 Check the ledger chain. Contacts nobody; exit code 1 if broken."""
    target = Path(ledger) if ledger else _ledger_path()
    result = verify_file(target)

    if not result.ok:
        console.print(f"❌ [red]{result}[/red]")
        console.print(f"   [dim]{target}[/dim]")
        raise typer.Exit(1)

    console.print(f"✅ [green]{result}[/green]")
    console.print(f"   [dim]{target}[/dim]")


def audit(
    ledger: Path = typer.Option(None, "--ledger", "-l", help="Ledger file"),
    held: bool = typer.Option(False, "--held", help="List every refusal in full"),
    subject: str = typer.Option(
        None, "--subject", "-s", help="Only the decisions of one person (as the IdP names them)"
    ),
):
    """📊 What actually happened: placements, holds, classes."""
    from runner.audit.ledger import read_entries

    target = Path(ledger) if ledger else _ledger_path()
    entries = list(read_entries(target))
    if subject is not None:
        entries = [e for e in entries if e.subject.lower() == subject.lower()]

    if not entries:
        who = f" for {subject}" if subject is not None else ""
        console.print(f"[yellow]No decisions recorded yet{who} at {target}[/yellow]")
        raise typer.Exit(0)

    placements: dict[str, int] = {}
    outcomes: dict[str, int] = {}
    classes: dict[str, int] = {}
    for entry in entries:
        outcomes[entry.outcome] = outcomes.get(entry.outcome, 0) + 1
        classes[entry.klass] = classes.get(entry.klass, 0) + 1
        if entry.substrate:
            placements[entry.substrate] = placements.get(entry.substrate, 0) + 1

    result = verify_file(target)
    chain = "[green]intact[/green]" if result.ok else f"[red]{result.problem}[/red]"

    console.print(f"\n📊 [bold]{len(entries)} decisions[/bold]  ·  chain {chain}")
    if subject is None:
        people: dict[str, int] = {}
        for entry in entries:
            people[entry.subject or "anonymous"] = people.get(entry.subject or "anonymous", 0) + 1
        if set(people) != {"anonymous"}:
            console.print(f"   subjects     {people}")
    console.print(f"   placements   {placements or '—'}")
    console.print(f"   outcomes     {outcomes}")
    console.print(f"   classes      {classes}")

    refusals = [e for e in entries if e.outcome == "held"]
    if refusals and not held:
        console.print(
            f"\n[yellow]{len(refusals)} refused[/yellow] — rerun with --held to list them"
        )
    elif refusals:
        console.print("")
        table = Table(title="Refused")
        table.add_column("step", style="cyan")
        table.add_column("kind")
        table.add_column("class", style="magenta")
        table.add_column("reason", overflow="fold")
        for entry in refusals:
            table.add_row(
                entry.step_id, entry.kind, entry.klass, escape(str(entry.detail.get("reason", "")))
            )
        console.print(table)


def pair(
    show: bool = typer.Option(
        False, "--show", help="Print the existing token instead of a new one"
    ),
    origin: list[str] = typer.Option(
        None, "--origin", "-o", help="Web origin allowed to use this machine (repeatable)"
    ),
    revoke: bool = typer.Option(False, "--revoke", help="Delete the pairing; refuse every web app"),
):
    """🔗 Let a web app use this machine as its executor.

    Prints a token to paste into the app. Until one exists, the daemon serves
    only the window it ships with — a page open in your browser cannot reach it,
    which is the correct default and the reason this is a command rather than a
    setting that is already on.
    """
    from runner.pairing import DEFAULT_REMOTE_ORIGINS, Pairing, pairing_path

    target = pairing_path()

    if revoke:
        if target.exists():
            target.unlink()
            console.print(f"🔗 [green]pairing revoked[/green] — {target} deleted")
            console.print("   Every web app now has to pair again before it can run anything here.")
        else:
            console.print("[yellow]nothing to revoke — this machine is not paired[/yellow]")
        raise typer.Exit(0)

    if show:
        existing = Pairing.load(target)
        if existing is None:
            console.print("[yellow]this machine is not paired[/yellow]")
            console.print("   Create a token with: [cyan]annona pair[/cyan]")
            raise typer.Exit(1)
        console.print(f"\n🔗 [bold]token[/bold]  [cyan]{existing.token}[/cyan]")
        console.print(f"   origins  {', '.join(existing.origins)}")
        console.print(f"   file     [dim]{existing.path}[/dim]")
        raise typer.Exit(0)

    origins = tuple(origin) if origin else DEFAULT_REMOTE_ORIGINS
    pairing = Pairing.create(target, origins=origins)

    console.print(
        "\n🔗 [bold]Paired.[/bold] Paste this token into the app's local-execution setting:\n"
    )
    console.print(f"   [cyan]{pairing.token}[/cyan]\n")
    console.print(f"   allowed origins  {', '.join(pairing.origins)}")
    console.print(f"   stored in        [dim]{pairing.path}[/dim] (mode 600)")
    console.print(
        "\n[dim]Anyone holding this token can run steps on this machine from a listed origin. "
        "Revoke with `annona pair --revoke`; there is no recovery, only a new token.[/dim]"
    )


def comply(
    ledger: Path = typer.Option(None, "--ledger", "-l", help="Ledger file"),
    policy: Path = typer.Option(None, "--policy", "-p", help="The approved policy file"),
    limit: int = typer.Option(20, "--limit", help="Violations to list"),
):
    """⚖️  Re-derive every decision from the ledger and the policy alone.

    Checks that each run names this policy, that every placement was permitted
    and was the one the rule prescribes, that holds were necessary, that no
    inference was placed below the run's class, and that network tools stayed
    within their ceiling. Needs nothing but the two files.
    """
    from runner.audit.compliance import audit_compliance

    approved, policy_file = _load(policy)
    target = Path(ledger) if ledger else _ledger_path()
    report = audit_compliance(target, approved)
    console.print(f"\n⚖️  [bold]{report.entries} entries[/bold] against {policy_file}")
    console.print(report.summary())
    for violation in report.violations[:limit]:
        console.print(f"   [red]{violation}[/red]")
    if not report.ok:
        raise typer.Exit(1)
    console.print("✅ [green]every decision is one the policy prescribes[/green]")


def report(
    days: int = typer.Option(7, "--days", "-d", help="How far back to look"),
    html: Path = typer.Option(None, "--html", help="Write a self-contained page to this file"),
    as_json: bool = typer.Option(False, "--json", help="Print the report as JSON"),
    push: str = typer.Option(
        None,
        "--push",
        help="Send the report to this URL (key in $ANNONA_REPORT_KEY). Numbers and names only",
    ),
    machine: str = typer.Option(None, "--machine", help="Name this machine reports as"),
    ledger: Path = typer.Option(None, "--ledger", "-l", help="Ledger file"),
):
    """📈 The team's week: who used it, what stayed in, what went out, what was held."""
    import json
    from datetime import datetime, timedelta, timezone

    from runner.audit.ledger import read_entries
    from runner.audit.report import render_html, team_report

    target = Path(ledger) if ledger else _ledger_path()
    try:
        local = {s.id for s in load_policy(policy_path()).substrates if s.distance == 0}
    except (PolicyError, OSError):
        # Without a policy nothing is known to be inside, and the report says so
        # by counting every placement as outside rather than guessing.
        local = set()
    data = team_report(
        read_entries(target),
        local=local,
        since=datetime.now(timezone.utc) - timedelta(days=days),
        chain_ok=verify_file(target).ok,
    )
    if push:
        # The one thing this command sends anywhere, and only when asked: the
        # same numbers it prints. The ledger holds no material, so neither does
        # this — but it does name people, which is why it is never a default.
        import os
        import socket

        import httpx

        key = os.environ.get("ANNONA_REPORT_KEY", "")
        if not key:
            console.print("[red]Set ANNONA_REPORT_KEY to push a report.[/red]")
            raise typer.Exit(1)
        name = machine or socket.gethostname().split(".")[0]
        try:
            answer = httpx.post(
                push,
                json={"machine": name, "days": days, "report": data},
                headers={"X-Annona-Key": key},
                timeout=20,
            )
            answer.raise_for_status()
        except httpx.HTTPError as exc:
            console.print(f"[red]The report was not accepted: {exc}[/red]")
            raise typer.Exit(1) from exc
        console.print(
            f"📈 report for [cyan]{name}[/cyan] sent ({data['totals']['requests']} requests)"
        )
        return
    if html is not None:
        html.write_text(render_html(data), encoding="utf-8")
        console.print(f"📈 report written to [cyan]{html}[/cyan]")
        return
    if as_json:
        print(json.dumps(data, indent=2))
        return

    totals = data["totals"]
    chain = "[green]intact[/green]" if data["chain_ok"] else "[red]BROKEN[/red]"
    console.print(
        f"\n📈 [bold]last {days} days[/bold]  ·  {totals['requests']} requests  ·  "
        f"{totals['outside']} outside  ·  {totals['kept_in']} kept in  ·  "
        f"{totals['held']} held  ·  chain {chain}"
    )
    table = Table()
    for column in ("who", "requests", "outside", "kept in", "held", "tokens in", "tokens out"):
        table.add_column(column, justify="left" if column == "who" else "right")
    for row in data["people"]:
        table.add_row(
            escape(row["subject"]),
            *(
                str(row[k])
                for k in ("requests", "outside", "kept_in", "held", "tokens_in", "tokens_out")
            ),
        )
    console.print(table)


# ── shared gateway and the organisation's own server ─────────────────────────

gateway_app = typer.Typer(
    name="gateway", help="🚪 One gateway for the whole office", no_args_is_help=True
)
org_app = typer.Typer(
    name="org", help="🏢 Serve the organisation's policies and reports", no_args_is_help=True
)
_TLS_HELP = "A reverse proxy terminates TLS in front of this port (required beyond loopback)"


@gateway_app.command("serve")
def gateway_serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Address to bind"),
    port: int = typer.Option(7071, "--port"),
    behind_tls_proxy: bool = typer.Option(False, "--behind-tls-proxy", help=_TLS_HELP),
):
    """Serve /v1/ (the gateway) and /health only, for every PC in the office.

    Refuses to start unless the policy requires identity with a provider the
    network cannot forge (jwt, or proxy with its secret set).
    """
    from runner.central_gateway import serve

    serve(host, port, behind_tls_proxy=behind_tls_proxy)


@org_app.command("serve")
def org_serve(
    directory: Path = typer.Argument(..., help="keys.yaml, policies/<org>.yaml, reports/"),
    host: str = typer.Option("127.0.0.1", "--host", help="Address to bind"),
    port: int = typer.Option(8443, "--port"),
    behind_tls_proxy: bool = typer.Option(False, "--behind-tls-proxy", help=_TLS_HELP),
):
    """The policy and report server `annona policy pull` and `report --push` talk to.

    The admin summary needs ANNONA_ORG_ADMIN_KEY in the environment.
    """
    import os

    import uvicorn

    from runner.central_gateway import network_refusal
    from runner.org_server import OrgServerError, create_org_app

    why = network_refusal(host, behind_tls_proxy)
    if why:
        console.print(f"❌ [red]{escape(why)}[/red]")
        raise typer.Exit(1)
    try:
        app = create_org_app(directory, admin_key=os.environ.get("ANNONA_ORG_ADMIN_KEY", ""))
    except OrgServerError as exc:
        console.print(f"❌ [red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"🏢 Annona org server on {escape(host)}:{port} serving {directory}")
    uvicorn.run(app, host=host, port=port, log_level="warning")


def register(app: typer.Typer) -> None:
    """Attach the perimeter commands to the main CLI.

    A function rather than decorators at import time, so this module can be
    imported by tests without a Typer app existing.
    """
    app.add_typer(policy_app)
    app.add_typer(gateway_app)
    app.add_typer(org_app)
    app.command("substrates")(substrates)
    app.command("skills")(skills)
    app.command("skills-install")(skills_install)
    app.command("why")(why)
    app.command("verify")(verify)
    app.command("audit")(audit)
    app.command("report")(report)
    app.command("comply")(comply)
    app.command("pair")(pair)
