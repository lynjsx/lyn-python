"""Marks HTTP endpoints (@route), server functions (RPC), or plain .lynpy functions
for discovery by the built-in `/_lyn/admin` Application Admin Console, with grouping
and typed UI rendering.

    @admin(group="Users", type=Admin.TABLE, title="All Users")
    @route("/api/admin/users")
    def list_admin_users(search: str = ""): ...

    @admin(
        group="Users",
        type=Admin.FORM,
        title="Create User",
        fields={"role": {"type": "select", "options": ["admin", "member"]}},
    )
    @auth("admin")
    def create_admin_user(name: str, email: str, role: str = "member"): ...

Programmatic registration and group metadata:

    Admin.group("Users", icon="users", order=10, description="Manage accounts and roles")
    Admin.register("flush_cache", lambda: Cache.flush(), group="System", type=Admin.ACTION, danger=True)
"""

from __future__ import annotations

from typing import Any, Callable


class Admin:
    TABLE = "table"
    STATS = "stats"
    FORM = "form"
    ACTION = "action"
    LOG = "log"
    DETAIL = "detail"
    CHART = "chart"
    IMPORT = "import"
    CUSTOM = "custom"

    TYPES: tuple[str, ...] = (
        TABLE,
        STATS,
        FORM,
        ACTION,
        LOG,
        DETAIL,
        CHART,
        IMPORT,
        CUSTOM,
    )

    _groups: dict[str, dict[str, Any]] = {}
    _registered: dict[str, dict[str, Any]] = {}

    def __init__(
        self,
        group: str = "General",
        type: str = ACTION,
        title: str | None = None,
        description: str = "",
        icon: str = "",
        order: int = 100,
        group_order: int | None = None,
        ability: str | None = None,
        fields: dict[str, dict[str, Any]] | None = None,
        columns: list[str] | tuple[str, ...] | None = None,
        confirm: str | None = None,
        danger: bool = False,
        auto_load: bool | None = None,
        submit_label: str | None = None,
        hidden: bool = False,
    ) -> None:
        clean_group = str(group).strip()
        self.group: str = clean_group if clean_group else "General"
        norm_type = str(type).strip().lower()
        if norm_type not in self.TYPES:
            raise ValueError(f"Invalid @admin type '{type}'. Expected one of: {', '.join(self.TYPES)}")
        self.type: str = norm_type
        self.title: str | None = title
        self.description: str = str(description or "")
        self.icon: str = str(icon or "")
        self.order: int = int(order)
        self.group_order: int | None = int(group_order) if group_order is not None else None
        self.ability: str | None = str(ability).strip() if ability is not None and str(ability).strip() else None
        self.fields: dict[str, dict[str, Any]] = dict(fields or {})
        self.columns: list[str] = [str(c) for c in (columns or [])]
        self.confirm: str | None = str(confirm) if confirm is not None and str(confirm) != "" else None
        self.danger: bool = bool(danger)
        self.auto_load: bool | None = bool(auto_load) if auto_load is not None else None
        self.submit_label: str | None = str(submit_label) if submit_label is not None else None
        self.hidden: bool = bool(hidden)

    def __call__(self, fn: Any) -> Any:
        """Allows using `@Admin(...)` directly as a decorator in addition to `@admin(...)`."""
        fn._lyn_admin = self
        return fn

    @classmethod
    def group(
        cls,
        name: str,
        icon: str = "",
        order: int = 100,
        description: str = "",
    ) -> None:
        """Configures display metadata (SVG icon, tab order, description) for a group tab in `/_lyn/admin`."""
        clean = str(name).strip()
        if not clean:
            raise ValueError("Admin group name cannot be empty")
        cls._groups[clean.lower()] = {
            "name": clean,
            "icon": str(icon or ""),
            "order": int(order),
            "description": str(description or ""),
        }

    @classmethod
    def register(
        cls,
        id: str,
        handler: Callable[..., Any],
        group: str = "General",
        type: str = ACTION,
        title: str | None = None,
        description: str = "",
        icon: str = "",
        order: int = 100,
        group_order: int | None = None,
        ability: str | None = None,
        fields: dict[str, dict[str, Any]] | None = None,
        columns: list[str] | tuple[str, ...] | None = None,
        confirm: str | None = None,
        danger: bool = False,
        auto_load: bool | None = None,
        submit_label: str | None = None,
    ) -> None:
        """Programmatically registers any Python callable as an admin item in `/_lyn/admin`."""
        clean_id = str(id).strip()
        if not clean_id:
            raise ValueError("Admin item id cannot be empty")
        if not callable(handler):
            raise ValueError("Admin handler must be callable")
        cls._registered[clean_id] = {
            "id": clean_id,
            "handler": handler,
            "meta": cls(
                group=group,
                type=type,
                title=title,
                description=description,
                icon=icon,
                order=order,
                group_order=group_order,
                ability=ability,
                fields=fields,
                columns=columns,
                confirm=confirm,
                danger=danger,
                auto_load=auto_load,
                submit_label=submit_label,
            ),
        }

    @classmethod
    def groups(cls) -> dict[str, dict[str, Any]]:
        return dict(cls._groups)

    @classmethod
    def registered(cls) -> dict[str, dict[str, Any]]:
        return dict(cls._registered)

    @classmethod
    def reset(cls) -> None:
        """Clears programmatically registered groups and handlers (for tests)."""
        cls._groups = {}
        cls._registered = {}

    @classmethod
    def default_auto_load(cls, type_name: str) -> bool:
        """Whether a given renderer type auto-loads by default when it has no required inputs."""
        return type_name in (cls.TABLE, cls.STATS, cls.LOG, cls.DETAIL, cls.CHART)


def admin(
    group: Any = "General",
    type: str = Admin.ACTION,
    title: str | None = None,
    description: str = "",
    icon: str = "",
    order: int = 100,
    group_order: int | None = None,
    ability: str | None = None,
    fields: dict[str, dict[str, Any]] | None = None,
    columns: list[str] | tuple[str, ...] | None = None,
    confirm: str | None = None,
    danger: bool = False,
    auto_load: bool | None = None,
    submit_label: str | None = None,
    hidden: bool = False,
) -> Any:
    """Decorator marking a `@route` endpoint, RPC server function, or admin-only `.lynpy` function
    for discovery and typed rendering in `/_lyn/admin`.
    """
    if callable(group):
        fn = group
        fn._lyn_admin = Admin()
        return fn

    meta = Admin(
        group=group,
        type=type,
        title=title,
        description=description,
        icon=icon,
        order=order,
        group_order=group_order,
        ability=ability,
        fields=fields,
        columns=columns,
        confirm=confirm,
        danger=danger,
        auto_load=auto_load,
        submit_label=submit_label,
        hidden=hidden,
    )
    return meta


__all__ = ["Admin", "admin"]
