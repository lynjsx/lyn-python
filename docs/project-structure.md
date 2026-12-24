# Project structure and lyn.json

Every Lyn port (PHP, Go, Python, Ruby, and the rest) uses the same project layout and the same `lyn.json`
keys, so a Lyn app looks the same whatever language runs it. This page is the same in every port; only the
code-entry file and the namespace syntax change. In lyn-python the code entry is `app/bootstrap.py`, and
Python has no namespaces: a source file is found by its folder.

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

Python's own modules come first where the names are the same: a module in `app/` can't be called `json.py` or
`calendar.py`, as `import calendar` gives Python's.

Other folders under `ui/` are yours: `ui/api/` for JSON endpoints, `ui/billing/` for a team's feature. Every
`.lynpy` and `.lpy` file under a source folder belongs to the project.

## File extensions

A source file ends in `.lynpy` or in `.lpy`: `Card.lynpy` and `Card.lpy` are the same kind of file. Use the one you
like, or both in one project; components, pages, layouts and hot reloading work across them. To switch, rename the
files: nothing in them changes, and addresses stay the same (`ui/pages/about.lpy` is still `/about`).

`"extension"` in lyn.json says which one the generators write (`lynpy make:...`, `lynpy make:crud`, `lynpy ui:add`,
`lynpy ui:install`, Studio's UI kit). `lynpy new my-app --ext=lpy` starts an app with it. The same component, page or
layout in a `.lynpy` and a `.lpy` file is an error that names both; the generators replace or refuse the file that is
there, whichever extension it has.

Every Lyn port has two extensions: its own `.lyn...` one, and `l` with the language's (`.lphp`, `.lrs`, `.lgo`).

## lyn.json

```json
{
    "name": "My app",
    "sources": ["ui"],
    "pages": "ui/pages",
    "components": "ui/components",
    "extension": "lynpy",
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
| `name` | The app's name: the title of a page that sets none (without it `.env`'s `APP_NAME`, else the folder's name), and the Admin Console's (`<name> Admin`) | none (`Lyn Admin`) |
| `sources` | The source folders. lyn-python has no namespaces, so a list (`["ui"]`) is all it needs; an object's keys are read as the folders | `["ui"]` |
| `pages` | The pages folder; `false` for none (`@route` endpoints still work) | `ui/pages` |
| `components` | The components folder: where `lynpy ui:add`, Studio's UI kit and the generators put components | `components` in the first source folder |
| `extension` | What the generators name source files: `"lynpy"` or `"lpy"`. Files of both are always read | `"lynpy"` |
| `public` | Static files, served as they are (never dotfiles) | `public/` |
| `cache` | Compiled files and the cache's data. Give it a folder of its own: `lynpy clear` deletes nothing in one that holds something of the app | `.lyn-cache` |
| `navigation` | `"spa"`: links load the next page in the background and keep shared layouts alive; `"mpa"`: every link loads a whole page | `"spa"` |
| `bootstrap` | The code every entry point runs first: `.env`, the database, auth, context | none |
| `database` | The default SQLite database: used when the bootstrap connects no database. Opened on the first query | none |
| `migrations` | The migrations folder: `lynpy migrate`, `lynpy make:migration`, Studio's Migrations tab | `database/migrations` |
| `port` | The port `lynpy serve` listens on unless `--port` is given | `8080` |

A key with a wrong value is named once, with its file and what it should be, and its default is used; so is a misspelled
key (`Lyn has no key "nmae". Did you mean "name"?`). `lynpy check`, `cache` and `build` fail until it is right. Only a
wrong `sources`, `bootstrap` or `middleware` stops the app, a bootstrap file that isn't there included: without them it
would run without its sign-in and access rules.

lyn-python: `.env`'s `DB_DATABASE` (read by the bootstrap of the default and the saas starter) can point at
another SQLite file, and the bootstrap may connect PostgreSQL or MySQL instead (`Db.connect(native=...)`, see database.md);
`database` is the SQLite fallback.

## Folder names and case

The standard folders are lowercase: `ui/pages`, `ui/components`. A port may keep another case only where its
language has a hard rule that requires it.

**lyn-python has no such rule.** Lyn loads `.lynpy` files itself, and Python's import system never sees them.
Page files are lowercase, as Python module names are (`ui/pages/index.lynpy`, `ui/pages/product_detail.lynpy`
for `/product-detail`); component files keep their component's name (`ui/components/Counter.lynpy`).

## Compatibility

Projects made before this layout keep their folders and their lyn.json:

- lyn-python: every key lyn-python read before (`sources`, `pages`, `cache`, `navigation`, `bootstrap`,
  `public`) means what it meant, and a `bootstrap.py` next to lyn.json works as it did (lyn.json names it).
  Migrations were already in `database/migrations`. lyn-python has no old key names, so it prints no notice. What else
  is different after the update: [What changes for an existing app](#what-changes-for-an-existing-app).
- Other ports read their old keys and folders too (for example COBOL's `src/`, Lua's `sourceDir`, Java's and
  OCaml's `title`, `data/`, `storage/`) and print one line naming the new key or folder, such as
  `lyn.json: "title" is now "name"`.

`lynpy new` only writes the standard layout.

## What `lynpy new` writes

Every preset (`--preset=default`, which is what `lynpy new my-app` makes; `minimal`; `api`; `saas`) writes the same base: `lyn.json`
with every key above, `.env` with a random `APP_KEY`, `.gitignore`, `app/bootstrap.py`, `public/style.css`,
`ui/pages/`, `ui/components/`, `database/migrations/` (empty folders get a `.gitkeep`). The presets differ in
what is in them:

| Preset | ui/pages | ui/components | Other |
| --- | --- | --- | --- |
| `default` | minimal + register, login, dashboard | Counter | users migration, `ui/api/auth.lynpy`, the database, the queue and auth in the bootstrap |
| `minimal` | layout, index, about | Counter | no database code (`database` still works) |
| `api` | (empty) | (empty) | `ui/api/endpoints.lynpy`, items migration |
| `saas` | default + projects, settings | Counter | default + projects migration. `/auth/login` and `/auth/signup`, where 0.8 had these pages, lead to `/login` and `/register` |

The app's name comes from its folder: `lynpy new my-shop` names it "My Shop" in `lyn.json` and `.env`.

## Upgrading an existing project

The folders can stay as they are. To use the standard layout:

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

### What changes for an existing app

Compared with lyn-python 0.8.0:

- **`lynpy new` makes the default starter**, with sign-up and a database: run `lynpy migrate` in it before `lynpy serve`. What it
  made before is `--minimal`. A folder that holds files is refused; the files used to be kept, and the others written around them.
- **`lynpy make:crud User`** (the table of accounts) makes a page for the role `admin`; it was for whoever is signed in. Pages that are
  there stay as they are.
- **Commands don't run the migrations of the bootstrap file.** `Db.Migrator().run_dir()` in it runs when the app is served, as
  before, and not for `lynpy migrate:status`, `queue:work` and the others. Run `lynpy migrate` when you deploy.
- **A built app is in production.** After `lynpy build` (or `cache`), an app with neither `LYN_ENV` nor `APP_ENV`, not in `.env`
  either, was in development under Gunicorn or Uvicorn. `lynpy serve` stays for developing. In production, an app without
  `APP_KEY` says so in the log at its start.
- **Commands need an app**: in a folder without a `lyn.json` (or `bootstrap.py`, or `ui/` with source files), also above it, they
  stop. `lynpy check` there used to say that all was well.
- New migrations are named `2026_12_24_120000_create_notes`, and always sort after the ones that are there, those named
  `20261224120000_...` included.
- A page without a title has the app's name. It was "Lyn Python".
- A mistake in a source file is one line in the server's log, and the traceback of another error begins at the app's own code.

Compared with lyn-python 0.7.3, for an app that is older still. Most apps notice none of it; look for what yours uses.

**lyn.json and starting**

- `LYN_ENV` and `APP_ENV`: a name other than `development`, `dev`, `local`, `test` and `testing` counts as production now (`staging`, or a
  misspelled `prodution`), and the log says so once. Such an app was in development before, with Studio and hot reload.
- A comment after a quoted value in `.env` is left out: `APP_ENV="production" # live` is `production`. The quotes used to stay in the
  value, so such an app ran in development.
- Run `lynpy check` first. It fails for mistakes in lyn.json that were passed over before: a wrong type, a misspelled key,
  a `bootstrap` file that isn't there. A wrong `sources`, `bootstrap` or `middleware` stops the app.
- `name`, `components`, `extension`, `database`, `migrations` and `port` are read. If your lyn.json had one of them for
  another purpose, rename that. Where `LYN_APP_SECRET`
  isn't set, `APP_KEY` signs sessions and links now, so that they last over a restart.
- `lynpy clear` (since 0.9.0) deletes nothing, and exits with 1, when the `cache` folder holds something of the app. With
  `"cache": "."` it deleted the app. In a folder that isn't named `.lyn-cache`, files that aren't Lyn's stay.
- `lynpy check nosuch`, for a folder that isn't there, exits with 1.
- The bootstrap file's folder is on the import path, after Python's own modules.
- `lynpy serve` takes up edited `.py` modules of the app, so what such a module kept in memory is gone after you save it.
  `--no-hot` doesn't run an edited bootstrap file again.

**Errors**

- `job_progress()` and `job:<id>` say `The job failed` in development too. Raise `RpcError` for a text that visitors should read.
- Details of an error (message, source, stack) are shown on the computer the server runs on only. A phone on your network, or a
  tunnel's visitor, gets the plain page that production has, from a development server too. The terminal has the details.
- Passwords and keys are replaced by dots in what an error shows, to you as well.
- For you, the JSON of an error also has `exception`, `file` and `line`.

**Database**

- `Db.has_table()`, `Db.columns()` and the lists of roles and accounts raise when the database can't be reached. They said "no"
  or gave nothing before, which looked like an empty database.
- While it can't be reached, visitors whose session is an account of the `users` table get a 500. They were taken for signed out before.
- `query()` commits a write that returns rows (`INSERT ... RETURNING`).
- A failed migration's message begins with the migration's name.
- An entry of the file cache holds its key as text, so that Studio can list it.

**Schedules**

- An expression, time or time zone that can't be read no longer stops the app: that task shows its error (Studio,
  `lynpy schedule:list`, the log), and the others run.
