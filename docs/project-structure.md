# Project structure and lyn.json

Every Lyn port (PHP, Go, Python, Ruby, and the rest) uses the same project layout and the same `lyn.json`
keys, so a Lyn app looks the same whatever language runs it. This page is the same in every port; only the
code-entry file and the namespace syntax change. In lyn-python the code entry is `app/bootstrap.py`, and
Python has no namespaces: a `.lynpy` file is found by its folder.

## The layout

`lynpy new my-app` creates:

```
my-app/
├── lyn.json              the project's settings (below)
├── .env                  APP_ENV, APP_KEY (random), APP_NAME, DB settings; never committed
├── .gitignore            .env, the cache, database/*.sqlite
├── ui/
│   ├── pages/            pages: ui/pages/index.lynpy is /, ui/pages/layout.lynpy wraps them
│   └── components/       components the pages use
├── public/               static files (images, CSS, favicon), served as they are
├── database/
│   ├── app.sqlite        the default SQLite database (created on first use, gitignored)
│   └── migrations/       migrations, run in file-name order
├── app/                  server code in Python, with the bootstrap (lyn-python: app/bootstrap.py)
└── tests/                optional
```

lyn-python's `app/` folder is on the import path once the bootstrap runs, so a page imports a module there by
its name: `from shop_store import ShopStore` loads `app/shop_store.py`.

Other folders under `ui/` are yours: `ui/api/` for JSON endpoints, `ui/billing/` for a team's feature. Every
`.lynpy` file under a source folder belongs to the project.

## lyn.json

```json
{
    "name": "My app",
    "sources": ["ui"],
    "pages": "ui/pages",
    "components": "ui/components",
    "public": "public",
    "cache": ".lyn-cache",
    "navigation": "spa",
    "bootstrap": "app/bootstrap.py",
    "database": "database/app.sqlite",
    "migrations": "database/migrations",
    "port": 8080
}
```

Every key may be left out; the default is used then. `lynpy new` writes them all so they are easy to find and
change. Paths are relative to the folder lyn.json is in (absolute paths work too).

| Key | Meaning | Default |
| --- | --- | --- |
| `name` | The app's name: the Admin Console's title (`<name> Admin`) | none (`Lyn Admin`) |
| `sources` | The source folders. lyn-python has no namespaces, so a list (`["ui"]`) is all it needs; an object's keys are read as the folders | `["ui"]` |
| `pages` | The pages folder; `false` for none (`@route` endpoints still work) | `ui/pages` |
| `components` | The components folder: where `lynpy ui:add`, Studio's UI kit and the generators put components | `components` in the first source folder |
| `public` | Static files, served as they are (never dotfiles) | `public/` |
| `cache` | Compiled files and the cache's data | `.lyn-cache` |
| `navigation` | `"spa"`: links load the next page in the background and keep shared layouts alive; `"mpa"`: every link loads a whole page | `"spa"` |
| `bootstrap` | The code every entry point runs first: `.env`, the database, auth, context | none |
| `database` | The default SQLite database: used when the bootstrap connects no database. Opened on the first query | none |
| `migrations` | The migrations folder: `lynpy migrate`, `lynpy make:migration`, Studio's Migrations tab | `database/migrations` |
| `port` | The port `lynpy serve` listens on unless `--port` is given | `8080` |

lyn-python: `.env`'s `DB_DATABASE` (read by the bootstrap `lynpy new --preset=saas` writes) can point at
another SQLite file, and the bootstrap may connect PostgreSQL or MySQL instead (`Db.connect(native=...)`, see database.md);
`database` is the SQLite fallback.

## Folder names and case

The standard folders are lowercase: `ui/pages`, `ui/components`. A port may keep another case only where its
language has a hard rule that requires it.

**lyn-python has no such rule.** Lyn loads `.lynpy` files itself, and Python's import system never sees them.
Page files are lowercase, as Python module names are (`ui/pages/index.lynpy`, `ui/pages/product_detail.lynpy`
for `/product-detail`); component files keep their component's name (`ui/components/Counter.lynpy`).

## Compatibility

Projects made before this layout keep working unchanged:

- lyn-python: every key lyn-python read before (`sources`, `pages`, `cache`, `navigation`, `bootstrap`,
  `public`) means what it meant, and a `bootstrap.py` next to lyn.json works as it did (lyn.json names it).
  Migrations were already in `database/migrations`. lyn-python has no old key names, so it prints no notice.
- Other ports read their old keys and folders too (for example COBOL's `src/`, Lua's `sourceDir`, Java's and
  OCaml's `title`, `data/`, `storage/`) and print one line naming the new key or folder, such as
  `lyn.json: "title" is now "name"`.

`lynpy new` only writes the standard layout.

## What `lynpy new` writes

Every preset (`--preset=minimal`, the default; `--preset=api`; `--preset=saas`) writes the same base: `lyn.json`
with every key above, `.env` with a random `APP_KEY`, `.gitignore`, `app/bootstrap.py`, `public/style.css`,
`ui/pages/`, `ui/components/`, `database/migrations/` (empty folders get a `.gitkeep`). The presets differ in
what is in them:

| Preset | ui/pages | ui/components | Other |
| --- | --- | --- | --- |
| `minimal` (default) | layout, index, about | Counter | no database code (`database` still works) |
| `api` | (empty) | (empty) | `ui/api/endpoints.lynpy` |
| `saas` | minimal + auth/login, auth/signup, dashboard | Counter | users migration, `ui/api/auth.lynpy`, `.env`, the database, the queue and auth in the bootstrap |

The app's name comes from its folder: `lynpy new my-shop` names it "My Shop" in `lyn.json` and `.env`.

## Upgrading an existing project

Nothing has to change. To use the standard layout:

1. Move `bootstrap.py` into `app/` (`git mv bootstrap.py app/bootstrap.py`) with the Python modules it and
   the pages import, and set `"bootstrap": "app/bootstrap.py"`. Imports stay as they are: `app/` is on the
   import path. A path built from `__file__` in a moved module now starts one folder lower
   (`os.path.dirname(os.path.dirname(os.path.abspath(__file__)))` is the project folder).
2. Move SQLite files from `data/` or `storage/` to `database/` if you like, and name the one the app uses in
   `"database"`; Studio's Database tab then shows it even when the app opens it with `sqlite3` itself.
3. Add the keys you want: `name`, `components`, `database`, `migrations`, `port`.
4. Set `APP_KEY` in `.env` (`python -c "import secrets; print(secrets.token_hex(32))"`): sessions and
   signed links use it when `LYN_APP_SECRET` isn't set.

The examples in `examples/` were upgraded this way.
