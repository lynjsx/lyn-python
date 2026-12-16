# Database, Query Builder, Models & Migrations (`lyn.Db`)

`lyn.Db` uses Python's built-in **`sqlite3`** natively in-process (zero pip packages!) and also supports any DB-API 2.0 connection (`psycopg`, `pymysql`, etc.) via `native=...`.

## Lazy Connection Registration & WAL Mode

```python
from lyn import Db

# Lazy factory — zero DB open cost on requests that don't run SQL
Db.register(lambda: Db.Connection(path="data/app.sqlite3", wal=True))

# Or connect immediately (great for tests)
Db.connect(":memory:")
```

## Fluent Query Builder

```python
# Insert returns lastrowid
note_id = Db.table("notes").insert({"title": "Ship lynpy", "done": 0})

# Query with WHERE, IN, LIKE, ORDER BY, LIMIT/OFFSET
rows = (
    Db.table("notes")
    .select("id", "title", "done")
    .where("done", 0)
    .where("title", "LIKE", "%lyn%")
    .order_by("id", "desc")
    .limit(20)
    .get()
)

first = Db.table("notes").where("id", note_id).first()
count = Db.table("notes").where("done", 0).count()
Db.table("notes").where("id", note_id).update({"done": 1})
Db.table("notes").where("id", note_id).delete()
```

## Transactions

```python
with Db.connection().transaction(immediate=True) as conn:
    conn.table("accounts").where("id", 1).update({"balance": 90})
    conn.table("accounts").where("id", 2).update({"balance": 110})
```

A nested `transaction()` is a SAVEPOINT on SQLite: if it raises, only its own writes roll back. On a DB-API
(`native=`) connection it is part of the outer transaction. `conn.in_transaction()` (or `Db.in_transaction()`) is
true inside any `transaction()` block, and in a transaction begun with a raw `conn.execute("BEGIN")`, which runs
until your own `COMMIT` or `ROLLBACK`.

`conn.after_commit(fn)` runs `fn` once the open transaction has committed (at once outside one), and never if it
rolls back. Model broadcasts use it, so subscribers never refetch data that isn't committed yet.

## Lightweight `Model` with Automatic `LiveHub` Broadcasts

```python
from lyn import Db, Live

class Note(Db.Model):
    table_name = "notes"
    live_channel = "notes"
    fillable = ("body",)   # the columns create() / update_by_id() may write (see Mass assignment below)

Live.channel("notes", lambda _user=None: True)

# Mutations broadcast automatically to LiveHub ("notes"):
note = Note.create({"body": "Hello from Python!"})
Note.update_by_id(note["id"], {"body": "Updated!"})
Note.destroy(note["id"])
```

Reads inside `live(Note.all())` automatically record the channel `"notes"` for zero-config realtime subscriptions!

### Mass assignment (`fillable` / `guarded`)

`create()` and `update_by_id()` write only the columns a model allows, so `User.create(request.params)` can't set
`is_admin` or `id`:

- `fillable = ("body", "done")`: only these columns. Any other key raises `Db.Error`.
- `guarded = ("is_admin",)`: every column but these. Set `guarded = ()` to allow every column.
- With neither set (the default is `guarded = ("*",)`), `create()` and `update_by_id()` raise `Db.Error`
  naming the model.

Keys are compared by the column they actually write, after the same clean-up identifier quoting applies, so
`" is_admin"` and `"is-admin"` count as `is_admin`. The query builder (`Db.table(...).insert(...)`) is not
affected: it writes what you give it.

## Schema Migrations (`Db.Migrator`)

```python
migrator = Db.Migrator()
ran = migrator.run(
    [
        ("001_create_notes", "CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)"),
        ("002_add_done", "ALTER TABLE notes ADD COLUMN done INTEGER NOT NULL DEFAULT 0"),
    ]
)
```

Applied migrations are tracked in `_lyn_migrations` and skipped on subsequent runs.