- A day of the month together with a weekday means either of them, as in cron: `0 0 13 * 5` is the 13th and every Friday. Steps
  count from the field's first value (`*/10` in the days is 1, 11, 21, 31). `7` is Sunday too. `@daily`, `@weekly` and the like work.
- `lynpy schedule:work` runs what was due in the last 60 minutes while another task took its time.

**Pages and answers**

- An expression that goes on over several lines (`{note and` with the markup on the next line) is followed in the browser as one on a
  single line is. Before, it stayed as the server had rendered it, and in a component that others use it was a `SyntaxError`.
- `<select value={x}>` selects its option on the server already, and `<textarea value={True}>` holds `1`, as an input does.
- A redirect to an address with a control character raises, and one with a space in front counts as another site's. A character
  outside ASCII is percent-encoded in `Location` (`/café` is `/caf%C3%A9`).
- A header with a character outside ASCII goes out in UTF-8. Before, `é` was sent as one byte of Latin-1, and `ā` or `日` broke
  the connection.
- `live()` events are numbered by the time in milliseconds, not from 1.
- An OAuth profile whose id is missing, empty, a list or an object is refused.

**Mail**

- `Cc`, `Bcc` and `Reply-To` in `headers=` reach Resend, Postmark and Mailgun as such, and `To` there adds recipients. `From` and
  `Subject` there raise `ValueError`: use `from_addr=` and `subject=`.
- When the server refuses some of the recipients, the others get the mail and it isn't sent again; the refusal is logged.
- In development, the last 50 mails are kept for Studio ([what is kept](studio-lsp-testing.md#what-is-kept-for-these-pages)).

**Admin Console**

- Signing in to the console doesn't sign you in to the app's pages.
- While the `users` table decides who gets in and the database can't be reached, the console is closed for everybody: pages answer
  403, the API 503.
- One address can sign in 10 times a minute, successful sign-ins counted too; then it gets 429. One account takes 20 tries in 5 minutes
  (30 in 15 before) from addresses that haven't signed in to it in the last 30 days.
- Access Control only takes roles and groups that exist: in a seed or a migration, make the roles first, then the groups with these
  roles, then add the members.
- `auto_load=True` counts for `table`, `stats`, `chart`, `log` and `detail` only. A `form`, `action`, `import` or `custom` panel never
  runs before somebody clicks.
- Two `@admin` functions of one name in two files have the file in their id.
- Studio's **Lock File** page is gone: `lyn-ui.lock.json` is still written.

**Types** (for apps checked with mypy or pyright)

- `security_headers` in lyn.json takes texts, whole numbers and `null`.
