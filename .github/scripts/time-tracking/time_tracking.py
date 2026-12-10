#!/usr/bin/env python3
"""Consuntivo ore 13oolean: parser /ore, validazione globale e sincronizzazione Project V2.

Il registro non è incrementale: a ogni evento si rileggono i commenti del repository.
Modifiche e cancellazioni dei commenti producono quindi un ricalcolo idempotente.
Richiede Python >= 3.11 e usa esclusivamente la standard library.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = ROOT / "pianificazione.toml"
TIME_COMMAND = re.compile(
    r"^/ore\s+(?:(\d{4}-\d{2}-\d{2})\s+)?"
    r"(\d{1,2}:\d{2})-(\d{1,2}:\d{2})\s+([A-Za-zÀ-ÿ]+)\s*$",
    re.IGNORECASE,
)
SUMMARY_MARKER = "<!-- 13oolean-time-tracking -->"
MAX_GRAPHQL_RETRIES = 3


class TrackingError(Exception):
    """Errore bloccante di configurazione o comunicazione con GitHub."""


@dataclass
class Entry:
    comment_id: str
    comment_url: str
    author: str
    author_name: str
    issue_number: int
    source_kind: str
    source_number: int
    role: str
    start: datetime
    end: datetime
    minutes: int
    anomalies: list[str] = field(default_factory=list)

@dataclass
class Rejected:
    author: str
    source_kind: str
    source_number: int
    issue_number: int | None
    url: str
    command: str
    reason: str


@dataclass
class Project:
    node_id: str
    title: str
    fields: dict[str, dict[str, Any]]
    iterations: list[dict[str, Any]]


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).casefold()


def load_config(path: Path = DEFAULT_CONFIG) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError as exc:  # pragma: no cover - Python 3.10 e precedenti
        raise TrackingError("Serve Python 3.11 o successivo (modulo tomllib)") from exc
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TrackingError(f"Configurazione non trovata: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise TrackingError(f"Errore TOML in {path.name}: {exc}") from exc

    required = ("repository", "team", "roles", "budget", "project", "fields")
    missing = [key for key in required if key not in data]
    if missing:
        raise TrackingError("Sezioni TOML mancanti: " + ", ".join(missing))

    members = data["team"].get("members", {})
    if not members:
        raise TrackingError("[team.members] è vuota")
    if len({norm(v["github"]) for v in members.values()}) != len(members):
        raise TrackingError("Username GitHub duplicato in [team.members]")

    roles = data["roles"]
    if not roles:
        raise TrackingError("[roles] è vuota")
    for role, details in roles.items():
        rate = float(details.get("rate_eur", 0)) if isinstance(details, dict) else 0
        if not math.isfinite(rate) or rate <= 0:
            raise TrackingError(f"[roles.{role}] deve specificare rate_eur finito e > 0")
        budget = data["budget"].get("hours_by_role", {})
        if role not in budget or not math.isfinite(float(budget[role])) or float(budget[role]) < 0:
            raise TrackingError(f"[budget.hours_by_role] manca un budget valido per {role}")

    budget = data["budget"]
    period_start = budget.get("period_start")
    period_end = budget.get("period_end")
    if not isinstance(period_start, date) or not isinstance(period_end, date):
        raise TrackingError("[budget] richiede period_start e period_end in formato AAAA-MM-GG")
    if period_start > period_end:
        raise TrackingError("[budget].period_start non può essere successivo a period_end")
    hours_by_role = budget.get("hours_by_role", {})
    if set(hours_by_role) != set(roles):
        raise TrackingError("[budget.hours_by_role] deve contenere esattamente i ruoli configurati")
    planned_hours = sum(float(v) for v in hours_by_role.values())
    planned_cost = sum(
        float(hours_by_role.get(role, 0)) * float(details["rate_eur"])
        for role, details in roles.items()
    )
    member_hours = sum(float(v.get("budget_hours", 0)) for v in members.values())
    if abs(planned_hours - float(budget.get("total_hours", planned_hours))) > 0.001:
        raise TrackingError("La somma del budget per ruolo non coincide con [budget].total_hours")
    if abs(member_hours - float(budget.get("total_hours", member_hours))) > 0.001:
        raise TrackingError("La somma delle ore budget dei membri non coincide con [budget].total_hours")
    if abs(planned_cost - float(budget.get("total_eur", planned_cost))) > 0.01:
        raise TrackingError("Il costo preventivato per ruolo non coincide con [budget].total_eur")

    member_role_budgets = budget.get("hours_by_member_role", {})
    if member_role_budgets:
        if set(member_role_budgets) != set(members):
            raise TrackingError(
                "[budget.hours_by_member_role] deve contenere esattamente tutti i membri "
                "(usando le chiavi di [team.members])"
            )
        for member_key, allocations in member_role_budgets.items():
            if set(allocations) != set(roles):
                raise TrackingError(
                    f"[budget.hours_by_member_role.{member_key}] deve contenere tutti i ruoli"
                )
            if any(not math.isfinite(float(value)) or float(value) < 0 for value in allocations.values()):
                raise TrackingError(
                    f"[budget.hours_by_member_role.{member_key}] non ammette valori negativi"
                )
            if abs(sum(float(value) for value in allocations.values()) -
                   float(members[member_key]["budget_hours"])) > 0.001:
                raise TrackingError(
                    f"La matrice ruoli di {member_key} non coincide con budget_hours individuale"
                )
        for role in roles:
            allocated = sum(float(member_role_budgets[m][role]) for m in members)
            if abs(allocated - float(hours_by_role[role])) > 0.001:
                raise TrackingError(
                    f"La matrice per persona/ruolo non coincide con il budget del ruolo {role}"
                )

    repo = data["repository"].get("full_name", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise TrackingError("[repository].full_name deve avere forma owner/repo")

    project = data["project"]
    if project.get("owner_type", "user") not in ("user", "organization"):
        raise TrackingError("[project].owner_type deve essere 'user' oppure 'organization'")
    if not str(project.get("owner", "")).strip():
        raise TrackingError("[project].owner è obbligatorio")
    project_number = int(project.get("number", 0))
    if project_number <= 0:
        raise TrackingError("[project].number deve essere un numero positivo")
    team = data["team"]
    for key, default, minimum, maximum in (
        ("max_hours_per_day", 8, 1, 24),
        ("max_hours_per_entry", 12, 1, 24),
        ("comment_end_grace_minutes", 30, 0, 180),
    ):
        value = int(team.get(key, default))
        if not minimum <= value <= maximum:
            raise TrackingError(f"[team].{key} deve essere compreso tra {minimum} e {maximum}")
    for member_key, member in members.items():
        if not member.get("name") or not member.get("github"):
            raise TrackingError(f"[team.members.{member_key}] richiede name e github")
        member_budget = float(member.get("budget_hours", 0))
        if not math.isfinite(member_budget) or member_budget < 0:
            raise TrackingError(f"[team.members.{member_key}].budget_hours deve essere finito e non negativo")

    required_fields = (
        "planned_role", "estimate", "sprint", "status",
        "new_status", "review_status", "done_status", "reopened_status",
        "pr_unmerged_status", "actual_hours",
        "actual_cost", "remaining_hours",
    )
    missing_fields = [key for key in required_fields if not data["fields"].get(key)]
    if missing_fields:
        raise TrackingError("[fields] incompleta: " + ", ".join(missing_fields))
    try:
        data["_zone"] = ZoneInfo(team.get("timezone", "Europe/Rome"))
    except Exception as exc:
        raise TrackingError(f"Fuso orario non valido: {team.get('timezone')}") from exc
    data["_member_by_login"] = {
        norm(v["github"]): {"key": k, **v} for k, v in members.items()
    }
    data["_role_by_name"] = {norm(k): k for k in roles}
    return data


def command_lines(body: str) -> list[str]:
    """Individua le righe /ore fuori dai fenced code block Markdown."""
    found: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    for line in (body or "").splitlines():
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            marker = fence.group(1)
            if fence_char is None:
                fence_char, fence_length = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_length:
                fence_char, fence_length = None, 0
            continue
        if fence_char is None and re.match(r"^\s*/ore(?:\s|$)", line, re.IGNORECASE):
            found.append(line.strip())
    return found


def parse_datetime(value: str, zone: ZoneInfo) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def parse_hhmm(value: str, *, allow_24: bool = False) -> int:
    hour, minute = (int(x) for x in value.split(":"))
    if minute > 59 or hour > (24 if allow_24 else 23) or (hour == 24 and (not allow_24 or minute != 0)):
        raise ValueError(f"orario non valido: {value}")
    return hour * 60 + minute


def parse_comment(
    *,
    comment: dict[str, Any],
    source_kind: str,
    source_number: int,
    issue_number: int,
    config: dict[str, Any],
    now: datetime | None = None,
) -> tuple[Entry | None, Rejected | None]:
    body = comment.get("body") or ""
    lines = command_lines(body)
    if not lines:
        return None, None

    author_data = comment.get("author") or {}
    author = author_data.get("login") or "sconosciuto"
    url = comment.get("url") or ""
    comment_id = str(comment.get("id") or "")
    zone: ZoneInfo = config["_zone"]
    created_at = comment.get("createdAt")
    updated_at = comment.get("updatedAt") or created_at
    if not created_at:
        return None, Rejected(author, source_kind, source_number, issue_number, url,
                              lines[0], "il commento non contiene createdAt")

    def reject(line: str, reason: str):
        return None, Rejected(author, source_kind, source_number, issue_number, url, line, reason)

    if len(lines) != 1:
        return reject("\n".join(lines), "è ammesso un solo comando /ore per commento")

    if author_data.get("__typename") == "Bot":
        return None, None

    member = config["_member_by_login"].get(norm(author))
    if member is None:
        return reject(lines[0], "autore non presente in [team.members]")

    match = TIME_COMMAND.fullmatch(lines[0])
    if not match:
        return reject(
            lines[0],
            "sintassi non valida; usare /ore HH:MM-HH:MM Ruolo oppure "
            "/ore AAAA-MM-GG HH:MM-HH:MM Ruolo",
        )

    date_text, start_text, end_text, role_text = match.groups()
    role = config["_role_by_name"].get(norm(role_text))
    if role is None:
        return reject(lines[0], f"ruolo sconosciuto: {role_text}")

    try:
        comment_time = parse_datetime(created_at, zone)
        registration_time = parse_datetime(updated_at, zone)
        work_day = date.fromisoformat(date_text) if date_text else comment_time.date()
        start_min = parse_hhmm(start_text)
        end_min = parse_hhmm(end_text, allow_24=True)
    except (ValueError, TypeError) as exc:
        return reject(lines[0], f"data/orario non valido: {exc}")

    current = now.astimezone(zone) if now else datetime.now(zone)
    if work_day > current.date():
        return reject(lines[0], "la data di lavoro è nel futuro")

    # Un intervallo notturno scritto dopo mezzanotte, senza data, appartiene al giorno prima.
    if not date_text and end_min <= start_min and comment_time.hour * 60 + comment_time.minute < start_min:
        work_day -= timedelta(days=1)

    duration = end_min - start_min
    if duration <= 0:
        duration += 24 * 60
    max_entry = int(config["team"].get("max_hours_per_entry", 12)) * 60
    if duration <= 0 or duration > max_entry:
        return reject(lines[0], f"durata non valida: massimo {max_entry // 60} ore per registrazione")

    start = datetime.combine(work_day, dtime(start_min // 60, start_min % 60), tzinfo=zone)
    end = start + timedelta(minutes=duration)
    period_start: date = config["budget"]["period_start"]
    period_end: date = config["budget"]["period_end"]
    period_end_exclusive = datetime.combine(
        period_end + timedelta(days=1), dtime.min, tzinfo=zone
    )
    if work_day < period_start or end > period_end_exclusive:
        return reject(
            lines[0],
            f"intervallo fuori dal periodo di rendicontazione "
            f"{period_start.isoformat()}–{period_end.isoformat()}",
        )

    grace = int(config["team"].get("comment_end_grace_minutes", 30))
    if start > current:
        return reject(lines[0], "l'inizio dell'intervallo è nel futuro")
    if end > registration_time + timedelta(minutes=grace):
        return reject(
            lines[0],
            f"l'intervallo termina oltre il margine di {grace} minuti rispetto alla creazione/modifica del commento",
        )

    return Entry(
        comment_id=comment_id,
        comment_url=url,
        author=author,
        author_name=str(member.get("name", author)),
        issue_number=issue_number,
        source_kind=source_kind,
        source_number=source_number,
        role=role,
        start=start,
        end=end,
        minutes=duration,
    ), None


def _minutes_by_day(entry: Entry) -> list[tuple[date, int]]:
    result: list[tuple[date, int]] = []
    cursor = entry.start
    while cursor < entry.end:
        next_day = datetime.combine(cursor.date() + timedelta(days=1), dtime.min, tzinfo=cursor.tzinfo)
        segment_end = min(entry.end, next_day)
        minutes = int((segment_end - cursor).total_seconds() // 60)
        if minutes:
            result.append((cursor.date(), minutes))
        cursor = segment_end
    return result


def validate_entries(entries: list[Entry], config: dict[str, Any]) -> set[str]:
    """Marca tutte le registrazioni coinvolte in sovrapposizioni o sforamenti giornalieri."""
    by_author: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        entry.anomalies.clear()
        by_author[norm(entry.author)].append(entry)

    for author_entries in by_author.values():
        author_entries.sort(key=lambda e: e.start)
        for i, first in enumerate(author_entries):
            for second in author_entries[i + 1:]:
                if second.start >= first.end:
                    break
                if first.start < second.end and second.start < first.end:
                    first.anomalies.append("intervallo sovrapposto")
                    second.anomalies.append("intervallo sovrapposto")

    limit = int(config["team"].get("max_hours_per_day", 8)) * 60
    for author_entries in by_author.values():
        daily: dict[date, list[tuple[Entry, int]]] = defaultdict(list)
        for entry in author_entries:
            for day, minutes in _minutes_by_day(entry):
                daily[day].append((entry, minutes))
        for day, portions in daily.items():
            if sum(minutes for _, minutes in portions) > limit:
                for entry, _ in portions:
                    entry.anomalies.append(f"oltre {limit // 60} ore il {day.isoformat()}")

    pending = set()
    for entry in entries:
        if entry.anomalies:
            pending.add(entry.comment_id)
            entry.anomalies = sorted(set(entry.anomalies))
    return pending


def extract_issue_section(body: str, *headings: str) -> str | None:
    for heading in headings:
        pattern = re.compile(
            r"^###\s+" + re.escape(heading) + r"\s*\n+(.*?)(?=\n###\s|\Z)",
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        match = pattern.search(body or "")
        if match:
            value = match.group(1).strip()
            if value and value.strip().casefold() not in {"_no response_", "no response"}:
                return value
    return None


def has_issue_section(body: str, *headings: str) -> bool:
    for heading in headings:
        pattern = re.compile(
            r"^###\s+" + re.escape(heading) + r"\s*$",
            re.MULTILINE | re.IGNORECASE,
        )
        if pattern.search(body or ""):
            return True
    return False


def estimate_from_body(body: str) -> float | None:
    value = extract_issue_section(body, "Stima in ore", "Ore stimate", "Estimate")
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*", value)
    return float(match.group(1).replace(",", ".")) if match else None


def role_from_body(body: str, config: dict[str, Any]) -> str | None:
    value = extract_issue_section(body, "Ruolo pianificato", "Ruolo")
    return config["_role_by_name"].get(norm(value)) if value else None


class GitHub:
    URL = "https://api.github.com/graphql"

    def __init__(self, token: str | None = None):
        self.token = token or os.environ.get("GH_TOKEN")
        if not self.token:
            raise TrackingError(
                "Manca GH_TOKEN: in GitHub Actions usare il GITHUB_TOKEN per la sola lettura "
                "oppure PROJECTS_TOKEN (PAT classic con scope public_repo+project) "
                "per abilitare la sincronizzazione del Project personale."
            )

    def query(self, query: str, **variables: Any) -> dict[str, Any]:
        payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        for attempt in range(MAX_GRAPHQL_RETRIES):
            request = urllib.request.Request(
                self.URL,
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "User-Agent": "13oolean-time-tracking",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if data.get("errors"):
                    details = "; ".join(e.get("message", "errore GraphQL") for e in data["errors"])
                    raise TrackingError(details)
                return data.get("data") or {}
            except urllib.error.HTTPError as exc:
                message = exc.read(500).decode("utf-8", errors="replace")
                if exc.code in (502, 503, 504) and attempt < MAX_GRAPHQL_RETRIES - 1:
                    time.sleep(2 + attempt * 2)
                    continue
                raise TrackingError(f"GitHub GraphQL HTTP {exc.code}: {message}") from exc
            except urllib.error.URLError as exc:
                if attempt < MAX_GRAPHQL_RETRIES - 1:
                    time.sleep(2 + attempt * 2)
                    continue
                raise TrackingError(f"Connessione a GitHub non riuscita: {exc}") from exc
        raise TrackingError("GitHub GraphQL non risponde")


COMMENT_FIELDS = """
  pageInfo { hasNextPage endCursor }
  nodes { id url body createdAt updatedAt author { login __typename } }
