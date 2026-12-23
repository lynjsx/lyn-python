"""Granular RBAC & Permission Objects Engine for lyn-python (.lynpy).

Developers define Permission Objects anywhere in their app:
  1. JSX element tag:        `<div permission="tasks.delete">...</div>`
  2. JSX component tag:      `<BillingPanel permission="billing.view" />`
  3. Component / route dec:  `@permission("analytics.view", label="View Analytics", group="Analytics")`
  4. Top body or JSX flow:   `isAllowed("tasks.create")` / `is_allowed("tasks.create")`
  5. Programmatic registry:  `Permissions.define("reports.export", ...)`

Admins create Roles with granular Permission Object checkboxes, create User Groups, assign Roles
to User Groups, and add users to User Groups directly from `/_lyn/admin` (or via this API).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .auth import Auth, _request_box, _request_permissions
from ._dialects import id_column
from ._masking import message
from .db import Db

log = logging.getLogger("lyn")

_UNSET = object()
_PERM_KEY_RE = re.compile(r"[a-z0-9][a-z0-9._:*-]{0,188}")
_JSX_PERM_TAG_RE = re.compile(
    r"""<([A-Za-z][A-Za-z0-9_.:-]*)\b[^>]*?\bpermission\s*=\s*(?:"([^"]+)"|'([^']+)')""",
    re.DOTALL,
)
_CALL_ALLOWED_RE = re.compile(
    r"""(?:\b(?:isAllowed|is_allowed)|Permissions\.allowed)\s*\(\s*(?:'([^']+)'|"([^"]+)")""",
)
_PY_DEF_RE = re.compile(r"""^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(""", re.MULTILINE)
_JSX_RETURN_RE = re.compile(r"""return\s*\(?\s*<""", re.DOTALL)


@dataclass(frozen=True)
class Permission:
    """Metadata attached by `@permission(...)` to a component, page, endpoint, or RPC."""

    key: str
    label: str = ""
    group: str = ""
    description: str = ""
    fallback: str = ""
    enforce: bool = True

    def __post_init__(self) -> None:
        clean = str(self.key).strip()
        if not clean:
            raise ValueError("@permission key cannot be empty")
        object.__setattr__(self, "key", clean)


def permission(
    key: str,
    label: str = "",
    group: str = "",
    description: str = "",
    fallback: str = "",
    enforce: bool = True,
) -> Callable[[Any], Any]:
    """Declares and optionally enforces a granular Permission Object on a component, endpoint, or RPC.

    Repeatable: multiple `@permission(...)` decorators may be stacked on the same function.
    Set `enforce=False` to register the permission for `/_lyn/admin` discovery without blocking render.
    """
    meta = Permission(
        key=key,
        label=str(label),
        group=str(group),
        description=str(description),
        fallback=str(fallback),
        enforce=bool(enforce),
    )

    def decorator(fn: Any) -> Any:
        existing = list(getattr(fn, "_lyn_permissions", []))
        existing.append(meta)
        fn._lyn_permissions = existing
        return fn

    return decorator


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _whole(fn: Callable[..., Any]) -> Callable[..., Any]:
    """A change of roles or groups happens as a whole or not at all, with the checks before it: two saves at once leave
    the last one, and a refused one nothing."""

    @functools.wraps(fn)
    def run(cls: Any, *args: Any, **kwargs: Any) -> Any:
        cls.ensure_tables()  # (before: MySQL ends a transaction for it)
        try:
            with Db.connection().transaction(immediate=True):
                return fn(cls, *args, **kwargs)
        finally:
            cls.clear_cache()

    return run


