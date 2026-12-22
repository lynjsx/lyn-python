"""Keeps Lyn Studio's SQL Runner read-only unless "Allow write queries" is on.

One statement that starts as a read, no word or function that writes, locks or opens files, and a read-only
transaction (SQLite: `PRAGMA query_only`) that is always rolled back. Databases disagree about where comments and
quotes end, and a write hides wherever this module and the server disagree, so spellings that could be read two ways
are refused instead of guessed. A port of lyn-php's SqlGuard; dialects are lyn-python's: sqlite, postgres, mysql.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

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


def select(conn: Any, sql: str) -> list[dict[str, Any]]:
    """Runs a statement problem() accepted on a lyn Connection, read-only, in a transaction that is rolled back."""
    with conn._lock:
        if conn.dialect == "sqlite":
            raw = conn._ensure_sqlite() if conn.native is None else conn.native
            was = tuple(raw.cursor().execute("PRAGMA query_only").fetchone() or (0,))[0]
            raw.cursor().execute("PRAGMA query_only = ON")
            try:
                with any_text(conn):
                    return conn.query(sql)
            finally:
                # The app's own connection: it must be able to write again, whatever happened
                raw.cursor().execute(f"PRAGMA query_only = {1 if was else 0}")
        if conn.in_transaction() or conn.dialect not in ("postgres", "mysql"):
            return conn.query(sql)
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
            return conn._rows(cur)
        finally:
            if explicit:
                # psycopg2's rollback() does nothing in autocommit mode: the app's connection would stay read-only
                conn.native.cursor().execute("ROLLBACK")
            else:
                conn.native.rollback()
