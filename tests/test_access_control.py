from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from duomit.access_control import (
    OrganizationAccessStore,
    ROLE_IDENTITY_ADMINISTRATOR,
    ROLE_MEMBER,
    ROLE_ORGANIZATION_OWNER,
)
from duomit.access_server import AccessApplication
from duomit.errors import DuomitError


class OrganizationAccessTests(unittest.TestCase):
    owner_password = "Owner-password-2026"
    member_password = "Member-password-2026"

    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "access.sqlite3"
        self.now = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)
        self.store = OrganizationAccessStore(self.database, clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.owner = self.store.bootstrap_owner(
            deployment_id="deployment-one",
            organization_id="organization-one",
            organization_name="Example Organization",
            login_name="owner@example.com",
            display_name="Organization Owner",
            password=self.owner_password,
        )

    def login_owner(self):
        return self.store.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password=self.owner_password,
        )

    def create_member(self, owner_token, *, login="member@example.com",
                      roles=(ROLE_MEMBER,)):
        return self.store.create_member(
            owner_token,
            login_name=login,
            display_name="Ordinary Member",
            password=self.member_password,
            roles=roles,
        )

    def test_bootstrap_is_one_time_and_creates_owner_role(self):
        self.assertEqual(self.owner.roles, (ROLE_ORGANIZATION_OWNER,))
        status = self.store.deployment_status()
        self.assertTrue(status["bootstrapped"])
        self.assertEqual(status["organization"]["organization_id"], "organization-one")
        with self.assertRaises(DuomitError) as error:
            self.store.bootstrap_owner(
                deployment_id="other-deployment",
                organization_id="other-organization",
                organization_name="Other",
                login_name="other@example.com",
                display_name="Other",
                password="Other-password-2026",
            )
        self.assertEqual(error.exception.code, "BOOTSTRAP_CLOSED")

    def test_owner_and_member_use_same_login_but_receive_different_authority(self):
        owner_grant = self.login_owner()
        member = self.create_member(owner_grant.access_token)
        member_grant = self.store.login(
            organization_id="organization-one",
            login_name="MEMBER@example.com",
            password=self.member_password,
        )
        self.assertTrue(owner_grant.context.is_administrator)
        self.assertFalse(member_grant.context.is_administrator)
        self.assertEqual(member_grant.context.membership_id, member.membership_id)
        self.assertEqual(member_grant.context.roles, (ROLE_MEMBER,))
        self.assertEqual(member_grant.context.organization_context().principal_id,
                         member.principal_id)
        with self.assertRaises(DuomitError) as error:
            self.store.list_members(member_grant.access_token)
        self.assertEqual(error.exception.code, "FORBIDDEN")
        self.assertEqual(len(self.store.list_members(owner_grant.access_token)), 2)

    def test_identity_administrator_can_manage_members(self):
        owner_grant = self.login_owner()
        self.create_member(
            owner_grant.access_token,
            login="admin@example.com",
            roles=(ROLE_IDENTITY_ADMINISTRATOR, ROLE_MEMBER),
        )
        admin_grant = self.store.login(
            organization_id="organization-one",
            login_name="admin@example.com",
            password=self.member_password,
        )
        self.assertTrue(admin_grant.context.is_administrator)
        created = self.create_member(admin_grant.access_token, login="second@example.com")
        self.assertEqual(created.organization_id, "organization-one")
        with self.assertRaises(DuomitError) as error:
            self.store.set_membership_state(
                admin_grant.access_token, self.owner.membership_id, "suspended"
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_passwords_tokens_and_csrf_values_are_never_persisted(self):
        grant = self.login_owner()
        raw = self.database.read_bytes()
        for secret in (self.owner_password, grant.access_token, grant.csrf_token):
            self.assertNotIn(secret.encode("utf-8"), raw)
        self.assertEqual(self.store.validate_csrf(
            grant.access_token, grant.csrf_token).session_id, grant.context.session_id)
        with self.assertRaises(DuomitError) as error:
            self.store.validate_csrf(grant.access_token, "x" * 43)
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_wrong_password_unknown_login_and_wrong_organization_are_indistinguishable(self):
        attempts = (
            ("owner@example.com", "Wrong-password-2026", "organization-one"),
            ("unknown@example.com", "Wrong-password-2026", "organization-one"),
            ("owner@example.com", self.owner_password, "unknown-organization"),
        )
        messages = []
        for login, password, organization in attempts:
            with self.assertRaises(DuomitError) as error:
                self.store.login(organization_id=organization, login_name=login, password=password)
            self.assertEqual(error.exception.code, "UNAUTHENTICATED")
            messages.append(error.exception.message)
        self.assertEqual(len(set(messages)), 1)

    def test_repeated_failures_lock_the_account_temporarily(self):
        for _ in range(5):
            with self.assertRaises(DuomitError):
                self.store.login(
                    organization_id="organization-one",
                    login_name="owner@example.com",
                    password="Wrong-password-2026",
                )
        with self.assertRaises(DuomitError):
            self.login_owner()
        self.now += timedelta(seconds=301)
        self.assertTrue(self.login_owner().context.is_administrator)

    def test_logout_expiry_and_membership_suspension_invalidate_sessions(self):
        owner_grant = self.login_owner()
        member = self.create_member(owner_grant.access_token)
        member_grant = self.store.login(
            organization_id="organization-one",
            login_name="member@example.com",
            password=self.member_password,
            valid_seconds=60,
        )
        self.store.set_membership_state(owner_grant.access_token, member.membership_id, "suspended")
        with self.assertRaises(DuomitError):
            self.store.authenticate(member_grant.access_token)
        self.store.logout(owner_grant.access_token)
        with self.assertRaises(DuomitError):
            self.store.authenticate(owner_grant.access_token)

        second_owner = self.login_owner()
        self.now += timedelta(seconds=1801)
        with self.assertRaises(DuomitError):
            self.store.authenticate(second_owner.access_token)

    def test_administrator_cannot_suspend_self_or_grant_owner_role(self):
        owner_grant = self.login_owner()
        with self.assertRaises(DuomitError) as error:
            self.store.set_membership_state(
                owner_grant.access_token, owner_grant.context.membership_id, "suspended"
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        with self.assertRaises(DuomitError):
            self.create_member(
                owner_grant.access_token,
                login="other-owner@example.com",
                roles=(ROLE_ORGANIZATION_OWNER,),
            )

    def test_removed_membership_is_terminal_in_the_member_admin_flow(self):
        owner_grant = self.login_owner()
        member = self.create_member(owner_grant.access_token)
        self.store.set_membership_state(owner_grant.access_token, member.membership_id, "removed")
        with self.assertRaises(DuomitError):
            self.store.set_membership_state(owner_grant.access_token, member.membership_id, "active")

    def test_invitation_is_one_time_and_employee_establishes_the_password(self):
        owner_grant = self.login_owner()
        invitation = self.store.create_invitation(
            owner_grant.access_token,
            login_name="invited@example.com",
            display_name="Invited Member",
        )
        self.assertEqual(self.store.list_invitations(owner_grant.access_token)[0]["state"],
                         "pending")
        raw = self.database.read_bytes()
        self.assertNotIn(invitation.activation_token.encode("utf-8"), raw)
        invited_password = "Invited-password-2026"
        member = self.store.accept_invitation(
            invitation.activation_token, password=invited_password
        )
        self.assertEqual(member.login_name, "invited@example.com")
        self.assertNotIn(invited_password.encode("utf-8"), self.database.read_bytes())
        self.assertEqual(self.store.list_invitations(owner_grant.access_token)[0]["state"],
                         "accepted")
        grant = self.store.login(
            organization_id="organization-one",
            login_name="invited@example.com",
            password=invited_password,
        )
        self.assertEqual(grant.context.membership_id, member.membership_id)
        with self.assertRaises(DuomitError) as error:
            self.store.accept_invitation(
                invitation.activation_token, password="Another-password-2026"
            )
        self.assertEqual(error.exception.code, "INVITATION_INVALID")

    def test_expired_invitation_can_be_replaced_but_not_accepted(self):
        owner_grant = self.login_owner()
        invitation = self.store.create_invitation(
            owner_grant.access_token,
            login_name="invited@example.com",
            display_name="Invited Member",
            valid_seconds=3600,
        )
        self.now += timedelta(seconds=3601)
        with self.assertRaises(DuomitError) as error:
            self.store.accept_invitation(
                invitation.activation_token, password="Invited-password-2026"
            )
        self.assertEqual(error.exception.code, "INVITATION_INVALID")
        owner_grant = self.login_owner()
        replacement = self.store.create_invitation(
            owner_grant.access_token,
            login_name="invited@example.com",
            display_name="Invited Member",
        )
        self.assertNotEqual(replacement.invitation_id, invitation.invitation_id)
        states = [item["state"] for item in self.store.list_invitations(
            owner_grant.access_token
        )]
        self.assertEqual(states, ["pending", "expired"])

    def test_member_cannot_create_or_list_invitations(self):
        owner_grant = self.login_owner()
        self.create_member(owner_grant.access_token)
        member_grant = self.store.login(
            organization_id="organization-one",
            login_name="member@example.com",
            password=self.member_password,
        )
        with self.assertRaises(DuomitError) as error:
            self.store.create_invitation(
                member_grant.access_token,
                login_name="other@example.com",
                display_name="Other Member",
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        with self.assertRaises(DuomitError) as error:
            self.store.list_invitations(member_grant.access_token)
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_invitation_can_be_revoked_and_reissued_without_storing_raw_tokens(self):
        owner_grant = self.login_owner()
        invitation = self.store.create_invitation(
            owner_grant.access_token,
            login_name="invited@example.com",
            display_name="Invited Member",
        )
        self.store.revoke_invitation(owner_grant.access_token, invitation.invitation_id)
        self.assertEqual(
            self.store.list_invitations(owner_grant.access_token)[0]["state"], "revoked"
        )
        with self.assertRaises(DuomitError) as error:
            self.store.accept_invitation(
                invitation.activation_token, password="Invited-password-2026"
            )
        self.assertEqual(error.exception.code, "INVITATION_INVALID")

        replacement = self.store.reissue_invitation(
            owner_grant.access_token, invitation.invitation_id
        )
        self.assertNotEqual(replacement.invitation_id, invitation.invitation_id)
        self.assertNotEqual(replacement.activation_token, invitation.activation_token)
        raw = self.database.read_bytes()
        self.assertNotIn(invitation.activation_token.encode("utf-8"), raw)
        self.assertNotIn(replacement.activation_token.encode("utf-8"), raw)
        accepted = self.store.accept_invitation(
            replacement.activation_token, password="Invited-password-2026"
        )
        self.assertEqual(accepted.login_name, "invited@example.com")
        with self.assertRaises(DuomitError) as error:
            self.store.reissue_invitation(
                owner_grant.access_token, replacement.invitation_id
            )
        self.assertEqual(error.exception.code, "CONFLICT")

    def test_password_change_revokes_every_session_and_requires_new_password(self):
        first = self.login_owner()
        second = self.login_owner()
        summary = self.store.account_summary(first.access_token)
        self.assertEqual(summary["login_name"], "owner@example.com")
        self.assertEqual(summary["auth_revision"], 1)

        with self.assertRaises(DuomitError) as error:
            self.store.change_password(
                first.access_token,
                current_password="Wrong-password-2026",
                new_password="New-owner-password-2026",
            )
        self.assertEqual(error.exception.code, "UNAUTHENTICATED")
        with self.assertRaises(DuomitError) as error:
            self.store.change_password(
                first.access_token,
                current_password=self.owner_password,
                new_password=self.owner_password,
            )
        self.assertEqual(error.exception.code, "INVALID_CONTRACT")

        new_password = "New-owner-password-2026"
        self.store.change_password(
            first.access_token,
            current_password=self.owner_password,
            new_password=new_password,
        )
        for token in (first.access_token, second.access_token):
            with self.assertRaises(DuomitError) as error:
                self.store.authenticate(token)
            self.assertEqual(error.exception.code, "UNAUTHENTICATED")
        with self.assertRaises(DuomitError):
            self.login_owner()
        replacement = self.store.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password=new_password,
        )
        self.assertEqual(self.store.account_summary(replacement.access_token)["auth_revision"], 2)
        self.assertNotIn(new_password.encode("utf-8"), self.database.read_bytes())
        event_types = [event["event_type"] for event in
                       self.store.list_audit_events(replacement.access_token)]
        self.assertIn("identity.password_changed", event_types)

    def test_member_can_list_and_revoke_only_their_own_sessions(self):
        first = self.login_owner()
        second = self.store.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password=self.owner_password,
            client_context="second-browser",
        )
        sessions = self.store.list_sessions(first.access_token)
        self.assertEqual(len(sessions), 2)
        current = next(item for item in sessions if item["is_current"])
        other = next(item for item in sessions if not item["is_current"])
        self.assertEqual(current["session_id"], first.context.session_id)
        self.assertEqual(other["client_context"], "second-browser")
        self.assertNotIn(first.access_token, repr(sessions))
        self.assertFalse(self.store.revoke_session(first.access_token, other["session_id"]))
        with self.assertRaises(DuomitError):
            self.store.authenticate(second.access_token)
        self.assertEqual(
            next(item for item in self.store.list_sessions(first.access_token)
                 if item["session_id"] == other["session_id"])["state"],
            "revoked",
        )

        member = self.create_member(first.access_token)
        member_grant = self.store.login(
            organization_id="organization-one",
            login_name=member.login_name,
            password=self.member_password,
        )
        with self.assertRaises(DuomitError) as error:
            self.store.revoke_session(first.access_token, member_grant.context.session_id)
        self.assertEqual(error.exception.code, "NOT_FOUND")

    def test_session_renewal_rotates_both_tokens_and_preserves_absolute_deadline(self):
        original = self.login_owner()
        self.now += timedelta(minutes=20)
        renewed = self.store.renew_session(original.access_token)
        self.assertNotEqual(renewed.access_token, original.access_token)
        self.assertNotEqual(renewed.csrf_token, original.csrf_token)
        self.assertNotEqual(renewed.context.session_id, original.context.session_id)
        with self.assertRaises(DuomitError) as error:
            self.store.authenticate(original.access_token)
        self.assertEqual(error.exception.code, "UNAUTHENTICATED")
        self.assertEqual(
            self.store.authenticate(renewed.access_token).session_id,
            renewed.context.session_id,
        )
        sessions = self.store.list_sessions(renewed.access_token)
        self.assertEqual(len(sessions), 2)
        self.assertEqual([item["state"] for item in sessions], ["active", "revoked"])
        raw = self.database.read_bytes()
        for secret in (renewed.access_token, renewed.csrf_token):
            self.assertNotIn(secret.encode("utf-8"), raw)
        events = self.store.list_audit_events(renewed.access_token)
        self.assertEqual(events[-1]["event_type"], "identity.session_renewed")
        self.assertEqual(
            events[-1]["details"]["previous_session_id"], original.context.session_id
        )

    def test_session_renewal_requires_fresh_login_at_absolute_deadline(self):
        original = self.store.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password=self.owner_password,
            valid_seconds=28800,
        )
        self.now += timedelta(hours=8) - timedelta(seconds=30)
        with self.assertRaises(DuomitError) as error:
            self.store.renew_session(original.access_token)
        self.assertEqual(error.exception.code, "REAUTHENTICATION_REQUIRED")

    def test_identity_changes_produce_append_only_audit_evidence(self):
        owner_grant = self.login_owner()
        member = self.create_member(owner_grant.access_token)
        self.store.set_membership_state(
            owner_grant.access_token, member.membership_id, "suspended"
        )
        events = self.store.list_audit_events(owner_grant.access_token)
        self.assertEqual([event["event_type"] for event in events], [
            "identity.bootstrap_completed",
            "identity.login_succeeded",
            "identity.member_created",
            "identity.membership_state_changed",
        ])
        self.assertEqual(events[-1]["subject_reference"], member.membership_id)
        self.assertEqual(events[-1]["details"], {"state": "suspended"})