"""


def fetch_all_nodes(gh: GitHub, config: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    owner, repo = config["repository"]["full_name"].split("/", 1)
    if kind == "issue":
        connection = "issues"
        states = "states: [OPEN, CLOSED]"
    else:
        connection = "pullRequests"
        states = "states: [OPEN, CLOSED, MERGED]"
    query = f"""
      query($owner: String!, $repo: String!, $cursor: String) {{
        repository(owner: $owner, name: $repo) {{
          {connection}(first: 100, after: $cursor, {states}) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              id number title body url state
              {"isDraft" if kind == "pr" else ""}
              repository {{ nameWithOwner }}
              comments(first: 100) {{ {COMMENT_FIELDS} }}
              {"closingIssuesReferences(first: 100) { nodes { number repository { nameWithOwner } } }" if kind == "pr" else ""}
            }}
          }}
        }}
      }}
    """
    result: list[dict[str, Any]] = []
    cursor = None
    while True:
        data = gh.query(query, owner=owner, repo=repo, cursor=cursor)
        connection_data = (data.get("repository") or {}).get(connection) or {}
        result.extend(connection_data.get("nodes") or [])
        page = connection_data.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return result


def all_comments(gh: GitHub, node: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    connection = node.get("comments") or {}
    result = list(connection.get("nodes") or [])
    page = connection.get("pageInfo") or {}
    if not page.get("hasNextPage"):
        return result

    query = """
      query($id: ID!, $cursor: String) {
        node(id: $id) {
          ... on Issue { comments(first: 100, after: $cursor) { %s } }
          ... on PullRequest { comments(first: 100, after: $cursor) { %s } }
        }
      }
    """ % (COMMENT_FIELDS, COMMENT_FIELDS)
    while page.get("hasNextPage"):
        data = gh.query(query, id=node["id"], cursor=page.get("endCursor"))
        conn = (data.get("node") or {}).get("comments") or {}
        result.extend(conn.get("nodes") or [])
        page = conn.get("pageInfo") or {}
    return result


def collect_records(gh: GitHub, config: dict[str, Any]) -> tuple[list[Entry], list[Rejected], dict[int, dict[str, Any]]]:
    nodes = fetch_all_nodes(gh, config, "issue")
    prs = fetch_all_nodes(gh, config, "pr")
    issue_by_number = {int(n["number"]): n for n in nodes}
    entries: list[Entry] = []
    rejected: list[Rejected] = []
    seen_comments: set[str] = set()

    for node in nodes:
        for comment in all_comments(gh, node, "issue"):
            if not command_lines(comment.get("body") or ""):
                continue
            result, error = parse_comment(
                comment=comment, source_kind="issue", source_number=int(node["number"]),
                issue_number=int(node["number"]), config=config,
            )
            cid = str(comment.get("id") or "")
            if cid in seen_comments:
                continue
            seen_comments.add(cid)
            if result:
                entries.append(result)
            if error:
                rejected.append(error)

    for pr in prs:
        refs = (pr.get("closingIssuesReferences") or {}).get("nodes") or []
        local_refs = [
            ref for ref in refs
            if (ref.get("repository") or {}).get("nameWithOwner", "").casefold()
            == config["repository"]["full_name"].casefold()
        ]
        destination = int(local_refs[0]["number"]) if len(refs) == 1 and len(local_refs) == 1 else None
        for comment in all_comments(gh, pr, "pr"):
            lines = command_lines(comment.get("body") or "")
            if not lines:
                continue
            cid = str(comment.get("id") or "")
            if cid in seen_comments:
                continue
            seen_comments.add(cid)
            author = (comment.get("author") or {}).get("login") or "sconosciuto"
            if destination is None:
                reason = (
                    "un commento /ore su PR richiede una sola Issue di destinazione "
                    "nello stesso repository (Closes #numero)"
                )
                rejected.append(Rejected(
                    author, "pr", int(pr["number"]), None, comment.get("url", ""),
                    "\n".join(lines), reason,
                ))
                continue
            result, error = parse_comment(
                comment=comment, source_kind="pr", source_number=int(pr["number"]),
                issue_number=destination, config=config,
            )
            if result:
                entries.append(result)
            if error:
                rejected.append(error)

    return entries, rejected, issue_by_number


class ProjectClient:
    def __init__(self, gh: GitHub, config: dict[str, Any]):
        self.gh = gh
        self.config = config
        project_cfg = config["project"]
        number = int(project_cfg.get("number", 0))
        if number <= 0:
            raise TrackingError(
                "Manca [project].number in pianificazione.toml. Inserire il numero del Project "
                "dall'URL diretto https://github.com/users/OWNER/projects/NUMERO."
            )
        owner = project_cfg.get("owner", "")
        owner_type = project_cfg.get("owner_type", "user")
        query_root = "organization" if owner_type == "organization" else "user"
        data = gh.query(f"""
          query($owner: String!, $number: Int!) {{
            {query_root}(login: $owner) {{
              projectV2(number: $number) {{
                id title
                fields(first: 100) {{
                  nodes {{
                    __typename
                    ... on ProjectV2Field {{
                      id name dataType isIssueField
                      issueField {{
                        __typename
                        ... on IssueFieldDate {{ id name dataType }}
                        ... on IssueFieldMultiSelect {{ id name dataType }}
                        ... on IssueFieldNumber {{ id name dataType }}
                        ... on IssueFieldSingleSelect {{ id name dataType }}
                        ... on IssueFieldText {{ id name dataType }}
                      }}
                    }}
                    ... on ProjectV2SingleSelectField {{
                      id name dataType isIssueField
                      options {{ id name }}
                      issueField {{
                        __typename
                        ... on IssueFieldDate {{ id name dataType }}
                        ... on IssueFieldMultiSelect {{ id name dataType }}
                        ... on IssueFieldNumber {{ id name dataType }}
                        ... on IssueFieldSingleSelect {{ id name dataType }}
                        ... on IssueFieldText {{ id name dataType }}
                      }}
                    }}
                    ... on ProjectV2IterationField {{
                      id name dataType isIssueField
                      configuration {{
                        iterations {{ id title startDate duration }}
                        completedIterations {{ id title startDate duration }}
                      }}
                    }}
                  }}
                }}
              }}
            }}
          }}
        """, owner=owner, number=number)
        project = ((data.get(query_root) or {}).get("projectV2"))
        if not project:
            raise TrackingError(f"Project V2 {owner}/{number} non trovato o non accessibile")
        self.project = Project(
            node_id=project["id"],
            title=project["title"],
            fields={norm(f["name"]): f for f in project["fields"]["nodes"] if f and f.get("id")},
            iterations=[
                *[
                    it
                    for field_data in project["fields"]["nodes"]
                    if field_data and field_data.get("__typename") == "ProjectV2IterationField"
                    for it in (field_data.get("configuration") or {}).get("iterations", [])
                ],
                *[
                    it
                    for field_data in project["fields"]["nodes"]
                    if field_data and field_data.get("__typename") == "ProjectV2IterationField"
                    for it in (field_data.get("configuration") or {}).get("completedIterations", [])
                ],
            ],
        )
        expected = {
            config["fields"]["planned_role"]: "SINGLE_SELECT",
            config["fields"]["estimate"]: "NUMBER",
            config["fields"]["sprint"]: "ITERATION",
            config["fields"]["status"]: "SINGLE_SELECT",
            config["fields"]["actual_hours"]: "NUMBER",
            config["fields"]["actual_cost"]: "NUMBER",
            config["fields"]["remaining_hours"]: "NUMBER",
        }
        actual_issue_fields = {
            norm(config["fields"][key])
            for key in ("actual_hours", "actual_cost", "remaining_hours")
        }
        problems = []
        for field_name, expected_type in expected.items():
            field_data = self.field(field_name)
            if field_data is None:
                problems.append(f"campo mancante: {field_name}")
                continue

            if field_data.get("dataType") != expected_type:
                problems.append(
                    f"'{field_name}' è {field_data.get('dataType')}, atteso {expected_type}"
                )

            if norm(field_name) in actual_issue_fields:
                issue_field = field_data.get("issueField") or {}
                if field_data.get("isIssueField") is not True or not issue_field:
                    problems.append(
                        f"'{field_name}' deve essere un Issue field associato al Project"
                    )
                elif (
                    issue_field.get("__typename") != "IssueFieldNumber"
                    or issue_field.get("dataType") != "NUMBER"
                ):
                    problems.append(
                        f"'{field_name}' non è un Issue field di tipo Number"
                    )
            elif field_data.get("isIssueField"):
                problems.append(
                    f"'{field_name}' deve essere un campo nativo del Project"
                )
        for field_name, option in (
            (config["fields"]["planned_role"], next(iter(config["roles"]))),
            (config["fields"]["status"], config["fields"]["new_status"]),
            (config["fields"]["status"], config["fields"]["review_status"]),
            (config["fields"]["status"], config["fields"]["done_status"]),
            (config["fields"]["status"], config["fields"]["reopened_status"]),
            (config["fields"]["status"], config["fields"]["pr_unmerged_status"]),
        ):
            field_data = self.field(field_name) or {}
            options = {norm(o["name"]) for o in field_data.get("options", [])}
            if norm(option) not in options:
                problems.append(f"opzione '{option}' assente nel campo '{field_name}'")
        role_options = {
            norm(o["name"])
            for o in (self.field(config["fields"]["planned_role"]) or {}).get("options", [])
        }
        missing_roles = [role for role in config["roles"] if norm(role) not in role_options]
        if missing_roles:
            problems.append(
                "opzioni Ruolo mancanti: " + ", ".join(missing_roles)
            )
        if problems:
            raise TrackingError(
                "Project non pronto per il consuntivo: " + "; ".join(problems)
                + ". Verificare i campi nativi del Project e i tre Issue fields numerici."
            )

    def field(self, configured_name: str) -> dict[str, Any] | None:
        return self.project.fields.get(norm(configured_name))

    def item_id(self, issue_node_id: str, *, add: bool) -> str | None:
        data = self.gh.query("""
          query($id: ID!) {
            node(id: $id) {
              ... on Issue {
                projectItems(first: 100) { nodes { id project { id } } }
              }
            }
          }
        """, id=issue_node_id)
        nodes = (((data.get("node") or {}).get("projectItems") or {}).get("nodes") or [])
        for item in nodes:
            if (item.get("project") or {}).get("id") == self.project.node_id:
                return item["id"]
        if not add:
            return None
        result = self.gh.query("""
          mutation($project: ID!, $content: ID!) {
            addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
              item { id }
            }
          }
        """, project=self.project.node_id, content=issue_node_id)
        created = (result.get("addProjectV2ItemById") or {}).get("item") or {}
        if created.get("id"):
            return created["id"]
        # Se un altro processo ha aggiunto l'elemento nel frattempo, recupera il suo ID.
        existing = self.item_id(issue_node_id, add=False)
        if existing:
            return existing
        raise TrackingError("GitHub non ha restituito l'elemento aggiunto al Project V2")

    def issue_items(self, repository_full_name: str) -> dict[int, dict[str, Any]]:
        """Restituisce tutti gli elementi Issue del Project appartenenti al repository configurato."""
        result: dict[int, dict[str, Any]] = {}
        cursor = None
        while True:
            data = self.gh.query("""
              query($id: ID!, $cursor: String) {
                node(id: $id) {
                  ... on ProjectV2 {
                    items(first: 100, after: $cursor) {
                      pageInfo { hasNextPage endCursor }
                      nodes {
                        id
                        content {
                          ... on Issue {
                            id number title body
                            repository { nameWithOwner }
                          }
                        }
                      }
                    }
                  }
                }
              }
            """, id=self.project.node_id, cursor=cursor)
            connection = (((data.get("node") or {}).get("items")) or {})
            for item in connection.get("nodes") or []:
                content = item.get("content") or {}
                repo_name = (content.get("repository") or {}).get("nameWithOwner", "")
                if content.get("number") is not None and repo_name.casefold() == repository_full_name.casefold():
                    result[int(content["number"])] = {**content, "item_id": item["id"]}
            page = connection.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        return result

    def clear_field(self, item: str, field_name: str) -> None:
        field_data = self.field(field_name)
        if not field_data:
            raise TrackingError(f"Nel Project manca il campo da svuotare '{field_name}'")
        self.gh.query("""
          mutation($project: ID!, $item: ID!, $field: ID!) {
            clearProjectV2ItemFieldValue(input: {
              projectId: $project, itemId: $item, fieldId: $field
            }) { projectV2Item { id } }
          }
        """, project=self.project.node_id, item=item, field=field_data["id"])

    def set_number(self, item: str, field_name: str, value: float) -> None:
        field_data = self.field(field_name)
        if not field_data:
            raise TrackingError(f"Nel Project manca il campo numerico obbligatorio '{field_name}'")
        if field_data.get("dataType") != "NUMBER":
            raise TrackingError(f"Il campo '{field_name}' non è di tipo NUMBER")
        self.gh.query("""
          mutation($project: ID!, $item: ID!, $field: ID!, $value: Float!) {
            updateProjectV2ItemFieldValue(input: {
              projectId: $project, itemId: $item, fieldId: $field,
              value: {number: $value}
            }) { projectV2Item { id } }
          }
        """, project=self.project.node_id, item=item, field=field_data["id"], value=float(value))

    def set_issue_number(
        self, issue_id: str, field_name: str, value: float
    ) -> None:
        project_field = self.field(field_name)
        issue_field = (project_field or {}).get("issueField") or {}

        if not project_field or project_field.get("isIssueField") is not True:
            raise TrackingError(
                f"Il campo '{field_name}' non è un Issue field associato al Project"
            )
        if issue_field.get("__typename") != "IssueFieldNumber":
            raise TrackingError(
                f"Il campo Issue '{field_name}' non è di tipo Number"
            )

        self.gh.query("""
          mutation($issue: ID!, $field: ID!, $value: Float!) {
            setIssueFieldValue(input: {
              issueId: $issue,
              issueFields: [{
                fieldId: $field,
                numberValue: $value
              }]
            }) {
              issue { id }
            }
          }
        """, issue=issue_id, field=issue_field["id"], value=float(value))

    def clear_issue_field(self, issue_id: str, field_name: str) -> None:
        project_field = self.field(field_name)
        issue_field = (project_field or {}).get("issueField") or {}

        if not project_field or project_field.get("isIssueField") is not True:
            raise TrackingError(
                f"Il campo '{field_name}' non è un Issue field associato al Project"
            )
        if issue_field.get("__typename") != "IssueFieldNumber":
            raise TrackingError(
                f"Il campo Issue '{field_name}' non è di tipo Number"
            )

        self.gh.query("""
          mutation($issue: ID!, $field: ID!) {
            setIssueFieldValue(input: {
              issueId: $issue,
              issueFields: [{
                fieldId: $field,
                delete: true
              }]
            }) {
              issue { id }
            }
          }
        """, issue=issue_id, field=issue_field["id"])

    def set_select(self, item: str, field_name: str, option_name: str) -> None:
        field_data = self.field(field_name)
        if not field_data:
            raise TrackingError(f"Nel Project manca il campo a scelta obbligatorio '{field_name}'")
        options = {norm(o["name"]): o["id"] for o in field_data.get("options", [])}
        option_id = options.get(norm(option_name))
        if not option_id:
            raise TrackingError(f"Il campo '{field_name}' non contiene l'opzione '{option_name}'")
        self.gh.query("""
          mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
            updateProjectV2ItemFieldValue(input: {
              projectId: $project, itemId: $item, fieldId: $field,
              value: {singleSelectOptionId: $option}
            }) { projectV2Item { id } }
          }
        """, project=self.project.node_id, item=item, field=field_data["id"], option=option_id)

    def set_iteration_for_day(self, item: str, field_name: str, day: date) -> None:
        field_data = self.field(field_name)
        if not field_data or field_data.get("dataType") != "ITERATION":
            print(f"::warning::Nel Project manca il campo iterazione '{field_name}'")
            return
        for iteration in self.project.iterations:
            start = date.fromisoformat(iteration["startDate"])
            end = start + timedelta(days=int(iteration["duration"]))
            if start <= day < end:
                self.gh.query("""
                  mutation($project: ID!, $item: ID!, $field: ID!, $iteration: String!) {
                    updateProjectV2ItemFieldValue(input: {
                      projectId: $project, itemId: $item, fieldId: $field,
                      value: {iterationId: $iteration}
                    }) { projectV2Item { id } }
                  }
                """, project=self.project.node_id, item=item,
                     field=field_data["id"], iteration=iteration["id"])
                return
        print(f"::warning::Nessuna iterazione '{field_name}' contiene {day.isoformat()}")


def query_issue(gh: GitHub, config: dict[str, Any], number: int) -> dict[str, Any] | None:
    owner, repo = config["repository"]["full_name"].split("/", 1)
    data = gh.query("""
      query($owner: String!, $repo: String!, $number: Int!) {
        repository(owner: $owner, name: $repo) {
          issueOrPullRequest(number: $number) {
            ... on Issue { id number title body }
          }
        }
      }
    """, owner=owner, repo=repo, number=number)
    return ((data.get("repository") or {}).get("issueOrPullRequest"))


def sync_issue_planning(
    gh: GitHub,
    project: ProjectClient,
    config: dict[str, Any],
    issue: dict[str, Any],
    action: str,
) -> None:
    item = project.item_id(issue["id"], add=True)
    if not item:
        raise TrackingError(f"Impossibile ottenere l'elemento Project per Issue #{issue['number']}")
    fields = config["fields"]
    if action == "closed":
        project.set_select(item, fields["status"], fields.get("done_status", "Done"))
        print(f"Issue #{issue['number']} chiusa: Status impostato su Done")
        return
    if action == "reopened":
        project.set_select(item, fields["status"], fields.get("reopened_status", "Ready"))
        print(f"Issue #{issue['number']} riaperta: Status impostato su Ready")
        return
    if action == "opened":
        project.set_select(item, fields["status"], fields.get("new_status", "Backlog"))
    if action not in ("opened", "edited"):
        print(f"Issue #{issue['number']} presente nel Project; nessuna modifica ai campi pianificati")
        return

    body = issue.get("body") or ""
    raw_role = extract_issue_section(body, "Ruolo pianificato", "Ruolo")
    role = role_from_body(body, config)
    if raw_role is None:
        if has_issue_section(body, "Ruolo pianificato", "Ruolo"):
            project.clear_field(item, fields["planned_role"])
    elif role is None:
        print(f"::warning::Issue #{issue['number']}: ruolo pianificato non riconosciuto: {raw_role!r}")
    else:
        project.set_select(item, fields["planned_role"], role)

    raw_estimate = extract_issue_section(body, "Stima in ore", "Ore stimate", "Estimate")
    estimate = estimate_from_body(body)
    if raw_estimate is None:
        if has_issue_section(body, "Stima in ore", "Ore stimate", "Estimate"):
            project.clear_field(item, fields["estimate"])
    elif estimate is None:
        print(f"::warning::Issue #{issue['number']}: stima non valida: {raw_estimate!r}")
    else:
        project.set_number(item, fields["estimate"], estimate)

    # La Sprint viene assegnata solo all'apertura iniziale.
    if action == "opened":
        project.set_iteration_for_day(item, fields["sprint"], datetime.now(config["_zone"]).date())
    print(
        f"Issue #{issue['number']} sincronizzata nel Project "
        f"(azione={action}, ruolo={role or 'non specificato'}, stima={estimate})"
    )


def fetch_open_pull_requests(
    gh: GitHub, config: dict[str, Any]
) -> list[dict[str, Any]]:
    """Legge solo i riferimenti delle PR aperte, senza scaricarne tutti i commenti."""
    owner, repo = config["repository"]["full_name"].split("/", 1)
    result: list[dict[str, Any]] = []
    cursor = None
    while True:
        data = gh.query("""
          query($owner: String!, $repo: String!, $cursor: String) {
            repository(owner: $owner, name: $repo) {
              pullRequests(first: 100, after: $cursor, states: [OPEN]) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  number isDraft
                  closingIssuesReferences(first: 100) {
                    nodes { number repository { nameWithOwner } }
                  }
                }
              }
            }
          }
        """, owner=owner, repo=repo, cursor=cursor)
        connection = ((data.get("repository") or {}).get("pullRequests") or {})
        result.extend(connection.get("nodes") or [])
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return result


def sync_pr_status(gh: GitHub, project: ProjectClient, config: dict[str, Any], event: dict[str, Any]) -> None:
    pr_number = int(event["pull_request"]["number"])
    owner, repo = config["repository"]["full_name"].split("/", 1)
    data = gh.query("""
      query($owner: String!, $repo: String!, $number: Int!) {
        repository(owner: $owner, name: $repo) {
          pullRequest(number: $number) {
            closingIssuesReferences(first: 100) {
              nodes { id number state repository { nameWithOwner } }
            }
          }
        }
      }
    """, owner=owner, repo=repo, number=pr_number)
    refs = (((data.get("repository") or {}).get("pullRequest") or {}).get("closingIssuesReferences") or {}).get("nodes") or []
    action = event.get("action")
    merged = bool((event.get("pull_request") or {}).get("merged"))
    if (event.get("pull_request") or {}).get("draft"):
        print(f"PR #{pr_number} in bozza: lo stato delle Issue non viene modificato")
        return
    if action == "closed" and not merged:
        open_prs = [
            p for p in fetch_open_pull_requests(gh, config)
            if int(p["number"]) != pr_number and not p.get("isDraft", False)
        ]
        for ref in refs:
            if (ref.get("repository") or {}).get("nameWithOwner", "").casefold() != config["repository"]["full_name"].casefold():
                continue
            if ref.get("state") != "OPEN":
                continue
            issue_number = int(ref["number"])
            still_in_review = any(
                any(
                    int(other_ref.get("number", 0)) == issue_number
                    and (other_ref.get("repository") or {}).get("nameWithOwner", "").casefold()
                    == config["repository"]["full_name"].casefold()
                    for other_ref in ((p.get("closingIssuesReferences") or {}).get("nodes") or [])
                )
                for p in open_prs
            )
            if not still_in_review:
                item = project.item_id(ref["id"], add=True)
                if not item:
                    raise TrackingError(
                        f"Impossibile ottenere l'elemento Project per Issue #{issue_number}"
                    )
                project.set_select(
                    item,
                    config["fields"]["status"],
                    config["fields"].get("pr_unmerged_status", "In progress"),
                )
        print(f"PR #{pr_number} chiusa senza merge: stato delle Issue aggiornato se non ci sono altre PR aperte")
        return
    if not refs:
        print(f"::warning::PR #{pr_number} senza Issue collegate (aggiungere 'Closes #numero')")
        return
    target_status = (
        config["fields"].get("done_status", "Done")
        if action == "closed" and merged
        else config["fields"].get("review_status", "In review")
    )
    for ref in refs:
        if (ref.get("repository") or {}).get("nameWithOwner", "").casefold() != config["repository"]["full_name"].casefold():
            continue
        if action != "closed" and ref.get("state") != "OPEN":
            continue
        item = project.item_id(ref["id"], add=True)
        if not item:
            raise TrackingError(f"Impossibile ottenere l'elemento Project per Issue #{ref['number']}")
        project.set_select(item, config["fields"]["status"], target_status)


def sprint_for_day(project: ProjectClient | None, field_name: str, day: date) -> str:
    if project is None:
        return ""
    field_data = project.field(field_name)
    if not field_data or field_data.get("dataType") != "ITERATION":
        return ""
    for iteration in project.project.iterations:
        start = date.fromisoformat(iteration["startDate"])
        if start <= day < start + timedelta(days=int(iteration["duration"])):
            return iteration["title"]
    return ""


def write_reports(
    config: dict[str, Any],
    project: ProjectClient | None,
    entries: list[Entry],
    rejected: list[Rejected],
    issue_nodes: dict[int, dict[str, Any]],
) -> None:
    output = Path("reports/time-tracking")
    output.mkdir(parents=True, exist_ok=True)
    rates = {role: float(data["rate_eur"]) for role, data in config["roles"].items()}

    detail_rows = []
    grouped_person_role_sprint: dict[tuple[str, str, str], list[float]] = defaultdict(lambda: [0, 0.0])
    grouped_issue: dict[int, list[float]] = defaultdict(lambda: [0, 0.0])
    for entry in entries:
        status = "Da verificare" if entry.anomalies else "Valida"
        cost = entry.minutes / 60 * rates[entry.role]
        sprint = sprint_for_day(project, config["fields"]["sprint"], entry.start.date())
        detail_rows.append({
            "data": entry.start.date().isoformat(),
            "persona": entry.author_name,
            "username": entry.author,
            "ruolo_effettivo": entry.role,
            "inizio": entry.start.isoformat(),
            "fine": entry.end.isoformat(),
            "minuti": entry.minutes,
            "ore": f"{entry.minutes / 60:.2f}",
            "costo_eur": f"{cost:.2f}",
            "sprint": sprint,
            "issue": f"{config['repository']['full_name']}#{entry.issue_number}",
            "origine": f"{entry.source_kind}#{entry.source_number}",
            "url_commento": entry.comment_url,
            "stato": status,
            "anomalie": "; ".join(entry.anomalies),
        })
        if not entry.anomalies:
            pkey = (entry.author_name, entry.role, sprint or "Fuori iterazione")
            grouped_person_role_sprint[pkey][0] += entry.minutes
            grouped_person_role_sprint[pkey][1] += cost
            grouped_issue[entry.issue_number][0] += entry.minutes
            grouped_issue[entry.issue_number][1] += cost

    with (output / "consuntivo-dettaglio.csv").open("w", newline="", encoding="utf-8-sig") as file:
        fields = list(detail_rows[0].keys()) if detail_rows else [
            "data", "persona", "username", "ruolo_effettivo", "inizio", "fine",
            "minuti", "ore", "costo_eur", "sprint", "issue", "origine",
            "url_commento", "stato", "anomalie",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(detail_rows)

    with (output / "consuntivo-persona-ruolo-sprint.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["persona", "ruolo_effettivo", "sprint", "minuti", "ore", "costo_eur"])
        for (person, role, sprint), values in sorted(grouped_person_role_sprint.items()):
            writer.writerow([person, role, sprint, int(values[0]), f"{values[0]/60:.2f}", f"{values[1]:.2f}"])

    with (output / "consuntivo-per-issue.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["repository", "issue", "titolo", "ore_effettive", "costo_effettivo_eur"])
        for number, values in sorted(grouped_issue.items()):
            node = issue_nodes.get(number, {})
            writer.writerow([
                config["repository"]["full_name"], number, node.get("title", ""),
                f"{values[0]/60:.2f}", f"{values[1]:.2f}",
            ])

    # Confronto del consuntivo con i budget approvati per ruolo e per componente.
    actual_role_minutes: dict[str, int] = defaultdict(int)
    actual_role_cost: dict[str, float] = defaultdict(float)
    actual_person_minutes: dict[str, int] = defaultdict(int)
    actual_person_cost: dict[str, float] = defaultdict(float)
    actual_person_role_minutes: dict[tuple[str, str], int] = defaultdict(int)
    actual_person_role_cost: dict[tuple[str, str], float] = defaultdict(float)
    for entry in entries:
        if entry.anomalies:
            continue
        actual_role_minutes[entry.role] += entry.minutes
        actual_role_cost[entry.role] += entry.minutes / 60 * rates[entry.role]
        actual_person_minutes[norm(entry.author)] += entry.minutes
        actual_person_cost[norm(entry.author)] += entry.minutes / 60 * rates[entry.role]
        person_role_key = (norm(entry.author), entry.role)
        actual_person_role_minutes[person_role_key] += entry.minutes
        actual_person_role_cost[person_role_key] += entry.minutes / 60 * rates[entry.role]

    with (output / "budget-per-ruolo.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["ruolo", "ore_preventivate", "ore_effettive", "ore_residue", "costo_preventivato_eur", "costo_effettivo_eur", "costo_residuo_eur"])
        for role, details in config["roles"].items():
            budget_hours = float(config["budget"]["hours_by_role"][role])
            actual_hours = actual_role_minutes[role] / 60
            budget_cost = budget_hours * rates[role]
            actual_cost = actual_role_cost[role]
            writer.writerow([
                role, f"{budget_hours:.2f}", f"{actual_hours:.2f}",
                f"{budget_hours - actual_hours:.2f}", f"{budget_cost:.2f}",
                f"{actual_cost:.2f}", f"{budget_cost - actual_cost:.2f}",
            ])

    with (output / "budget-per-persona.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["persona", "username", "ore_budget", "ore_effettive", "ore_residue", "costo_effettivo_eur"])
        for member in config["team"]["members"].values():
            login = member["github"]
            budget_hours = float(member.get("budget_hours", 0))
            actual_hours = actual_person_minutes[norm(login)] / 60
            writer.writerow([
                member["name"], login, f"{budget_hours:.2f}", f"{actual_hours:.2f}",
                f"{budget_hours - actual_hours:.2f}", f"{actual_person_cost[norm(login)]:.2f}",
            ])

    # Budget per componente/ruolo: la matrice resta vuota finché non viene fornita
    # la ripartizione approvata; non viene mai stimata con una divisione uniforme.
    member_role_budgets = config["budget"].get("hours_by_member_role", {})
    with (output / "budget-per-persona-ruolo.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow([
            "persona", "username", "ruolo", "ore_budget", "ore_effettive",
            "ore_residue", "costo_effettivo_eur",
        ])
        for member_key, member in config["team"]["members"].items():
            login = member["github"]
            for role in config["roles"]:
                actual_minutes = actual_person_role_minutes[(norm(login), role)]
                actual_hours = actual_minutes / 60
                budget_hours = member_role_budgets.get(member_key, {}).get(role)
                writer.writerow([
                    member["name"], login, role,
                    "" if budget_hours is None else f"{float(budget_hours):.2f}",
                    f"{actual_hours:.2f}",
                    "" if budget_hours is None else f"{float(budget_hours) - actual_hours:.2f}",
                    f"{actual_person_role_cost[(norm(login), role)]:.2f}",
                ])

    with (output / "anomalie.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["autore", "origine", "issue_destinazione", "comando", "motivo", "url"])
        for entry in entries:
            if entry.anomalies:
                writer.writerow([
                    entry.author, f"{entry.source_kind}#{entry.source_number}", entry.issue_number,
                    f"/ore {entry.start.isoformat()}-{entry.end.isoformat()} {entry.role}",
                    "; ".join(entry.anomalies), entry.comment_url,
                ])
        for item in rejected:
            writer.writerow([
                item.author, f"{item.source_kind}#{item.source_number}",
                item.issue_number or "", item.command, item.reason, item.url,
            ])


def sync_actuals(
    project: ProjectClient,
    config: dict[str, Any],
    entries: list[Entry],
    rejected: list[Rejected],
    issue_nodes: dict[int, dict[str, Any]],
    current_issue: int | None,
) -> None:
    rates = {role: float(data["rate_eur"]) for role, data in config["roles"].items()}
    totals: dict[int, list[float]] = defaultdict(lambda: [0, 0.0])
    repo_name = config["repository"]["full_name"]
    project_issues = project.issue_items(repo_name)
    affected = set(project_issues)
    affected.update(e.issue_number for e in entries)
    affected.update(r.issue_number for r in rejected if r.issue_number is not None)
    if current_issue is not None:
        affected.add(current_issue)

    for entry in entries:
        if entry.anomalies:
            continue
        totals[entry.issue_number][0] += entry.minutes
        totals[entry.issue_number][1] += entry.minutes / 60 * rates[entry.role]

    for number in sorted(affected):
        issue = issue_nodes.get(number) or project_issues.get(number)
        if issue is None:
            continue
        item = project_issues.get(number, {}).get("item_id")
        if not item:
            item = project.item_id(issue["id"], add=True)
        if not item:
            raise TrackingError(f"Impossibile ottenere l'elemento Project per Issue #{number}")
        minutes, cost = totals[number]
        hours = minutes / 60
        fields = config["fields"]
        project.set_issue_number(issue["id"], fields["actual_hours"], hours)
        project.set_issue_number(issue["id"], fields["actual_cost"], cost)
        body = issue.get("body") or ""
        raw_estimate = extract_issue_section(body, "Stima in ore", "Ore stimate", "Estimate")
        estimate = estimate_from_body(body)
        if raw_estimate is None:
            if has_issue_section(body, "Stima in ore", "Ore stimate", "Estimate"):
                project.clear_issue_field(issue["id"], fields["remaining_hours"])
        elif estimate is None:
            print(f"::warning::Issue #{number}: stima non valida; Ore residue non aggiornate")
        else:
            project.set_issue_number(
                issue["id"], fields["remaining_hours"], estimate - hours
            )


def resolve_current_issue(event: dict[str, Any], event_name: str) -> int | None:
    if event_name == "issues":
        return int(event["issue"]["number"])
    if event_name == "issue_comment":
        issue = event.get("issue") or {}
        # Una PR è esposta da issue_comment sotto la forma Issue con campo pull_request.
        if not issue.get("pull_request"):
            return int(issue["number"])
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--validate-config", action="store_true")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        if args.validate_config:
            print("Configurazione TOML valida.")
            return 0

        event_path = os.environ.get("GITHUB_EVENT_PATH")
        event_name = os.environ.get("GITHUB_EVENT_NAME")
        if not event_path or not event_name:
            raise TrackingError("GITHUB_EVENT_PATH e GITHUB_EVENT_NAME sono richiesti fuori da --validate-config")
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))

        gh = GitHub()
        project_sync_enabled = os.environ.get("PROJECT_SYNC_ENABLED", "true").strip().lower() in {
            "1", "true", "yes", "on"
        }
        project: ProjectClient | None = ProjectClient(gh, config) if project_sync_enabled else None
        if project is None:
            print("::notice::Sincronizzazione Project disattivata: eseguo la sola lettura e genero i report.")
        if event_name == "issues":
            issue_number = int(event["issue"]["number"])
            if project is not None:
                issue = query_issue(gh, config, issue_number)
                if issue:
                    action = str(event.get("action", ""))
                    sync_issue_planning(gh, project, config, issue, action)
            else:
                print("Issue ricevuta; aggiornamento del Project saltato (nessuna credenziale Project).")
            entries, rejected, issue_nodes = collect_records(gh, config)
            validate_entries(entries, config)
            if project is not None:
                sync_actuals(
                    project, config, entries, rejected, issue_nodes, issue_number
                )
            write_reports(config, project, entries, rejected, issue_nodes)
            valid = sum(1 for e in entries if not e.anomalies)
            pending = len(entries) - valid
            print(f"Consuntivo ricalcolato: {valid} registrazioni valide, {pending} da verificare, {len(rejected)} non valide.")
        elif event_name == "pull_request":
            if project is None:
                print("PR ricevuta; aggiornamento dello stato Project saltato (nessuna credenziale Project).")
            else:
                sync_pr_status(gh, project, config, event)
        elif event_name in ("issue_comment", "workflow_dispatch"):
            entries, rejected, issue_nodes = collect_records(gh, config)
            validate_entries(entries, config)
            current_issue = resolve_current_issue(event, event_name)
            if current_issue is None and event_name == "issue_comment":
                # Se il commento è su una PR, determina la destinazione univoca dalla scansione.
                pr_number = int((event.get("issue") or {}).get("number", 0))
                pr = next((p for p in fetch_all_nodes(gh, config, "pr") if int(p["number"]) == pr_number), None)
                refs = (pr or {}).get("closingIssuesReferences", {}).get("nodes", [])
                if pr and len(refs) == 1 and (refs[0].get("repository") or {}).get("nameWithOwner", "").casefold() == config["repository"]["full_name"].casefold():
                    current_issue = int(refs[0]["number"])
            if project is not None:
                sync_actuals(project, config, entries, rejected, issue_nodes, current_issue)
            write_reports(config, project, entries, rejected, issue_nodes)
            valid = sum(1 for e in entries if not e.anomalies)
            pending = len(entries) - valid
            print(f"Consuntivo ricalcolato: {valid} registrazioni valide, {pending} da verificare, {len(rejected)} non valide.")
        else:
            raise TrackingError(f"Evento non gestito: {event_name}")
        return 0
    except (TrackingError, KeyError, ValueError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
