from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest

from duomit.access_control import OrganizationAccessStore
from duomit.access_server import create_access_server


class AccessHttpTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        database = Path(self.temp.name) / "access.sqlite3"
        store = OrganizationAccessStore(database)
        store.bootstrap_owner(
            deployment_id="deployment-one",
            organization_id="organization-one",
            organization_name="Example Organization",
            login_name="owner@example.com",
            display_name="Organization Owner",
            password="Owner-password-2026",
        )
        store.close()
        self.server = create_access_server(database, port=0)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"

    def _stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        request_headers = {"Origin": self.origin}
        request_headers.update(headers or {})
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as connection:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()

    def login(self, login_name="owner@example.com", password="Owner-password-2026"):
        status, headers, body = self.request(
            "POST", "/api/login",
            json.dumps({"organization_id": "organization-one",
                        "login_name": login_name, "password": password}),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        cookie_headers = [value for name, value in headers if name.lower() == "set-cookie"]
        self.assertEqual(len(cookie_headers), 2)
        session_cookie = next(value.split(";", 1)[0] for value in cookie_headers
                              if value.startswith("duomit_access="))
        csrf_cookie = next(value.split(";", 1)[0] for value in cookie_headers
                           if value.startswith("duomit_csrf="))
        return data, f"{session_cookie}; {csrf_cookie}"

    def test_page_login_refresh_and_admin_mutation_use_protected_cookies(self):
        status, headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("进入组织，而不是进入一个容器".encode("utf-8"), page)
        self.assertIn('id="workflows-page"'.encode("utf-8"), page)
        self.assertIn('id="projects-page"'.encode("utf-8"), page)
        self.assertIn('"projects/rebuild"'.encode("utf-8"), page)
        self.assertIn('"tasks/decline"'.encode("utf-8"), page)
        self.assertIn("frame-ancestors 'none'", dict(headers)["Content-Security-Policy"])

        login, cookie = self.login()
        self.assertEqual(login["destination"], "admin")
        csrf = login["csrf_token"]
        status, _, body = self.request("GET", "/api/session", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["session"]["is_administrator"])

        status, _, body = self.request(
            "POST", "/api/admin/members",
            json.dumps({"login_name": "member@example.com", "display_name": "Member",
                        "password": "Member-password-2026", "account_type": "member"}),
            {"Content-Type": "application/json", "Cookie": cookie,
             "X-Duomit-CSRF": csrf},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["member"]["roles"], ["member"])

    def test_member_cookie_cannot_enter_admin_api(self):
        owner, owner_cookie = self.login()
        self.request(
            "POST", "/api/admin/members",
            json.dumps({"login_name": "member@example.com", "display_name": "Member",
                        "password": "Member-password-2026", "account_type": "member"}),
            {"Content-Type": "application/json", "Cookie": owner_cookie,
             "X-Duomit-CSRF": owner["csrf_token"]},
        )
        member, member_cookie = self.login("member@example.com", "Member-password-2026")
        self.assertEqual(member["destination"], "workbench")
        status, _, body = self.request(
            "GET", "/api/admin/members", headers={"Cookie": member_cookie}
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["code"], "FORBIDDEN")

    def test_wrong_origin_and_missing_csrf_are_rejected(self):
        owner, cookie = self.login()
        payload = json.dumps({"login_name": "member@example.com", "display_name": "Member",
                              "password": "Member-password-2026", "account_type": "member"})
        status, _, _ = self.request(
            "POST", "/api/admin/members", payload,
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/api/admin/members", payload,
            {"Content-Type": "application/json", "Cookie": cookie,
             "X-Duomit-CSRF": owner["csrf_token"], "Origin": "https://attacker.invalid"},
        )
        self.assertEqual(status, 403)

    def test_invitation_activation_uses_one_time_token(self):
        owner, cookie = self.login()
        status, _, body = self.request(
            "POST", "/api/admin/invitations",
            json.dumps({"login_name": "invited@example.com",
                        "display_name": "Invited Member", "account_type": "member"}),
            {"Content-Type": "application/json", "Cookie": cookie,
             "X-Duomit-CSRF": owner["csrf_token"]},
        )
        self.assertEqual(status, 200)
        token = json.loads(body)["invitation"]["activation_token"]
        activation = json.dumps({
            "activation_token": token,
            "password": "Invited-password-2026",
        })
        status, _, body = self.request(
            "POST", "/api/activate", activation, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["activated"])
        status, _, body = self.request(
            "POST", "/api/activate", activation, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "INVITATION_INVALID")

    def test_invitation_can_be_revoked_and_reissued_over_http(self):
        owner, cookie = self.login()
        headers = {"Content-Type": "application/json", "Cookie": cookie,
                   "X-Duomit-CSRF": owner["csrf_token"]}
        status, _, body = self.request(
            "POST", "/api/admin/invitations",
            json.dumps({"login_name": "invited@example.com",
                        "display_name": "Invited Member", "account_type": "member"}),
            headers,
        )
        self.assertEqual(status, 200)
        invitation = json.loads(body)["invitation"]
        status, _, _ = self.request(
            "POST", "/api/admin/invitations/revoke",
            json.dumps({"invitation_id": invitation["invitation_id"]}), headers,
        )
        self.assertEqual(status, 200)
        status, _, body = self.request(
            "POST", "/api/admin/invitations/reissue",
            json.dumps({"invitation_id": invitation["invitation_id"]}), headers,
        )
        self.assertEqual(status, 200)
        replacement = json.loads(body)["invitation"]
        self.assertNotEqual(replacement["activation_token"], invitation["activation_token"])

    def test_password_change_clears_cookies_and_requires_new_login(self):
        owner, cookie = self.login()
        status, headers, body = self.request(
            "POST", "/api/account/password",
            json.dumps({"current_password": "Owner-password-2026",
                        "new_password": "New-owner-password-2026"}),
            {"Content-Type": "application/json", "Cookie": cookie,
             "X-Duomit-CSRF": owner["csrf_token"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["reauthentication_required"])
        cleared = [value for name, value in headers if name.lower() == "set-cookie"]
        self.assertEqual(len(cleared), 2)
        self.assertTrue(all("Max-Age=0" in value for value in cleared))
        status, _, body = self.request("GET", "/api/account", headers={"Cookie": cookie})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["code"], "UNAUTHENTICATED")
        login, _ = self.login(password="New-owner-password-2026")
        self.assertEqual(login["destination"], "admin")

    def test_account_can_list_and_revoke_another_browser_session(self):
        first, first_cookie = self.login()
        second, second_cookie = self.login()
        status, _, body = self.request(
            "GET", "/api/account/sessions",
            headers={"Cookie": first_cookie, "User-Agent": "Mozilla/5.0 (Macintosh)"},
        )
        self.assertEqual(status, 200)
        sessions = json.loads(body)["sessions"]
        self.assertEqual(len(sessions), 2)
        target = next(item for item in sessions if not item["is_current"])
        status, headers, body = self.request(
            "POST", "/api/account/sessions/revoke",
            json.dumps({"session_id": target["session_id"]}),
            {"Content-Type": "application/json", "Cookie": first_cookie,
             "X-Duomit-CSRF": first["csrf_token"]},
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["current_session_revoked"])
        self.assertFalse(any("Max-Age=0" in value for name, value in headers
                             if name.lower() == "set-cookie"))
        status, _, _ = self.request(
            "GET", "/api/account", headers={"Cookie": second_cookie}
        )
        self.assertEqual(status, 401)
        current = next(item for item in sessions if item["is_current"])
        status, headers, body = self.request(
            "POST", "/api/account/sessions/revoke",
            json.dumps({"session_id": current["session_id"]}),
            {"Content-Type": "application/json", "Cookie": first_cookie,
             "X-Duomit-CSRF": first["csrf_token"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["current_session_revoked"])
        cleared = [value for name, value in headers if name.lower() == "set-cookie"]
        self.assertEqual(len(cleared), 2)
        self.assertTrue(all("Max-Age=0" in value for value in cleared))

    def test_session_renewal_rotates_protected_cookies_and_rejects_old_cookie(self):
        login, old_cookie = self.login()
        status, headers, body = self.request(
            "POST", "/api/session/renew", json.dumps({}),
            {"Content-Type": "application/json", "Cookie": old_cookie,
             "X-Duomit-CSRF": login["csrf_token"]},
        )
        self.assertEqual(status, 200)
        renewed = json.loads(body)
        self.assertTrue(renewed["renewed"])
        self.assertNotEqual(renewed["csrf_token"], login["csrf_token"])
        cookie_headers = [value for name, value in headers if name.lower() == "set-cookie"]
        self.assertEqual(len(cookie_headers), 2)
        session_cookie = next(value.split(";", 1)[0] for value in cookie_headers
                              if value.startswith("duomit_access="))
        csrf_cookie = next(value.split(";", 1)[0] for value in cookie_headers
                           if value.startswith("duomit_csrf="))
        new_cookie = f"{session_cookie}; {csrf_cookie}"
        status, _, _ = self.request("GET", "/api/account", headers={"Cookie": old_cookie})
        self.assertEqual(status, 401)
        status, _, body = self.request(
            "GET", "/api/account", headers={"Cookie": new_cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["account"]["login_name"], "owner@example.com")

    def test_workflow_task_reaches_member_workbench_and_is_accepted_by_command(self):
        owner, owner_cookie = self.login()
        owner_headers = {"Content-Type": "application/json", "Cookie": owner_cookie,
                         "X-Duomit-CSRF": owner["csrf_token"]}
        status, _, body = self.request(
            "POST", "/api/admin/members",
            json.dumps({"login_name": "member@example.com", "display_name": "Member",
                        "password": "Member-password-2026", "account_type": "member"}),
            owner_headers,
        )
        self.assertEqual(status, 200)
        membership_id = json.loads(body)["member"]["membership_id"]
        status, _, body = self.request(
            "POST", "/api/workflows/start",
            json.dumps({
                "title": "客户交付准备",
                "objective": "形成可验收的交付包",
                "first_task_title": "整理交付清单",
                "expected_result": "一份覆盖全部验收项的清单",
                "assignee_membership_id": membership_id,
            }),
            owner_headers,
        )
        self.assertEqual(status, 200)
        offered = json.loads(body)["workflow_task"]
        self.assertEqual(offered["state"], "offered")
        self.assertTrue(offered["workflow_id"])

        member, member_cookie = self.login("member@example.com", "Member-password-2026")
        status, _, body = self.request(
            "GET", "/api/workbench", headers={"Cookie": member_cookie}
        )
        self.assertEqual(status, 200)
        workbench = json.loads(body)
        self.assertEqual(workbench["summary"]["pending_decisions"], 1)
        self.assertEqual(workbench["tasks"][0]["workflow_id"], offered["workflow_id"])
        status, _, body = self.request(
            "POST", "/api/tasks/accept",
            json.dumps({"task_id": offered["task_id"],
                        "expected_revision": offered["revision"]}),
            {"Content-Type": "application/json", "Cookie": member_cookie,
             "X-Duomit-CSRF": member["csrf_token"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["workflow_task"]["state"], "accepted")
        status, _, body = self.request(
            "GET", "/api/workbench", headers={"Cookie": member_cookie}
        )
        self.assertEqual(status, 200)
        summary = json.loads(body)["summary"]
        self.assertEqual(summary["active_tasks"], 1)
        self.assertEqual(summary["pending_decisions"], 0)

        status, _, body = self.request(
            "POST", "/api/workflows/start",
            json.dumps({
                "title": "Unauthorized", "objective": "Must fail",
                "first_task_title": "Task", "expected_result": "Nothing",
                "assignee_membership_id": membership_id,
            }),
            {"Content-Type": "application/json", "Cookie": member_cookie,
             "X-Duomit-CSRF": member["csrf_token"]},
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["code"], "FORBIDDEN")

    def post(self, path, payload, login):
        data, cookie = login
        headers = {"Content-Type": "application/json", "Cookie": cookie,
                   "X-Duomit-CSRF": data["csrf_token"]}
        status, _, body = self.request("POST", path, json.dumps(payload), headers)
        return status, json.loads(body)

    def test_full_task_command_journey_between_admin_entry_and_workbench(self):
        owner = self.login()
        members = {}
        for name in ("member", "second"):
            status, body = self.post("/api/admin/members", {
                "login_name": f"{name}@example.com", "display_name": name.title(),
                "password": f"{name.title()}-password-2026", "account_type": "member",
            }, owner)
            self.assertEqual(status, 200)
            members[name] = body["member"]["membership_id"]
        status, body = self.post("/api/workflows/start", {
            "title": "季度复盘", "objective": "形成复盘结论",
            "first_task_title": "汇总指标", "expected_result": "指标表",
            "assignee_membership_id": members["member"],
        }, owner)
        self.assertEqual(status, 200)
        task = body["workflow_task"]
        member = self.login("member@example.com", "Member-password-2026")
        second = self.login("second@example.com", "Second-password-2026")

        status, _, _ = self.request("GET", "/api/workflows", headers={"Cookie": member[1]})
        self.assertEqual(status, 403)
        status, _ = self.post("/api/tasks/decline", {
            "task_id": task["task_id"], "expected_revision": 1, "reason": "冲突",
        }, second)
        self.assertEqual(status, 403)
        status, body = self.post("/api/tasks/decline", {
            "task_id": task["task_id"], "expected_revision": 1, "reason": "本周排满",
        }, member)
        self.assertEqual((status, body["workflow_task"]["state"]), (200, "declined"))

        status, _, raw = self.request("GET", "/api/workflows", headers={"Cookie": owner[1]})
        overview = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(overview["summary"]["needs_reassignment"], 1)
        self.assertEqual(overview["workflows"][0]["tasks"][0]["decline_reason"], "本周排满")
        status, body = self.post("/api/workflows/tasks/reassign", {
            "task_id": task["task_id"], "expected_revision": 2,
            "assignee_membership_id": members["second"],
        }, owner)
        self.assertEqual((status, body["workflow_task"]["revision"]), (200, 3))

        status, body = self.post("/api/tasks/accept", {
            "task_id": task["task_id"], "expected_revision": 3,
        }, second)
        self.assertEqual(status, 200)
        status, body = self.post("/api/tasks/accept", {
            "task_id": task["task_id"], "expected_revision": 3,
        }, second)
        self.assertEqual((status, body["code"]), (409, "CONFLICT"))
        status, _, _ = self.request(
            "POST", "/api/tasks/submit",
            json.dumps({"task_id": task["task_id"], "expected_revision": 4,
                        "result_summary": "No CSRF"}),
            {"Content-Type": "application/json", "Cookie": second[1]},
        )
        self.assertEqual(status, 403)
        status, body = self.post("/api/tasks/submit", {
            "task_id": task["task_id"], "expected_revision": 4,
            "result_summary": "指标表已上传",
        }, second)
        self.assertEqual((status, body["workflow_task"]["state"]), (200, "submitted"))
        status, body = self.post("/api/workflows/tasks/verify", {
            "task_id": task["task_id"], "expected_revision": 5, "decision": "approve",
        }, second)
        self.assertEqual(status, 403)
        status, body = self.post("/api/workflows/tasks/verify", {
            "task_id": task["task_id"], "expected_revision": 5, "decision": "rework",
            "note": "补充环比",
        }, owner)
        self.assertEqual((status, body["workflow_task"]["state"]), (200, "accepted"))
        status, _, raw = self.request("GET", "/api/workbench", headers={"Cookie": second[1]})
        self.assertEqual(json.loads(raw)["tasks"][0]["review_note"], "补充环比")
        self.post("/api/tasks/submit", {
            "task_id": task["task_id"], "expected_revision": 6, "result_summary": "已补充",
        }, second)
        status, body = self.post("/api/workflows/tasks/verify", {
            "task_id": task["task_id"], "expected_revision": 7, "decision": "approve",
            "note": "",
        }, owner)
        self.assertEqual((status, body["workflow_task"]["state"]), (200, "completed"))
        status, _, raw = self.request("GET", "/api/workflows", headers={"Cookie": owner[1]})
        self.assertEqual(json.loads(raw)["workflows"][0]["state"], "completed")

    def test_assignment_to_unknown_member_is_unprocessable(self):
        owner = self.login()
        status, body = self.post("/api/workflows/start", {
            "title": "X", "objective": "Y", "first_task_title": "Z",
            "expected_result": "W", "assignee_membership_id": "missing-member",
        }, owner)
        self.assertEqual((status, body["code"]), (422, "INVALID_ASSIGNMENT"))

    def test_member_draft_is_reviewed_and_instantiated_by_unit_lead(self):
        owner = self.login()
        status, body = self.post("/api/admin/members", {
            "login_name": "member@example.com", "display_name": "Member",
            "password": "Member-password-2026", "account_type": "member",
        }, owner)
        self.assertEqual(status, 200)
        member_id = body["member"]["membership_id"]
        owner_id = owner[0]["session"]["membership_id"]
        status, body = self.post("/api/governance/units", {
            "name": "客户交付", "lead_membership_id": owner_id,
            "member_membership_ids": [member_id],
        }, owner)
        self.assertEqual(status, 200)
        unit_id = body["unit"]["unit_id"]

        member = self.login("member@example.com", "Member-password-2026")
        status, _, raw = self.request(
            "GET", "/api/governance", headers={"Cookie": member[1]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["units"][0]["name"], "客户交付")
        status, body = self.post("/api/governance/drafts", {
            "unit_id": unit_id, "title": "上线准备",
            "objective": "形成可验收的上线准备包",
            "first_task_title": "整理上线清单", "expected_result": "完整清单",
            "first_assignee_membership_id": member_id, "mode": "manual",
        }, member)
        self.assertEqual(status, 200)
        draft = body["draft"]
        status, body = self.post("/api/governance/drafts/submit", {
            "draft_id": draft["draft_id"], "expected_revision": draft["revision"],
        }, member)
        self.assertEqual((status, body["draft"]["state"]), (200, "submitted"))

        status, _, raw = self.request(
            "GET", "/api/governance", headers={"Cookie": owner[1]}
        )
        review = json.loads(raw)["reviews"][0]
        status, body = self.post("/api/governance/drafts/review", {
            "draft_id": review["draft_id"], "expected_revision": review["revision"],
            "decision": "approve", "note": "目标与验收条件清晰",
        }, owner)
        self.assertEqual((status, body["draft"]["state"]), (200, "instantiated"))
        self.assertTrue(body["draft"]["workflow_id"])
        status, _, raw = self.request(
            "GET", "/api/workbench", headers={"Cookie": member[1]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["pending_decisions"], 1)

    def test_identity_administrator_has_no_implicit_workflow_authority(self):
        owner = self.login()
        status, body = self.post("/api/admin/members", {
            "login_name": "identity@example.com", "display_name": "Identity Admin",
            "password": "Identity-password-2026", "account_type": "administrator",
        }, owner)
        self.assertEqual(status, 200)
        admin_id = body["member"]["membership_id"]
        identity_admin = self.login("identity@example.com", "Identity-password-2026")
        self.assertTrue(identity_admin[0]["session"]["can_manage_identity"])
        self.assertFalse(identity_admin[0]["session"]["can_manage_workflows"])
        status, body = self.post("/api/workflows/start", {
            "title": "Unauthorized", "objective": "Must fail",
            "first_task_title": "Task", "expected_result": "Nothing",
            "assignee_membership_id": admin_id,
        }, identity_admin)
        self.assertEqual((status, body["code"]), (403, "FORBIDDEN"))
        status, body = self.post("/api/governance/units", {
            "name": "Unauthorized", "lead_membership_id": admin_id,
            "member_membership_ids": [],
        }, identity_admin)
        self.assertEqual((status, body["code"]), (403, "FORBIDDEN"))

    def test_layered_project_platform_parent_child_rollup_and_rebuild_over_http(self):
        owner = self.login()
        members = {}
        for name in ("lead", "alice", "bob"):
            status, body = self.post("/api/admin/members", {
                "login_name": f"{name}@example.com", "display_name": name.title(),
                "password": f"{name.title()}-password-2026", "account_type": "member",
            }, owner)
            self.assertEqual(status, 200)
            members[name] = body["member"]["membership_id"]
        status, body = self.post("/api/governance/units", {
            "name": "客户交付部", "lead_membership_id": members["lead"],
            "member_membership_ids": [members["alice"]],
        }, owner)
        self.assertEqual(status, 200)
        unit_id = body["unit"]["unit_id"]

        # Owner starts a top-level parent workflow scoped to unit_id.
        status, body = self.post("/api/workflows/start", {
            "title": "年度交付主项目", "objective": "完成年度大客户交付",
            "first_task_title": "方案定稿", "expected_result": "主方案文档",
            "assignee_membership_id": members["bob"], "unit_id": unit_id,
        }, owner)
        self.assertEqual(status, 200)
        parent = body["workflow_task"]

        # Alice proposes a child workflow draft under parent; Unit Lead approves it.
        alice = self.login("alice@example.com", "Alice-password-2026")
        lead = self.login("lead@example.com", "Lead-password-2026")
        bob = self.login("bob@example.com", "Bob-password-2026")
        self.assertEqual(lead[0]["session"]["view_level"], "lead")
        self.assertEqual(alice[0]["session"]["view_level"], "member")

        status, body = self.post("/api/governance/drafts", {
            "unit_id": unit_id, "title": "现场实施子流程", "objective": "完成现场部署",
            "first_task_title": "现场部署", "expected_result": "部署验收单",
            "first_assignee_membership_id": members["alice"], "mode": "manual",
            "parent_workflow_id": parent["workflow_id"],
        }, alice)
        self.assertEqual(status, 200)
        draft = body["draft"]
        status, body = self.post("/api/governance/drafts/submit", {
            "draft_id": draft["draft_id"], "expected_revision": draft["revision"],
        }, alice)
        self.assertEqual(status, 200)
        status, body = self.post("/api/governance/drafts/review", {
            "draft_id": draft["draft_id"], "expected_revision": body["draft"]["revision"],
            "decision": "approve", "note": "同意拆分子流程",
        }, lead)
        self.assertEqual((status, body["draft"]["state"]), (200, "instantiated"))
        child_wf_id = body["draft"]["workflow_id"]

        # Alice accepts and submits child task (not yet verified -> 0% verified progress!).
        status, _, raw = self.request("GET", "/api/workbench", headers={"Cookie": alice[1]})
        alice_task = json.loads(raw)["tasks"][0]
        self.post("/api/tasks/accept", {
            "task_id": alice_task["task_id"], "expected_revision": 1,
        }, alice)
        self.post("/api/tasks/submit", {
            "task_id": alice_task["task_id"], "expected_revision": 2,
            "result_summary": "现场已部署完成",
        }, alice)

        # Executive view sees root + child with 0% verified progress and 1 submitted pending.
        status, _, raw = self.request("GET", "/api/projects", headers={"Cookie": owner[1]})
        self.assertEqual(status, 200)
        exec_data = json.loads(raw)
        self.assertEqual(exec_data["view_level"], "executive")
        root_proj = exec_data["projects"][0]
        self.assertEqual(root_proj["verified_progress_pct"], 0)
        self.assertEqual(root_proj["submitted_tasks"], 1)
        self.assertEqual(root_proj["children"][0]["workflow_id"], child_wf_id)

        # Lead verifies Alice's child task via unit lead scope!
        status, body = self.post("/api/workflows/tasks/verify", {
            "task_id": alice_task["task_id"], "expected_revision": 3, "decision": "approve",
        }, lead)
        self.assertEqual((status, body["workflow_task"]["state"]), (200, "completed"))

        # Lead view now shows 50% verified rollup; Alice (member) only sees her own workflow.
        status, _, raw = self.request("GET", "/api/projects", headers={"Cookie": lead[1]})
        lead_data = json.loads(raw)
        self.assertEqual(lead_data["view_level"], "lead")
        self.assertEqual(lead_data["projects"][0]["verified_progress_pct"], 50)
        status, _, raw = self.request("GET", "/api/projects", headers={"Cookie": alice[1]})
        alice_data = json.loads(raw)
        self.assertEqual(alice_data["view_level"], "member")
        self.assertEqual([p["workflow_id"] for p in alice_data["projects"]], [child_wf_id])

        # Rebuild endpoint requires owner; member gets 403, owner succeeds.
        status, _ = self.post("/api/projects/rebuild", {}, alice)
        self.assertEqual(status, 403)
        status, body = self.post("/api/projects/rebuild", {}, owner)
        self.assertEqual((status, body["rebuilt"], body["workflows"]), (200, True, 2))
        self.assertTrue(bob[0]["session"]["membership_id"])

    def test_multi_node_draft_advice_handoff_progress_and_cancel_over_http(self):
        owner = self.login()
        members = {}
        for name in ("lead", "alice", "bob"):
            status, body = self.post("/api/admin/members", {
                "login_name": f"{name}@example.com", "display_name": name.title(),
                "password": f"{name.title()}-password-2026", "account_type": "member",
            }, owner)
            self.assertEqual(status, 200)
            members[name] = body["member"]["membership_id"]
        status, body = self.post("/api/governance/units", {
            "name": "研发部", "lead_membership_id": members["lead"],
            "member_membership_ids": [members["alice"], members["bob"]],
        }, owner)
        unit_id = body["unit"]["unit_id"]
        alice = self.login("alice@example.com", "Alice-password-2026")
        bob = self.login("bob@example.com", "Bob-password-2026")
        lead = self.login("lead@example.com", "Lead-password-2026")

        status, advice = self.post("/api/governance/drafts/advise", {
            "unit_id": unit_id, "title": "接口重构", "objective": "重构认证网关",
            "mode": "ai_assisted",
        }, alice)
        self.assertEqual((status, advice["advisory_only"]), (200, True))
        baseline = advice["suggested_nodes"]
        nodes = [
            {**baseline[0], "assignee_membership_id": members["alice"]},
            {**baseline[1], "assignee_membership_id": members["bob"], "executor_type": "agent"},
        ]
        status, body = self.post("/api/governance/drafts", {
            "unit_id": unit_id, "title": "接口重构", "objective": "重构认证网关",
            "mode": "ai_assisted", "nodes": nodes, "ai_baseline_nodes": baseline,
        }, alice)
        self.assertEqual((status, len(body["draft"]["nodes"])), (200, 2))
        draft = body["draft"]
        self.post("/api/governance/drafts/submit", {
            "draft_id": draft["draft_id"], "expected_revision": 1,
        }, alice)
        status, body = self.post("/api/governance/drafts/review", {
            "draft_id": draft["draft_id"], "expected_revision": 2,
            "decision": "approve", "note": "同意执行",
        }, lead)
        self.assertEqual((status, body["draft"]["state"]), (200, "instantiated"))
        wf_id = body["draft"]["workflow_id"]

        # Alice accepts step_1, reports progress, hands off to Bob, Bob accepts & submits.
        status, _, raw = self.request("GET", "/api/workbench", headers={"Cookie": alice[1]})
        step1 = json.loads(raw)["tasks"][0]
        self.post("/api/tasks/accept", {"task_id": step1["task_id"], "expected_revision": 1}, alice)
        status, body = self.post("/api/tasks/progress", {
            "task_id": step1["task_id"], "expected_revision": 2,
            "progress_percent": 50, "note": "已完成接口清单",
        }, alice)
        self.assertEqual((status, body["workflow_task"]["progress_percent"]), (200, 50))
        status, body = self.post("/api/tasks/handoff/request", {
            "task_id": step1["task_id"], "expected_revision": 3,
            "target_membership_id": members["bob"], "note": "请接手收尾",
        }, alice)
        self.assertEqual(status, 200)
        status, body = self.post("/api/tasks/handoff/respond", {
            "task_id": step1["task_id"], "expected_revision": 4, "decision": "accept",
        }, bob)
        self.assertEqual((status, body["workflow_task"]["assignee_membership_id"]),
                         (200, members["bob"]))
        self.post("/api/tasks/submit", {
            "task_id": step1["task_id"], "expected_revision": 5, "result_summary": "材料已交齐",
        }, bob)
        # Lead verifies step_1 -> step_2 automatically unblocks into Bob's workbench!
        status, _ = self.post("/api/workflows/tasks/verify", {
            "task_id": step1["task_id"], "expected_revision": 6, "decision": "approve",
        }, lead)
        self.assertEqual(status, 200)
        status, _, raw = self.request("GET", "/api/workbench", headers={"Cookie": bob[1]})
        wb_bob = json.loads(raw)["tasks"]
        self.assertEqual((len(wb_bob), wb_bob[0]["state"], wb_bob[0]["executor_type"]),
                         (1, "offered", "agent"))

        # Owner can inspect experience signals and cancel remaining workflow cleanly.
        status, _, raw = self.request(
            "GET", "/api/governance/experience-signals", headers={"Cookie": owner[1]}
        )
        self.assertEqual((status, len(json.loads(raw)["signals"])), (200, 1))
        status, body = self.post("/api/workflows/cancel", {
            "workflow_id": wf_id, "reason": "方案调整暂停",
        }, lead)
        self.assertEqual((status, body["state"], body["cancelled_tasks"]), (200, "cancelled", 1))

    def test_task_support_and_artifact_endpoints_enforce_visibility_over_http(self):
        owner = self.login()
        members = {}
        for name in ("alice", "outsider"):
            status, body = self.post("/api/admin/members", {
                "login_name": f"{name}@example.com", "display_name": name.title(),
                "password": f"{name.title()}-password-2026", "account_type": "member",
            }, owner)
            self.assertEqual(status, 200)
            members[name] = body["member"]["membership_id"]
        status, body = self.post("/api/workflows/start", {
            "title": "材料交付", "objective": "提交可验证产物",
            "first_task_title": "整理架构文档", "expected_result": "Markdown 架构文档",
            "assignee_membership_id": members["alice"],
        }, owner)
        task = body["workflow_task"]
        alice = self.login("alice@example.com", "Alice-password-2026")
        outsider = self.login("outsider@example.com", "Outsider-password-2026")
        self.post("/api/tasks/accept", {"task_id": task["task_id"], "expected_revision": 1}, alice)
        status, body = self.post("/api/tasks/support", {
            "task_id": task["task_id"], "expected_revision": 2,
            "reason": "需要确认安全基线版本",
        }, alice)
        self.assertEqual((status, body["workflow_task"]["support_note"]),
                         (200, "需要确认安全基线版本"))
        status, body = self.post("/api/tasks/artifacts", {
            "task_id": task["task_id"], "expected_revision": 3,
            "title": "architecture.md", "media_type": "text/markdown",
            "content": "# Architecture\nVerified.\n",
        }, alice)
        self.assertEqual(status, 200)
        self.assertTrue(body["artifact"]["content_sha256"])
        status, _, raw = self.request(
            "GET", f"/api/tasks/artifacts/{task['task_id']}", headers={"Cookie": owner[1]}
        )
        self.assertEqual((status, len(json.loads(raw)["artifacts"])), (200, 1))
        status, _, _ = self.request(
            "GET", f"/api/tasks/artifacts/{task['task_id']}", headers={"Cookie": outsider[1]}
        )
        self.assertEqual(status, 404)

    def test_p4_federation_and_experience_lifecycle_endpoints_over_http(self):
        owner = self.login()
        status, body = self.post("/api/admin/members", {
            "login_name": "alice@example.com", "display_name": "Alice",
            "password": "Alice-password-2026", "account_type": "member",
        }, owner)
        alice_id = body["member"]["membership_id"]
        status, body = self.post("/api/admin/members", {
            "login_name": "idadmin@example.com", "display_name": "IdAdmin",
            "password": "IdAdmin-password-2026", "account_type": "administrator",
        }, owner)
        self.assertEqual(status, 200)
        alice = self.login("alice@example.com", "Alice-password-2026")
        idadmin = self.login("idadmin@example.com", "IdAdmin-password-2026")

        # Identity Admin and ordinary Member cannot access federation or experience governance.
        for non_owner in (alice, idadmin):
            st, _, _ = self.request("GET", "/api/federation", headers={"Cookie": non_owner[1]})
            self.assertEqual(st, 403)
            st, _, _ = self.request(
                "GET", "/api/experiences/workflow", headers={"Cookie": non_owner[1]}
            )
            self.assertEqual(st, 403)

        # Start workflow, accept, submit, and verify -> auto-mints workflow experience candidate!
        _, wf_body = self.post("/api/workflows/start", {
            "title": "经验沉淀验证", "objective": "验证验收驱动候选经验生成",
            "first_task_title": "完成基准任务", "expected_result": "基准报告",
            "assignee_membership_id": alice_id,
        }, owner)
        task = wf_body["workflow_task"]
        self.post("/api/tasks/accept", {"task_id": task["task_id"], "expected_revision": 1}, alice)
        self.post("/api/tasks/submit", {
            "task_id": task["task_id"], "expected_revision": 2, "result_summary": "报告已完成",
        }, alice)
        status, verify_body = self.post("/api/workflows/tasks/verify", {
            "task_id": task["task_id"], "expected_revision": 3, "decision": "approve",
        }, owner)
        self.assertEqual(status, 200)
        exp_id = verify_body["experience_candidate_id"]
        self.assertTrue(exp_id)

        # Validate -> Activate -> Export .exp -> Mount (always quarantined)
        status, body = self.post("/api/experiences/validate", {
            "domain": "workflow", "experience_id": exp_id, "passed": True,
        }, owner)
        self.assertEqual((status, body["experience"]["state"]), (200, "validated"))
        status, body = self.post("/api/experiences/activate", {
            "domain": "workflow", "experience_id": exp_id,
        }, owner)
        self.assertEqual((status, body["experience"]["state"]), (200, "active"))

        status, exp_out = self.post("/api/experiences/export", {
            "domain": "workflow", "name": "wf-pack", "version": "1.0.0", "publisher": "org-one",
        }, owner)
        self.assertEqual((status, exp_out["package"]["format"]), (200, "duomit.exp/1"))
        status, mount_out = self.post("/api/experiences/mount", {
            "domain": "workflow", "package": exp_out["package"],
        }, owner)
        self.assertEqual(
            (status, mount_out["mount_report"]["initial_state"]), (200, "quarantined")
        )

        # Execute a non-fixed capability plan (legally omitting Need) and inspect federation.
        status, exec_body = self.post("/api/federation/execute", {
            "workflow_id": "wf-fed-exec",
            "stages": [
                [{"step_id": "b1", "capability_id": "builder/assemble@1",
                  "payload": {"goal": "快速构建"}}],
                [{"step_id": "r1", "capability_id": "run/execute@1",
                  "payload": {"goal": "快速构建"}}],
            ],
        }, owner)
        self.assertEqual((status, exec_body["execution"]["state"]), (200, "completed"))
        status, _, raw = self.request("GET", "/api/federation", headers={"Cookie": owner[1]})
        fed_snapshot = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(fed_snapshot["enterprise_builder"]["object_kind"], "enterprise_builder")
        self.assertEqual(len(fed_snapshot["contracts"]), 4)

    def test_p5_execution_grant_sandbox_reconcile_and_negative_policies_over_http(self):
        owner = self.login()
        _, mem_body = self.post("/api/admin/members", {
            "login_name": "alice@example.com", "display_name": "Alice",
            "password": "Alice-password-2026", "account_type": "member",
        }, owner)
        alice_id = mem_body["member"]["membership_id"]
        alice = self.login("alice@example.com", "Alice-password-2026")

        # Ordinary member cannot issue execution grants.
        status, _ = self.post("/api/runs/grants", {
            "workflow_id": "wf-1", "task_id": "t-1",
            "subject_membership_id": alice_id, "idempotency_key": "idem-unauth",
        }, alice)
        self.assertEqual(status, 403)

        # Credential injection attempt is blocked with 403.
        status, body = self.post("/api/runs/grants", {
            "workflow_id": "wf-1", "task_id": "t-1",
            "subject_membership_id": alice_id, "idempotency_key": "idem-bad",
            "allowed_secret_names": ["duomit_access"],
        }, owner)
        self.assertEqual((status, body["code"]), (403, "FORBIDDEN_CREDENTIAL_INJECTION"))

        # Issue valid grant and run in isolated_dir sandbox adapter with output artifact.
        status, g_body = self.post("/api/runs/grants", {
            "workflow_id": "wf-p5", "task_id": "t-p5",
            "subject_membership_id": alice_id, "idempotency_key": "idem-p5-ok",
            "allowed_artifact_ids": ["art-1"], "allowed_tools": ["verify"],
        }, owner)
        self.assertEqual(status, 200)
        grant_id = g_body["grant"]["grant_id"]
        status, exec_body = self.post("/api/runs/execute", {
            "grant_id": grant_id, "adapter": "isolated_dir",
            "artifact_reads": ["art-1"], "tool_calls": ["verify"],
            "artifacts": {"art-1": "hello"}, "output_files": {"out.txt": "verified"},
        }, owner)
        self.assertEqual((status, exec_body["receipt"]["status"]), (200, "succeeded"))
        self.assertTrue(exec_body["receipt"]["temp_cleaned"])

        # Inspect receipts & audit trail.
        status, _, raw = self.request(
            "GET", f"/api/runs/receipts/{grant_id}", headers={"Cookie": owner[1]}
        )
        self.assertEqual((status, len(json.loads(raw)["receipts"])), (200, 1))

        # Receipt-lost side effect enters reconciliation_required and can be reconciled.
        _, g2_body = self.post("/api/runs/grants", {
            "workflow_id": "wf-p5", "task_id": "t-p5-se",
            "subject_membership_id": alice_id, "idempotency_key": "idem-p5-lost",
            "max_side_effects": 1,
        }, owner)
        g2_id = g2_body["grant"]["grant_id"]
        status, r2 = self.post("/api/runs/execute", {
            "grant_id": g2_id, "adapter": "simulated",
            "side_effects": [{"effect_key": "notify", "target": "webhook", "action": "post"}],
            "simulated_receipt_lost": True,
        }, owner)
        self.assertEqual((status, r2["receipt"]["status"]), (200, "reconciliation_required"))
        status, rec = self.post("/api/runs/reconcile", {
            "grant_id": g2_id, "external_committed": True, "note": "Webhook confirmed",
        }, owner)
        self.assertEqual((status, rec["grant"]["state"]), (200, "completed"))

    def test_r1_tools_task_execution_and_downstream_procurement_handoff_over_http(self):
        owner = self.login()
        members = {}
        for name in ("designer", "buyer"):
            _, body = self.post("/api/admin/members", {
                "login_name": f"{name}@example.com", "display_name": name.title(),
                "password": f"{name.title()}-password-2026", "account_type": "member",
            }, owner)
            members[name] = body["member"]["membership_id"]
        owner_id = owner[0]["session"]["membership_id"]
        _, u_design = self.post("/api/governance/units", {
            "name": "设计部", "lead_membership_id": owner_id,
            "member_membership_ids": [members["designer"]],
        }, owner)
        _, u_proc = self.post("/api/governance/units", {
            "name": "采购部", "lead_membership_id": owner_id,
            "member_membership_ids": [members["buyer"]],
        }, owner)

        designer = self.login("designer@example.com", "Designer-password-2026")
        buyer = self.login("buyer@example.com", "Buyer-password-2026")
        status, _, raw = self.request("GET", "/api/tools", headers={"Cookie": designer[1]})
        self.assertEqual(status, 200)
        self.assertTrue(any(t["tool_id"] == "mcp/cad_solidworks@1" for t in json.loads(raw)["tools"]))

        _, wf = self.post("/api/workflows/start", {
            "title": "设计一个手柄", "objective": "完成手柄设计与出图",
            "first_task_title": "手柄调研建模出图", "expected_result": "图纸与BOM",
            "assignee_membership_id": members["designer"], "unit_id": u_design["unit"]["unit_id"],
        }, owner)
        task = wf["workflow_task"]
        status, exec_body = self.post("/api/tasks/execute", {
            "task_id": task["task_id"], "expected_revision": 1,
            "goal": "设计一个手柄", "constraints": ["人体工学握持", "成本<=80元"],
            "tool_ids": ["skill/market_research@1", "mcp/cad_solidworks@1", "skill/doc_packager@1"],
        }, designer)
        self.assertEqual((status, exec_body["status"], len(exec_body["artifacts"])), (200, "submitted", 4))

        status, verified = self.post("/api/workflows/tasks/verify", {
            "task_id": task["task_id"],
            "expected_revision": exec_body["workflow_task"]["revision"],
            "decision": "approve", "note": "验收通过，流转采购",
            "downstream_handoff": {
                "unit_id": u_proc["unit"]["unit_id"],
                "title": "手柄厂家打样定制",
                "objective": "根据已验收图纸对接厂家定制",
                "first_task_title": "发起厂家打样询价",
                "expected_result": "报价单",
                "assignee_membership_id": members["buyer"],
            },
        }, owner)
        self.assertEqual((status, verified["workflow_task"]["state"]), (200, "completed"))
        self.assertIsNotNone(verified["downstream_workflow_task"])
        status, _, raw = self.request("GET", "/api/workbench", headers={"Cookie": buyer[1]})
        self.assertEqual((status, json.loads(raw)["summary"]["pending_decisions"]), (200, 1))


if __name__ == "__main__":
    unittest.main()