class AccessApplicationTests(unittest.TestCase):
    owner_password = OrganizationAccessTests.owner_password
    member_password = OrganizationAccessTests.member_password

    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.store = OrganizationAccessStore(Path(self.temp.name) / "access.sqlite3")
        self.addCleanup(self.store.close)
        self.store.bootstrap_owner(
            deployment_id="deployment-one",
            organization_id="organization-one",
            organization_name="Example Organization",
            login_name="owner@example.com",
            display_name="Organization Owner",
            password=self.owner_password,
        )
        self.application = AccessApplication(self.store)

    def test_role_aware_login_destinations_and_admin_boundary(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        self.assertEqual(owner["destination"], "admin")
        created = self.application.dispatch(
            "POST", "admin/members",
            {"login_name": "member@example.com", "display_name": "Member",
             "password": self.member_password, "account_type": "member"},
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )
        member = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "member@example.com",
            "password": self.member_password,
        })
        self.assertEqual(member["destination"], "workbench")
        workbench = self.application.dispatch(
            "GET", "workbench", access_token=member["access_token"]
        )
        self.assertEqual(workbench["summary"]["active_tasks"], 0)
        with self.assertRaises(DuomitError) as error:
            self.application.dispatch(
                "GET", "admin/members", access_token=member["access_token"]
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        self.assertEqual(created["member"]["roles"], [ROLE_MEMBER])

    def test_mutating_routes_require_session_specific_csrf(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        body = {"login_name": "member@example.com", "display_name": "Member",
                "password": self.member_password, "account_type": "member"}
        with self.assertRaises(DuomitError) as error:
            self.application.dispatch(
                "POST", "admin/members", body,
                access_token=owner["access_token"], csrf_token="wrong-token-value-0000000000000000",
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_invitation_route_activates_employee_without_admin_setting_password(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        invited = self.application.dispatch(
            "POST", "admin/invitations",
            {"login_name": "invited@example.com", "display_name": "Invited Member",
             "account_type": "member"},
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )
        token = invited["invitation"]["activation_token"]
        activated = self.application.dispatch(
            "POST", "activate",
            {"activation_token": token, "password": "Invited-password-2026"},
        )
        self.assertTrue(activated["activated"])
        self.assertEqual(activated["account"]["organization_id"], "organization-one")
        login = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "invited@example.com",
            "password": "Invited-password-2026",
        })
        self.assertEqual(login["destination"], "workbench")

    def test_account_password_route_requires_csrf_and_invalidates_the_session(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        account = self.application.dispatch(
            "GET", "account", access_token=owner["access_token"]
        )
        self.assertEqual(account["account"]["login_name"], "owner@example.com")
        body = {
            "current_password": self.owner_password,
            "new_password": "New-owner-password-2026",
        }
        with self.assertRaises(DuomitError) as error:
            self.application.dispatch(
                "POST", "account/password", body,
                access_token=owner["access_token"], csrf_token="wrong-token-value-0000000000000000",
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        result = self.application.dispatch(
            "POST", "account/password", body,
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )
        self.assertTrue(result["reauthentication_required"])
        with self.assertRaises(DuomitError):
            self.application.dispatch(
                "GET", "account", access_token=owner["access_token"]
            )
        replacement = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": "New-owner-password-2026",
        })
        self.assertEqual(replacement["destination"], "admin")

    def test_invitation_routes_revoke_and_reissue_the_one_time_secret(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        invited = self.application.dispatch(
            "POST", "admin/invitations",
            {"login_name": "invited@example.com", "display_name": "Invited Member",
             "account_type": "member"},
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )["invitation"]
        revoked = self.application.dispatch(
            "POST", "admin/invitations/revoke",
            {"invitation_id": invited["invitation_id"]},
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )
        self.assertTrue(revoked["revoked"])
        replacement = self.application.dispatch(
            "POST", "admin/invitations/reissue",
            {"invitation_id": invited["invitation_id"]},
            access_token=owner["access_token"], csrf_token=owner["csrf_token"],
        )["invitation"]
        self.assertNotEqual(replacement["activation_token"], invited["activation_token"])

    def test_session_routes_list_and_revoke_another_login(self):
        first = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        }, client_context="first-browser")
        second = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        }, client_context="second-browser")
        sessions = self.application.dispatch(
            "GET", "account/sessions", access_token=first["access_token"]
        )["sessions"]
        target = next(item for item in sessions
                      if item["client_context"] == "second-browser")
        with self.assertRaises(DuomitError) as error:
            self.application.dispatch(
                "POST", "account/sessions/revoke",
                {"session_id": target["session_id"]},
                access_token=first["access_token"], csrf_token="wrong-token-value-0000000000000000",
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        revoked = self.application.dispatch(
            "POST", "account/sessions/revoke",
            {"session_id": target["session_id"]},
            access_token=first["access_token"], csrf_token=first["csrf_token"],
        )
        self.assertFalse(revoked["current_session_revoked"])
        with self.assertRaises(DuomitError):
            self.application.dispatch(
                "GET", "account", access_token=second["access_token"]
            )

    def test_session_renewal_route_requires_csrf_and_returns_rotated_grant(self):
        owner = self.application.dispatch("POST", "login", {
            "organization_id": "organization-one",
            "login_name": "owner@example.com",
            "password": self.owner_password,
        })
        with self.assertRaises(DuomitError) as error:
            self.application.dispatch(
                "POST", "session/renew", {}, access_token=owner["access_token"],
                csrf_token="wrong-token-value-0000000000000000",
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        renewed = self.application.dispatch(
            "POST", "session/renew", {}, access_token=owner["access_token"],
            csrf_token=owner["csrf_token"],
        )
        self.assertTrue(renewed["renewed"])
        self.assertNotEqual(renewed["access_token"], owner["access_token"])
        self.assertNotEqual(renewed["csrf_token"], owner["csrf_token"])
        with self.assertRaises(DuomitError):
            self.application.dispatch(
                "GET", "account", access_token=owner["access_token"]
            )
        account = self.application.dispatch(
            "GET", "account", access_token=renewed["access_token"]
        )
        self.assertEqual(account["account"]["login_name"], "owner@example.com")


if __name__ == "__main__":
    unittest.main()
