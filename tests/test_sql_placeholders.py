"""Which columns the placeholders of a statement belong to (lyn/_sql_columns.py): what Studio's profiler hides goes by it."""

from __future__ import annotations

import time
import unittest

from lyn._sql_columns import DEEPEST, LONGEST, UNKNOWN, Placeholder, placeholders

# A statement, and the columns of each placeholder ("?" where the statement doesn't tell), those of one with a +
CASES = (
    # fmt: off
    ('INSERT INTO t (a, secret, b) VALUES (1, ?, ?)', 'secret b'),
    ("INSERT INTO t (a, secret, b) VALUES ('x, (?', ?, NULL), (?, 'it''s', ?)", 'secret a b'),
    ('INSERT INTO t (a, secret, b) VALUES (COALESCE(?, 1, 2), LOWER(?), ?)', 'a secret b'),
    ('INSERT INTO t (a, b, secret) VALUES (?, -1.5e3, ?),(?,?,?)', 'a secret a b secret'),
    ('INSERT INTO t (a, secret) VALUES (/* , ? */ 1, -- , ?\n ?)', 'secret'),
    ('INSERT INTO t (a, tags, secret) VALUES (1, ARRAY[?, ?], ?)', 'tags tags secret'),
    ('INSERT INTO t (a, secret) VALUES (CASE WHEN ? THEN 1 ELSE 2 END, ?)', 'a secret'),
    ('INSERT INTO t (a, owner) VALUES (?, (SELECT id FROM u WHERE token = ?))', 'a owner+token'),
    ('INSERT INTO "my db"."my (t)" ("a, b", "secret"" (x)") VALUES (1, ?)', 'secret" (x)'),
    ('INSERT INTO `s`.`t` (`a`, `VALUES`, `secret`) VALUES (1, 2, ?)', 'secret'),
    ('INSERT INTO [dbo].[my t] ([a], [secret (x)]) OUTPUT inserted.id VALUES (1, ?)', 'secret (x)'),
    ('insert\n into\tt(a,secret)values(1,?)', 'secret'),
    ('INSERT INTO t ("ключ", пароль) VALUES (1, ?)', 'пароль'),
    ('INSERT OR REPLACE INTO t (a, secret) VALUES (1, ?)', 'secret'),
    ('INSERT IGNORE INTO t (a, secret) VALUE (1, ?)', 'secret'),
    ('REPLACE INTO t (a, secret) VALUES (1, ?)', 'secret'),
    ('INSERT INTO t AS x (a, secret) OVERRIDING SYSTEM VALUE VALUES (1, ?)', 'secret'),
    ('INSERT INTO t (a, secret) VALUES (1, ?) ON CONFLICT (a) DO UPDATE SET b = ?, secret = excluded.secret, c = ? RETURNING id', 'secret b c'),
    ('INSERT INTO t (a, secret) VALUES (1, ?) ON DUPLICATE KEY UPDATE a = VALUES(a), secret = ?, b = ?', 'secret secret b'),
    ('INSERT INTO t SET a = ?, secret = ?', 'a secret'),
    ('INSERT INTO t (a, secret, b) SELECT 1, ?, ? FROM u WHERE id = ? UNION ALL SELECT ?, ?, 3', 'secret b id a secret'),
    ('INSERT INTO t (a, secret) (SELECT 1, ? FROM u WHERE id = ?)', 'secret id'),
    ('WITH u AS (SELECT id FROM v WHERE n = ?) INSERT INTO t (a, secret) SELECT id, ? FROM u', 'n secret'),
    ('INSERT INTO t (a, secret) WITH u AS (SELECT 1 WHERE n = ?) SELECT 1, ? FROM u', 'n secret'),
    ('INSERT INTO a (x, y) VALUES (?, ?); UPDATE b SET z = ?', 'x y z'),
    ('INSERT INTO t DEFAULT VALUES', ''),
    ('INSERT INTO t VALUES (1, ?, ?)', '? ?'),
    ('INSERT INTO t SELECT ?, ? FROM u WHERE id = ?', '? ? id'),
    ('INSERT INTO t (a) VALUES (?, ?)', 'a ?'),
    ('INSERT INTO t', ''),
    ('INSERT', ''),
    ('MERGE INTO t USING (SELECT ? AS [a], ? AS [secret]) AS [s] ON (t.a = s.a) WHEN NOT MATCHED THEN INSERT ([a], [secret]) VALUES ([s].[a], ?);', 'a secret secret'),
    ('MERGE INTO t USING (VALUES (1, ?, ?), (?, ?, ?)) AS s (a, secret, b) ON t.a = s.a', 'secret b a secret b'),
    ('SELECT * FROM (VALUES (?, ?)) v', '? ?'),
    ('SELECT * FROM (VALUES ROW(?, 1), ROW(2, ?)) AS v (a, secret)', 'a+? secret+?'),
    ('SELECT * FROM t WHERE a = 1 AND "t"."secret" = ? OR b <> ? LIMIT ? OFFSET ?', 'secret b  '),
    ('SELECT * FROM t WHERE secret IN (?, ?) AND b NOT IN (?) AND c NOT LIKE ? AND ? < d', 'secret secret b c d'),
    ('SELECT * FROM t WHERE secret BETWEEN ? AND ? AND ? = b', 'secret secret b'),
    ('UPDATE t SET a = a + ?, secret = COALESCE(?, secret), b = CASE WHEN c = ? THEN ? ELSE b END WHERE LOWER(d) = ?', 'a secret b+c b d'),
    ('UPDATE t SET a = REPLACE(a, ?, ?), b = INSERT(b, 1, 2, ?), secret = ?', 'a a b secret'),
    ('SELECT * FROM t WHERE LOWER(?) = secret', 'secret'),
    ('SELECT * FROM t WHERE CAST(? AS TEXT) = secret', 'secret+TEXT'),
    ("SELECT ?, secret FROM t WHERE x->>'a' = ? AND data ?? 'k' AND e = ?", ' x e'),
    ('SELECT \'?\', "a?", `b?` FROM t WHERE a = $$ ? $$ AND b = $x$ ? $$ $x$ AND c = ? /* ? */ -- ?', 'c'),
    ('SELECT * FROM t WHERE (secret, a) = (?, ?) AND b = ?', 'secret+a secret+a b'),
    ('SELECT * FROM t WHERE (a, secret) IN ((?, ?), (?, ?))', 'a+secret a+secret a+secret a+secret'),
    ('UPDATE t SET (secret, a) = ROW(?, ?), b = ?', 'secret+a secret+a b'),
    ("SELECT * FROM t WHERE COALESCE(secret, '') = ? AND ? = COALESCE(b, secret, 'x')", 'secret b+secret'),
    ('SELECT * FROM t WHERE ? = LOWER(t.secret) OR ? = b', 'secret b'),
    ('SELECT * FROM t WHERE secret || a = ? AND ? IN (b, secret)', 'secret+a b+secret'),
    ('SELECT * FROM t WHERE (a = ? OR secret = ?) AND NOT (secret = 1 AND a = 2) AND b = ?', 'a secret b'),
    ('SELECT * FROM t WHERE secret IS NOT DISTINCT FROM ? AND SUBSTRING(secret FROM ? FOR 2) = b', 'secret b+secret'),
    ('SELECT * FROM t WHERE ? = (SELECT secret FROM u WHERE id = ? LIMIT 1) AND a = ?::text', 'secret id a'),
    ('SELECT ARRAY[?], b FROM t WHERE secret && ARRAY[?] AND ARRAY[?, 1] = a AND secret = ANY(ARRAY[?])', ' secret a secret'),
    ('UPDATE t SET a = ARRAY[?], secret = ARRAY[b, ?]', 'a secret+b'),
    ('SELECT * FROM t WHERE CASE secret WHEN ? THEN 1 WHEN ? THEN ? ELSE ? END = b', 'b+secret b+secret b b'),
    ('SELECT * FROM t WHERE CASE ? WHEN 1 THEN 2 WHEN secret THEN a END = b', 'b+secret'),
    ('SELECT CASE WHEN secret = ? AND c = ? THEN b WHEN c = ? THEN ? END, CASE a WHEN 1 THEN 2 WHEN ? END FROM t', 'secret c c  a'),
    ('INSERT INTO t (a, secret) SELECT ?, ? UNION SELECT ?, ? INTERSECT SELECT ?, ?', 'a secret a secret a secret'),
    ('INSERT INTO t (a, secret) (SELECT ?, ?) UNION ALL ((SELECT ?, ?)) ORDER BY 1 LIMIT ?', 'a secret a secret '),
    ('INSERT INTO t (a, secret) SELECT u.*, ? FROM u', '?'),
    ('INSERT INTO t (a, secret) SELECT 1, 2 * ? FROM u ON CONFLICT (a) DO UPDATE SET b = ?', 'secret b'),
    ('INSERT INTO t (a, secret) (VALUES (?, ?))', 'a secret'),
    ('INSERT INTO t (a, secret) WITH u AS (SELECT ? AS x, ? AS y WHERE n = ?), v AS (SELECT 1) SELECT x, ? FROM u', '?+x ?+y n secret'),
    ('INSERT INTO t (a, secret) WITH u (x, secret) AS (VALUES (?, 1)) VALUES (?, ?)', 'x+secret+? a secret'),
    ('UPDATE t SET secret = v.x FROM (SELECT ? AS x FROM w WHERE n = ?) v WHERE t.id = ?', '?+x n id'),
    ('SELECT COUNT(*) FROM (SELECT * FROM t WHERE a = ? AND secret = ?) AS s JOIN unnest(?) AS token ON b = ?', 'a secret token+? b'),
    ('WITH secrets AS (INSERT INTO t (a, secret) VALUES (?, ?) RETURNING id), d AS (UPDATE t SET a = ?, secret = ? WHERE b = ?) SELECT 1', 'a secret a secret b'),
    ('MERGE INTO t USING (SELECT 1 AS b, ?) AS s ON (t.a = s.a) WHEN MATCHED THEN UPDATE SET c = ?', '? c'),
    ("SELECT * FROM t WHERE data->>'secret' = ? AND data->>'a' = ? AND b = 'secret'", "data+'secret' data"),
    ("UPDATE t SET data = json_set(data, '$.secret', ?), b = ? WHERE kind = 'secret' AND c = ?", "data+'$.secret' b c"),
    ('SELECT set_secret(?, ?), LOWER(?)', 'set_secret set_secret '),
    ("SELECT 'secretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecretsecret' || ?", ''),
    ('WITH u AS (SELECT LOWER(secret) AS s, b AS c FROM t AS b) SELECT * FROM u WHERE s = ? AND C = ?', 's+secret C+b'),
    ('SELECT x AS y, CAST(b AS y) FROM (SELECT secret AS X FROM t) AS u WHERE y = ? AND b = ?', 'y+x+secret b'),
    ('SELECT 1 FROM t WHERE (SELECT * FROM u) = ? AND a = ?', '? a'),
    ('SELECT 1 FROM t WHERE ? IN (SELECT u.* FROM u) AND ? = (SELECT COUNT(*) FROM u)', '? '),
    ('SELECT 1 FROM t WHERE ? IN (SELECT a, * FROM u) OR ? IN (SELECT DISTINCT * FROM u) OR ? IN (TABLE u) OR 2 * ? = b', 'a+? ? ?+TABLE+u b'),
    ('INSERT INTO t (a, secret, b, c) VALUES (?3, ?1, ?, ?1)', 'secret+c ? a b'),
    ('SELECT 1 WHERE a = ?3', '? ? a'),
    ('UPDATE t SET secret = u.s FROM unnest(?, ?) AS u (id, s) WHERE t.id = u.id AND b = ?', 'id+s+? id+s+? b'),
    ('SELECT * FROM login(?, LOWER(?)) WHERE a = ?', '? ? a'),
    ('INSERT INTO t (a, secret) VALUES (1, :v) ON CONFLICT DO UPDATE SET n = :n::int', ':v=secret :n=n'),
    ('INSERT INTO t (a, secret, b) VALUES (?2, :v, ?1)', ':v=secret b a'),
    ("SELECT $x$ a = ? $x$, b FROM t WHERE secret = ? AND a = $$ ? $$", 'secret'),
    (')) ] END , ? (', ''),
    ("INSERT INTO t (a, b) VALUES (%s, %s)", "a b"),
    ("SELECT * FROM t WHERE secret = %s AND note = '%s'", "secret"),
    ("SELECT n %s ? FROM t WHERE secret = ?", "n secret"),
    ("INSERT INTO t (a, secret) VALUES (%(a)s, %(it_s)s)", ":a=a :it_s=secret"),
    ("SELECT 1 WHERE ? = TIMESTAMP WITH TIME ZONE", "TIMESTAMP+TIME+ZONE"),
    # fmt: on
)


