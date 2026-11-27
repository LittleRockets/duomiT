"""Organization login and role-aware access sessions.

This module is the trusted application boundary for the first duomiT user entry
path.  Administrators and ordinary users authenticate through the same service;
their active Membership and Role Bindings determine what they may do after
login.  Raw passwords and session tokens are never persisted.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
from threading import RLock
import unicodedata
import uuid

from .contracts import identifier
from .errors import DuomitError, require
from .foundation import OrganizationContext


ROLE_ORGANIZATION_OWNER = "organization_owner"
ROLE_IDENTITY_ADMINISTRATOR = "identity_administrator"
ROLE_MEMBER = "member"
LOGIN_ROLES = (ROLE_ORGANIZATION_OWNER, ROLE_IDENTITY_ADMINISTRATOR, ROLE_MEMBER)
ADMIN_ROLES = frozenset((ROLE_ORGANIZATION_OWNER, ROLE_IDENTITY_ADMINISTRATOR))

PRINCIPAL_STATES = ("active", "disabled")
MEMBERSHIP_STATES = ("active", "suspended", "removed")
SESSION_STATES = ("active", "revoked")
INVITATION_STATES = ("pending", "accepted", "revoked", "expired")

_PASSWORD_SCHEME = "scrypt-n16384-r8-p1"
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_LOCK_AFTER_FAILURES = 5
_LOCK_SECONDS = 300


def _utc(value: datetime) -> datetime:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _normalize_login(value: str) -> str:
    require(isinstance(value, str), "Invalid login name")
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    require(2 <= len(normalized) <= 128 and not any(char.isspace() or ord(char) < 32
            for char in normalized), "Invalid login name")
    return normalized


def _display_name(value: str) -> str:
    require(isinstance(value, str) and 1 <= len(value.strip()) <= 128,
            "Invalid display name")
    return value.strip()


def _password_bytes(password: str) -> bytes:
    require(isinstance(password, str), "Invalid password")
    encoded = password.encode("utf-8")
    require(12 <= len(password) <= 256 and len(encoded) <= 1024,
            "Password must contain 12 to 256 characters")
    return encoded


def _password_candidate_bytes(password: object) -> bytes:
    if not isinstance(password, str):
        return b"invalid-password-type"
    encoded = password.encode("utf-8")
    if len(encoded) > 1024:
        return b"invalid-password-length"
    return encoded


def _derive_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(_password_candidate_bytes(password), salt=salt, n=_SCRYPT_N,
                          r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _valid_token(token: object) -> bool:
    return (isinstance(token, str) and 32 <= len(token) <= 128
            and all(char.isascii() and (char.isalnum() or char in "_-") for char in token))


@dataclass(frozen=True)
class ProvisionedMember:
    principal_id: str
    membership_id: str
    organization_id: str
    login_name: str
    display_name: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class AccessContext:
    deployment_id: str
    organization_id: str
    principal_id: str
    membership_id: str
    session_id: str
    display_name: str
    roles: tuple[str, ...]
    role_binding_references: tuple[str, ...]
    policy_revision: int
    issued_at: str
    expires_at: str

    @property
    def is_administrator(self) -> bool:
        return bool(ADMIN_ROLES.intersection(self.roles))

    def organization_context(self, *, request_id: str | None = None,
                             trace_id: str | None = None) -> OrganizationContext:
        return OrganizationContext(
            self.organization_id,
            self.membership_id,
            self.principal_id,
            "browser-client",
            self.session_id,
            request_id or uuid.uuid4().hex,
            trace_id or uuid.uuid4().hex,
            self.policy_revision,
        )

    def to_public_dict(self) -> dict:
        return {
            "organization_id": self.organization_id,
            "principal_id": self.principal_id,
            "membership_id": self.membership_id,
            "display_name": self.display_name,
            "roles": list(self.roles),
            "is_administrator": self.is_administrator,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class AccessGrant:
    access_token: str
    csrf_token: str
    context: AccessContext


@dataclass(frozen=True)
class InvitationGrant:
    invitation_id: str
    organization_id: str
    login_name: str
    display_name: str
    roles: tuple[str, ...]
    activation_token: str
    expires_at: str


class OrganizationAccessStore:
    """Dependency-free SQLite adapter for local organization authentication."""

    def __init__(self, database: str | Path, *, clock=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._db = sqlite3.connect(str(database), isolation_level=None, timeout=5,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS access_deployments (
                deployment_id TEXT PRIMARY KEY,
                bootstrap_closed INTEGER NOT NULL CHECK(bootstrap_closed IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS access_organizations (
                organization_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                state TEXT NOT NULL,
                policy_revision INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_principals (
                principal_id TEXT PRIMARY KEY,
                login_name TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_scheme TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                auth_revision INTEGER NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_memberships (
                membership_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES access_organizations(organization_id),
                principal_id TEXT NOT NULL REFERENCES access_principals(principal_id),
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(organization_id, principal_id)
            );
            CREATE TABLE IF NOT EXISTS access_role_bindings (
                binding_id TEXT PRIMARY KEY,
                membership_id TEXT NOT NULL REFERENCES access_memberships(membership_id),
                role TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                UNIQUE(membership_id, role, scope_type, scope_id)
            );
            CREATE TABLE IF NOT EXISTS access_sessions (
                session_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                csrf_hash TEXT NOT NULL,
                deployment_id TEXT NOT NULL REFERENCES access_deployments(deployment_id),
                organization_id TEXT NOT NULL REFERENCES access_organizations(organization_id),
                principal_id TEXT NOT NULL REFERENCES access_principals(principal_id),
                membership_id TEXT NOT NULL REFERENCES access_memberships(membership_id),
                authentication_method TEXT NOT NULL,
                role_binding_references TEXT NOT NULL,
                policy_revision INTEGER NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                renewal_deadline TEXT NOT NULL,
                client_context TEXT NOT NULL,
                risk_context TEXT NOT NULL,
                state TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS access_sessions_membership
                ON access_sessions(membership_id, state);
            CREATE TABLE IF NOT EXISTS access_invitations (
                invitation_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES access_organizations(organization_id),
                login_name TEXT NOT NULL,
                display_name TEXT NOT NULL,
                roles_json TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                created_by_membership_id TEXT NOT NULL
                    REFERENCES access_memberships(membership_id),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                accepted_at TEXT,
                accepted_membership_id TEXT REFERENCES access_memberships(membership_id)
            );
            CREATE INDEX IF NOT EXISTS access_invitations_organization
                ON access_invitations(organization_id, state, created_at);
            CREATE TABLE IF NOT EXISTS access_audit_events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                organization_id TEXT,
                actor_principal_id TEXT,
                actor_membership_id TEXT,
                subject_reference TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                details_json TEXT NOT NULL
            );
        """)
        session_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(access_sessions)")
        }
        if "renewal_deadline" not in session_columns:
            self._db.execute("ALTER TABLE access_sessions ADD COLUMN renewal_deadline TEXT")
            # Existing sessions were issued without an absolute renewal contract.  Keep
            # their current expiry as the conservative deadline and require a fresh login.
            self._db.execute("UPDATE access_sessions SET renewal_deadline=expires_at")
        dummy_salt = b"duomit-login-dummy-salt"
        self._dummy_salt = dummy_salt
        self._dummy_hash = _derive_password("not-a-real-password", dummy_salt)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _now(self) -> datetime:
        return _utc(self._clock())

    @staticmethod
    def _validate_roles(roles: tuple[str, ...], *, bootstrap: bool = False) -> tuple[str, ...]:
        require(type(roles) is tuple and roles and len(set(roles)) == len(roles),
                "Roles must be a non-empty immutable tuple")
        allowed = set(LOGIN_ROLES if bootstrap else (ROLE_IDENTITY_ADMINISTRATOR, ROLE_MEMBER))
        require(set(roles) <= allowed, "Role cannot be granted through this operation")
        return tuple(sorted(roles))

    @staticmethod
    def _password_record(password: str) -> tuple[str, str]:
        _password_bytes(password)
        salt = secrets.token_bytes(16)
        password_hash = _derive_password(password, salt)
        return (base64.b64encode(salt).decode("ascii"),
                base64.b64encode(password_hash).decode("ascii"))

    def bootstrap_owner(self, *, deployment_id: str, organization_id: str,
                        organization_name: str, login_name: str, display_name: str,
                        password: str) -> ProvisionedMember:
        """Atomically close bootstrap after creating the first Organization Owner."""
        identifier(deployment_id)
        identifier(organization_id)
        organization_name = _display_name(organization_name)
        login_name = _normalize_login(login_name)
        display_name = _display_name(display_name)
        salt, password_hash = self._password_record(password)
        now = _timestamp(self._now())
        principal_id = uuid.uuid4().hex
        membership_id = uuid.uuid4().hex
        roles = (ROLE_ORGANIZATION_OWNER,)
        with self._transaction():
            count = self._db.execute("SELECT COUNT(*) FROM access_deployments").fetchone()[0]
            if count:
                raise DuomitError("BOOTSTRAP_CLOSED", "Initial organization setup is already complete")
            self._db.execute("INSERT INTO access_deployments VALUES (?,1)", (deployment_id,))
            self._db.execute("INSERT INTO access_organizations VALUES (?,?,?,1)",
                             (organization_id, organization_name, "active"))
            self._db.execute("""INSERT INTO access_principals
                VALUES (?,?,?,?,?,?,?,?,0,NULL,?)""",
                (principal_id, login_name, display_name, _PASSWORD_SCHEME, salt,
                 password_hash, "active", 1, now))
            self._db.execute("INSERT INTO access_memberships VALUES (?,?,?,?,1,?)",
                             (membership_id, organization_id, principal_id, "active", now))
            self._insert_role_bindings(membership_id, organization_id, roles)
            self._audit(
                "identity.bootstrap_completed",
                organization_id=organization_id,
                actor_principal_id=principal_id,
                actor_membership_id=membership_id,
                subject_reference=deployment_id,
                details={"owner_membership_id": membership_id},
                occurred_at=now,
            )
        return ProvisionedMember(principal_id, membership_id, organization_id,
                                 login_name, display_name, roles)

    def _insert_role_bindings(self, membership_id: str, organization_id: str,
                              roles: tuple[str, ...]) -> tuple[str, ...]:
        references = []
        for role in roles:
            binding_id = uuid.uuid4().hex
            self._db.execute("INSERT INTO access_role_bindings VALUES (?,?,?,?,?,?,1)",
                             (binding_id, membership_id, role, "organization",
                              organization_id, "active"))
            references.append(binding_id)
        return tuple(references)

    def _audit(self, event_type: str, *, organization_id: str | None,
               actor_principal_id: str | None, actor_membership_id: str | None,
               subject_reference: str, details: dict, occurred_at: str | None = None) -> None:
        self._db.execute("INSERT INTO access_audit_events VALUES (?,?,?,?,?,?,?,?)", (
            uuid.uuid4().hex,
            event_type,
            organization_id,
            actor_principal_id,
            actor_membership_id,
            subject_reference,
            occurred_at or _timestamp(self._now()),
            json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ))

    def deployment_status(self) -> dict:
        with self._lock:
            deployment = self._db.execute(
                "SELECT deployment_id,bootstrap_closed FROM access_deployments"
            ).fetchone()
            organization = self._db.execute(
                "SELECT organization_id,name,state FROM access_organizations"
            ).fetchone()
        return {
            "bootstrapped": deployment is not None and bool(deployment["bootstrap_closed"]),
            "deployment_id": deployment["deployment_id"] if deployment else None,
            "organization": dict(organization) if organization else None,
        }

    def login(self, *, organization_id: str, login_name: str, password: str,
              client_context: str = "browser", risk_context: str = "standard",
              valid_seconds: int = 1800) -> AccessGrant:
        identifier(organization_id)
        login_name = _normalize_login(login_name)
        require(type(valid_seconds) is int and 60 <= valid_seconds <= 28800,
                "Invalid session lifetime")
        require(isinstance(client_context, str) and 1 <= len(client_context) <= 256,
                "Invalid client context")
        require(isinstance(risk_context, str) and 1 <= len(risk_context) <= 256,
                "Invalid risk context")
        now = self._now()
        authentication_failed = False
        grant = None
        with self._transaction():
            principal = self._db.execute(
                "SELECT * FROM access_principals WHERE login_name=?", (login_name,)
            ).fetchone()
            if principal is None:
                supplied = _derive_password(password, self._dummy_salt)
                hmac.compare_digest(supplied, self._dummy_hash)
                authentication_failed = True
            else:
                salt = base64.b64decode(principal["password_salt"], validate=True)
                expected = base64.b64decode(principal["password_hash"], validate=True)
                supplied = _derive_password(password, salt)
                password_valid = hmac.compare_digest(supplied, expected)
                locked_until = (_parse_timestamp(principal["locked_until"])
                                if principal["locked_until"] else None)
                if not password_valid or (locked_until is not None and locked_until > now):
                    self._record_failure(principal, now)
                    authentication_failed = True
                else:
                    membership = self._db.execute("""SELECT m.*,o.state AS organization_state,
                        o.policy_revision FROM access_memberships m
                        JOIN access_organizations o ON o.organization_id=m.organization_id
                        WHERE m.organization_id=? AND m.principal_id=?""",
                        (organization_id, principal["principal_id"])).fetchone()
                    if (principal["state"] != "active" or membership is None
                            or membership["state"] != "active"
                            or membership["organization_state"] != "active"):
                        authentication_failed = True
                    else:
                        bindings = self._active_bindings(
                            membership["membership_id"], organization_id
                        )
                        if not bindings:
                            authentication_failed = True
                        else:
                            self._db.execute("""UPDATE access_principals
                                SET failed_attempts=0,locked_until=NULL WHERE principal_id=?""",
                                (principal["principal_id"],))
                            access_token = secrets.token_urlsafe(32)
                            csrf_token = secrets.token_urlsafe(32)
                            session_id = uuid.uuid4().hex
                            issued_at = _timestamp(now)
                            expires_at = _timestamp(now + timedelta(seconds=valid_seconds))
                            renewal_deadline = _timestamp(now + timedelta(hours=8))
                            references = tuple(row["binding_id"] for row in bindings)
                            roles = tuple(sorted(row["role"] for row in bindings))
                            deployment_id = self._db.execute(
                                "SELECT deployment_id FROM access_deployments"
                            ).fetchone()[0]
                            self._db.execute("""INSERT INTO access_sessions
                                (session_id,token_hash,csrf_hash,deployment_id,organization_id,
                                 principal_id,membership_id,authentication_method,
                                 role_binding_references,policy_revision,issued_at,expires_at,
                                 renewal_deadline,client_context,risk_context,state)
                                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (session_id, _token_hash(access_token), _token_hash(csrf_token),
                                 deployment_id, organization_id, principal["principal_id"],
                                 membership["membership_id"], "password", json.dumps(references),
                                 membership["policy_revision"], issued_at, expires_at,
                                 renewal_deadline, client_context, risk_context, "active"))
                            context = AccessContext(
                                deployment_id, organization_id, principal["principal_id"],
                                membership["membership_id"], session_id,
                                principal["display_name"], roles, references,
                                membership["policy_revision"], issued_at, expires_at,
                            )
                            grant = AccessGrant(access_token, csrf_token, context)
            login_reference = hashlib.sha256(login_name.encode("utf-8")).hexdigest()
            if authentication_failed:
                self._audit(
                    "identity.login_failed",
                    organization_id=organization_id,
                    actor_principal_id=None,
                    actor_membership_id=None,
                    subject_reference=login_reference,
                    details={"authentication_method": "password"},
                    occurred_at=_timestamp(now),
                )
            elif grant is not None:
                self._audit(
                    "identity.login_succeeded",
                    organization_id=grant.context.organization_id,
                    actor_principal_id=grant.context.principal_id,
                    actor_membership_id=grant.context.membership_id,
                    subject_reference=grant.context.session_id,
                    details={"authentication_method": "password"},
                    occurred_at=_timestamp(now),
                )
        if authentication_failed or grant is None:
            self._invalid_credentials()
        return grant

    @staticmethod
    def _invalid_credentials():
        raise DuomitError("UNAUTHENTICATED", "Login name, password, or organization is invalid")

    def _record_failure(self, principal: sqlite3.Row, now: datetime) -> None:
        failures = principal["failed_attempts"] + 1
        locked_until = (_timestamp(now + timedelta(seconds=_LOCK_SECONDS))
                        if failures >= _LOCK_AFTER_FAILURES else principal["locked_until"])
        self._db.execute("""UPDATE access_principals
            SET failed_attempts=?,locked_until=? WHERE principal_id=?""",
            (failures, locked_until, principal["principal_id"]))

    def _active_bindings(self, membership_id: str, organization_id: str):
        return self._db.execute("""SELECT binding_id,role FROM access_role_bindings
            WHERE membership_id=? AND scope_type='organization' AND scope_id=?
            AND state='active' ORDER BY role,binding_id""",
            (membership_id, organization_id)).fetchall()

    def authenticate(self, access_token: str) -> AccessContext:
        if not _valid_token(access_token):
            raise DuomitError("UNAUTHENTICATED", "Access session is invalid or expired")
        with self._lock:
            row = self._db.execute("""SELECT s.*,p.display_name,p.state AS principal_state,
                m.state AS membership_state,o.state AS organization_state,
                o.policy_revision AS current_policy_revision
                FROM access_sessions s
                JOIN access_principals p ON p.principal_id=s.principal_id
                JOIN access_memberships m ON m.membership_id=s.membership_id
                JOIN access_organizations o ON o.organization_id=s.organization_id
                WHERE s.token_hash=?""", (_token_hash(access_token),)).fetchone()
            if (row is None or row["state"] != "active" or row["principal_state"] != "active"
                    or row["membership_state"] != "active" or row["organization_state"] != "active"
                    or _parse_timestamp(row["expires_at"]) <= self._now()
                    or row["policy_revision"] != row["current_policy_revision"]):
                raise DuomitError("UNAUTHENTICATED", "Access session is invalid or expired")
            bindings = self._active_bindings(row["membership_id"], row["organization_id"])
            active_references = tuple(item["binding_id"] for item in bindings)
            issued_references = tuple(json.loads(row["role_binding_references"]))
            if not bindings or active_references != issued_references:
                raise DuomitError("UNAUTHENTICATED", "Access session is invalid or expired")
            return AccessContext(
                row["deployment_id"], row["organization_id"], row["principal_id"],
                row["membership_id"], row["session_id"], row["display_name"],
                tuple(sorted(item["role"] for item in bindings)), active_references,
                row["policy_revision"], row["issued_at"], row["expires_at"],
            )

    def validate_csrf(self, access_token: str, csrf_token: str) -> AccessContext:
        context = self.authenticate(access_token)
        if not _valid_token(csrf_token):
            raise DuomitError("FORBIDDEN", "Request verification failed")
        with self._lock:
            row = self._db.execute(
                "SELECT csrf_hash FROM access_sessions WHERE session_id=?", (context.session_id,)
            ).fetchone()
        if row is None or not hmac.compare_digest(row["csrf_hash"], _token_hash(csrf_token)):
            raise DuomitError("FORBIDDEN", "Request verification failed")
        return context

    def renew_session(self, access_token: str, *, valid_seconds: int = 1800) -> AccessGrant:
        """Rotate the current session within its fixed reauthentication window."""
        require(type(valid_seconds) is int and 60 <= valid_seconds <= 1800,
                "Invalid renewal lifetime")
        now = self._now()
        with self._transaction():
            actor = self.authenticate(access_token)
            current = self._db.execute("""SELECT authentication_method,client_context,
                risk_context,renewal_deadline FROM access_sessions WHERE session_id=?""",
                (actor.session_id,)).fetchone()
            if current is None or not current["renewal_deadline"]:
                raise DuomitError("REAUTHENTICATION_REQUIRED",
                                  "Fresh login is required to continue")
            deadline = _parse_timestamp(current["renewal_deadline"])
            requested_expiry = now + timedelta(seconds=valid_seconds)
            expires = min(requested_expiry, deadline)
            if deadline <= now or (expires - now).total_seconds() < 60:
                raise DuomitError("REAUTHENTICATION_REQUIRED",
                                  "Fresh login is required to continue")
            bindings = self._active_bindings(actor.membership_id, actor.organization_id)
            references = tuple(row["binding_id"] for row in bindings)
            roles = tuple(sorted(row["role"] for row in bindings))
            access_token_new = secrets.token_urlsafe(32)
            csrf_token_new = secrets.token_urlsafe(32)
            session_id_new = uuid.uuid4().hex
            issued_at = _timestamp(now)
            expires_at = _timestamp(expires)
            self._db.execute(
                "UPDATE access_sessions SET state='revoked' WHERE session_id=?",
                (actor.session_id,),
            )
            self._db.execute("""INSERT INTO access_sessions
                (session_id,token_hash,csrf_hash,deployment_id,organization_id,
                 principal_id,membership_id,authentication_method,role_binding_references,
                 policy_revision,issued_at,expires_at,renewal_deadline,client_context,
                 risk_context,state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    session_id_new, _token_hash(access_token_new), _token_hash(csrf_token_new),
                    actor.deployment_id, actor.organization_id, actor.principal_id,
                    actor.membership_id, current["authentication_method"],
                    json.dumps(references), actor.policy_revision, issued_at, expires_at,
                    current["renewal_deadline"], current["client_context"],
                    current["risk_context"], "active",
                ))
            self._audit(
                "identity.session_renewed",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=session_id_new,
                details={"previous_session_id": actor.session_id,
                         "renewal_deadline": current["renewal_deadline"]},
                occurred_at=issued_at,
            )
            context = AccessContext(
                actor.deployment_id, actor.organization_id, actor.principal_id,
                actor.membership_id, session_id_new, actor.display_name, roles, references,
                actor.policy_revision, issued_at, expires_at,
            )
        return AccessGrant(access_token_new, csrf_token_new, context)

    @staticmethod
    def _require_administrator(context: AccessContext) -> None:
        if not context.is_administrator:
            raise DuomitError("FORBIDDEN", "Identity administration permission is required")

    def create_member(self, access_token: str, *, login_name: str, display_name: str,
                      password: str, roles: tuple[str, ...] = (ROLE_MEMBER,)) -> ProvisionedMember:
        login_name = _normalize_login(login_name)
        display_name = _display_name(display_name)
        roles = self._validate_roles(roles)
        salt, password_hash = self._password_record(password)
        now = _timestamp(self._now())
        principal_id = uuid.uuid4().hex
        membership_id = uuid.uuid4().hex
        try:
            with self._transaction():
                actor = self.authenticate(access_token)
                self._require_administrator(actor)
                self._db.execute("""INSERT INTO access_principals
                    VALUES (?,?,?,?,?,?,?,?,0,NULL,?)""",
                    (principal_id, login_name, display_name, _PASSWORD_SCHEME, salt,
                     password_hash, "active", 1, now))
                self._db.execute("INSERT INTO access_memberships VALUES (?,?,?,?,1,?)",
                                 (membership_id, actor.organization_id, principal_id, "active", now))
                self._insert_role_bindings(membership_id, actor.organization_id, roles)
                self._audit(
                    "identity.member_created",
                    organization_id=actor.organization_id,
                    actor_principal_id=actor.principal_id,
                    actor_membership_id=actor.membership_id,
                    subject_reference=membership_id,
                    details={"roles": list(roles)},
                    occurred_at=now,
                )
        except sqlite3.IntegrityError as exc:
            raise DuomitError("CONFLICT", "Login name is already in use") from exc
        return ProvisionedMember(principal_id, membership_id, actor.organization_id,
                                 login_name, display_name, roles)

    def create_invitation(self, access_token: str, *, login_name: str, display_name: str,
                          roles: tuple[str, ...] = (ROLE_MEMBER,),
                          valid_seconds: int = 259200) -> InvitationGrant:
        """Create a one-time invitation without choosing the employee's password."""
        login_name = _normalize_login(login_name)
        display_name = _display_name(display_name)
        roles = self._validate_roles(roles)
        require(type(valid_seconds) is int and 3600 <= valid_seconds <= 604800,
                "Invitation lifetime must be between one hour and seven days")
        now = self._now()
        created_at = _timestamp(now)
        expires_at = _timestamp(now + timedelta(seconds=valid_seconds))
        invitation_id = uuid.uuid4().hex
        activation_token = secrets.token_urlsafe(32)
        with self._transaction():
            actor = self.authenticate(access_token)
            self._require_administrator(actor)
            existing_principal = self._db.execute(
                "SELECT 1 FROM access_principals WHERE login_name=?", (login_name,)
            ).fetchone()
            if existing_principal is not None:
                raise DuomitError("CONFLICT", "Login name is already in use")
            active_invitation = self._db.execute("""SELECT 1 FROM access_invitations
                WHERE organization_id=? AND login_name=? AND state='pending' AND expires_at>?""",
                (actor.organization_id, login_name, created_at)).fetchone()
            if active_invitation is not None:
                raise DuomitError("CONFLICT", "An active invitation already exists")
            self._db.execute("""INSERT INTO access_invitations
                VALUES (?,?,?,?,?,?,'pending',?,?,?,?,NULL)""",
                (invitation_id, actor.organization_id, login_name, display_name,
                 json.dumps(roles), _token_hash(activation_token), actor.membership_id,
                 created_at, expires_at, None))
            self._audit(
                "identity.invitation_created",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=invitation_id,
                details={"roles": list(roles), "expires_at": expires_at},
                occurred_at=created_at,
            )
        return InvitationGrant(
            invitation_id, actor.organization_id, login_name, display_name, roles,
            activation_token, expires_at,
        )

    def accept_invitation(self, activation_token: str, *, password: str) -> ProvisionedMember:
        """Accept a valid invitation once and let the employee establish the password."""
        if not _valid_token(activation_token):
            raise DuomitError("INVITATION_INVALID", "Invitation is invalid or expired")
        salt, password_hash = self._password_record(password)
        now = self._now()
        accepted_at = _timestamp(now)
        principal_id = uuid.uuid4().hex
        membership_id = uuid.uuid4().hex
        try:
            with self._transaction():
                invitation = self._db.execute("""SELECT * FROM access_invitations
                    WHERE token_hash=?""", (_token_hash(activation_token),)).fetchone()
                if (invitation is None or invitation["state"] != "pending"
                        or _parse_timestamp(invitation["expires_at"]) <= now):
                    raise DuomitError("INVITATION_INVALID", "Invitation is invalid or expired")
                roles = tuple(json.loads(invitation["roles_json"]))
                self._validate_roles(roles)
                self._db.execute("""INSERT INTO access_principals
                    VALUES (?,?,?,?,?,?,?,?,0,NULL,?)""",
                    (principal_id, invitation["login_name"], invitation["display_name"],
                     _PASSWORD_SCHEME, salt, password_hash, "active", 1, accepted_at))
                self._db.execute("INSERT INTO access_memberships VALUES (?,?,?,?,1,?)",
                    (membership_id, invitation["organization_id"], principal_id,
                     "active", accepted_at))
                self._insert_role_bindings(
                    membership_id, invitation["organization_id"], roles
                )
                self._db.execute("""UPDATE access_invitations
                    SET state='accepted',accepted_at=?,accepted_membership_id=?
                    WHERE invitation_id=?""",
                    (accepted_at, membership_id, invitation["invitation_id"]))
                self._audit(
                    "identity.invitation_accepted",
                    organization_id=invitation["organization_id"],
                    actor_principal_id=principal_id,
                    actor_membership_id=membership_id,
                    subject_reference=invitation["invitation_id"],
                    details={"membership_id": membership_id},
                    occurred_at=accepted_at,
                )
        except sqlite3.IntegrityError as exc:
            raise DuomitError("CONFLICT", "Login name is already in use") from exc
        return ProvisionedMember(
            principal_id, membership_id, invitation["organization_id"],
            invitation["login_name"], invitation["display_name"], roles,
        )

    def list_invitations(self, access_token: str) -> list[dict]:
        actor = self.authenticate(access_token)
        self._require_administrator(actor)
        now = self._now()
        with self._lock:
            rows = self._db.execute("""SELECT invitation_id,login_name,display_name,
                roles_json,state,created_at,expires_at,accepted_at,accepted_membership_id
                FROM access_invitations WHERE organization_id=?
                ORDER BY created_at DESC,invitation_id""", (actor.organization_id,)).fetchall()
        result = []
        for row in rows:
            state = row["state"]
            if state == "pending" and _parse_timestamp(row["expires_at"]) <= now:
                state = "expired"
            result.append({
                "invitation_id": row["invitation_id"],
                "login_name": row["login_name"],
                "display_name": row["display_name"],
                "roles": json.loads(row["roles_json"]),
                "state": state,
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "accepted_at": row["accepted_at"],
                "accepted_membership_id": row["accepted_membership_id"],
            })
        return result

    def revoke_invitation(self, access_token: str, invitation_id: str) -> None:
        identifier(invitation_id)
        with self._transaction():
            actor = self.authenticate(access_token)
            self._require_administrator(actor)
            invitation = self._db.execute("""SELECT invitation_id,state FROM access_invitations
                WHERE invitation_id=? AND organization_id=?""",
                (invitation_id, actor.organization_id)).fetchone()
            if invitation is None:
                raise DuomitError("NOT_FOUND", "Invitation is not available")
            if invitation["state"] != "pending":
                raise DuomitError("CONFLICT", "Invitation can no longer be revoked")
            self._db.execute("UPDATE access_invitations SET state='revoked' WHERE invitation_id=?",
                             (invitation_id,))
            self._audit(
                "identity.invitation_revoked",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=invitation_id,
                details={"reason": "administrator_revoked"},
            )

    def reissue_invitation(self, access_token: str, invitation_id: str, *,
                           valid_seconds: int = 259200) -> InvitationGrant:
        identifier(invitation_id)
        require(type(valid_seconds) is int and 3600 <= valid_seconds <= 604800,
                "Invitation lifetime must be between one hour and seven days")
        now = self._now()
        created_at = _timestamp(now)
        expires_at = _timestamp(now + timedelta(seconds=valid_seconds))
        replacement_id = uuid.uuid4().hex
        activation_token = secrets.token_urlsafe(32)
        with self._transaction():
            actor = self.authenticate(access_token)
            self._require_administrator(actor)
            invitation = self._db.execute("""SELECT * FROM access_invitations
                WHERE invitation_id=? AND organization_id=?""",
                (invitation_id, actor.organization_id)).fetchone()
            if invitation is None:
                raise DuomitError("NOT_FOUND", "Invitation is not available")
            if invitation["state"] == "accepted":
                raise DuomitError("CONFLICT", "Accepted invitation cannot be reissued")
            active_replacement = self._db.execute("""SELECT 1 FROM access_invitations
                WHERE organization_id=? AND login_name=? AND invitation_id<>?
                AND state='pending' AND expires_at>?""",
                (actor.organization_id, invitation["login_name"], invitation_id,
                 created_at)).fetchone()
            if active_replacement is not None:
                raise DuomitError("CONFLICT", "An active invitation already exists")
            roles = tuple(json.loads(invitation["roles_json"]))
            self._validate_roles(roles)
            if invitation["state"] == "pending":
                self._db.execute(
                    "UPDATE access_invitations SET state='revoked' WHERE invitation_id=?",
                    (invitation_id,),
                )
            self._db.execute("""INSERT INTO access_invitations
                VALUES (?,?,?,?,?,?,'pending',?,?,?,?,NULL)""",
                (replacement_id, actor.organization_id, invitation["login_name"],
                 invitation["display_name"], json.dumps(roles),
                 _token_hash(activation_token), actor.membership_id, created_at,
                 expires_at, None))
            self._audit(
                "identity.invitation_reissued",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=replacement_id,
                details={"replaces_invitation_id": invitation_id,
                         "expires_at": expires_at},
                occurred_at=created_at,
            )
        return InvitationGrant(
            replacement_id, actor.organization_id, invitation["login_name"],
            invitation["display_name"], roles, activation_token, expires_at,
        )

    def account_summary(self, access_token: str) -> dict:
        actor = self.authenticate(access_token)
        with self._lock:
            principal = self._db.execute("""SELECT login_name,display_name,auth_revision
                FROM access_principals WHERE principal_id=?""",
                (actor.principal_id,)).fetchone()
        if principal is None:
            raise DuomitError("UNAUTHENTICATED", "Access session is invalid or expired")
        return {
            "organization_id": actor.organization_id,
            "principal_id": actor.principal_id,
            "membership_id": actor.membership_id,
            "login_name": principal["login_name"],
            "display_name": principal["display_name"],
            "roles": list(actor.roles),
            "auth_revision": principal["auth_revision"],
            "session_issued_at": actor.issued_at,
            "session_expires_at": actor.expires_at,
        }

    def change_password(self, access_token: str, *, current_password: str,
                        new_password: str) -> None:
        new_salt, new_hash = self._password_record(new_password)
        with self._transaction():
            actor = self.authenticate(access_token)
            principal = self._db.execute("SELECT * FROM access_principals WHERE principal_id=?",
                                         (actor.principal_id,)).fetchone()
            if principal is None:
                raise DuomitError("UNAUTHENTICATED", "Access session is invalid or expired")
            salt = base64.b64decode(principal["password_salt"], validate=True)
            expected = base64.b64decode(principal["password_hash"], validate=True)
            supplied = _derive_password(current_password, salt)
            if not hmac.compare_digest(supplied, expected):
                raise DuomitError("UNAUTHENTICATED", "Current password is invalid")
            if hmac.compare_digest(_derive_password(new_password, salt), expected):
                raise DuomitError("INVALID_CONTRACT", "New password must be different")
            self._db.execute("""UPDATE access_principals SET password_salt=?,password_hash=?,
                auth_revision=auth_revision+1,failed_attempts=0,locked_until=NULL
                WHERE principal_id=?""", (new_salt, new_hash, actor.principal_id))
            self._db.execute("""UPDATE access_sessions SET state='revoked'
                WHERE principal_id=? AND state='active'""", (actor.principal_id,))
            self._audit(
                "identity.password_changed",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=actor.principal_id,
                details={"revoked_all_sessions": True},
            )

    def list_sessions(self, access_token: str) -> list[dict]:
        """Return the caller's own sessions without exposing bearer credentials."""
        actor = self.authenticate(access_token)
        now = self._now()
        with self._lock:
            rows = self._db.execute("""SELECT session_id,client_context,risk_context,
                issued_at,expires_at,state FROM access_sessions
                WHERE organization_id=? AND principal_id=?
                ORDER BY issued_at DESC,session_id""",
                (actor.organization_id, actor.principal_id)).fetchall()
        result = []
        for row in rows:
            state = row["state"]
            if state == "active" and _parse_timestamp(row["expires_at"]) <= now:
                state = "expired"
            result.append({
                "session_id": row["session_id"],
                "client_context": row["client_context"],
                "risk_context": row["risk_context"],
                "issued_at": row["issued_at"],
                "expires_at": row["expires_at"],
                "state": state,
                "is_current": row["session_id"] == actor.session_id,
            })
        return result

    def revoke_session(self, access_token: str, session_id: str) -> bool:
        """Revoke one session owned by the caller; return whether it was current."""
        identifier(session_id)
        with self._transaction():
            actor = self.authenticate(access_token)
            target = self._db.execute("""SELECT session_id,state FROM access_sessions
                WHERE session_id=? AND organization_id=? AND principal_id=?""",
                (session_id, actor.organization_id, actor.principal_id)).fetchone()
            if target is None:
                raise DuomitError("NOT_FOUND", "Session is not available")
            is_current = session_id == actor.session_id
            if target["state"] == "active":
                self._db.execute(
                    "UPDATE access_sessions SET state='revoked' WHERE session_id=?",
                    (session_id,),
                )
                self._audit(
                    "identity.session_revoked",
                    organization_id=actor.organization_id,
                    actor_principal_id=actor.principal_id,
                    actor_membership_id=actor.membership_id,
                    subject_reference=session_id,
                    details={"reason": "account_session_management",
                             "current_session": is_current},
                )
            return is_current

    def list_members(self, access_token: str) -> list[dict]:
        actor = self.authenticate(access_token)
        self._require_administrator(actor)
        with self._lock:
            rows = self._db.execute("""SELECT m.membership_id,m.state,m.revision,
                p.principal_id,p.login_name,p.display_name,p.state AS principal_state
                FROM access_memberships m JOIN access_principals p
                ON p.principal_id=m.principal_id WHERE m.organization_id=?
                ORDER BY p.display_name,p.login_name""", (actor.organization_id,)).fetchall()
            result = []
            for row in rows:
                roles = self._db.execute("""SELECT role FROM access_role_bindings
                    WHERE membership_id=? AND state='active' ORDER BY role""",
                    (row["membership_id"],)).fetchall()
                result.append({
                    "membership_id": row["membership_id"],
                    "principal_id": row["principal_id"],
                    "login_name": row["login_name"],
                    "display_name": row["display_name"],
                    "membership_state": row["state"],
                    "principal_state": row["principal_state"],
                    "roles": [item["role"] for item in roles],
                    "revision": row["revision"],
                })
            return result

    def is_active_membership(self, organization_id: str, membership_id: str) -> bool:
        """Public identity capability used by other modules without sharing private tables."""
        reference = self.membership_reference(organization_id, membership_id)
        return bool(reference and reference["is_active"])

    def membership_reference(self, organization_id: str, membership_id: str) -> dict | None:
        """Return the minimal public member projection needed by other capabilities."""
        identifier(organization_id)
        identifier(membership_id)
        with self._lock:
            row = self._db.execute("""SELECT m.membership_id,m.state AS membership_state,
                p.display_name,p.state AS principal_state,o.state AS organization_state,
                EXISTS(SELECT 1 FROM access_role_bindings r
                    WHERE r.membership_id=m.membership_id
                    AND r.scope_type='organization' AND r.scope_id=m.organization_id
                    AND r.state='active') AS has_active_role
                FROM access_memberships m
                JOIN access_principals p ON p.principal_id=m.principal_id
                JOIN access_organizations o ON o.organization_id=m.organization_id
                WHERE m.organization_id=? AND m.membership_id=?""",
                (organization_id, membership_id)).fetchone()
        if row is None:
            return None
        is_active = (
            row["membership_state"] == "active"
            and row["principal_state"] == "active"
            and row["organization_state"] == "active"
            and bool(row["has_active_role"])
        )
        return {
            "membership_id": row["membership_id"],
            "display_name": row["display_name"],
            "is_active": is_active,
        }

    def set_membership_state(self, access_token: str, membership_id: str, state: str) -> None:
        identifier(membership_id)
        require(state in MEMBERSHIP_STATES, "Invalid membership state")
        with self._transaction():
            actor = self.authenticate(access_token)
            self._require_administrator(actor)
            if membership_id == actor.membership_id:
                raise DuomitError("FORBIDDEN", "An administrator cannot change their own membership here")
            row = self._db.execute("""SELECT membership_id,state FROM access_memberships
                WHERE membership_id=? AND organization_id=?""",
                (membership_id, actor.organization_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Membership is not available")
            owner_binding = self._db.execute("""SELECT 1 FROM access_role_bindings
                WHERE membership_id=? AND role=? AND state='active'""",
                (membership_id, ROLE_ORGANIZATION_OWNER)).fetchone()
            if owner_binding is not None:
                raise DuomitError(
                    "FORBIDDEN",
                    "Organization Owner membership requires the ownership governance flow",
                )
            allowed_transitions = {
                ("active", "suspended"),
                ("active", "removed"),
                ("suspended", "active"),
                ("suspended", "removed"),
            }
            require((row["state"], state) in allowed_transitions,
                    "Invalid membership state transition")
            self._db.execute("""UPDATE access_memberships SET state=?,revision=revision+1
                WHERE membership_id=?""", (state, membership_id))
            if state != "active":
                self._db.execute("""UPDATE access_sessions SET state='revoked'
                    WHERE membership_id=? AND state='active'""", (membership_id,))
            self._audit(
                "identity.membership_state_changed",
                organization_id=actor.organization_id,
                actor_principal_id=actor.principal_id,
                actor_membership_id=actor.membership_id,
                subject_reference=membership_id,
                details={"state": state},
            )

    def list_audit_events(self, access_token: str) -> list[dict]:
        actor = self.authenticate(access_token)
        self._require_administrator(actor)
        with self._lock:
            rows = self._db.execute("""SELECT * FROM access_audit_events
                WHERE organization_id=? ORDER BY rowid""", (actor.organization_id,)).fetchall()
        return [{
            "event_id": row["event_id"],
            "event_type": row["event_type"],
            "organization_id": row["organization_id"],
            "actor_principal_id": row["actor_principal_id"],
            "actor_membership_id": row["actor_membership_id"],
            "subject_reference": row["subject_reference"],
            "occurred_at": row["occurred_at"],
            "details": json.loads(row["details_json"]),
        } for row in rows]

    def logout(self, access_token: str) -> None:
        if not _valid_token(access_token):
            return
        with self._transaction():
            session = self._db.execute("""SELECT session_id,organization_id,principal_id,
                membership_id,state FROM access_sessions WHERE token_hash=?""",
                (_token_hash(access_token),)).fetchone()
            self._db.execute("UPDATE access_sessions SET state='revoked' WHERE token_hash=?",
                             (_token_hash(access_token),))
            if session is not None and session["state"] == "active":
                self._audit(
                    "identity.session_revoked",
                    organization_id=session["organization_id"],
                    actor_principal_id=session["principal_id"],
                    actor_membership_id=session["membership_id"],
                    subject_reference=session["session_id"],
                    details={"reason": "logout"},
                )
