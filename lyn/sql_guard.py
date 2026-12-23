"""Keeps Lyn Studio's SQL Runner read-only unless "Allow write queries" is on.

One statement that starts as a read, no word or function that writes, locks or opens files, and a read-only
transaction (SQLite: `PRAGMA query_only`) that is always rolled back. Databases disagree about where comments and
quotes end, and a write hides wherever this module and the server disagree, so spellings that could be read two ways
are refused instead of guessed. A port of lyn-php's SqlGuard; dialects are lyn-python's: sqlite, postgres, mysql.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from ._dialects import DbError, tidy_up
from .table_reader import any_text

WORDS = frozenset(
    (
        "INSERT UPDATE DELETE MERGE UPSERT CREATE DROP ALTER TRUNCATE RENAME ATTACH DETACH VACUUM REINDEX"
        " ANALYZE ANALYSE GRANT REVOKE INTO COPY CALL EXEC EXECUTE DO LOCK UNLOCK SET RESET LOAD HANDLER PREPARE DEALLOCATE"
        " LISTEN NOTIFY CHECKPOINT CLUSTER BEGIN COMMIT ROLLBACK SAVEPOINT RELEASE OUTFILE DUMPFILE UESCAPE SHUTDOWN KILL"
        " DBCC BACKUP RESTORE DENY RECONFIGURE WAITFOR WRITETEXT UPDATETEXT BULK"
    ).split()
)

# Functions that read or write the server's files, change something, wait, or run SQL given as text
FUNCTIONS = re.compile(
    r"^(?:LOAD_EXTENSION|LOAD_FILE|READFILE|WRITEFILE|EDIT|FTS3_TOKENIZER|LO_.*|LOWRITE|LOREAD|NEXTVAL|SETVAL|LASTVAL"
    r"|SET_CONFIG|SLEEP|BENCHMARK|XP_.*|SP_.*|OPENROWSET|OPENQUERY|OPENDATASOURCE|DBLINK.*|QUERY_TO_XML.*|CURSOR_TO_XML.*|TABLE_TO_XML.*"
    r"|SCHEMA_TO_XML.*|DATABASE_TO_XML.*|GET_LOCK|RELEASE_LOCK|RELEASE_ALL_LOCKS|MASTER_.*_WAIT|SOURCE_POS_WAIT|SYS_EXEC|SYS_EVAL"
    r"|PG_(?:READ_|LS_|FILE_|SLEEP|ADVISORY_|TRY_ADVISORY_|LOGICAL_|REPLICATION_|CREATE_|DROP_|COPY_|BACKUP_|START_BACKUP|STOP_BACKUP"
    r"|STAT_RESET|STAT_FILE|WAL_REPLAY_|LOG_|TERMINATE_|CANCEL_|RELOAD_CONF|ROTATE_LOGFILE|SWITCH_WAL|PROMOTE|NOTIFY|EXPORT_SNAPSHOT).*)$",
    re.DOTALL,
)

# These take a table's or an index's name in parentheses; for the others, parentheses set the value
PRAGMAS_OF_A_TABLE = (
    "table_info", "table_xinfo", "index_list", "index_info", "index_xinfo", "foreign_key_list",
    "foreign_key_check", "integrity_check", "quick_check",
)  # fmt: skip
PRAGMAS = (
    "database_list", "collation_list", "compile_options", "function_list", "module_list", "pragma_list",
    "table_list", "user_version", "schema_version", "application_id", "page_count", "page_size", "freelist_count", "encoding",
    "journal_mode", "foreign_keys", "data_version", "auto_vacuum", "cache_size", "synchronous", "busy_timeout", "query_only",
    *PRAGMAS_OF_A_TABLE,
)  # fmt: skip

READS = ("SELECT", "WITH", "VALUES", "EXPLAIN", "SHOW", "DESCRIBE", "DESC")
_WORD_RE = re.compile(r"[\w\u0080-\U0010ffff][\w$\u0080-\U0010ffff]*")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][\w\u0080-\U0010ffff]*)?\$")

Token = tuple[str, str]


def problem(sql: str, dialect: str) -> str | None:
    """Why `sql` can't run as a read on a `dialect` database (sqlite, postgres, mysql), or None when it can."""
    tokens = _tokens(sql, dialect)
    if isinstance(tokens, str):
        return tokens
    while tokens and tokens[-1][1] == ";":
        tokens.pop()
    if any(t[1] == ";" for t in tokens):
        return "only one statement at a time"
    first = tokens[0][1].upper() if tokens and tokens[0][0] == "word" else ""
    if first == "PRAGMA":
        return _pragma_problem(tokens[1:])
    if first not in READS:
        return "a read starts with SELECT, WITH, VALUES, EXPLAIN, SHOW, DESCRIBE or PRAGMA"
    for i, (kind, text) in enumerate(tokens):
        upper = (text[1:-1].strip() if kind == "name" else text).upper()
        if kind == "word" and i > 0 and (first != "SHOW" or upper == "INTO"):  # (SHOW CREATE TABLE is a read)
            # Servers read 1.0INTO as 1.0 INTO
            digit = upper[:1].isdigit()
            at = 0
            while at == 0 or (digit and at < len(upper)):
                if upper[at:] in WORDS:
                    return f"{upper[at:]} is not for reading"
                at += 1
        nxt = tokens[i + 1][1] if i + 1 < len(tokens) else None
        if kind in ("word", "name") and nxt == "(" and FUNCTIONS.match(upper):
            return f"{upper}() does more than read the database"
    return None


