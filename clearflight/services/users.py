"""Users, application members and sessions.

**A role is not a property of a person, it is a property of "person x application".** Globally
there is only one "user" concept (account, password, disabled state), while permissions hang off
the membership: the same person can be admin in application A, developer in application B, and
not exist at all in application C (seeing no resources).

Two roles, with the boundary fixed here:

    admin      everything inside that application: add/remove members, change roles, cleanup,
               delete runs, plus all day-to-day operations
    developer  day-to-day operations: see everything, start releases/runs, cancel/rerun/submit
               inputs. Component definitions (bindings, default pipeline) and credentials are
               admin-only -- those write endpoints call check_app_admin

"Register", "invite", "create":

    register  Self-service account creation. The first application (default) makes them its
              admin -- otherwise a new account sees a blank page, without even the entry point
              to "create the first application" (creating one requires being admin somewhere)
    invite    An existing account is pulled in by an application's admin, with a role.
              **Only existing users can be invited**; no account creation on the side here,
              because that would mean someone else sets the password -- a security risk and a
              bad experience
    create    A system administrator creates the account itself on the accounts page, for
              people who cannot sign themselves up (service accounts, a colleague who is
              locked out). Same rule as invite: the password is set once, by a human, and
              handed over out of band

Authentication paths (highest priority first):

1. the `clearflight_session` cookie -- what the browser gets on the login page
2. `X-ClearFlight-Token: <session>` -- the same session token on a header, for deployments where a
   fronting gateway rewrites `Authorization` with its own credential
3. `Authorization: Bearer <session>` -- plain clients and scripts
4. `Authorization: Bearer <CLEARFLIGHT_AUTH_TOKEN>` -- the global operations token, equivalent to admin
   across tenants (kept so scripts/CI need not create a user first)
5. Nothing at all, and **the database has no users** -- anonymous = admin (zero-config)

Once the first user exists, the last path stops working automatically: no login means 401.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Conflict, Forbidden, NotFound, Unauthorized

ROLE_ADMIN = "admin"
ROLE_DEVELOPER = "developer"
ROLES = (ROLE_ADMIN, ROLE_DEVELOPER)


# Permission point -> allowed roles. Roles come from the membership of the "current
# application"; any operation not listed here only requires "logged in and a member of that
# application".
PERMS: Dict[str, tuple] = {
    "members.manage": (ROLE_ADMIN,),      # add/remove members, change roles in an application
    "system.cleanup": (ROLE_ADMIN,),      # purge run history, WAL checkpoint
    "runs.delete": (ROLE_ADMIN,),         # delete runs (along with log and artifact files)
}

SESSION_TTL = timedelta(days=7)

USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,31}$")
PASSWORD_MIN = 8
PASSWORD_MAX = 200
PBKDF2_ITERATIONS = 260_000

# The most common weak passwords. A complete dictionary is not the goal (that is the job of a
# password policy service), only the ones that are "obviously cracked at a glance" -- inside an
# internal tool 12345678 / password are still the two most common.
WEAK_PASSWORDS = {
    "12345678", "123456789", "1234567890", "password", "password1", "password123",
    "passw0rd", "qwerty123", "qwertyuiop", "abc12345", "admin123", "administrator",
    "iloveyou", "letmein1", "welcome1", "monkey123", "dragon123", "11111111",
    "00000000", "88888888", "a1234567", "1qaz2wsx", "zaq12wsx", "changeme",
}

# The application new users are added to on registration: the "team space" of this
# single-instance tool, where existing data also lives
DEFAULT_APP = "default"


def can(role: str, perm: str) -> bool:
    """Whether the role has a permission point. Unregistered points are allowed by default
    (being a member is enough)."""
    allowed = PERMS.get(perm)
    if allowed is None:
        return True
    return role in allowed


def require_perm(role: str, perm: str, what: str = "") -> None:
    if not can(role, perm):
        raise Forbidden(what or "The current role is not allowed to perform this operation",
                        details={"perm": perm, "role": role})


# ---------------------------------------------------------------- password


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = (stored or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters))
    except Exception:
        return False
    return hmac.compare_digest(got, expect)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _check_password(password: str, username: str = "") -> str:
    """Password strength: length plus three minimal anti-patterns.

    No "must contain upper/lower case + symbol" scheme: it pushes people toward `Passw0rd!`,
    which is both hard to remember and no safer. Here we only block shapes that a dictionary or
    credential-stuffing attack really breaks instantly.
    """
    password = password or ""
    if len(password) < PASSWORD_MIN:
        raise BadRequest(f"Password must be at least {PASSWORD_MIN} characters")
    if len(password) > PASSWORD_MAX:
        raise BadRequest(f"Password is at most {PASSWORD_MAX} characters")

    low = password.lower()
    if low in WEAK_PASSWORDS:
        raise BadRequest("Password is too common, choose another one")
    if password.isdigit():
        raise BadRequest("Password cannot be all digits")
    if len(set(password)) < 3:
        raise BadRequest("Password is too simple (too many repeated characters)")
    if username and username.strip() and username.strip().lower() in low:
        raise BadRequest("Password cannot contain the username")
    return password


def _check_username(username: str) -> str:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise BadRequest("Username may contain only letters, digits, dots, underscores and "
                         "hyphens (2-32 characters, starting with a letter or digit)")
    return username.lower()


def public(user: Optional[Dict[str, Any]], apps: Optional[List[Dict[str, Any]]] = None
           ) -> Optional[Dict[str, Any]]:
    """External projection: never carries password_hash, nor role (a role belongs to an
    application, not to a person).

    `apps` is the applications this person joined with their roles -- the frontend switcher in
    the top bar and the navigation visibility both rely on it.
    """
    if not user:
        return None
    out = {
        "id": user["id"],
        "username": user["username"],
        "display_name": user.get("display_name") or "",
        "disabled": bool(user.get("disabled")),
        # The one system-level boolean: whether this user can govern the platform-wide policy.
        # It is a different thing from apps[].role (the in-application role); neither is derived
        # from the other.
        "is_system_admin": bool(user.get("is_system_admin")),
        "created_at": user.get("created_at") or "",
        "updated_at": user.get("updated_at") or "",
        "last_login_at": user.get("last_login_at") or "",
    }
    if apps is not None:
        out["apps"] = [
            {"id": a["application_id"], "name": a.get("name") or a["application_id"],
             "role": a.get("role") or ROLE_DEVELOPER}
            for a in apps
        ]
    return out


class UserService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()

    # ---------------------------------------------------------------- queries

    def list(self, with_apps: bool = False) -> List[Dict[str, Any]]:
        """User directory (global). Used as the picker when "inviting an existing user".

        No roles: the same person has different roles in different applications, and writing a
        single role in a global list only misleads.

        `with_apps` adds "which applications this person belongs to" -- only for the accounts
        page (system administrators): for an ordinary application admin that is cross-tenant
        information (they would learn that someone belongs to another team's application).
        """
        users = self.repos.users.list()
        if not with_apps:
            return [public(u) for u in users]
        return [public(u, self.repos.members.list_for_user(u["id"])) for u in users]

    def get(self, user_id: str) -> Dict[str, Any]:
        user = self.repos.users.get(user_id)
        if not user:
            raise NotFound(f"User not found: {user_id}")
        return public(user, self.repos.members.list_for_user(user_id))

    def count(self) -> int:
        return self.repos.users.count()

    def has_users(self) -> bool:
        return self.repos.users.count() > 0

    def apps_of(self, user_id: str) -> List[Dict[str, Any]]:
        return self.repos.members.list_for_user(user_id)

    def app_role(self, user_id: str, app_id: str) -> str:
        """The user's role in that application; an empty string when not a member."""
        return self.repos.members.role_of(app_id, user_id)

    def can_create_app(self, user_id: str) -> bool:
        """The prerequisite for creating an application: being admin in some application.

        There is no system-level administrator concept here, so "can I create a new application"
        must be derived from "are you admin somewhere" -- otherwise yet another permission
        dimension outside applications would appear.
        """
        return self.repos.members.is_admin_anywhere(user_id)

    # ---------------------------------------------------------------- register / create

    def register(self, username: str, password: str, display_name: str = "",
                 user_agent: str = "") -> Dict[str, Any]:
        """Self-service registration: create the account + join the default application + log
        in directly.

        The role depends on "is this the first one": the first registrant is the admin of
        default (the team finally has an owner), later ones are developers. Otherwise anyone
        could register as an admin and "an administrator invites members" would lose its
        meaning -- escalation must be done on the members page by an existing administrator.
        """
        username = _check_username(username)
        _check_password(password, username)
        if self.repos.users.get_by_username(username):
            raise Conflict(f"Username already exists: {username}")
        if not self.repos.applications.get(DEFAULT_APP):
            # Rare: the database was cleaned by hand. Add a default, since registration should
            # not fail over a missing seed application
            self.repos.applications.create(DEFAULT_APP, DEFAULT_APP, created_by="system")

        # The first registrant is also the **system administrator**: the database had nobody,
        # so this person owns the platform. Later registrations are ordinary accounts, and
        # system-level rights can only be granted by an existing system administrator on the
        # members page. The decision is made atomically in the repository behind the
        # single-row `system_bootstrap` gate, so two concurrent registrations cannot both
        # read "no users yet" and both become admins.
        user_id = uuid.uuid4().hex[:12]
        password_hash = hash_password(password)
        created = self.repos.users.create_first(
            user_id, username, password_hash,
            display_name=(display_name or "").strip(), default_app_id=DEFAULT_APP)
        first_user = created["first_user"]
        if first_user:
            self.repos.audit.record(
                action="system_admin.bootstrap", actor="register",
                target_type="user", target_id=user_id,
                details={"username": username, "reason": "first registered account"},
            )
        return self.login(username, password, user_agent)

    def create(self, username: str, password: str, app_id: str = DEFAULT_APP,
               role: str = ROLE_DEVELOPER, display_name: str = "",
               created_by: str = "") -> Dict[str, Any]:
        """Administrator-created account (accounts page, system administrators only); it is
        immediately a member of the given application."""
        username = _check_username(username)
        _check_password(password, username)
        if role not in ROLES:
            raise BadRequest(f"role must be one of {' / '.join(ROLES)}")
        if self.repos.users.get_by_username(username):
            raise Conflict(f"Username already exists: {username}")
        if not self.repos.applications.get(app_id):
            raise NotFound(f"Application not found: {app_id}")

        user_id = uuid.uuid4().hex[:12]
        self.repos.users.create(user_id, username, hash_password(password),
                                display_name=(display_name or "").strip())
        self.repos.members.add(app_id, user_id, role, created_by=created_by or "system_admin")
        return self.get(user_id)

    # ---------------------------------------------------------------- account maintenance

    def update(self, user_id: str, *, display_name: Optional[str] = None,
               disabled: Optional[bool] = None, password: Optional[str] = None,
               actor: str = "") -> Dict[str, Any]:
        """Account-level update. **No roles** -- changing a role is an in-application matter
        handled by the members endpoint."""
        user = self.repos.users.get(user_id)
        if not user:
            raise NotFound(f"User not found: {user_id}")

        fields: Dict[str, Any] = {}
        if display_name is not None:
            fields["display_name"] = display_name.strip()
        if disabled is not None:
            if disabled and actor and user["username"] == actor.lower():
                raise Conflict("You cannot disable your own account")
            fields["disabled"] = 1 if disabled else 0
        if password is not None:
            _check_password(password, user["username"])
            fields["password_hash"] = hash_password(password)

        self.repos.users.update(user_id, **fields)
        # Password change / disable -> drop all of that user's sessions immediately
        if password is not None or disabled:
            self.repos.users.delete_user_sessions(user_id)
        return self.get(user_id)

    def set_system_admin(self, user_id: str, enabled: bool, *, actor: str = "",
                         actor_id: str = "", request_id: str = "",
                         client_ip: str = "") -> Dict[str, Any]:
        """Promote / demote a system administrator.

        Two hard constraints, both about "avoid locking yourself out":

        - You cannot demote yourself: one slip would close the only management entrance and
          only fixing the database could recover it; this also removes the "last person demotes
          themselves" scenario at the source
        - You cannot demote the last enabled system administrator: the system would lose its
          governance ability forever
        """
        user = self.repos.users.get(user_id)
        if not user:
            raise NotFound(f"User not found: {user_id}")

        if enabled:
            if user.get("disabled"):
                raise Conflict("A disabled account cannot be made a system administrator")
        else:
            if actor_id and user_id == actor_id:
                raise Conflict("You cannot demote yourself, ask another system administrator "
                               "to do it")
            if self.repos.users.count_system_admins(exclude_user_id=user_id) == 0:
                raise Conflict("The system needs at least one enabled system administrator, the "
                               "last one cannot be demoted")

        before = bool(user.get("is_system_admin"))
        if before != bool(enabled):
            self.repos.users.update(user_id, is_system_admin=bool(enabled))
            self.repos.audit.record(
                action="user.system_admin",
                actor=actor or "system",
                target_type="user",
                target_id=user_id,
                request_id=request_id,
                client_ip=client_ip or None,
                details={"username": user["username"], "previous": before,
                         "current": bool(enabled)},
            )
        return self.get(user_id)

    def delete(self, user_id: str, actor: str = "", force: bool = False) -> None:
        """Delete a global account (accounts page, system administrators only).

        Memberships are removed by the foreign key CASCADE. If this user is the only admin of
        some application, that application loses its manager -- so the default is to refuse and
        an explicit `--force` is required.
        """
        user = self.repos.users.get(user_id)
        if not user:
            raise NotFound(f"User not found: {user_id}")
        if actor and user["username"] == actor.lower():
            raise Conflict("You cannot delete your own account")
        if not force:
            stranded = [a for a in self.repos.members.list_for_user(user_id)
                        if a["role"] == ROLE_ADMIN
                        and self.repos.members.count_admins(a["application_id"], user_id) == 0]
            if stranded:
                names = ", ".join(a["name"] for a in stranded)
                raise Conflict(
                    f"This user is the only administrator of application {names}; nobody could "
                    f"manage it after deletion (pass force=true to delete anyway)")
        self.repos.users.delete(user_id)   # sessions and memberships are cleared by FK CASCADE

    # ---------------------------------------------------------------- application members

    def members(self, app_id: str) -> List[Dict[str, Any]]:
        if not self.repos.applications.get(app_id):
            raise NotFound(f"Application not found: {app_id}")
        extra = self.repos.roles.roles_by_user(app_id)
        return [
            {
                "user_id": m["user_id"],
                "username": m["username"],
                "display_name": m.get("display_name") or "",
                "role": m["role"],
                # Primary role first, custom roles after; the frontend renders chips from it
                "roles": [m["role"], *extra.get(m["user_id"], [])],
                "disabled": bool(m.get("disabled")),
                "created_at": m.get("created_at") or "",
                "created_by": m.get("created_by") or "",
                "last_login_at": m.get("last_login_at") or "",
            }
            for m in self.repos.members.list_for_app(app_id)
        ]

    def add_member(self, app_id: str, username: str, role: str = ROLE_DEVELOPER,
                   actor: str = "") -> Dict[str, Any]:
        """Add an **existing user** to the application. An unknown username is an error; no
        account is created on the side."""
        if role not in ROLES:
            raise BadRequest(f"role must be one of {' / '.join(ROLES)}")
        if not self.repos.applications.get(app_id):
            raise NotFound(f"Application not found: {app_id}")
        user = self.repos.users.get_by_username((username or "").strip())
        if not user:
            raise NotFound(f"User not found: {username} (have them register first, then invite)")
        if self.repos.members.get(app_id, user["id"]):
            raise Conflict(f"{user['username']} is already a member of this application")
        self.repos.members.add(app_id, user["id"], role, created_by=actor)
        return self.get(user["id"])

    def update_member(self, app_id: str, user_id: str, role: str,
                      actor: str = "") -> Dict[str, Any]:
        if role not in ROLES:
            raise BadRequest(f"role must be one of {' / '.join(ROLES)}")
        member = self.repos.members.get(app_id, user_id)
        if not member:
            raise NotFound("This user is not a member of this application")
        if (member["role"] == ROLE_ADMIN and role != ROLE_ADMIN
                and self.repos.members.count_admins(app_id, user_id) == 0):
            raise Conflict("This is the last administrator of the application and cannot be "
                           "demoted")
        self.repos.members.update_role(app_id, user_id, role)
        return self.get(user_id)

    def remove_member(self, app_id: str, user_id: str, actor: str = "",
                      actor_id: str = "") -> None:
        member = self.repos.members.get(app_id, user_id)
        if not member:
            raise NotFound("This user is not a member of this application")
        if actor_id and user_id == actor_id:
            raise Conflict("You cannot remove yourself from the application (ask another "
                           "administrator to do it)")
        if (member["role"] == ROLE_ADMIN
                and self.repos.members.count_admins(app_id, user_id) == 0):
            raise Conflict("This is the last administrator of the application and cannot be "
                           "removed")
        self.repos.members.remove(app_id, user_id)

    # ---------------------------------------------------------------- authentication

    def login(self, username: str, password: str, user_agent: str = "") -> Dict[str, Any]:
        user = self.repos.users.get_by_username((username or "").strip())
        # Report the same message for a missing user and a wrong password, to avoid account
        # enumeration
        if not user or not verify_password(password or "", user["password_hash"]):
            raise Unauthorized("Incorrect username or password")
        if user.get("disabled"):
            raise Forbidden("This account has been disabled")

        token = secrets.token_urlsafe(32)
        self.repos.users.create_session(
            _token_hash(token), user["id"],
            _iso(_now() + SESSION_TTL), user_agent or "")
        self.repos.users.touch_login(user["id"])
        self.repos.users.purge_expired(_iso(_now()))
        fresh = self.repos.users.get(user["id"])
        return {"token": token, "expires_in": int(SESSION_TTL.total_seconds()),
                "user": public(fresh, self.repos.members.list_for_user(user["id"]))}

    def logout(self, token: str) -> None:
        if token:
            self.repos.users.delete_session(_token_hash(token))

    def resolve(self, token: str) -> Optional[Dict[str, Any]]:
        """Find the person by session token; expired / disabled both return None (and the
        session is cleaned up on the way)."""
        if not token:
            return None
        th = _token_hash(token)
        sess = self.repos.users.get_session(th)
        if not sess:
            return None
        try:
            expires = datetime.fromisoformat(sess["expires_at"])
        except ValueError:
            expires = _now() - timedelta(seconds=1)
        if expires <= _now():
            self.repos.users.delete_session(th)
            return None
        user = self.repos.users.get(sess["user_id"])
        if not user or user.get("disabled"):
            self.repos.users.delete_session(th)
            return None
        self.repos.users.touch_session(th)
        return user

    def change_password(self, user_id: str, old_password: str, new_password: str) -> None:
        user = self.repos.users.get(user_id)
        if not user:
            raise NotFound("User not found")
        if not verify_password(old_password or "", user["password_hash"]):
            raise BadRequest("The current password is incorrect")
        _check_password(new_password, user["username"])
        self.repos.users.update(user_id, password_hash=hash_password(new_password))
        self.repos.users.delete_user_sessions(user_id)
