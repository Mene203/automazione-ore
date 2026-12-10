import csv
import importlib.util
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MODULE_PATH = Path(__file__).with_name("time_tracking.py")
spec = importlib.util.spec_from_file_location("time_tracking", MODULE_PATH)
tracking = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tracking
spec.loader.exec_module(tracking)

ZONE = ZoneInfo("Europe/Rome")


def config():
    roles = {
        name: {"rate_eur": rate}
        for name, rate in {
            "Responsabile": 30, "Amministratore": 20, "Analista": 25,
            "Progettista": 25, "Programmatore": 15, "Verificatore": 15,
        }.items()
    }
    members = {
        "Mene203": {
            "name": "Davide Menegaldo",
            "github": "Mene203",
            "budget_hours": 95,
        }
    }
    data = {
        "repository": {"full_name": "Mene203/automazione-ore"},
        "team": {
            "timezone": "Europe/Rome",
            "max_hours_per_day": 8,
            "max_hours_per_entry": 12,
            "comment_end_grace_minutes": 30,
            "members": members,
        },
        "roles": roles,
        "budget": {
            "total_hours": 95,
            "total_eur": 0,
            "period_start": date(2026, 11, 4),
            "period_end": date(2027, 3, 19),
            "hours_by_role": {k: 0 for k in roles},
        },
        "project": {"owner": "Mene203", "owner_type": "user", "number": 6},
        "fields": {
            "planned_role": "Ruolo",
            "estimate": "Estimate",
            "sprint": "Sprint",
            "status": "Status",
            "new_status": "Backlog",
            "review_status": "In review",
            "done_status": "Done",
            "reopened_status": "Ready",
            "pr_unmerged_status": "In progress",
            "actual_hours": "Ore effettive",
            "actual_cost": "Costo effettivo",
            "remaining_hours": "Ore residue",
        },
    }
    data["_zone"] = ZONE
    data["_member_by_login"] = {
        "mene203": {"key": "Mene203", **members["Mene203"]}
    }
    data["_role_by_name"] = {tracking.norm(k): k for k in roles}
    return data


def comment(
    body,
    created="2026-12-06T10:00:00+01:00",
    updated=None,
    login="Mene203",
    typename="User",
):
    return {
        "id": "IC_kw_test",
        "url": "https://github.com/Mene203/automazione-ore/issues/1#issuecomment-1",
        "body": body,
        "createdAt": created,
        "updatedAt": updated or created,
        "author": {"login": login, "__typename": typename},
    }


class FakeProject:
    def __init__(self):
        self.calls = []
        self.iterations = []
        self.existing_issue_items = {}
        self.project = type("ProjectData", (), {"iterations": self.iterations})()

    def issue_items(self, repository_full_name):
        self.calls.append(("issue_items", repository_full_name))
        return self.existing_issue_items

    def item_id(self, issue_node_id, *, add):
        self.calls.append(("item_id", issue_node_id, add))
        return "ITEM1"

    def set_select(self, item, field, value):
        self.calls.append(("set_select", item, field, value))

    def set_number(self, item, field, value):
        self.calls.append(("set_number", item, field, value))

    def set_issue_number(self, issue_id, field, value):
        self.calls.append(("set_issue_number", issue_id, field, value))

    def clear_issue_field(self, issue_id, field):
        self.calls.append(("clear_issue_field", issue_id, field))

    def clear_field(self, item, field):
        self.calls.append(("clear_field", item, field))

    def set_iteration_for_day(self, item, field, day):
        self.calls.append(("set_iteration_for_day", item, field, day))

    def field(self, field_name):
        return {"dataType": "ITERATION"}


