#!/usr/bin/env python3
"""Persist compact, agent-neutral task handovers outside agent runtimes."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


REQUIRED_HEADINGS = (
    "Objective",
    "Completed",
    "Decisions",
    "Files changed",
    "Validation",
    "Blockers",
    "Pending",
    "Next step",
)
SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|gh[opusr]|AIza)[-_A-Za-z0-9]{16,}\b"),
    re.compile(r"\b(?:xox[baprs]-|glpat-)[-_A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[-_A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}"),
    re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://"
        r"[^\s:/@]+:[^\s/@]+@"
    ),
    re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret)"
        r"\s*[:=]\s*['\"]?[^\s'\"<>]{8,}"
    ),
)
MAX_PAYLOAD_BYTES = 64 * 1024

# Limits on Blockers + Pending: prevent unbounded growth across saves.
# Only automatic carries increment the counter; repeating an item with its id
# is a deliberate decision and does not count as a carry, though it does not
# reset the item's age since first saved.
MAX_OPEN_ITEMS = 10
MAX_ITEM_CARRIES = 3  # the third automatic carry is rejected
MAX_ITEM_AGE = dt.timedelta(days=14)
REJECTED_EXIT = 5
ITEMS_FILE = "items.json"
ITEM_ID = re.compile(r"\[(h-[0-9a-f]{4,8})\]")
_BULLET = re.compile(r"^(\s*(?:[-*]|\d+\.)\s+)(.*)$")
_SEPARATORS = ":\u2014-.,;()"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def run_git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def repository_context(cwd: Path) -> dict[str, str]:
    repo_root = run_git(cwd, "rev-parse", "--show-toplevel")
    identity = Path(repo_root).resolve() if repo_root else cwd.resolve()
    branch = run_git(identity, "branch", "--show-current") if repo_root else None
    commit = run_git(identity, "rev-parse", "HEAD") if repo_root else None
    porcelain = run_git(identity, "status", "--short") if repo_root else None
    return {
        "identity": str(identity),
        "repo_root": repo_root or "none",
        "branch": branch or "detached-or-none",
        "commit": commit or "none",
        "dirty": "yes" if porcelain else "no",
    }


def state_root() -> Path:
    override = os.environ.get("AGENT_HANDOVER_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = (
        Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state"
    )
    return base / "agent-handover"


def project_directory(context: dict[str, str]) -> Path:
    identity = context["identity"]
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    slug = (
        re.sub(r"[^a-zA-Z0-9._-]+", "-", Path(identity).name).strip("-") or "workspace"
    )
    return state_root() / f"{slug}-{digest}"


def unique_archive_path(archive_dir: Path, stamp: str, label: str) -> Path:
    archive = archive_dir / f"{stamp}-{label}.md"
    suffix = 1
    while archive.exists():
        archive = archive_dir / f"{stamp}-{label}-{suffix}.md"
        suffix += 1
    return archive


def validate_payload(payload: str) -> None:
    if not payload.strip():
        raise ValueError("handover payload is empty")
    if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"handover payload exceeds {MAX_PAYLOAD_BYTES} bytes")
    missing = [
        heading for heading in REQUIRED_HEADINGS if f"## {heading}" not in payload
    ]
    if missing:
        raise ValueError("missing required headings: " + ", ".join(missing))
    for pattern in SECRET_PATTERNS:
        if pattern.search(payload):
            raise ValueError(
                "payload looks like it contains a credential or secret value"
            )


def render_handover(
    payload: str, agent: str, cwd: Path, context: dict[str, str]
) -> str:
    created_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    metadata = (
        "---\n"
        "schema_version: 1\n"
        f"created_at: {created_at}\n"
        f"source_agent: {agent}\n"
        f"cwd: {cwd.resolve()}\n"
        f"repo_root: {context['repo_root']}\n"
        f"branch: {context['branch']}\n"
        f"commit: {context['commit']}\n"
        f"dirty: {context['dirty']}\n"
        "---\n\n"
    )
    return metadata + payload.strip() + "\n"


def _normalize_item(item: str) -> str:
    """Comparable form of a bullet, insensitive to the ways agents restyle one.

    Markdown emphasis and trailing punctuation are dropped because they are not
    the item: without this, "- rotate token", "- rotate token." and
    "- **rotate token**" would be treated as three separate items across saves.
    """
    stripped = re.sub(r"^(?:[-*]|\d+\.)\s+", "", item.strip())
    stripped = re.sub(r"^\[h-[0-9a-f]{4,8}\]\s*", "", stripped)
    stripped = re.sub(r"[*_`]+", "", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped.rstrip(".,;:!\u2014- ").casefold()


# Placeholder bullets ("None.", "N/A") appear when agents fill an empty section
# rather than leave it blank; carrying those forward as inherited blockers would
# be noise. Kept as a closed list rather than a broad prefix pattern so real
# terse items are never dropped.
_PLACEHOLDER_ITEM = re.compile(
    r"^(?:none|nothing|n/?a|empty|no (?:blockers|pending(?: items?)?)"
    r"|ninguno|ninguna|nada|vacio|vac\u00edo"
    r"|sin (?:bloqueos|pendientes|blockers))\b[.\s]*$"
)


def _iter_items(text: str, headings: tuple[str, ...]) -> list[tuple[str, int, str]]:
    """(heading, first line index, item text) for every bullet under `headings`.

    Each item keeps its indented continuation lines: handovers often wrap an
    item's reason onto the next indented line, and reading only the marker line
    would carry the title forward and drop the context.
    """
    found: list[list] = []
    section = None
    for index, line in enumerate(text.splitlines()):
        heading = re.match(r"^## (.+?)\s*$", line)
        if heading:
            section = heading.group(1).strip()
            continue
        if section not in headings:
            continue
        stripped = line.strip()
        if re.match(r"^(?:[-*]|\d+\.)\s+\S", stripped):
            found.append([section, index, line.rstrip()])
        elif (
            found
            and found[-1][0] == section
            and stripped
            and line[:1].isspace()  # indented: a wrapped line, not a new block
            and not stripped.startswith("#")  # never the `### Inherited` marker
        ):
            found[-1][2] += "\n" + line.rstrip()
    return [
        (h, i, t)
        for h, i, t in found
        if not _PLACEHOLDER_ITEM.match(_normalize_item(t))
    ]


def _section_bullets(text: str, heading: str) -> list[str]:
    """Items under `## <heading>` (see `_iter_items`)."""
    return [t for _, _, t in _iter_items(text, (heading,))]


def _item_id(item: str) -> str | None:
    """The explicit `[h-xxxxxx]` id written at the start of an item, if any."""
    body = re.sub(r"^(?:[-*]|\d+\.)\s+", "", item.strip())
    match = ITEM_ID.match(body)
    return match.group(1) if match else None


def _derived_id(norm: str) -> str:
    """Stable id from the item's text, so a retried save assigns the same ids."""
    return "h-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:6]