def shown(found: list[Placeholder]) -> str:
    return " ".join((f":{p.name}=" if p.name is not None else "") + "+".join(p.columns) for p in found)


class PlaceholdersTest(unittest.TestCase):
    def test_which_columns_a_value_belongs_to(self) -> None:
        for sql, wanted in CASES:
            with self.subTest(sql):
                self.assertEqual(shown(placeholders(sql)), wanted)
        columns = [f"c{i}" for i in range(1, 61)]
        self.assertEqual(shown(placeholders(f"SELECT 1 WHERE {' || '.join(columns)} = ?")), "+".join(columns[:50]) + "+?")
        self.assertEqual(shown(placeholders(f"SELECT {', '.join(f'{c} AS k' for c in columns)} WHERE k = ?")), "k+" + "+".join(columns[:49]) + "+?")
        self.assertEqual(shown(placeholders("SELECT '" + "secret" * 40 + "' || ?")), "")

    def test_a_backslash_before_a_quote(self) -> None:
        """In MySQL \\' doesn't end a text, elsewhere it does: the number of values tells which it is."""
        self.assertEqual(shown(placeholders("INSERT INTO t (a, b) VALUES ('x\\', ?)", 1)), "b")
        self.assertEqual(shown(placeholders("INSERT INTO t (a, b, secret) VALUES ('x\\'?', 2, ?)", 1)), "secret")
        for times in (1, 2, 3):
            self.assertEqual(shown(placeholders("UPDATE t SET a = '" + "it\\'s ?" * times + "', secret = ?", 1)), "secret")
        # Both can be: a value has the columns of either
        self.assertEqual(shown(placeholders("INSERT INTO t (a, secret, b) VALUES ('x\\',\\'', ?, 1) ON CONFLICT DO UPDATE SET c = ?", 2)), "b+secret c")
        self.assertEqual(shown(placeholders("INSERT INTO t (a, secret, b) VALUES ('x\\',\\'', :v, 1)")), ":v=b :v=secret")
        self.assertEqual(shown(placeholders("INSERT INTO t (a, secret, b, token) VALUES ('x\\',\\'', ?, 1, :v)")), ":v=? :v=token b+secret")

    def test_statements_that_can_not_be_read(self) -> None:
        for sql in (
            "SELECT CASE a ? THEN 1 SELECT ? ; ELSE 3 END", "CASE 0 ? ELSE UPDATE THEN USING (THEN", "SELECT CASE a WHEN 1 THEN ? SELECT ? END", "SELECT CASE a WHEN ? THEN 1 FROM t", "CASE [ ? ] THEN INSERT INSERT t (a) THEN",
            "SELECT 1 WHERE a = ?) OR b = ?", "SELECT 1 WHERE a = (? ; b = ?", "INSERT INTO t (a, b) VALUES (?, ?", "INSERT INTO t (a, b) VALUES (? ; ?)", "SELECT (CASE WHEN a = ?) FROM t",
            # A text without an end: it began somewhere else than it looks
            "SELECT 1 # it's\n WHERE a = ?", "SELECT 1 WHERE $x$ = $y$ AND a = ?", 'UPDATE t SET b = "x, a = ?', "UPDATE t SET `b = 1, a = ?", "SELECT 1 WHERE a = ?300000000",
            "UPDATE t SET a = '" + "x" * LONGEST + "', secret = ?", "(" * (DEEPEST + 1) + "?", "CASE " * (DEEPEST + 1) + "?",
        ):  # fmt: skip
            with self.subTest(sql[:80]):
                marks = sql.count("?")
                self.assertEqual([p.columns for p in placeholders(sql, marks)], [["?"]] * marks)
        self.assertEqual(shown(placeholders("SELECT 1 WHERE a = ?", 3)), "? ? ?")  # another number of values
        self.assertEqual(placeholders("SELECT 1 WHERE secret = ?200000"), [])  # (no list of 200,000 for one value)
        self.assertEqual(shown(placeholders("INSERT INTO t (a, secret) VALUES (? END], ?)", 2)), "a secret")
        self.assertEqual(shown(placeholders("SELECT 1 WHERE secret = " + "f(" * (DEEPEST - 1) + "?" + ")" * (DEEPEST - 1))), "secret")

    def test_as_many_values_as_sqlite_takes(self) -> None:
        many = placeholders("INSERT INTO t (a, secret) VALUES " + ",".join(["(?,?)"] * 16_383), 32_766)
        self.assertEqual((len(many), many[-2].columns, many[-1].columns), (32_766, ["a"], ["secret"]))
        for part in ("it''s ", "\\'"):
            self.assertEqual(shown(placeholders("UPDATE t SET a = '" + part * 16_000 + "', secret = ?", 1)), "secret")

    def test_none_takes_long(self) -> None:
        """A request waits for its profile. (The time of the processor: the clock's depends on what else the computer does.)"""
        names = ",".join(f"b{i}=?" for i in range(11_000))
        parts = {"(": "", "CASE ": "", "[x": "", "? ": "", "? a ": "", ":a": "", "INSERT(": "", "INSERT(a ": "", "REPLACE(a,": "", "INSERT INTO t OUTPUT a ": "", "$a ": "", "$a$": "", "(?)": "", "a=?1 OR ": "", "'": "", '"': "",
                 "VALUES (?),": "", "(VALUES (?)) AS s (a) ": "", "CASE a WHEN ? END ": "", "UNION SELECT ?, ? ": "INSERT INTO t (a, b) SELECT 1, 2 ", "?,": "a = (" * 490, "b": "? " * 40_000, "/*": "", "\\'": "'", "''": "'"}  # fmt: skip
        statements = [start + part * ((LONGEST - len(start)) // len(part)) for part, start in parts.items()]
        statements += ["".join(f"a{i} = (" for i in range(490)) + names, " ".join(f"$a{i}$" for i in range(12_000))]
        # Fifty names that stand for fifty others each, before thousands of values
        fifty = ", ".join("+".join(f"c{k}x{c}" for c in range(50)) + f" AS k{k}" for k in range(50))
        statements.append(f"SELECT {fifty} WHERE " + "+".join(f"k{k}" for k in range(50)) + " = " + "+".join(f"(b{i} = ?)" for i in range(4000)))
        self.assertIn(UNKNOWN, placeholders(statements[-1])[-1].columns)
        for sql in statements:
            self.assertLessEqual(len(sql), LONGEST)
            began = time.process_time()
            placeholders(sql)
            self.assertLess(time.process_time() - began, 2, sql[:60])