class Permissions:
    TABLE_PERMISSIONS = "lyn_permission_objects"
    TABLE_ROLES = "lyn_roles"
    TABLE_ROLE_PERMISSIONS = "lyn_role_permissions"
    TABLE_GROUPS = "lyn_user_groups"
    TABLE_GROUP_MEMBERS = "lyn_user_group_members"
    TABLE_GROUP_ROLES = "lyn_group_roles"
    TABLE_USER_ROLES = "lyn_user_roles"

    _defined: dict[str, dict[str, str]] = {}
    _resolver: Callable[[Any], list[str]] | None = None
    _granted_override: list[str] | None = None
    _tables_ensured: bool = False

    @classmethod
    def define(
        cls,
        key: str,
        label: str = "",
        category: str = "",
        description: str = "",
    ) -> None:
        """Programmatically registers a named Permission Object for discovery in `/_lyn/admin`."""
        clean = cls.normalize_key(key)
        if not clean:
            raise ValueError("Permission key cannot be empty")
        cls._defined[clean] = {
            "key": clean,
            "label": label.strip() if label.strip() else cls.humanize_key(clean),
            "category": category.strip() if category.strip() else cls.category_of(clean),
            "description": description.strip(),
        }

    @classmethod
    def defined(cls) -> dict[str, dict[str, str]]:
        return dict(cls._defined)

    @classmethod
    def resolve_using(cls, resolver: Callable[[Any], list[str]] | None) -> None:
        """Sets a custom effective-permission resolver: `(user) -> list[str]`."""
        cls._resolver = resolver
        cls.clear_cache()

    @classmethod
    def grant(cls, permissions: list[str] | tuple[str, ...] | None) -> None:
        """Grants an explicit list of permission keys in memory: for this request only while one is handled, else for
        the whole process and every visitor (tests, simple setups).

        Pass `None` to restore normal DB / resolver evaluation.
        """
        keys = None if permissions is None else cls._normalize_list(list(permissions))
        box = _request_box.get()
        if box is not None:
            box["granted"] = keys
        else:
            cls._granted_override = keys
        cls.clear_cache()

    @classmethod
    def _granted(cls) -> list[str] | None:
        return (_request_box.get() or {}).get("granted", cls._granted_override)

    @classmethod
    def clear_cache(cls) -> None:
        """Forgets this request's answers. Nothing is kept between requests: a role taken away by another process
        must stop working here too."""
        cache = _request_permissions.get()
        if cache is not None:
            cache.clear()

    @classmethod
    def reset(cls) -> None:
        cls._defined = {}
        cls._resolver = None
        cls._granted_override = None
        cls.clear_cache()
        cls._tables_ensured = False

    @classmethod
    def allowed(cls, perm: str, user: Any = _UNSET) -> bool:
        """Returns True if the active (or specified) user holds `perm`.

        Supports OR expressions (`'tasks.edit|tasks.manage'` or `'a,b'`) and wildcards (`'*'`, `'tasks.*'`, `'billing:*'`).
        """
        wanted = cls.split_keys(str(perm or ""))
        if not wanted:
            return False
        effective = cls.effective_permissions(user)
        if not effective:
            return False
        for needle in wanted:
            for grant_key in effective:
                if cls.matches(grant_key, needle):
                    return True
        return False

    @classmethod
    def allowed_all(cls, permissions: list[str] | tuple[str, ...], user: Any = _UNSET) -> bool:
        """Returns True when the user holds ALL specified permissions."""
        if not permissions:
            return False
        return all(cls.allowed(str(p), user) for p in permissions)

    @classmethod
    def effective_permissions(cls, user: Any = _UNSET) -> list[str]:
        """Returns the sorted list of effective permission keys granted to `user` (defaults to `Auth.user()`)."""
        explicit_user = user is not _UNSET and user is not None
        granted = cls._granted()
        if granted is not None and not explicit_user:
            return list(granted)

        target = Auth.user() if (user is _UNSET or user is None) else user
        if cls._resolver is not None:
            return cls._normalize_list(list(cls._resolver(target) or []))
        if granted is not None:
            return list(granted)
        if target is None:
            return []

        cache = _request_permissions.get()
        cache_key = cls._user_cache_key(target) if cache is not None else None
        if cache is not None and cache_key is not None and cache_key in cache:
            return list(cache[cache_key])

        perms: list[str] = []
        if isinstance(target, dict) and isinstance(target.get("permissions"), (list, tuple, set)):
            for p in target["permissions"]:
                if isinstance(p, str) and p.strip():
                    perms.append(cls.normalize_key(p))

        if Db.has_connection() and cls.has_tables():
            role_ids = cls._user_role_ids(target)
            if role_ids:
                rows = Db.table(cls.TABLE_ROLE_PERMISSIONS).where_in("role_id", role_ids).get()
                for row in rows:
                    k = cls.normalize_key(str(row.get("permission_key") or ""))
                    if k:
                        perms.append(k)

        result = cls._normalize_list(perms)
        if cache is not None and cache_key is not None:
            cache[cache_key] = result
        return list(result)

    @classmethod
    def is_active(cls) -> bool:
        """True if RBAC tables exist or programmatic grants/resolvers/definitions are configured."""
        return (
            cls._resolver is not None
            or cls._granted() is not None
            or bool(cls._defined)
            or (Db.has_connection() and cls.has_tables())
        )

    @classmethod
    def has_tables(cls) -> bool:
        """False as well when the database can't be reached: nobody has the permissions of a role that can't be read."""
        try:
            return cls._tables_are_there()
        except Exception as exc:
            log.warning("The roles can't be read, so they give nobody a permission now: %s", message(exc))
            return False

    @classmethod
    def _tables_are_there(cls) -> bool:
        """(Raises when the database can't be reached: "there are no roles" would be a wrong answer.)"""
        return Db.has_connection() and Db.has_table(cls.TABLE_ROLES) and Db.has_table(cls.TABLE_ROLE_PERMISSIONS)

    @classmethod
    def ensure_tables(cls) -> None:
        """Creates the 7 RBAC tables cleanly (idempotent)."""
        if not Db.has_connection():
            raise RuntimeError(
                "No database connection configured. Connect a database via Db.connect() to manage roles and user groups."
            )
        if cls._tables_ensured and cls._tables_are_there():
            return

        # The types are SQLite's, so tables of older versions stay the same. MySQL can't index TEXT or give it a default.
        conn = Db.connection()
        mysql = conn.dialect == "mysql"
        pk = id_column(conn.dialect)
        key, text, ref = ("VARCHAR(191)", "VARCHAR(255)", "BIGINT") if mysql else ("TEXT", "TEXT", "INTEGER")
        tables = {
            cls.TABLE_PERMISSIONS: f"""
                perm_key {key} NOT NULL UNIQUE,
                label {text} NOT NULL DEFAULT '',
                category {text} NOT NULL DEFAULT 'General',
                description TEXT,
                is_custom INTEGER NOT NULL DEFAULT 1,
                created_at TEXT,
                updated_at TEXT""",
            cls.TABLE_ROLES: f"""
                slug {key} NOT NULL UNIQUE,
                name {text} NOT NULL,
                description TEXT,
                is_system INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at TEXT""",
            cls.TABLE_ROLE_PERMISSIONS: f"""
                role_id {ref} NOT NULL,
                permission_key {key} NOT NULL,
                UNIQUE(role_id, permission_key)""",
            cls.TABLE_GROUPS: f"""
                slug {key} NOT NULL UNIQUE,
                name {text} NOT NULL,
                description TEXT,
                created_at TEXT,
                updated_at TEXT""",
            cls.TABLE_GROUP_MEMBERS: f"""
                group_id {ref} NOT NULL,
                user_id {key} NOT NULL,
                UNIQUE(group_id, user_id)""",
            cls.TABLE_GROUP_ROLES: f"""
                group_id {ref} NOT NULL,
                role_id {ref} NOT NULL,
                UNIQUE(group_id, role_id)""",
            cls.TABLE_USER_ROLES: f"""
                user_id {key} NOT NULL,
                role_id {ref} NOT NULL,
                UNIQUE(user_id, role_id)""",
        }
        for table, columns in tables.items():
            # Looking first: PostgreSQL refuses even IF NOT EXISTS to an account that may not create tables
            if not conn.has_table(table):
                conn.execute(f"CREATE TABLE IF NOT EXISTS {conn.quote_ident(table)} (\n                id {pk},{columns}\n            )")
        cls._tables_ensured = not conn.in_transaction()  # (a rollback takes them away again)

    # -------------------------------------------------------------------------
    # Static Discovery of Permission Objects Across a Lyn Python Project

    @classmethod
    def discover_in_project(cls, project: Any) -> list[dict[str, Any]]:
        """Scans all `.lynpy` files, `@permission(...)` decorators, programmatic `Permissions.define()`
        calls, and DB custom permission objects to build the complete Permission Object catalog.
        """
        catalog: dict[str, dict[str, Any]] = {}

        def add(
            key: str,
            source: dict[str, Any],
            label: str = "",
            category: str = "",
            description: str = "",
            is_custom: bool = False,
        ) -> None:
            for single in cls.split_keys(key):
                if single not in catalog:
                    catalog[single] = {
                        "key": single,
                        "label": label if label else cls.humanize_key(single),
                        "category": category if category else cls.category_of(single),
                        "description": description,
                        "isCustom": is_custom,
                        "sources": [],
                    }
                else:
                    entry = catalog[single]
                    if label and entry["label"] == cls.humanize_key(single):
                        entry["label"] = label
                    if category and entry["category"] == cls.category_of(single):
                        entry["category"] = category
                    if description and not entry["description"]:
                        entry["description"] = description
                    if is_custom:
                        entry["isCustom"] = True
                sig = json.dumps(source, sort_keys=True)
                if not any(json.dumps(ex, sort_keys=True) == sig for ex in catalog[single]["sources"]):
                    catalog[single]["sources"].append(source)

        root_prefix = project.config.root.rstrip(os.sep) + os.sep

        def rel_path(p: str) -> str:
            return p[len(root_prefix) :] if p.startswith(root_prefix) else p

        # 1. Scan every `.lynpy` file in the project
        files = list(project.compiled_files.keys()) if getattr(project, "compiled_files", None) else []
        for abs_path in files:
            try:
                with open(abs_path, "r", encoding="utf-8") as fh:
                    code = fh.read()
            except OSError:
                continue
            if not code:
                continue
            rel = rel_path(abs_path)
            fn_map = cls._map_function_line_ranges(code)

            # 1a. JSX element / component tag attribute: <tag ... permission="key" ...>
            for m in _JSX_PERM_TAG_RE.finditer(code):
                offset = m.start()
                line = code.count("\n", 0, offset) + 1
                tag = m.group(1)
                val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
                is_comp = bool(tag and tag[0].isupper())
                enclosing = cls._enclosing_function_at_line(fn_map, line)
                add(
                    val,
                    {
                        "kind": "jsx_component" if is_comp else "jsx_tag",
                        "tag": f"<{tag} permission>",
                        "component": enclosing,
                        "file": rel,
                        "line": line,
                    },
                )

            # 1b. isAllowed('key') / is_allowed('key') / Permissions.allowed('key')
            for m in _CALL_ALLOWED_RE.finditer(code):
                offset = m.start()
                line = code.count("\n", 0, offset) + 1
                val = m.group(1) if m.group(1) is not None else (m.group(2) or "")
                enclosing = cls._enclosing_function_at_line(fn_map, line)
                kind = "jsx_flow" if cls._is_inside_jsx_return(code, offset) else "component_body"
                full = m.group(0)
                tag_lbl = (
                    "is_allowed()"
                    if "is_allowed" in full
                    else ("Permissions.allowed()" if "Permissions." in full else "isAllowed()")
                )
                add(
                    val,
                    {
                        "kind": kind,
                        "tag": tag_lbl,
                        "component": enclosing,
                        "file": rel,
                        "line": line,
                    },
                )

        # 2. Inspect compiled `@permission(...)` decorators on components & functions
        for abs_path, cf in (getattr(project, "compiled_files", None) or {}).items():
            rel = rel_path(abs_path)
            mod = project._modules.get(abs_path) if hasattr(project, "_modules") else None
            for comp in cf.components:
                perms = list(getattr(comp, "permissions", []) or [])
                if not perms and mod is not None:
                    fn_obj = getattr(mod, comp.name, None)
                    perms = list(getattr(fn_obj, "_lyn_permissions", []) or [])
                for p in perms:
                    add(
                        p.key,
                        {
                            "kind": "component_attr",
                            "tag": "@permission",
                            "component": comp.name,
                            "file": rel,
                            "line": int(comp.line),
                        },
                        label=p.label,
                        category=p.group,
                        description=p.description,
                    )
            for fn in cf.functions:
                perms = list(getattr(fn, "permissions", []) or [])
                if not perms and mod is not None:
                    fn_obj = getattr(mod, fn.name, None)
                    perms = list(getattr(fn_obj, "_lyn_permissions", []) or [])
                for p in perms:
                    add(
                        p.key,
                        {
                            "kind": "function_attr",
                            "tag": "@permission",
                            "component": fn.name,
                            "file": rel,
                            "line": int(fn.line),
                        },
                        label=p.label,
                        category=p.group,
                        description=p.description,
                    )

        # 3. Programmatic Permissions.define(...)
        for d in cls._defined.values():
            add(
                d["key"],
                {"kind": "defined", "tag": "Permissions.define()"},
                label=d["label"],
                category=d["category"],
                description=d["description"],
            )

        # 4. Custom DB-stored permission objects
        if cls.has_tables() and Db.has_table(cls.TABLE_PERMISSIONS):
            for row in Db.table(cls.TABLE_PERMISSIONS).order_by("perm_key", "asc").get():
                k = cls.normalize_key(str(row.get("perm_key") or ""))
                if not k:
                    continue
                add(
                    k,
                    {"kind": "custom", "tag": "Admin Custom"},
                    label=str(row.get("label") or ""),
                    category=str(row.get("category") or ""),
                    description=str(row.get("description") or ""),
                    is_custom=bool(row.get("is_custom", True)),
                )

        items = list(catalog.values())
        items.sort(key=lambda item: (item["category"].lower(), item["key"].lower()))
        return items

    # -------------------------------------------------------------------------
    # Admin CRUD: Permission Objects, Roles, User Groups, Members, Inspector

    @classmethod
    @_whole
    def save_custom_permission(
        cls,
        key: str,
        label: str = "",
        category: str = "",
        description: str = "",
    ) -> dict[str, Any]:
        clean = cls.normalize_key(key)
        if not clean or not _PERM_KEY_RE.fullmatch(clean):
            raise ValueError(
                f"Invalid permission key '{key}'. Use lowercase letters, numbers, dots, colons, underscores, or hyphens (e.g. 'tasks.delete')."
            )
        final_label = label.strip() if label.strip() else cls.humanize_key(clean)
        final_cat = category.strip() if category.strip() else cls.category_of(clean)
        final_desc = description.strip()

        existing = Db.table(cls.TABLE_PERMISSIONS).where("perm_key", clean).first()
        if existing is not None:
            Db.table(cls.TABLE_PERMISSIONS).where("id", int(existing["id"])).update(
                {
                    "label": final_label,
                    "category": final_cat,
                    "description": final_desc,
                    "updated_at": _now_str(),
                }
            )
        else:
            Db.table(cls.TABLE_PERMISSIONS).insert(
                {
                    "perm_key": clean,
                    "label": final_label,
                    "category": final_cat,
                    "description": final_desc,
                    "is_custom": 1,
                    "created_at": _now_str(),
                }
            )
        return {
            "key": clean,
            "label": final_label,
            "category": final_cat,
            "description": final_desc,
            "isCustom": True,
        }

    @classmethod
    @_whole
    def delete_custom_permission(cls, key: str) -> bool:
        clean = cls.normalize_key(key)
        if not clean:
            return False
        deleted = Db.table(cls.TABLE_PERMISSIONS).where("perm_key", clean).delete()
        Db.table(cls.TABLE_ROLE_PERMISSIONS).where("permission_key", clean).delete()
        return deleted > 0

    @classmethod
    def list_roles(cls) -> list[dict[str, Any]]:
        if not cls._tables_are_there():
            return []
        roles = Db.table(cls.TABLE_ROLES).order_by("name", "asc").get()
        rp_rows = Db.table(cls.TABLE_ROLE_PERMISSIONS).get()
        gr_rows = Db.table(cls.TABLE_GROUP_ROLES).get() if Db.has_table(cls.TABLE_GROUP_ROLES) else []
        there = set(cls._that_exist(cls.TABLE_GROUPS, [int(gr["group_id"]) for gr in gr_rows]))

        perms_by_role: dict[int, list[str]] = {}
        for rp in rp_rows:
            rid = int(rp["role_id"])
            perms_by_role.setdefault(rid, []).append(str(rp["permission_key"]))

        groups_by_role: dict[int, list[int]] = {}
        for gr in gr_rows:
            rid = int(gr["role_id"])
            if int(gr["group_id"]) in there:
                groups_by_role.setdefault(rid, []).append(int(gr["group_id"]))

        out: list[dict[str, Any]] = []
        for r in roles:
            rid = int(r["id"])
            perms = cls._normalize_list(perms_by_role.get(rid, []))
            gids = list(dict.fromkeys(groups_by_role.get(rid, [])))
            out.append(
                {
                    "id": rid,
                    "slug": str(r["slug"]),
                    "name": str(r["name"]),
                    "description": str(r.get("description") or ""),
                    "isSystem": bool(r.get("is_system")),
                    "permissions": perms,
                    "permissionCount": len(perms),
                    "groupIds": gids,
                    "groupCount": len(gids),
                }
            )
        return out

    @classmethod
    def get_role(cls, role_id: int) -> dict[str, Any] | None:
        target = int(role_id)
        for r in cls.list_roles():
            if r["id"] == target:
                return r
        return None

    @classmethod
    @_whole
    def create_role(
        cls,
        name: str,
        slug: str | None = None,
        description: str = "",
        permissions: list[str] | None = None,
        *,
        is_system: bool = False,
    ) -> dict[str, Any]:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Role name is required.")
        clean_slug = cls._new_slug(cls.TABLE_ROLES, slug, clean_name)
        if Db.table(cls.TABLE_ROLES).where("slug", clean_slug).first() is not None:
            raise ValueError(f"Role slug '{clean_slug}' already exists.")

        role_id = int(
            Db.table(cls.TABLE_ROLES).insert(
                {
                    "slug": clean_slug,
                    "name": clean_name,
                    "description": str(description).strip(),
                    "is_system": 1 if is_system else 0,
                    "created_at": _now_str(),
                }
            )
        )
        # What an older version stored for this id when there was no such role
        for table in (cls.TABLE_ROLE_PERMISSIONS, cls.TABLE_GROUP_ROLES, cls.TABLE_USER_ROLES):
            Db.table(table).where("role_id", role_id).delete()
        if permissions:
            cls.set_role_permissions(role_id, permissions)
        return cls.get_role(role_id) or {
            "id": role_id,
            "slug": clean_slug,
            "name": clean_name,
            "description": str(description).strip(),
            "permissions": cls._normalize_list(list(permissions or [])),
        }

    @classmethod
    @_whole
    def update_role(
        cls,
        role_id: int,
        name: str,
        description: str = "",
        permissions: list[str] | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        rid = int(role_id)
        existing = Db.table(cls.TABLE_ROLES).where("id", rid).first()
        if existing is None:
            raise ValueError(f"Role #{rid} not found.")
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Role name is required.")
        update: dict[str, Any] = {
            "name": clean_name,
            "description": str(description).strip(),
            "updated_at": _now_str(),
        }
        if slug is not None and str(slug).strip():
            clean_slug = cls._slugify(str(slug))
            clash = Db.table(cls.TABLE_ROLES).where("slug", clean_slug).first()
            if clash is not None and int(clash["id"]) != rid:
                raise ValueError(f"Role slug '{clean_slug}' is already in use.")
            update["slug"] = clean_slug
        Db.table(cls.TABLE_ROLES).where("id", rid).update(update)
        if permissions is not None:
            cls.set_role_permissions(rid, permissions)
        return cls.get_role(rid) or {}

    @classmethod
    def _need_roles(cls, ids: list[int]) -> None:
        """ValueError for a role that doesn't exist: the one that gets its id later would be given out unseen."""
        for rid in ids:
            if Db.table(cls.TABLE_ROLES).where("id", rid).lock_for_update().first() is None:
                raise ValueError(f"Role #{rid} not found.")

    @classmethod
    def _need_group(cls, gid: int) -> None:
        if Db.table(cls.TABLE_GROUPS).where("id", gid).lock_for_update().first() is None:
            raise ValueError(f"User group #{gid} not found.")

    @classmethod
    @_whole
    def set_role_permissions(cls, role_id: int, permission_keys: list[str]) -> list[str]:
        rid = int(role_id)
        cls._need_roles([rid])
        clean = cls._normalize_list(list(permission_keys))
        Db.table(cls.TABLE_ROLE_PERMISSIONS).where("role_id", rid).delete()
        for k in clean:
            Db.table(cls.TABLE_ROLE_PERMISSIONS).insert({"role_id": rid, "permission_key": k})
        return clean

    @classmethod
    @_whole
    def delete_role(cls, role_id: int) -> bool:
        rid = int(role_id)
        Db.table(cls.TABLE_ROLE_PERMISSIONS).where("role_id", rid).delete()
        Db.table(cls.TABLE_GROUP_ROLES).where("role_id", rid).delete()
        Db.table(cls.TABLE_USER_ROLES).where("role_id", rid).delete()
        deleted = Db.table(cls.TABLE_ROLES).where("id", rid).delete()
        return deleted > 0

    @classmethod
    def list_user_groups(cls) -> list[dict[str, Any]]:
        if not Db.has_connection() or not Db.has_table(cls.TABLE_GROUPS):
            return []
        groups = Db.table(cls.TABLE_GROUPS).order_by("name", "asc").get()
        gr_rows = Db.table(cls.TABLE_GROUP_ROLES).get() if Db.has_table(cls.TABLE_GROUP_ROLES) else []
        gm_rows = Db.table(cls.TABLE_GROUP_MEMBERS).get() if Db.has_table(cls.TABLE_GROUP_MEMBERS) else []

        roles_by_id = {r["id"]: r for r in cls.list_roles()}

        role_ids_by_group: dict[int, list[int]] = {}
        for gr in gr_rows:
            role_ids_by_group.setdefault(int(gr["group_id"]), []).append(int(gr["role_id"]))

        members_by_group: dict[int, list[str]] = {}
        for gm in gm_rows:
            members_by_group.setdefault(int(gm["group_id"]), []).append(str(gm["user_id"]))

        out: list[dict[str, Any]] = []
        for g in groups:
            gid = int(g["id"])
            rids = [rid for rid in dict.fromkeys(role_ids_by_group.get(gid, [])) if rid in roles_by_id]
            mids = list(dict.fromkeys(members_by_group.get(gid, [])))
            role_objs: list[dict[str, Any]] = []
            eff_perms: list[str] = []
            for rid in rids:
                r = roles_by_id[rid]
                role_objs.append({"id": r["id"], "slug": r["slug"], "name": r["name"], "permissionCount": r["permissionCount"]})
                eff_perms.extend(r["permissions"])
            out.append(
                {
                    "id": gid,
                    "slug": str(g["slug"]),
                    "name": str(g["name"]),
                    "description": str(g.get("description") or ""),
                    "roleIds": rids,
                    "roles": role_objs,
                    "memberIds": mids,
                    "memberCount": len(mids),
                    "effectivePermissions": cls._normalize_list(eff_perms),
                }
            )
        return out

    @classmethod
    def get_user_group(cls, group_id: int) -> dict[str, Any] | None:
        target = int(group_id)
        for g in cls.list_user_groups():
            if g["id"] == target:
                return g
        return None

    @classmethod
    @_whole
    def create_user_group(
        cls,
        name: str,
        slug: str | None = None,
        description: str = "",
        role_ids: list[int | str] | None = None,
        member_ids: list[int | str] | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("User group name is required.")
        clean_slug = cls._new_slug(cls.TABLE_GROUPS, slug, clean_name)
        if Db.table(cls.TABLE_GROUPS).where("slug", clean_slug).first() is not None:
            raise ValueError(f"User group slug '{clean_slug}' already exists.")

        gid = int(
            Db.table(cls.TABLE_GROUPS).insert(
                {
                    "slug": clean_slug,
                    "name": clean_name,
                    "description": str(description).strip(),
                    "created_at": _now_str(),
                }
            )
        )
        for table in (cls.TABLE_GROUP_ROLES, cls.TABLE_GROUP_MEMBERS):  # (as for a role)
            Db.table(table).where("group_id", gid).delete()
        if role_ids:
            cls.set_group_roles(gid, role_ids)
        if member_ids:
            cls.set_group_members(gid, member_ids)
        return cls.get_user_group(gid) or {"id": gid, "slug": clean_slug, "name": clean_name}

    @classmethod
    @_whole
    def update_user_group(
        cls,
        group_id: int,
        name: str,
        description: str = "",
        role_ids: list[int | str] | None = None,
        member_ids: list[int | str] | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        gid = int(group_id)
        existing = Db.table(cls.TABLE_GROUPS).where("id", gid).first()
        if existing is None:
            raise ValueError(f"User group #{gid} not found.")
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("User group name is required.")
        update: dict[str, Any] = {
            "name": clean_name,
            "description": str(description).strip(),
            "updated_at": _now_str(),
        }
        if slug is not None and str(slug).strip():
            clean_slug = cls._slugify(str(slug))
            clash = Db.table(cls.TABLE_GROUPS).where("slug", clean_slug).first()
            if clash is not None and int(clash["id"]) != gid:
                raise ValueError(f"User group slug '{clean_slug}' is already in use.")
            update["slug"] = clean_slug
        Db.table(cls.TABLE_GROUPS).where("id", gid).update(update)
        if role_ids is not None:
            cls.set_group_roles(gid, role_ids)
        if member_ids is not None:
            cls.set_group_members(gid, member_ids)
        return cls.get_user_group(gid) or {}

    @classmethod
    @_whole
    def set_group_roles(cls, group_id: int, role_ids: list[int | str]) -> list[int]:
        gid = int(group_id)
        clean: list[int] = []
        for r in role_ids:
            try:
                rv = int(r)
            except (TypeError, ValueError):
                continue
            if rv > 0 and rv not in clean:
                clean.append(rv)
        cls._need_group(gid)
        cls._need_roles(clean)
        Db.table(cls.TABLE_GROUP_ROLES).where("group_id", gid).delete()
        for rid in clean:
            Db.table(cls.TABLE_GROUP_ROLES).insert({"group_id": gid, "role_id": rid})
        return clean

    @classmethod
    @_whole
    def set_group_members(cls, group_id: int, member_ids: list[int | str]) -> list[str]:
        gid = int(group_id)
        clean: list[str] = []
        for m in member_ids:
            val = str(m).strip()
            if val and val not in clean:
                clean.append(val)
        cls._need_group(gid)
        Db.table(cls.TABLE_GROUP_MEMBERS).where("group_id", gid).delete()
        for uid in clean:
            Db.table(cls.TABLE_GROUP_MEMBERS).insert({"group_id": gid, "user_id": uid})
        return clean

    @classmethod
    @_whole
    def set_user_roles(cls, user_id: int | str, role_ids: list[int | str]) -> list[int]:
        uid_str = str(user_id).strip()
        clean: list[int] = []
        for r in role_ids:
            try:
                rv = int(r)
            except (TypeError, ValueError):
                continue
            if rv > 0 and rv not in clean:
                clean.append(rv)
        cls._need_roles(clean)
        Db.table(cls.TABLE_USER_ROLES).where("user_id", uid_str).delete()
        for rid in clean:
            Db.table(cls.TABLE_USER_ROLES).insert({"user_id": uid_str, "role_id": rid})
        return clean

    @classmethod
    @_whole
    def delete_user_group(cls, group_id: int) -> bool:
        gid = int(group_id)
        Db.table(cls.TABLE_GROUP_ROLES).where("group_id", gid).delete()
        Db.table(cls.TABLE_GROUP_MEMBERS).where("group_id", gid).delete()
        deleted = Db.table(cls.TABLE_GROUPS).where("id", gid).delete()
        return deleted > 0

    @classmethod
    def inspect_user(cls, user_id: int | str) -> dict[str, Any]:
        """Inspects a user's User Groups, effective Roles (with source), and Effective Permissions. (An id without a
        row in the users table is inspected too: an app may keep its users elsewhere and give them groups here.)"""
        user = Auth.account(user_id) or {Auth.id_column(): user_id}

        uid_str = str(user_id)
        groups: list[dict[str, Any]] = []
        role_sources: dict[int, list[str]] = {}
        all_roles = {r["id"]: r for r in cls.list_roles()}

        for g in cls.list_user_groups():
            if uid_str in g["memberIds"]:
                groups.append({"id": g["id"], "slug": g["slug"], "name": g["name"]})
                for rid in g["roleIds"]:
                    role_sources.setdefault(rid, []).append(f"group: {g['name']}")

        if Db.has_connection() and Db.has_table(cls.TABLE_USER_ROLES):
            for ur in Db.table(cls.TABLE_USER_ROLES).where("user_id", uid_str).get():
                role_sources.setdefault(int(ur["role_id"]), []).append("direct assignment")

        direct_slug = str(user.get("role") or "").strip().lower()
        if direct_slug:
            for rid, r in all_roles.items():
                if r["slug"].lower() == direct_slug:
                    role_sources.setdefault(rid, []).append(f"user.role ({direct_slug})")

        effective_roles: list[dict[str, Any]] = []
        for rid, sources in role_sources.items():
            if rid in all_roles:
                r = all_roles[rid]
                effective_roles.append(
                    {
                        "id": rid,
                        "slug": r["slug"],
                        "name": r["name"],
                        "sources": list(dict.fromkeys(sources)),
                        "permissions": r["permissions"],
                    }
                )

        return {
            "user": user,
            "groups": groups,
            "roles": effective_roles,
            "permissions": cls.effective_permissions(user),
        }

    # -------------------------------------------------------------------------
    # Matching & Normalization Internals

    @classmethod
    def _user_role_ids(cls, user: Any) -> list[int]:
        role_ids: list[int] = []
        id_col = Auth.id_column()
        if isinstance(user, dict):
            uid = user.get(id_col, user.get("id", user.get("sub")))
            role_slug = user.get("role")
        else:
            uid = getattr(user, id_col, getattr(user, "id", None))
            role_slug = getattr(user, "role", None)

        if uid is not None and isinstance(uid, (int, str)) and str(uid) != "":
            uid_str = str(uid)
            if Db.has_table(cls.TABLE_GROUP_MEMBERS) and Db.has_table(cls.TABLE_GROUP_ROLES):
                group_ids = [
                    int(r["group_id"])
                    for r in Db.table(cls.TABLE_GROUP_MEMBERS).where("user_id", uid_str).get()
                ]
                group_ids = cls._that_exist(cls.TABLE_GROUPS, group_ids)
                if group_ids:
                    for gr in Db.table(cls.TABLE_GROUP_ROLES).where_in("group_id", group_ids).get():
                        role_ids.append(int(gr["role_id"]))
            if Db.has_table(cls.TABLE_USER_ROLES):
                for ur in Db.table(cls.TABLE_USER_ROLES).where("user_id", uid_str).get():
                    role_ids.append(int(ur["role_id"]))
        role_ids = cls._that_exist(cls.TABLE_ROLES, role_ids)

        if isinstance(role_slug, str) and role_slug.strip():
            row = Db.table(cls.TABLE_ROLES).where("slug", role_slug.strip().lower()).first()
            if row is not None:
                role_ids.append(int(row["id"]))

        return list(dict.fromkeys(role_ids))

    @classmethod
    def _that_exist(cls, table: str, ids: list[int]) -> list[int]:
        """The ids that have a row. Older versions stored any id, and one that isn't listed gives nobody a permission."""
        if not ids or not Db.has_table(table):
            return []
        return [int(r["id"]) for r in Db.table(table).where_in("id", list(dict.fromkeys(ids))).get()]

    @classmethod
    def _user_cache_key(cls, user: Any) -> str | None:
        if isinstance(user, dict):
            id_col = Auth.id_column()
            uid = user.get(id_col, user.get("id", user.get("sub")))
            role = user.get("role", "")
            extra_perms = user.get("permissions")
            if uid is not None and isinstance(uid, (int, str)):
                suffix = f"|p:{','.join(sorted(str(x) for x in extra_perms))}" if isinstance(extra_perms, (list, tuple, set)) else ""
                return f"u:{uid}|r:{role}{suffix}"
        return None

    @classmethod
    def matches(cls, granted: str, needed: str) -> bool:
        g = cls.normalize_key(granted)
        n = cls.normalize_key(needed)
        if not g or not n:
            return False
        if g == "*" or g == n:
            return True
        if g.endswith(".*"):
            return n.startswith(g[:-1])
        if g.endswith(":*"):
            return n.startswith(g[:-1])
        return False

    @classmethod
    def split_keys(cls, raw: str) -> list[str]:
        parts = re.split(r"[|,]+", str(raw or ""))
        out: list[str] = []
        for p in parts:
            clean = cls.normalize_key(p)
            if clean and clean not in out:
                out.append(clean)
        return out

    @staticmethod
    def normalize_key(key: str) -> str:
        return str(key or "").strip().lower()

    @classmethod
    def _normalize_list(cls, items: list[Any]) -> list[str]:
        out: set[str] = set()
        for item in items:
            if not isinstance(item, str):
                continue
            k = cls.normalize_key(item)
            if k:
                out.add(k)
        return sorted(out)

    @classmethod
    def category_of(cls, key: str) -> str:
        if key == "*":
            return "System"
        for sep in (".", ":"):
            pos = key.find(sep)
            if pos > 0:
                return cls._humanize_word(key[:pos])
        return "General"

    @classmethod
    def humanize_key(cls, key: str) -> str:
        if key == "*":
            return "Full Access (All Permissions)"
        parts = re.split(r"[.:]+", key)
        return " — ".join(cls._humanize_word(p) for p in parts)

    @staticmethod
    def _humanize_word(word: str) -> str:
        clean = re.sub(r"([a-z])([A-Z])", r"\1 \2", word)
        clean = clean.replace("_", " ").replace("-", " ")
        return " ".join(w.capitalize() for w in clean.split())

    @classmethod
    def _new_slug(cls, table: str, slug: str | None, name: str) -> str:
        """The slug asked for, or one from the name. Names without a Latin letter or digit all give "custom": those
        after the first are numbered, so that a second role in Japanese can be made."""
        slug = str(slug or "").strip()
        found = cls._slugify(slug or name)
        if slug or found != "custom" or "custom" in name.lower():
            return found
        number = 1
        while Db.table(table).where("slug", found).first() is not None:
            number += 1
            found = f"custom_{number}"
        return found

    @staticmethod
    def _slugify(text: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", str(text)).strip("_").lower()
        return slug or "custom"

    @staticmethod
    def _map_function_line_ranges(code: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in _PY_DEF_RE.finditer(code):
            line = code.count("\n", 0, m.start()) + 1
            out.append({"name": m.group(1), "line": line})
        return out

    @staticmethod
    def _enclosing_function_at_line(fn_map: list[dict[str, Any]], line: int) -> str:
        current = ""
        for fn in fn_map:
            if fn["line"] <= line:
                current = fn["name"]
            else:
                break
        return current

    @staticmethod
    def _is_inside_jsx_return(code: str, offset: int) -> bool:
        prefix = code[:offset]
        last_return = prefix.rfind("return")
        if last_return == -1:
            return False
        after = prefix[last_return:]
        return bool(_JSX_RETURN_RE.search(after))


def is_allowed(perm: str, user: Any = _UNSET) -> bool:
    """Returns True when the current (or given) user holds the granular Permission Object `perm`.

    Supports OR expressions (`'tasks.edit|tasks.manage'`) and wildcards (`'*'`, `'tasks.*'`).
    """
    return Permissions.allowed(perm, user)


def isAllowed(perm: str, user: Any = _UNSET) -> bool:
    """CamelCase alias for `is_allowed()` so components can call either form naturally."""
    return Permissions.allowed(perm, user)


__all__ = [
    "Permission",
    "Permissions",
    "permission",
    "is_allowed",
    "isAllowed",
]
