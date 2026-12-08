"""Application role service: create/delete custom roles and assign roles to members.

How it splits work with "primary role":
- The **primary role** (`application_members.role`) is only admin / developer and decides
  administrative power
- **Custom roles** (qa / release-manager ...) are only used for business decisions such as
  step approval gates

`set_member_roles()` accepts both: passing `["developer", "qa"]` means "still a developer,
plus QA qualification". The primary role is derived from whether `admin` is included,
which avoids the UI showing "two role switches fighting each other".
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional
from ..core.constants import ROLE_NAME_RE
from ..core.logging import current_request_id, get_logger
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Conflict, NotFound

_log = get_logger("clearflight.services.roles")

ROLE_ADMIN = "admin"
ROLE_DEVELOPER = "developer"
BUILTIN = (ROLE_ADMIN, ROLE_DEVELOPER)

MAX_ROLES_PER_APP = 32


class RoleService:
    def __init__(self, repos: Optional[Repositories] = None, application_id: str = "default"):
        self.repos = repos or get_repositories()
        self.application_id = application_id or "default"

    # ------------------------------------------------------------ role definitions

    def list(self) -> List[Dict[str, Any]]:
        holders = self.repos.roles.roles_by_user(self.application_id)
        counts: Dict[str, int] = {}
        for roles in holders.values():
            for r in roles:
                counts[r] = counts.get(r, 0) + 1

        out: List[Dict[str, Any]] = []
        for row in self.repos.roles.list(self.application_id):
            item = dict(row)
            item["builtin"] = bool(item.get("builtin"))
            # Holder counts for built-in roles come from the primary role column, those for
            # custom roles from member_roles
            if item["builtin"]:
                item["holders"] = self.repos.members.count_by_role(
                    self.application_id, item["name"])
            else:
                item["holders"] = counts.get(item["name"], 0)
            out.append(item)
        return out

    def create(self, name: str, display: str = "", description: str = "",
               actor: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not ROLE_NAME_RE.match(name):
            raise BadRequest(
                "Role names must start with a lowercase letter and contain only lowercase "
                "letters / digits / _ / - (2-32 characters)")
        if name in BUILTIN:
            raise Conflict(f"{name} is a built-in role and cannot be created again")
        if self.repos.roles.get(self.application_id, name):
            raise Conflict(f"Role {name} already exists")
        if len(self.repos.roles.names(self.application_id)) >= MAX_ROLES_PER_APP:
            raise BadRequest(f"An application can have at most {MAX_ROLES_PER_APP} roles")

        self.repos.roles.create(self.application_id, name, display or name,
                                description or "", builtin=False, created_by=actor)
        _log.info("Application %s created role %s (%s)", self.application_id, name,
                  actor or "-")
        # `application_id` and `request_id` are not decoration: the column decides which
        # application's audit trail the row belongs to (a role lives in one application,
        # not in `default`), and the request id is what lets the middleware recognise
        # "this request is already described" instead of appending a second, path-shaped
        # row for the same write (BB-215-02).
        self.repos.audit.record(
            action="role.create", actor=actor or "system",
            application_id=self.application_id, request_id=current_request_id(),
            target_type="application_role", target_id=f"{self.application_id}/{name}",
            details={"application_id": self.application_id, "name": name,
                     "display": display or name})
        return self.repos.roles.get(self.application_id, name) or {}

    def delete(self, name: str, actor: str = "") -> None:
        name = (name or "").strip()
        row = self.repos.roles.get(self.application_id, name)
        if not row:
            raise NotFound(f"Role not found: {name}")
        if row.get("builtin"):
            raise Conflict(f"{name} is a built-in role and cannot be deleted")

        holders = self.repos.roles.count_holders(self.application_id, name)
        if holders:
            raise Conflict(
                f"{holders} members still hold this role, remove them before deleting",
                details={"role": name, "holders": holders})

        self.repos.roles.delete(self.application_id, name)
        _log.info("Application %s deleted role %s (%s)", self.application_id, name,
                  actor or "-")
        self.repos.audit.record(
            action="role.delete", actor=actor or "system",
            application_id=self.application_id, request_id=current_request_id(),
            target_type="application_role", target_id=f"{self.application_id}/{name}",
            details={"application_id": self.application_id, "name": name})

    # ------------------------------------------------------------ member roles

    def roles_of(self, user_id: str) -> List[str]:
        return self.repos.roles.roles_of(self.application_id, user_id)

    def set_member_roles(self, user_id: str, roles: Iterable[str],
                         actor: str = "") -> Dict[str, Any]:
        """Replace someone's whole role set.

        `roles` must contain at least one built-in role (admin / developer); otherwise the
        person is "a member without any base role" and later permission checks would fall
        into odd branches.
        """
        member = self.repos.members.get(self.application_id, user_id)
        if not member:
            raise NotFound("This user is not a member of this application")

        wanted = {str(r).strip() for r in (roles or []) if str(r).strip()}
        if not wanted:
            raise BadRequest("At least one role must be kept")
        unknown = wanted - set(self.repos.roles.names(self.application_id))
        if unknown:
            raise BadRequest(f"Unknown roles: {', '.join(sorted(unknown))}",
                             details={"unknown": sorted(unknown)})

        previous = member["role"]
        primary = ROLE_ADMIN if ROLE_ADMIN in wanted else ROLE_DEVELOPER
        # Granting admin is a privilege escalation: the audit trail must say so explicitly so
        # an operator can find every promotion at a glance instead of diffing two role lists.
        escalated = previous != ROLE_ADMIN and primary == ROLE_ADMIN
        if (previous == ROLE_ADMIN and primary != ROLE_ADMIN
                and self.repos.members.count_admins(self.application_id, user_id) == 0):
            raise Conflict("This is the last administrator of the application and cannot be "
                           "demoted")

        if previous != primary:
            self.repos.members.update_role(self.application_id, user_id, primary)
        # admin / developer are expressed by the primary role column, not duplicated into
        # member_roles
        self.repos.roles.set_roles(
            self.application_id, user_id, wanted - set(BUILTIN), granted_by=actor)

        final = self.repos.roles.roles_of(self.application_id, user_id)
        _log.info("Application %s set roles for member %s: %s (%s)",
                  self.application_id, user_id, ",".join(final) or "-", actor or "-")
        self.repos.audit.record(
            action="member.roles", actor=actor or "system",
            application_id=self.application_id, request_id=current_request_id(),
            target_type="application_member",
            target_id=f"{self.application_id}/{user_id}",
            details={"application_id": self.application_id, "user_id": user_id,
                     "previous": previous, "roles": final,
                     "escalated": escalated})
        return {"user_id": user_id, "roles": final}
