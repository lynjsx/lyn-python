"""Studio's Database tab: tables, their rows (secrets masked), and migrations."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from .db import Db
from .http.response import Response
from .migrations import DIRECTORY, Migrator

if TYPE_CHECKING:
    from .db import Connection

ROWS_PER_PAGE = 50
MAX_CELL = 300
SECRET_COLUMN_RE = re.compile(r"passw|secret|token|api_?key|salt|otp", re.IGNORECASE)


def database_payload(root: str) -> dict[str, Any]:
    connections = []
    for name in Db.connection_names():
        try:
            conn = Db.connection(name)
            tables = [
                {"name": t, "rows": conn.table(t).count(), "columns": [c["name"] for c in conn.columns(t)]} for t in conn.tables()
            ]
            connections.append({"name": name, "dialect": conn.dialect, "tables": tables})
        except Exception as exc:
            connections.append({"name": name, "dialect": "", "error": str(exc), "tables": []})
    out: dict[str, Any] = {"connections": connections, "migrations": [], "error": ""}
    folder = os.path.join(root, DIRECTORY)
    # (a folder is only there in an app that uses Lyn's migrations: the list makes their table)
    if Db.has_connection() and os.path.isdir(folder):
        try:
            out["migrations"] = Migrator().status(folder)
        except Exception as exc:
            out["error"] = str(exc)
    return out


def table_response(connection: str, table: str, page: int) -> Response:
    """One page of a table's rows, as text."""
    conn: Connection | None = Db.connection(connection) if connection in Db.connection_names() else None
    if conn is None or table not in conn.tables():
        return Response.json({"ok": False, "error": "No such table"}, status=404)
    columns = [c["name"] for c in conn.columns(table)]
    query = conn.table(table)
    if "id" in columns:
        query = query.order_by("id", "desc")
    found = query.paginate(page, ROWS_PER_PAGE)
    rows = [[_cell(c, row.get(c)) for c in columns] for row in found["rows"]]
    return Response.json({"ok": True, "columns": columns, "rows": rows, "page": found["page"], "pages": max(1, found["pages"])})


def _cell(column: str, value: Any) -> str | None:
    if value is None:
        return None
    if SECRET_COLUMN_RE.search(column):
        return "••••••••"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"({len(bytes(value))} bytes)"
    text = str(value)
    return text if len(text) <= MAX_CELL else text[:MAX_CELL] + "…"


def migrate_response(root: str) -> Response:
    if not Db.has_connection():
        return Response.json({"ok": False, "error": "No database is connected"}, status=400)
    try:
        return Response.json({"ok": True, "ran": Migrator().run_dir(os.path.join(root, DIRECTORY))})
    except Exception as exc:
        return Response.json({"ok": False, "error": str(exc)}, status=422)


# sub: null (tables and migrations), or { connection, table, page }
DATABASE_JS = """
async function renderDatabase(sub) {
  activeSub = sub;
  const d = await api('database');
  const all = d.connections.flatMap(c => c.tables.map(t => ({ ...t, connection: c.name })));
  const pending = d.migrations.filter(m => !m.applied_at);
  setSidebar(`
    <div class="side-group">Database</div>
    <button class="nav ${sub ? '' : 'active'}" data-db="-1"><span>Tables &amp; Migrations</span><span class="nav-count">${pending.length ? pending.length + ' pending' : all.length}</span></button>
    ${d.connections.map(c => `<div class="side-group">${esc(c.name)} (${esc(c.dialect || 'not available')})</div>` +
      all.map((t, i) => t.connection !== c.name ? '' : `<button class="nav ${sub && sub.table === t.name && sub.connection === c.name ? 'active' : ''}" data-db="${i}"><span>${esc(t.name)}</span><span class="nav-count">${t.rows}</span></button>`).join('')).join('')}
  `);
  document.querySelectorAll('[data-db]').forEach(b => {
    const t = all[Number(b.dataset.db)];
    b.onclick = () => renderDatabase(t ? { connection: t.connection, table: t.name, page: 1 } : null);
  });
  if (sub) {
    const r = await api(`database/table?connection=${encodeURIComponent(sub.connection)}&table=${encodeURIComponent(sub.table)}&page=${sub.page}`);
    if (!r.ok) return setMain(`<h1>${esc(sub.table)}</h1><p class="muted">${esc(r.error)}</p>`);
    setMain(`
      <h1>${esc(sub.table)}</h1>
      <div class="card">
        <div class="card-head"><span>Page ${r.page} of ${r.pages}</span>
          <span><button class="btn sec" id="db-prev" ${r.page <= 1 ? 'disabled' : ''}>Previous</button> <button class="btn sec" id="db-next" ${r.page >= r.pages ? 'disabled' : ''}>Next</button></span></div>
        <table>
          <thead><tr>${r.columns.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead>
          <tbody>${r.rows.map(row => `<tr>${row.map(v => `<td>${v === null ? '<span class="muted">null</span>' : esc(v)}</td>`).join('')}</tr>`).join('') || `<tr><td colspan="${r.columns.length}" class="muted">No rows.</td></tr>`}</tbody>
        </table>
      </div>
    `);
    document.getElementById('db-prev').onclick = () => renderDatabase({ ...sub, page: r.page - 1 });
    document.getElementById('db-next').onclick = () => renderDatabase({ ...sub, page: r.page + 1 });
    return;
  }
  setMain(`
    <h1>Database ${pending.length ? `<button class="btn" id="db-migrate">Run ${pending.length} pending</button>` : ''}</h1>
    <p class="muted" id="db-note">${esc(d.error)}</p>
    <div class="card">
      <div class="card-head"><span>Tables</span><span>${all.length}</span></div>
      <table>
        <thead><tr><th>Table</th><th>Connection</th><th>Rows</th><th>Columns</th></tr></thead>
        <tbody>${all.map(t => `<tr><td><code>${esc(t.name)}</code></td><td>${esc(t.connection)}</td><td>${t.rows}</td><td><code>${t.columns.map(esc).join(', ')}</code></td></tr>`).join('') || '<tr><td colspan="4" class="muted">No tables: connect a database in bootstrap.py with Db.connect().</td></tr>'}</tbody>
      </table>
      ${d.connections.filter(c => c.error).map(c => `<p class="muted pad">${esc(c.name)}: ${esc(c.error)}</p>`).join('')}
    </div>
    <div class="card">
      <div class="card-head"><span>Migrations</span><span>${d.migrations.length}</span></div>
      <table>
        <thead><tr><th>Migration</th><th>Status</th><th>Batch</th><th>Ran at</th></tr></thead>
        <tbody>${d.migrations.map(m => `<tr><td><code>${esc(m.name)}</code></td><td><span class="badge ${m.applied_at ? 'b-get' : 'b-warn'}">${m.applied_at ? 'ran' : 'pending'}</span></td><td>${m.batch ?? ''}</td><td>${esc(m.applied_at || '')}</td></tr>`).join('') || '<tr><td colspan="4" class="muted">No migrations: lynpy make:migration create_posts</td></tr>'}</tbody>
      </table>
    </div>
  `);
  const run = document.getElementById('db-migrate');
  if (run) run.onclick = async () => {
    const r = await api('database/migrate', { method: 'POST', body: '{}' });
    await renderDatabase(null);
    document.getElementById('db-note').textContent = r.ok ? `Ran ${r.ran.join(', ')}` : r.error;
  };
}
"""
