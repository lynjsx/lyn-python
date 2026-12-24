# Database, Query Builder, Models & Migrations (`lyn.Db`)

`lyn.Db` uses Python's built-in `sqlite3`, or PostgreSQL and MySQL/MariaDB through a connection of `psycopg`, `psycopg2` or `pymysql`.

## Lazy Connection Registration & WAL Mode

```python
from lyn import Db

# Lazy factory — zero DB open cost on requests that don't run SQL
Db.register(lambda: Db.Connection(path="data/app.sqlite3", wal=True))

# Or connect immediately (great for tests)
Db.connect(":memory:")

# SQLite checks foreign keys only when asked to
Db.connect("data/app.sqlite3", wal=True, foreign_keys=True)
```

### More than one database

```python
Db.register(lambda: Db.Connection(native=psycopg.connect(Env.require("REPORTS_URL"), connect_timeout=5)),
            name="reports", dialect="postgres")

Db.connection("reports").query("SELECT * FROM visits")
with Db.as_default("reports"):           # in this block, and this thread or task alone
    Db.table("visits").count()
```

`dialect` (`"sqlite"`, `"postgres"` or `"mysql"`) tells [Lyn Studio](studio-lsp-testing.md#several-database-connections) what a
connection is before anything has opened it.

## PostgreSQL and MySQL

```python
import psycopg
from lyn import Db, Env

Db.register(lambda: Db.Connection(native=psycopg.connect(Env.require("DATABASE_URL"))))
```

```python
import pymysql
from lyn import Db

Db.connect(native=pymysql.connect(host="127.0.0.1", user="app", password="...", database="app"))
```

Queries, models, the schema builder and migrations are the same on all three. In your own SQL, write `?` for a value
on each of them, and `??` for a question mark (PostgreSQL's JSON operator).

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

```python
# Conditions: groups in parentheses, lists, NULL
Db.table("notes").where(lambda q: q.where("title", "LIKE", "%lyn%").or_where("pinned", 1)).get()
Db.table("notes").where_in("id", [1, 2, 3]).where_not_null("due").get()
Db.table("notes").where({"done": 0, "due": None}).get()
```

```python
# Joins, groups and totals
(
    Db.table("notes")
    .join("users", "users.id", "=", "notes.user_id")
    .select("users.name AS author", "COUNT(*) AS n")
    .group_by("users.name")
    .having("COUNT(*)", ">", 2)
    .get()
)
Db.table("orders").where("paid", 1).sum("total")
Db.table("notes").order_by("id").paginate(page=2, per_page=20)  # rows, page, per_page, total, pages
```

```python
# Several rows at once, insert or update, and a counter that two requests can change together
Db.table("tags").insert_many([{"name": "python"}, {"name": "web"}])
Db.table("settings").upsert({"name": "theme", "value": "dark"}, unique_by="name")
Db.table("posts").where("id", 1).increment("views")
```

An operator that isn't `=`, `!=`, `<>`, `<`, `<=`, `>`, `>=`, `LIKE`, `NOT LIKE`, `IN` or `NOT IN` raises `Db.Error`.
`update()` and `delete()` refuse a query with a join, a limit, an offset, a group or a having, which they would not honor.

## Transactions

```python
with Db.connection().transaction(immediate=True) as conn:
    conn.table("accounts").where("id", 1).update({"balance": 90})
    conn.table("accounts").where("id", 2).update({"balance": 110})
```

```python
with Db.connection().transaction() as conn:
    seat = conn.table("seats").where("id", 7).lock_for_update().first()  # PostgreSQL, MySQL
```

A nested `transaction()` is a SAVEPOINT: if it raises, only its own writes roll back. With a driver Lyn doesn't know
it is part of the outer transaction. `conn.in_transaction()` (or `Db.in_transaction()`) is
true inside any `transaction()` block, and in a transaction begun with a raw `conn.execute("BEGIN")`, which runs
until your own `COMMIT` or `ROLLBACK`.

`conn.query(sql)` returns the rows of a statement, and saves what it writes, as in `INSERT ... RETURNING id`: outside a transaction at
once, inside one with the rest. Of two columns with one name (`SELECT a.id, b.id`), SQLite's rows have the first and those of
PostgreSQL and MySQL the last: give one another name with `AS`.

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

```python
def list_notes():
    return Note.all()

def Notes():
    notes = live(list_notes())  # the channel "notes" is told from what list_notes() reads
    return <ul>{[<li key={n["id"]}>{n["body"]}</li> for n in notes]}</ul>
```

`live()` calls the server function again at each event, so give it one: with `live(Note.all())` the page would show the
event's payload in place of the notes.

### Relations

```python
from lyn import Db

class User(Db.Model):
    table_name = "users"
    posts = Db.has_many()                      # posts.user_id

class Post(Db.Model):
    table_name = "posts"
    user = Db.belongs_to()                     # posts.user_id -> users.id
    tags = Db.has_many(through="post_tags")    # post_tags.post_id and .tag_id

class Tag(Db.Model):
    table_name = "tags"
```

```python
posts = Post.with_("user", "tags").order_by("id", "desc").get()
posts[0]["user"]["name"]
User.related(User.find(1), "posts").where("draft", 0).get()
```

`with_()` runs one query for each relation, however many rows there are. `Db.has_one()` gives one row or None, and
`"posts.tags"` loads a relation of a relation.

### Casts, timestamps, soft deletes and hidden columns

```python
from lyn import Db

class Task(Db.Model):
    table_name = "tasks"
    fillable = ("title", "done", "options")
    casts = {"done": "bool", "options": "json", "due": "date"}
    timestamps = True       # created_at and updated_at
    soft_deletes = True     # destroy() sets deleted_at, and queries leave the row out
    hidden = ("notes",)     # never in the rows this model returns
```

```python
Task.destroy(7)
Task.only_trashed().get()
Task.restore(7)
Task.force_delete(7)
```

Password columns are hidden in every model: rows go to the browser as they are. Read one with `Db.table("users")`.

### What an edit changed

```python
with Task.edit(7) as task:
    task["done"] = True
# one UPDATE, of the columns that changed, then the broadcast
```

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

## Migrations

```bash
lynpy make:migration create_posts
lynpy migrate
lynpy migrate:status
lynpy migrate:rollback --steps=1
```

```python
# database/migrations/2026_12_18_120000_create_posts.py
def up(schema, db):
    def posts(t):
        t.id()
        t.foreign_id("user_id").constrained().cascade_on_delete()
        t.string("title", 140)
        t.text("body").nullable()
        t.decimal("price", 10, 2).default(0)
        t.boolean("published").default(False)
        t.timestamps()
        t.index("published", "created_at")

    schema.create("posts", posts)


def down(schema, db):
    schema.drop("posts")
```

Migrations run in the order of their names. `lynpy make:migration` and `make:crud` begin a name with the time in UTC, and with a
later one than that of the newest file there, so they run in the order they were made.

A migration can be a `.sql` file too, where what follows a line `-- down` undoes it. Each one runs in a transaction with
its record in `_lyn_migrations` (MySQL commits every `CREATE` and `ALTER` by itself).

```python
def up(schema, db):
    schema.table("posts", lambda t: (t.string("color").nullable(), t.drop_column("body")))
    schema.rename("posts", "articles")
    db.table("articles").update({"color": "green"})
```

Without files, for a script or a test:

```python
Db.schema().create("notes", lambda t: (t.id(), t.string("title")))
Db.Migrator().run([("001_add_done", "ALTER TABLE notes ADD COLUMN done INTEGER NOT NULL DEFAULT 0")])
```

## A page for a table

```bash
lynpy make:crud Post                                                    # from the table posts
lynpy make:crud Task --fields='title:string,done:bool,state:enum(open|closed)'   # and the table, when there is none
```

The page lists, searches, sorts, pages, creates, edits and deletes rows, and each of its functions has `@auth`
(`--ability=NAME` asks for an ability, `--public` for nothing). The page for the table of accounts is for the role `admin`. The
command says who may open the page and how to get in. Columns that look like a password, token or role are left
out unless `--fields` names them; those that a new row has to have are named in a comment of the page's save function.