def _pragma_problem(tokens: list[Token]) -> str | None:
    if len(tokens) > 1 and tokens[1][1] == ".":
        tokens = tokens[2:]  # main.
    name = tokens[0][1].lower() if tokens else ""
    if not tokens or tokens[0][0] != "word" or name not in PRAGMAS:
        return f"PRAGMA {name} is not one of those that only read"
    rest = tokens[1:]
    of_table = (
        len(rest) == 3 and rest[0][1] == "(" and rest[1][0] != "mark" and rest[2][1] == ")" and name in PRAGMAS_OF_A_TABLE
    )
    return None if not rest or of_table else f"PRAGMA {name} would set a value"


def _tokens(sql: str, dialect: str) -> list[Token] | str:
    """`sql` as words, quoted names, strings and other marks, without comments; or why it can't be told for sure."""
    if "\0" in sql:
        return "it contains a NUL byte"
    out: list[Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        two = sql[i : i + 2]
        if ch in " \t\n\r\f\v":
            i += 1
        elif two == "--":
            if dialect == "mysql" and (sql[i + 2] if i + 2 < n else "\n") not in " \t\r\n":
                return "a -- comment needs a space after the dashes (MySQL reads --1 as arithmetic)"
            end = sql.find("\n", i)
            line = sql[i:] if end < 0 else sql[i:end]
            if "\r" in line.rstrip("\r"):
                return "a comment contains a carriage return"
            i += len(line)
        elif two == "/*":
            end = sql.find("*/", i + 2)
            comment = "" if end < 0 else sql[i + 2 : end + 1]
            if end < 0 or "/*" in comment or re.match(r"(?:!|\+|M!)", comment):
                return "a comment is nested, not closed, or one that the server runs (/*! */)"
            i = end + 2
        elif ch == "#" and dialect == "mysql":
            return "it has a # comment; use -- instead"
        elif ch == "$" and dialect == "postgres" and _DOLLAR_TAG_RE.match(sql, i):
            return "it has a dollar-quoted string"
        elif ch in ("'", '"') or (ch == "`" and dialect != "postgres") or (ch == "[" and dialect not in ("postgres", "mysql")):
            close = "]" if ch == "[" else ch
            end = i
            while True:
                end = sql.find(close, end + 1)
                if end < 0:
                    return "a quote is not closed"
                doubled = end + 1 < n and sql[end + 1] == close and close != "]"
                if doubled:
                    end += 1
                    continue
                break
            text = sql[i : end + 1]
            if dialect != "sqlite" and ch != "[" and "\\" in text:
                return "a backslash inside quotes can be read two ways"
            out.append(("string" if ch == "'" else "name", text))
            i = end + 1
        else:
            m = _WORD_RE.match(sql, i)
            if m:
                word = m.group(0)
                if any(not c.isascii() and (unicodedata.category(c).startswith("Z") or c == "\x85") for c in word):
                    return "it has a space outside quotes that is not an ordinary one"
                if dialect == "postgres" and word[0].isdigit() and "$" in word:
                    return "it has a dollar-quoted string"
                out.append(("word", word))
                i = m.end()
            else:
                out.append(("mark", ch))
                i += 1
    return out


# Seconds a statement that somebody typed may take
LIMIT = 30.0


@contextmanager
def time_limit(conn: Any) -> Iterator[None]:
    """Stops a statement on SQLite that takes longer than LIMIT: one that never ends would hold the connection, which is the
    app's, and the database's lock until the server is stopped. A database server has limits of its own."""
    if conn.dialect != "sqlite" or conn.native is not None:
        yield
        return
    with conn._lock:
        raw = conn._ensure_sqlite()
        until = time.monotonic() + LIMIT
        raw.set_progress_handler(lambda: time.monotonic() >= until, 10_000)
        try:
            yield
        except Exception as exc:
            if time.monotonic() < until or "interrupted" not in str(exc):
                raise
            raise DbError(f"Stopped: it took longer than {LIMIT:g} seconds") from exc
        finally:
            raw.set_progress_handler(None, 0)


def select(conn: Any, sql: str, keep: int = 200) -> tuple[list[dict[str, Any]], int]:
    """Runs a statement problem() accepted on a lyn Connection, read-only, in a transaction that is rolled back. Its first
    `keep` rows, and how many there are."""

    def first_rows(cur: Any) -> tuple[list[dict[str, Any]], int]:
        return _first_rows(cur, keep)

    with conn._lock:
        if conn.dialect == "sqlite":
            raw = conn._ensure_sqlite() if conn.native is None else conn.native
            was = tuple(raw.cursor().execute("PRAGMA query_only").fetchone() or (0,))[0]
            raw.cursor().execute("PRAGMA query_only = ON")
            try:
                with any_text(conn):
                    return conn._run(sql, (), first_rows)
            finally:
                # The app's own connection: it must be able to write again, whatever happened
                tidy_up("a read", lambda: raw.cursor().execute(f"PRAGMA query_only = {1 if was else 0}"))
        if conn.in_transaction():
            # It would run in that transaction, where it can write; and the rollback would take the app's work away
            raise DbError("A transaction is open on this connection. Statements can be run here when it has ended")
        cur = conn.native.cursor()
        explicit = conn._driver_autocommit()
        try:
            if conn.dialect == "mysql":
                cur.execute("START TRANSACTION READ ONLY")
            elif explicit:
                cur.execute("BEGIN READ ONLY")
            else:
                cur.execute("SET TRANSACTION READ ONLY")  # the first statement of the transaction the driver opened
            cur.execute(sql)
            return first_rows(cur)
        finally:
            # (psycopg2's rollback() does nothing in autocommit mode: the app's connection would stay read-only)
            tidy_up("a read", (lambda: conn.native.cursor().execute("ROLLBACK")) if explicit else conn.native.rollback)


def _first_rows(cur: Any, keep: int) -> tuple[list[dict[str, Any]], int]:
    """Reads some rows at a time: a big table isn't loaded for the few that are shown. Of two columns with the same name
    (`SELECT * FROM a JOIN b`), the second is called `id (2)`."""
    names: list[str] = []
    for column in cur.description or []:
        name, number = str(column[0]), 1
        while name in names:
            number += 1
            name = f"{column[0]} ({number})"
        names.append(name)
    rows: list[dict[str, Any]] = []
    count = 0
    while names and (part := cur.fetchmany(500)):
        count += len(part)
        for row in part[: max(0, keep - len(rows))]:
            # (a driver whose rows are dicts has lost the second of the same name already)
            rows.append(dict(row) if isinstance(row, Mapping) else dict(zip(names, tuple(row))))
    return rows, count


# Statements that change the connection itself, which the app goes on using: what it writes later would wait in a
# transaction that nobody ends, or be written under other rules
_CONNECTION_WORDS = ("BEGIN", "START", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE", "ABORT", "SET", "RESET", "USE", "ATTACH", "DETACH", "LOCK", "UNLOCK", "XA")
# (these set something in the file, or do something once)
_WRITING_PRAGMAS = ("user_version", "application_id", "optimize", "wal_checkpoint", "incremental_vacuum", "journal_mode", "auto_vacuum")


def connection_problem(sql: str, dialect: str) -> str | None:
    """Why a statement that writes can't be run in Studio at all: it would change how the app's own connection works."""
    tokens = _tokens(sql, dialect)
    words = [t for t in tokens if t[1] != ";"] if not isinstance(tokens, str) else []
    if words:
        first = words[0][1].upper()
    else:  # (it can't be read for sure: look at its first word)
        found = re.match(r"(?:\s|;|--[^\n]*\n|/\*.*?\*/)*([A-Za-z]+)", sql, re.DOTALL)
        first = found.group(1).upper() if found else ""
    if first == "PRAGMA":
        name = next((t[1].lower() for i, t in enumerate(words[1:], 1) if not (i + 1 < len(words) and words[i + 1][1] == ".") and t[1] != "."), "")
        return None if name in _WRITING_PRAGMAS else f"PRAGMA {name} changes the connection that the app uses"
    if first in _CONNECTION_WORDS:
        return f"{first} changes the connection that the app uses"
    return None