def _effective_id(item: str) -> str:
    return _item_id(item) or _derived_id(_normalize_item(item))


def _append_to_section(text: str, heading: str, addition: str) -> str:
    """Insert `addition` at the end of `## <heading>`'s body, later sections intact."""
    pattern = re.compile(
        rf"^(## {re.escape(heading)}\s*$)(.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )

    def repl(match: "re.Match[str]") -> str:
        body = match.group(2).strip()
        parts = [match.group(1)]
        if body:
            parts.append(body)
        parts.append(addition)
        return "\n".join(parts) + "\n\n"

    return pattern.sub(repl, text, count=1)


def carry_forward(
    payload: str, previous: str, overhead: int = 0
) -> tuple[str, list[str], list[str]]:
    """Re-attach unresolved Blockers/Pending items the new payload left out.

    `save` archives instead of merging and only `current.md` is ever read back,
    so an item the new payload omits would otherwise be lost. An item is left
    behind only when the new payload accounts for it somewhere: still open in
    Blockers/Pending, closed in Completed, or dropped on purpose in Decisions.

    Matching is deliberately literal: a reworded item is carried twice rather
    than assumed handled. A visible duplicate is the safe failure mode; a
    silently dropped blocker is not.
    """
    created = parse_metadata(previous).get("created_at", "unknown")
    carried: list[str] = []
    skipped: list[str] = []
    # Still-open items, compared for equality and pooled across both sections:
    # an item promoted from Blockers to Pending (or back) is the same item.
    # Equality rather than substring containment prevents a negated sentence
    # ("do not deploy gateway yet") from silently swallowing "deploy gateway".
    open_items = [
        b for h in ("Blockers", "Pending") for b in _section_bullets(payload, h)
    ]
    prev_by_text = {
        _normalize_item(b): _effective_id(b)
        for h in ("Blockers", "Pending")
        for b in _section_bullets(previous, h)
    }
    still_open = {_normalize_item(b) for b in open_items}
    # An id matches before the text for reworded items, but an unchanged text
    # binds to its own previous id so a swapped id cannot silently drop another
    # live item.
    open_ids = {
        prev_by_text.get(_normalize_item(b), _effective_id(b)) for b in open_items
    }
    # Retired items: closing an item means restating it at the start of a
    # Completed/Decisions bullet followed by the evidence or destination.
    retired = [
        (_item_id(b), _normalize_item(b))
        for h in ("Completed", "Decisions")
        for b in _section_bullets(payload, h)
    ]

    def _closes(done: str, norm: str) -> bool:
        """Does this Completed/Decisions bullet close exactly `norm`?

        Anchored at the start AND required to end at a separator followed by
        evidence or a destination so "- rotate Slack token: done" never retires
        the separate item "- rotate token", and a bare restatement never retires
        an item without evidence.
        """
        if not done.startswith(norm):
            return False
        rest = done[len(norm) :].lstrip()
        return (
            bool(rest)
            and rest[0] in _SEPARATORS
            and bool(rest[1:].strip(_SEPARATORS + " "))
        )

    def _id_evidence(done: str, norm: str) -> bool:
        """At least two words of evidence or destination beyond the item."""
        rest = done[len(norm) :] if done.startswith(norm) else done
        return len(rest.strip(_SEPARATORS + " ").split()) >= 2

    def accounted_for(item: str) -> bool:
        norm = _normalize_item(item)
        item_id = _effective_id(item)
        if norm in still_open or item_id in open_ids:
            return True
        for done_id, done in retired:
            if _closes(done, norm):
                return True
            # By id the text may be reworded, but it must state evidence or a
            # destination beyond the bare item.
            if done_id == item_id and _id_evidence(done, norm):
                return True
        return False

    for heading in ("Blockers", "Pending"):
        old_items = _section_bullets(previous, heading)
        if not old_items:
            continue
        missing = [i for i in old_items if not accounted_for(i)]
        if not missing:
            continue
        header = f"### Inherited from handover {created} \u2014 unresolved"
        accepted: list[str] = []
        for item in missing:
            block = "\n".join([header, *accepted, item])
            candidate = _append_to_section(payload, heading, block)
            if len(candidate.encode("utf-8")) + overhead > MAX_PAYLOAD_BYTES:
                skipped.append(item)
                continue
            accepted.append(item)
        if accepted:
            payload = _append_to_section(
                payload, heading, "\n".join([header, *accepted])
            )
            carried.extend(accepted)
    return payload, carried, skipped


def _parse_time(value: str | None, fallback: dt.datetime) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value) if value else fallback
    except ValueError:
        return fallback
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def load_item_meta(target_dir: Path) -> dict[str, dict]:
    """Per-item `since`/`carries`, keyed by id. Missing or corrupt reads as empty.

    Version 1 stored `saves`, which mixed deliberate repeats with automatic
    carries. It is ignored: those items keep `since` and restart at 0 carries.
    """
    try:
        data = json.loads((target_dir / ITEMS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, dict) else {}


def _write_atomic(target: Path, text: str) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _with_ids(text: str) -> str:
    """Show the id each Blockers/Pending item will get, legacy ones included."""
    lines = text.splitlines()
    for _, index, item in _iter_items(text, ("Blockers", "Pending")):
        bullet = _BULLET.match(lines[index])
        if bullet and _item_id(item) is None:
            lines[index] = f"{bullet.group(1)}[{_effective_id(item)}] {bullet.group(2)}"
    return "\n".join(lines)


def item_states(text: str, meta: dict[str, dict], now: dt.datetime) -> list[dict]:
    """Age and carry count of every Blockers/Pending item in a saved handover.

    Items written before ids existed have no record: they date from the
    handover's `created_at` and have no carries.
    """
    created = _parse_time(parse_metadata(text).get("created_at"), now)
    states = []
    seen: set[str] = set()
    for heading, _, item in _iter_items(text, ("Blockers", "Pending")):
        item_id = _effective_id(item)
        if item_id in seen:
            continue  # counted once, as the cap counts it
        seen.add(item_id)
        record = meta.get(item_id) or {}
        since = _parse_time(record.get("since"), created)
        states.append(
            {
                "id": item_id,
                "heading": heading,
                "text": _normalize_item(item.splitlines()[0]),
                "since": since,
                "carries": int(record.get("carries", 0)),
            }
        )
    return states


def register_items(
    payload: str,
    previous: str | None,
    meta: dict[str, dict],
    now: dt.datetime,
    carried: list[str] | None = None,
) -> tuple[str, list[dict]]:
    """Tag every Blockers/Pending item with an id and advance its record.

    An item keeps its id across saves: written explicitly, recovered from the
    previous handover by its exact text, or derived from the text. Age and carry
    count follow the id, so rewording an item that keeps its id does not reset
    them, and dropping the id from an unchanged text does not either.

    `carried` are the items `carry_forward` re-attached; only those add a carry.
    An item the payload repeats itself keeps its count as it was.
    """
    carried_norms = {_normalize_item(item) for item in carried or []}
    previous_states = {}
    previous_by_text: dict[str, str] = {}
    if previous:
        for state in item_states(previous, meta, now):
            previous_states[state["id"]] = state
        for _, _, item in _iter_items(previous, ("Blockers", "Pending")):
            previous_by_text[_normalize_item(item)] = _effective_id(item)

    lines = payload.splitlines()
    records: dict[str, dict] = {}
    found = _iter_items(payload, ("Blockers", "Pending"))
    # An item whose text is unchanged claims its previous id first, so a
    # reworded copy carrying that id cannot take over its age and history.
    order = sorted(
        range(len(found)),
        key=lambda n: _normalize_item(found[n][2]) not in previous_by_text,
    )
    for n in order:
        heading, index, item = found[n]
        norm = _normalize_item(item)
        written = _item_id(item)
        item_id = written
        # The previous text wins over a mismatched written id: an invented or
        # swapped id on an unchanged item must not reset its age or hijack another.
        if norm in previous_by_text:
            item_id = previous_by_text[norm]
        elif item_id is None:
            item_id = _derived_id(norm)
        # One id, one item: a different text reusing a taken id gets its own,
        # or it would slip past the cap and share the other one's retirement.
        if item_id in records and records[item_id]["norm"] != norm:
            item_id = previous_by_text.get(norm) or _derived_id(norm)
            if item_id in records and records[item_id]["norm"] != norm:
                item_id = _derived_id(norm)
            suffix = 0
            while item_id in records and records[item_id]["norm"] != norm:
                suffix += 1
                item_id = _derived_id(f"{norm}#{suffix}")
        if item_id != written:
            bullet = _BULLET.match(lines[index])
            if bullet:
                body = re.sub(r"^\[h-[0-9a-f]{4,8}\]\s*", "", bullet.group(2)).lstrip()
                lines[index] = f"{bullet.group(1)}[{item_id}] {body}"
        if item_id in records:
            continue  # the same item listed twice counts once
        before = previous_states.get(item_id)
        records[item_id] = {
            "id": item_id,
            "heading": heading,
            "text": norm.splitlines()[0] if norm else norm,
            "norm": norm,
            "since": before["since"] if before else now,
            "carries": (before["carries"] if before else 0) + (norm in carried_norms),
        }
    tagged = "\n".join(lines) + ("\n" if payload.endswith("\n") else "")
    return tagged, list(records.values())


def limit_problems(records: list[dict], now: dt.datetime) -> tuple[list, list]:
    """(expired items, items over the cap). Both empty means the save may go."""
    expired = [
        r
        for r in records
        if r["carries"] >= MAX_ITEM_CARRIES or now - r["since"] > MAX_ITEM_AGE
    ]
    over = records[MAX_OPEN_ITEMS:]
    return expired, over


def _describe(record: dict, now: dt.datetime) -> str:
    days = (now - record["since"]).days
    return (
        f"[{record['id']}] {record['text'][:110]} "
        f"({record['heading']}, {days} d, {record['carries']} carry(ies))"
    )


def _report_rejection(expired: list, over: list, total: int, now: dt.datetime) -> None:
    out = sys.stderr
    print(
        "REJECTED: handover was NOT saved (nothing archived or overwritten).",
        file=out,
    )
    if over:
        print(
            f"\n{total} open items in Blockers+Pending; limit is "
            f"{MAX_OPEN_ITEMS}. Over the limit:",
            file=out,
        )
        for record in over:
            print(f"  - {_describe(record, now)}", file=out)
    if expired:
        print(
            f"\nExpired (reached automatic carry {MAX_ITEM_CARRIES} or older "
            f"than {MAX_ITEM_AGE.days} days since first saved). If an item is "
            f"within {MAX_ITEM_AGE.days} days and still live, repeat it with "
            "its id; close or move the rest:",
            file=out,
        )
        for record in expired:
            print(f"  - {_describe(record, now)}", file=out)
    print(
        "\nPending is only what the next session must do. Move each item to "
        "Completed (with evidence) or Decisions (with destination), starting "
        "with its id or its text:\n"
        "  - [h-xxxxxx] <item>: done, <evidence>\n"
        "  - [h-xxxxxx] <item>: moved to owner action <id> | spec <id> | "
        "dated TODO in <file> | AGENTS.md\n"
        "Owner actions -> issue/checklist; technical backlog -> spec or dated "
        "TODO; gotchas -> AGENTS.md. A line that only repeats the item does not "
        "retire it. Update the payload and run save again.",
        file=out,
    )


def save(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    input_path = Path(args.input).expanduser().resolve()
    payload = input_path.read_text(encoding="utf-8")
    validate_payload(payload)
    context = repository_context(cwd)
    target_dir = project_directory(context)
    archive_dir = target_dir / "archive"
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = target_dir / "current.md"
    lock_path = target_dir / ".lock"

    archived_from = None
    carried: list[str] = []
    skipped: list[str] = []
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        now = _now()
        previous = current.read_text(encoding="utf-8") if current.exists() else None
        meta = load_item_meta(target_dir)
        if previous is not None:
            overhead = len(
                render_handover("", args.agent, cwd, context).encode("utf-8")
            )
            payload, carried, skipped = carry_forward(
                payload, previous, overhead=overhead
            )
        payload, records = register_items(payload, previous, meta, now, carried)
        expired, over = limit_problems(records, now)
        if expired or over:
            _report_rejection(expired, over, len(records), now)
            return REJECTED_EXIT

        if previous is not None:
            stamp = now.strftime("%Y%m%dT%H%M%SZ")
            archive = unique_archive_path(archive_dir, stamp, args.agent)
            shutil.copy2(current, archive)
            archived_from = (archive, previous)

        _write_atomic(current, render_handover(payload, args.agent, cwd, context))
        _write_atomic(
            target_dir / ITEMS_FILE,
            json.dumps(
                {
                    "version": 2,
                    "items": {
                        r["id"]: {
                            "since": r["since"].isoformat(),
                            "carries": r["carries"],
                        }
                        for r in records
                    },
                },
                indent=2,
            )
            + "\n",
        )

    if carried:
        print(
            f"NOTE: {len(carried)} unresolved item(s) from the previous handover "
            "were automatically carried forward to Blockers/Pending under "
            "'Inherited'. Review them: if any are already resolved, close them "
            "with evidence in the next save.",
            file=sys.stderr,
        )
    if skipped:
        print(
            f"WARNING: {len(skipped)} item(s) from the previous handover exceed "
            f"the {MAX_PAYLOAD_BYTES}-byte limit and were left out.\n"
            "         Recover them manually from the archive before continuing:",
            file=sys.stderr,
        )
        for item in skipped:
            print(f"         {item}", file=sys.stderr)

    # Backstop for items reworded past literal recognition when Blockers/Pending
    # shrink significantly compared to the archived handover.
    if archived_from is not None:
        archive_path, previous = archived_from
        old_items = [
            b for h in ("Blockers", "Pending") for b in _section_bullets(previous, h)
        ]
        if old_items:
            new_body = "\n".join(
                extract_section(payload, h) for h in ("Blockers", "Pending")
            )
            if len(new_body.split()) < len(" ".join(old_items).split()) // 3:
                print(
                    f"WARNING: the archived handover had {len(old_items)} "
                    "items in Blockers/Pending and the new one has much less "
                    "text in those sections.\n"
                    f"         Check that nothing was dropped: {archive_path}\n"
                    "         (automatic carry-forward only matches literal items: "
                    "if you reworded one, copy it manually)",
                    file=sys.stderr,
                )

    print(current)
    return 0


def parse_metadata(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}
    metadata: dict[str, str] = {}
    for line in text[4:end].splitlines():
        key, separator, value = line.partition(":")
        if separator:
            metadata[key.strip()] = value.strip()
    return metadata


def load_current(target_dir: Path, keep: bool):
    current = target_dir / "current.md"
    if not current.exists():
        return None
    archive_dir = target_dir / "archive"
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = target_dir / ".lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not current.exists():
            return None
        text = current.read_text(encoding="utf-8")
        # Reserve rather than consume on read so a session that exits early
        # does not lose the handover before completing the work (`commit`).
        if not keep:
            if claim_is_contended(target_dir):
                raise ClaimContention(
                    "another session claimed this handover seconds ago; "
                    "not handing it to two sessions at once"
                )
            write_claim(target_dir)
    return text, None


# Two thresholds govern claims:
# - CONTENTION: rejects a second reader within 60 seconds so two sessions do not
#   grab the same handover simultaneously, while allowing retries after a crash.
# - GRACE: sweeps stale claims older than 4 hours automatically.
CLAIM_CONTENTION_SECONDS = 60
CLAIM_GRACE_SECONDS = 4 * 60 * 60


class ClaimContention(RuntimeError):
    """Raised when another session holds a fresh claim on the handover."""


def claim_path(target_dir: Path) -> Path:
    return target_dir / "current.claim"


def write_claim(target_dir: Path) -> None:
    """Mark the handover as taken without moving it."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    payload = f"claimed_at: {stamp}\npid: {os.getpid()}\n"
    path = claim_path(target_dir)
    path.write_text(payload, encoding="utf-8")
    os.chmod(path, 0o600)


def claim_age_seconds(target_dir: Path) -> float | None:
    """Age of the current claim, or None when absent or expired past grace."""
    path = claim_path(target_dir)
    if not path.exists():
        return None
    try:
        age = dt.datetime.now().timestamp() - path.stat().st_mtime
    except OSError:
        return None
    if age > CLAIM_GRACE_SECONDS:
        path.unlink(missing_ok=True)
        return None
    return age


def claim_is_contended(target_dir: Path) -> bool:
    """True only while another session's claim is seconds old."""
    age = claim_age_seconds(target_dir)
    return age is not None and age < CLAIM_CONTENTION_SECONDS


def commit(args) -> int:
    """Consume the handover: the session says the work is done."""
    cwd = Path(args.cwd).expanduser().resolve()
    context = repository_context(cwd)
    target_dir = project_directory(context)
    current = target_dir / "current.md"
    archive_dir = target_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not current.exists():
        print("no handover to commit", file=sys.stderr)
        return 3
    lock_path = target_dir / ".lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not current.exists():
            print("no handover to commit", file=sys.stderr)
            return 3
        text = current.read_text(encoding="utf-8")
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        label = parse_metadata(text).get("source_agent", "unknown") + "-consumed"
        archive = unique_archive_path(archive_dir, stamp, label)
        items = target_dir / ITEMS_FILE
        if items.exists():
            # Consumed work starts the next handover from zero, not from its ages.
            # Moved first: a crash before current.md moves leaves a handover with
            # no records (read as legacy), never records of a consumed handover.
            os.replace(items, archive.with_suffix(".items.json"))
        os.replace(current, archive)
        claim_path(target_dir).unlink(missing_ok=True)
    print(archive)
    return 0


def resume(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    context = repository_context(cwd)
    target_dir = project_directory(context)
    loaded = load_current(target_dir, args.keep)
    if loaded is None:
        print(f"No handover found for {context['identity']}")
        return 3
    text, consumed_archive = loaded
    metadata = parse_metadata(text)

    warnings: list[str] = []
    source_agent = metadata.get("source_agent", "unknown")
    if source_agent == "unknown":
        transfer_kind = "unknown"
    elif source_agent == args.agent:
        transfer_kind = "same-harness"
    else:
        transfer_kind = "cross-harness"
    created_at = metadata.get("created_at")
    if created_at:
        try:
            created = dt.datetime.fromisoformat(created_at)
            age = dt.datetime.now(dt.timezone.utc) - created
            if age > dt.timedelta(hours=24):
                warnings.append(
                    f"handover is {age.days * 24 + age.seconds // 3600}h old"
                )
        except ValueError:
            warnings.append("handover has an invalid creation timestamp")

    for key in ("repo_root", "branch", "commit", "dirty"):
        previous = metadata.get(key)
        current_value = context[key]
        if previous and previous != current_value:
            warnings.append(f"{key} changed: {previous} -> {current_value}")

    print(f"# Handover for {args.agent}\n")
    print("## Transfer context")
    print(f"- source harness: {source_agent}")
    print(f"- target harness: {args.agent}")
    print(f"- transfer kind: {transfer_kind}")
    if consumed_archive is not None:
        print(f"- consumed archive: {consumed_archive}")
    if transfer_kind == "same-harness" and not warnings:
        print("- continuation mode: use Next step directly")
    elif transfer_kind == "same-harness":
        print("- continuation mode: verify drift before using Next step")
    else:
        print("- continuation mode: reconcile project before using Next step")
    print()
    if warnings:
        print("## Verification warnings")
        for warning in warnings:
            print(f"- {warning}")
        print()
    print(text, end="")
    return 0


def show_path(args: argparse.Namespace) -> int:
    context = repository_context(Path(args.cwd).expanduser().resolve())
    print(project_directory(context) / "current.md")
    return 0


def extract_section(text: str, heading: str) -> str:
    """Body of `## <heading>` up to the next `## ` heading, or "" if absent."""
    match = re.search(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    return match.group(1).strip() if match else ""


def pending(args: argparse.Namespace) -> int:
    """Print the live handover's Blockers/Pending so a new save can carry them.

    `save` re-attaches unresolved items automatically, but it matches
    literally: a reworded item is carried twice, and an item you finished is
    only retired if you account for it in Completed or Decisions. Run this
    BEFORE writing a new handover and resolve each item explicitly.

    Read-only: never claims, consumes or writes anything, so it is safe to
    run at any point and does not interfere with a resume/commit cycle.
    """
    context = repository_context(Path(args.cwd).expanduser().resolve())
    current = project_directory(context) / "current.md"
    if not current.exists():
        print("no current handover: nothing to carry forward", file=sys.stderr)
        return 3

    text = current.read_text(encoding="utf-8")
    created = parse_metadata(text).get("created_at", "unknown")
    print(f"# active handover \u2014 created_at: {created}")
    print(f"# {current}")
    shown = _with_ids(text)
    for heading in ("Blockers", "Pending"):
        body = extract_section(shown, heading)
        print(f"\n## {heading}\n")
        print(body if body else "(empty)")

    now = _now()
    states = item_states(text, load_item_meta(current.parent), now)
    print(f"\n## Item status ({len(states)}/{MAX_OPEN_ITEMS})\n")
    for state in states:
        days = (now - state["since"]).days
        if now - state["since"] > MAX_ITEM_AGE:
            expires = " -> EXPIRES on next save (by age: close or move it)"
        elif state["carries"] + 1 >= MAX_ITEM_CARRIES:
            expires = " -> EXPIRES if next save carries it (repeat it or move it out)"
        else:
            expires = ""
        # Not a bullet and no item text: copied into Pending by mistake, the
        # parser ignores it instead of folding it into the item.
        print(f"\u00b7 {state['id']}: {days} d, {state['carries']} carry(ies){expires}")
    print(
        "\nDecide item by item, citing its id: still live and required next "
        "session (repeat it with its id) / resolved (move to Completed, with "
        "evidence) / not for next session (move to Decisions, with destination: "
        "owner action, spec, dated TODO, or AGENTS.md).\nAnything not repeated "
        "or accounted for is re-attached under '### Inherited' and counts as "
        f"an automatic carry: save rejects it on carry {MAX_ITEM_CARRIES}. "
        "Repeating it with its id does not add a carry, but does not reset its "
        f"age: after {MAX_ITEM_AGE.days} days since first saved, save rejects "
        f"it too. Limit: {MAX_OPEN_ITEMS} items.",
        file=sys.stderr,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("save", "resume", "commit", "path", "pending"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument("--cwd", default=os.getcwd())
        if command in ("save", "resume"):
            subparser.add_argument(
                "--agent", required=True, choices=("claude", "codex", "other")
            )
        if command == "resume":
            subparser.add_argument("--keep", action="store_true")
        if command == "save":
            subparser.add_argument("--input", required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "save":
            return save(args)
        if args.command == "resume":
            return resume(args)
        if args.command == "commit":
            return commit(args)
        if args.command == "pending":
            return pending(args)
        return show_path(args)
    except ClaimContention as exc:
        # Distinct exit code: the caller can tell "someone else is on it" from
        # "there is nothing here" (3) and from a real error (2).
        print(f"handover busy: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"handover error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