class FakeGitHub:
    def __init__(self):
        self.calls = []

    def query(self, query, **variables):
        self.calls.append((query, variables))
        return {}


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()
        self.now = datetime(2026, 12, 6, 10, 0, tzinfo=ZONE)

    def parse(self, body, *, now=None, **comment_kwargs):
        return tracking.parse_comment(
            comment=comment(body, **comment_kwargs),
            source_kind="issue",
            source_number=1,
            issue_number=1,
            config=self.cfg,
            now=now or self.now,
        )

    def test_valid_command_and_minutes(self):
        entry, error = self.parse("/ore 09:00-10:30 Analista")
        self.assertIsNone(error)
        self.assertEqual(entry.minutes, 90)
        self.assertEqual(entry.role, "Analista")

    def test_explicit_work_date(self):
        entry, error = self.parse("/ore 2026-12-05 09:00-10:00 Programmatore")
        self.assertIsNone(error)
        self.assertEqual(entry.start.date().isoformat(), "2026-12-05")

    def test_role_is_mandatory(self):
        entry, error = self.parse("/ore 09:00-10:00")
        self.assertIsNone(entry)
        self.assertIn("sintassi non valida", error.reason)

    def test_unknown_role_rejected(self):
        entry, error = self.parse("/ore 09:00-10:00 Sviluppatore")
        self.assertIsNone(entry)
        self.assertIn("ruolo sconosciuto", error.reason)

    def test_two_commands_in_same_comment_rejected(self):
        entry, error = self.parse(
            "/ore 09:00-10:00 Analista\n/ore 10:00-11:00 Analista"
        )
        self.assertIsNone(entry)
        self.assertIn("un solo comando", error.reason)

    def test_code_fence_is_ignored(self):
        self.assertEqual(
            tracking.command_lines(
                "Esempio:\n```text\n/ore 09:00-10:00 Analista\n```"
            ),
            [],
        )

    def test_tilde_code_fence_is_ignored(self):
        self.assertEqual(
            tracking.command_lines(
                "Esempio:\n~~~text\n/ore 09:00-10:00 Analista\n~~~"
            ),
            [],
        )

    def test_midnight_interval(self):
        entry, error = self.parse(
            "/ore 23:00-00:00 Verificatore",
            created="2026-12-06T00:15:00+01:00",
            now=datetime(2026, 12, 6, 0, 15, tzinfo=ZONE),
        )
        self.assertIsNone(error)
        self.assertEqual(entry.start.date().isoformat(), "2026-12-05")
        self.assertEqual(entry.minutes, 60)

    def test_future_work_time_rejected(self):
        entry, error = self.parse("/ore 10:15-10:30 Analista")
        self.assertIsNone(entry)
        self.assertIn("futuro", error.reason)

    def test_unknown_author_rejected(self):
        entry, error = self.parse("/ore 09:00-10:00 Analista", login="estraneo")
        self.assertIsNone(entry)
        self.assertIn("non presente", error.reason)

    def test_bot_comment_ignored(self):
        entry, error = self.parse("/ore 09:00-10:00 Analista", typename="Bot")
        self.assertIsNone(entry)
        self.assertIsNone(error)

    def test_invalid_calendar_date_rejected(self):
        entry, error = self.parse("/ore 2026-02-30 09:00-10:00 Analista")
        self.assertIsNone(entry)
        self.assertIn("data/orario non valido", error.reason)

    def test_maximum_entry_duration_enforced(self):
        entry, error = self.parse("/ore 08:00-21:00 Analista")
        self.assertIsNone(entry)
        self.assertIn("massimo 12 ore", error.reason)

    def test_grace_is_relative_to_last_comment_edit(self):
        entry, error = self.parse(
            "/ore 09:00-10:25 Analista",
            created="2026-12-06T08:00:00+01:00",
            updated="2026-12-06T10:00:00+01:00",
            now=datetime(2026, 12, 6, 20, 0, tzinfo=ZONE),
        )
        self.assertIsNone(error)
        self.assertEqual(entry.minutes, 85)

    def test_work_ending_after_edit_grace_is_rejected_even_if_job_runs_later(self):
        entry, error = self.parse(
            "/ore 09:00-10:31 Analista",
            created="2026-12-06T08:00:00+01:00",
            updated="2026-12-06T10:00:00+01:00",
            now=datetime(2026, 12, 6, 20, 0, tzinfo=ZONE),
        )
        self.assertIsNone(entry)
        self.assertIn("creazione/modifica", error.reason)

    def test_default_work_day_uses_comment_creation_date(self):
        entry, error = self.parse(
            "/ore 09:00-10:00 Analista",
            created="2026-12-05T11:00:00+01:00",
            updated="2026-12-06T10:00:00+01:00",
            now=datetime(2026, 12, 6, 20, 0, tzinfo=ZONE),
        )
        self.assertIsNone(error)
        self.assertEqual(entry.start.date(), date(2026, 12, 5))

    def test_work_outside_reporting_period_is_rejected(self):
        entry, error = self.parse(
            "/ore 2026-11-03 09:00-10:00 Analista",
            created="2026-11-03T10:00:00+01:00",
            now=datetime(2026, 12, 6, 10, 0, tzinfo=ZONE),
        )
        self.assertIsNone(entry)
        self.assertIn("fuori dal periodo", error.reason)

    def test_24_00_is_valid_as_end_time(self):
        entry, error = self.parse(
            "/ore 22:00-24:00 Analista",
            created="2026-12-06T23:59:00+01:00",
            now=datetime(2026, 12, 6, 23, 59, tzinfo=ZONE),
        )
        self.assertIsNone(error)
        self.assertEqual(entry.minutes, 120)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def entry(self, cid, issue, start, end):
        start_dt = datetime.fromisoformat(start).replace(tzinfo=ZONE)
        end_dt = datetime.fromisoformat(end).replace(tzinfo=ZONE)
        return tracking.Entry(
            comment_id=cid,
            comment_url="",
            author="Mene203",
            author_name="Davide Menegaldo",
            issue_number=issue,
            source_kind="issue",
            source_number=issue,
            role="Analista",
            start=start_dt,
            end=end_dt,
            minutes=int((end_dt - start_dt).total_seconds() // 60),
        )

    def test_overlap_across_issues_marks_both(self):
        first = self.entry("a", 1, "2026-12-05T09:00:00", "2026-12-05T11:00:00")
        second = self.entry("b", 2, "2026-12-05T10:00:00", "2026-12-05T12:00:00")
        pending = tracking.validate_entries([first, second], self.cfg)
        self.assertEqual(pending, {"a", "b"})

    def test_daily_limit_marks_all_contributors(self):
        first = self.entry("a", 1, "2026-12-05T08:00:00", "2026-12-05T12:30:00")
        second = self.entry("b", 2, "2026-12-05T13:00:00", "2026-12-05T17:00:00")
        pending = tracking.validate_entries([first, second], self.cfg)
        self.assertEqual(pending, {"a", "b"})

    def test_non_overlapping_within_daily_limit_passes(self):
        first = self.entry("a", 1, "2026-12-05T09:00:00", "2026-12-05T12:00:00")
        second = self.entry("b", 2, "2026-12-05T13:00:00", "2026-12-05T17:00:00")
        pending = tracking.validate_entries([first, second], self.cfg)
        self.assertEqual(pending, set())

    def test_validation_is_idempotent(self):
        entry = self.entry("a", 1, "2026-12-05T09:00:00", "2026-12-05T12:00:00")
        entry.anomalies.append("errore precedente")
        tracking.validate_entries([entry], self.cfg)
        self.assertEqual(entry.anomalies, [])


class IssueFormAndProjectTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def test_form_sections_extract_role_and_comma_decimal_estimate(self):
        body = (
            "### Ruolo pianificato\nAnalista\n\n"
            "### Stima in ore\n2,5\n\n"
            "### Descrizione\nAttività"
        )
        self.assertEqual(tracking.role_from_body(body, self.cfg), "Analista")
        self.assertEqual(tracking.estimate_from_body(body), 2.5)

    def test_no_response_is_treated_as_empty(self):
        body = "### Ruolo pianificato\n_No response_\n\n### Stima in ore\nNo response"
        self.assertIsNone(tracking.extract_issue_section(body, "Ruolo pianificato"))
        self.assertIsNone(tracking.estimate_from_body(body))

    def test_new_issue_is_added_with_backlog_status(self):
        project = FakeProject()
        issue = {
            "id": "ISSUE1",
            "number": 7,
            "body": "### Ruolo pianificato\\nAnalista\\n\\n### Stima in ore\\n4",
        }
        tracking.sync_issue_planning(None, project, self.cfg, issue, "opened")
        self.assertIn(("set_select", "ITEM1", "Status", "Backlog"), project.calls)

    def test_issue_edit_updates_planned_role_and_estimate(self):
        project = FakeProject()
        issue = {
            "id": "ISSUE1",
            "number": 7,
            "body": "### Ruolo pianificato\nAnalista\n\n### Stima in ore\n2,5",
        }
        tracking.sync_issue_planning(None, project, self.cfg, issue, "edited")
        self.assertIn(("set_select", "ITEM1", "Ruolo", "Analista"), project.calls)
        self.assertIn(("set_number", "ITEM1", "Estimate", 2.5), project.calls)

    def test_issue_edit_clears_explicitly_empty_role_and_estimate(self):
        project = FakeProject()
        issue = {
            "id": "ISSUE1",
            "number": 7,
            "body": (
                "### Ruolo pianificato\n_No response_\n\n"
                "### Stima in ore\n_No response_"
            ),
        }
        tracking.sync_issue_planning(None, project, self.cfg, issue, "edited")
        self.assertIn(("clear_field", "ITEM1", "Ruolo"), project.calls)
        self.assertIn(("clear_field", "ITEM1", "Estimate"), project.calls)

    def test_non_template_issue_preserves_manually_managed_project_values(self):
        project = FakeProject()
        issue = {"id": "ISSUE1", "number": 7, "body": "### Descrizione\nAttività"}
        tracking.sync_issue_planning(None, project, self.cfg, issue, "edited")
        self.assertFalse(any(call[0] == "clear_field" for call in project.calls))
        self.assertFalse(any(call[0] in {"set_select", "set_number"} for call in project.calls))

    def test_manual_issue_close_sets_done_status(self):
        project = FakeProject()
        issue = {"id": "ISSUE1", "number": 7, "body": ""}
        tracking.sync_issue_planning(None, project, self.cfg, issue, "closed")
        self.assertIn(("set_select", "ITEM1", "Status", "Done"), project.calls)

    def test_project_client_validates_configured_fields_and_options(self):
        class ProjectGitHub:
            def query(self, query, **variables):
                options = [
                    {"name": name, "id": f"OPT_{name.replace(' ', '_')}"}
                    for name in [
                        "Responsabile", "Amministratore", "Analista", "Progettista",
                        "Programmatore", "Verificatore", "Backlog", "Ready",
                        "In progress", "In review", "Done",
                    ]
                ]
                return {
                    "user": {
                        "projectV2": {
                            "id": "PROJECT6",
                            "title": "AIRA - Automazione ore (test)",
                            "fields": {
                                "nodes": [
                                    {
                                        "__typename": "ProjectV2SingleSelectField",
                                        "id": "ROLE",
                                        "name": "Ruolo",
                                        "dataType": "SINGLE_SELECT",
                                        "isIssueField": False,
                                        "issueField": None,
                                        "options": options[:6],
                                    },
                                    {
                                        "__typename": "ProjectV2Field",
                                        "id": "EST",
                                        "name": "Estimate",
                                        "dataType": "NUMBER",
                                        "isIssueField": False,
                                        "issueField": None,
                                    },
                                    {
                                        "__typename": "ProjectV2IterationField",
                                        "id": "SPRINT",
                                        "name": "Sprint",
                                        "dataType": "ITERATION",
                                        "isIssueField": False,
                                        "configuration": {"iterations": [], "completedIterations": []},
                                    },
                                    {
                                        "__typename": "ProjectV2SingleSelectField",
                                        "id": "STATUS",
                                        "name": "Status",
                                        "dataType": "SINGLE_SELECT",
                                        "isIssueField": False,
                                        "issueField": None,
                                        "options": options[6:],
                                    },
                                    *[
                                        {
                                            "__typename": "ProjectV2Field",
                                            "id": f"NUM_{name}",
                                            "name": name,
                                            "dataType": "NUMBER",
                                            "isIssueField": True,
                                            "issueField": {
                                                "__typename": "IssueFieldNumber",
                                                "id": f"ISSUE_NUM_{name}",
                                                "name": name,
                                                "dataType": "NUMBER",
                                            },
                                        }
                                        for name in ["Ore effettive", "Costo effettivo", "Ore residue"]
                                    ],
                                ]
                            },
                        }
                    }
                }

        client = tracking.ProjectClient(ProjectGitHub(), self.cfg)
        self.assertEqual(client.project.node_id, "PROJECT6")
        self.assertEqual(client.field("Ruolo")["dataType"], "SINGLE_SELECT")
        self.assertEqual(client.field("Sprint")["dataType"], "ITERATION")
        self.assertTrue(client.field("Ore effettive")["isIssueField"])
        self.assertEqual(
            client.field("Ore effettive")["issueField"]["__typename"],
            "IssueFieldNumber",
        )

    def test_project_issue_items_filters_by_repository(self):
        class ItemsGitHub:
            def __init__(self):
                self.calls = 0

            def query(self, query, **variables):
                self.calls += 1
                return {
                    "node": {
                        "items": {
                            "nodes": [
                                {
                                    "id": "ITEM1",
                                    "content": {
                                        "id": "ISSUE1",
                                        "number": 7,
                                        "title": "In repo",
                                        "body": "",
                                        "repository": {"nameWithOwner": "Mene203/automazione-ore"},
                                    },
                                },
                                {
                                    "id": "ITEM2",
                                    "content": {
                                        "id": "ISSUE2",
                                        "number": 8,
                                        "title": "Other repo",
                                        "body": "",
                                        "repository": {"nameWithOwner": "other/repo"},
                                    },
                                },
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }

        gh = ItemsGitHub()
        client = tracking.ProjectClient.__new__(tracking.ProjectClient)
        client.gh = gh
        client.project = tracking.Project("PROJECT1", "AIRA", {}, [])
        items = client.issue_items("Mene203/automazione-ore")
        self.assertEqual(list(items), [7])
        self.assertEqual(items[7]["item_id"], "ITEM1")

    def test_reopened_issue_returns_to_ready(self):
        project = FakeProject()
        issue = {"id": "ISSUE1", "number": 7, "body": ""}
        tracking.sync_issue_planning(None, project, self.cfg, issue, "reopened")
        self.assertIn(("set_select", "ITEM1", "Status", "Ready"), project.calls)

    def test_clear_field_uses_supported_graphql_mutation(self):
        gh = FakeGitHub()
        client = tracking.ProjectClient.__new__(tracking.ProjectClient)
        client.gh = gh
        client.project = tracking.Project(
            node_id="PROJECT1",
            title="AIRA test",
            fields={"estimate": {"id": "FIELD1", "name": "Estimate", "dataType": "NUMBER"}},
            iterations=[],
        )
        client.clear_field("ITEM1", "Estimate")
        query, variables = gh.calls[0]
        self.assertIn("clearProjectV2ItemFieldValue", query)
        self.assertEqual(
            variables,
            {"project": "PROJECT1", "item": "ITEM1", "field": "FIELD1"},
        )


class PullRequestStatusTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def make_github(self, refs):
        class PRGitHub:
            def query(self, query, **variables):
                return {
                    "repository": {
                        "pullRequest": {
                            "closingIssuesReferences": {"nodes": refs}
                        }
                    }
                }
        return PRGitHub()

    def test_another_open_non_draft_pr_keeps_issue_in_review(self):
        project = FakeProject()
        gh = self.make_github([{
            "id": "ISSUE1", "number": 1, "state": "OPEN",
            "repository": {"nameWithOwner": "Mene203/automazione-ore"},
        }])
        original = tracking.fetch_open_pull_requests
        tracking.fetch_open_pull_requests = lambda *args, **kwargs: [{
            "number": 9,
            "isDraft": False,
            "closingIssuesReferences": {
                "nodes": [{
                    "number": 1,
                    "repository": {"nameWithOwner": "Mene203/automazione-ore"},
                }]
            },
        }]
        try:
            event = {
                "action": "closed",
                "pull_request": {"number": 8, "merged": False, "draft": False},
            }
            tracking.sync_pr_status(gh, project, self.cfg, event)
        finally:
            tracking.fetch_open_pull_requests = original
        self.assertFalse(any(call[0] == "set_select" for call in project.calls))

    def test_merged_pr_marks_closed_issue_done(self):
        project = FakeProject()
        gh = self.make_github([{
            "id": "ISSUE1", "number": 1, "state": "CLOSED",
            "repository": {"nameWithOwner": "Mene203/automazione-ore"},
        }])
        event = {
            "action": "closed",
            "pull_request": {"number": 8, "merged": True, "draft": False},
        }
        tracking.sync_pr_status(gh, project, self.cfg, event)
        self.assertIn(("set_select", "ITEM1", "Status", "Done"), project.calls)

    def test_closed_unmerged_pr_returns_issue_to_in_progress(self):
        project = FakeProject()
        gh = self.make_github([{
            "id": "ISSUE1", "number": 1, "state": "OPEN",
            "repository": {"nameWithOwner": "Mene203/automazione-ore"},
        }])
        original = tracking.fetch_open_pull_requests
        tracking.fetch_open_pull_requests = lambda *args, **kwargs: []
        try:
            event = {
                "action": "closed",
                "pull_request": {"number": 8, "merged": False, "draft": False},
            }
            tracking.sync_pr_status(gh, project, self.cfg, event)
        finally:
            tracking.fetch_open_pull_requests = original
        self.assertIn(("set_select", "ITEM1", "Status", "In progress"), project.calls)


class ActualsAndReportTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def test_explicitly_removing_estimate_clears_remaining_hours_and_zeroes_actuals(self):
        project = FakeProject()
        issue_nodes = {
            1: {
                "id": "ISSUE1",
                "number": 1,
                "title": "Test",
                "body": "### Stima in ore\n_No response_",
            }
        }
        tracking.sync_actuals(project, self.cfg, [], [], issue_nodes, 1)
        self.assertIn(("set_issue_number", "ISSUE1", "Ore effettive", 0.0), project.calls)
        self.assertIn(("set_issue_number", "ISSUE1", "Costo effettivo", 0.0), project.calls)
        self.assertIn(("clear_issue_field", "ISSUE1", "Ore residue"), project.calls)

    def test_issue_without_estimate_section_preserves_remaining_hours(self):
        project = FakeProject()
        issue_nodes = {
            1: {"id": "ISSUE1", "number": 1, "title": "Test", "body": "### Descrizione\nTest"}
        }
        tracking.sync_actuals(project, self.cfg, [], [], issue_nodes, 1)
        self.assertFalse(
            any(call[0] == "clear_issue_field" and call[2] == "Ore residue" for call in project.calls)
        )

    def test_remaining_hours_recalculated_from_estimate(self):
        project = FakeProject()
        issue_nodes = {
            1: {
                "id": "ISSUE1",
                "number": 1,
                "title": "Test",
                "body": "### Stima in ore\n4",
            }
        }
        entry = tracking.Entry(
            comment_id="c1",
            comment_url="",
            author="Mene203",
            author_name="Davide Menegaldo",
            issue_number=1,
            source_kind="issue",
            source_number=1,
            role="Analista",
            start=datetime(2026, 12, 5, 9, 0, tzinfo=ZONE),
            end=datetime(2026, 12, 5, 10, 30, tzinfo=ZONE),
            minutes=90,
        )
        tracking.sync_actuals(project, self.cfg, [entry], [], issue_nodes, 1)
        self.assertIn(("set_issue_number", "ISSUE1", "Ore effettive", 1.5), project.calls)
        self.assertIn(("set_issue_number", "ISSUE1", "Costo effettivo", 37.5), project.calls)
        self.assertIn(("set_issue_number", "ISSUE1", "Ore residue", 2.5), project.calls)

    def test_reports_are_written_without_project_token(self):
        self.cfg["budget"]["hours_by_role"] = {
            "Responsabile": 54,
            "Amministratore": 42,
            "Analista": 78,
            "Progettista": 96,
            "Programmatore": 162,
            "Verificatore": 138,
        }
        self.cfg["budget"]["total_hours"] = 570
        self.cfg["budget"]["total_eur"] = 11310
        with tempfile.TemporaryDirectory() as temp_dir:
            old_cwd = os.getcwd()
            os.chdir(temp_dir)
            try:
                entry = tracking.Entry(
                    comment_id="c1",
                    comment_url="https://github.com/example/comment",
                    author="Mene203",
                    author_name="Davide Menegaldo",
                    issue_number=1,
                    source_kind="issue",
                    source_number=1,
                    role="Analista",
                    start=datetime(2026, 12, 5, 9, 0, tzinfo=ZONE),
                    end=datetime(2026, 12, 5, 10, 30, tzinfo=ZONE),
                    minutes=90,
                )
                tracking.write_reports(self.cfg, None, [entry], [], {
                    1: {"title": "Test"}
                })
                report_dir = Path("reports/time-tracking")
                self.assertTrue((report_dir / "consuntivo-dettaglio.csv").exists())
                with (report_dir / "consuntivo-per-issue.csv").open(
                    encoding="utf-8-sig", newline=""
                ) as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(rows[0]["ore_effettive"], "1.50")
                self.assertEqual(rows[0]["costo_effettivo_eur"], "37.50")
                with (report_dir / "budget-per-ruolo.csv").open(
                    encoding="utf-8-sig", newline=""
                ) as file:
                    role_rows = list(csv.DictReader(file))
                analyst = next(row for row in role_rows if row["ruolo"] == "Analista")
                self.assertEqual(analyst["ore_preventivate"], "78.00")
                self.assertEqual(analyst["ore_effettive"], "1.50")
                with (report_dir / "budget-per-persona-ruolo.csv").open(
                    encoding="utf-8-sig", newline=""
                ) as file:
                    member_role_rows = list(csv.DictReader(file))
                mene_analyst = next(
                    row for row in member_role_rows
                    if row["username"] == "Mene203" and row["ruolo"] == "Analista"
                )
                self.assertEqual(mene_analyst["ore_budget"], "")
                self.assertEqual(mene_analyst["ore_effettive"], "1.50")
            finally:
                os.chdir(old_cwd)

    def test_report_sprint_is_empty_without_project_access(self):
        self.assertEqual(
            tracking.sprint_for_day(None, "Sprint", date(2026, 12, 5)),
            "",
        )


class MainModeTests(unittest.TestCase):
    def test_issue_event_generates_reports_without_project_token(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            event_path = Path(temp_dir) / "event.json"
            event_path.write_text(
                '{"action":"edited","issue":{"number":7}}',
                encoding="utf-8",
            )
            config_data = tracking.load_config(tracking.DEFAULT_CONFIG)
            with (
                patch.dict(os.environ, {
                    "GITHUB_EVENT_PATH": str(event_path),
                    "GITHUB_EVENT_NAME": "issues",
                    "PROJECT_SYNC_ENABLED": "false",
                    "GH_TOKEN": "dummy-read-token",
                }, clear=False),
                patch.object(tracking, "GitHub", return_value=FakeGitHub()),
                patch.object(tracking, "ProjectClient", side_effect=AssertionError("non deve essere creato")),
                patch.object(tracking, "load_config", return_value=config_data),
                patch.object(sys, "argv", [sys.argv[0]]),
                patch.object(tracking, "collect_records", return_value=([], [], {})) as collect,
                patch.object(tracking, "write_reports") as reports,
            ):
                self.assertEqual(tracking.main(), 0)
                collect.assert_called_once()
                reports.assert_called_once_with(config_data, None, [], [], {})


class ConfigurationTests(unittest.TestCase):
    def test_repository_configuration_points_to_project_six(self):
        loaded = tracking.load_config(tracking.DEFAULT_CONFIG)
        self.assertEqual(loaded["repository"]["full_name"], "Mene203/automazione-ore")
        self.assertEqual(loaded["project"]["owner"], "Mene203")
        self.assertEqual(loaded["project"]["owner_type"], "user")
        self.assertEqual(loaded["project"]["number"], 6)
        self.assertEqual(len(loaded["team"]["members"]), 6)
        self.assertAlmostEqual(loaded["budget"]["total_eur"], 11310.0)

    def test_missing_project_number_fails_validation(self):
        original = tracking.DEFAULT_CONFIG.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pianificazione.toml"
            path.write_text(original.replace("number = 6", "number = 0"), encoding="utf-8")
            with self.assertRaises(tracking.TrackingError):
                tracking.load_config(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
