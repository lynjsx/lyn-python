"""Online component registry: browse and install `.lynpy` components from a GitHub repository.

The default repository is `lynjsx/python-components`. Each component has its own folder:

    components/<Category>/<Name>/
      component/<Name>.lynpy   # the component you install
      demo/Demo.lynpy          # a `Demo()` component that shows it in use
      docs/README.md           # props and usage
      faq/FAQ.md               # questions and answers
      preview/preview.svg      # 16:9 picture for the listing (svg, png, jpg or webp)

A `registry.json` at the repository root lists the components with their metadata. Without one, the folders
above are found through GitHub's tree API.

Pinning: a branch moves, so what was listed or reviewed may not be what gets installed. Every call first
resolves the branch to a commit SHA, and reads all files at that commit. Installs are recorded in
`lyn-ui.lock.json` at the project root: repository, branch, commit, and the sha256 of the downloaded source
and of the installed file. Installing the same file at a recorded commit again must give the same bytes.

Same rules as Lyn PHP's RemoteRegistry: owner/repo, branch and file paths are validated (no `..`, no
absolute paths, only https://github.com URLs are built), and a component must compile before it is written.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Iterable
from urllib.parse import quote, urlsplit

from .._sources import EXTENSIONS, stem
from .._sources import extension as source_extension
from ..http.response import shown_address
from .kit import BUNDLE_EXTENSION, UiError, UiKit

DEFAULT_REPO = "lynjsx/python-components"
DEFAULT_BRANCH = "main"
LOCK_FILE = "lyn-ui.lock.json"
CACHE_TTL = 300  # seconds a listing is reused from the cache folder
COMMIT_TTL = 60  # seconds a branch's resolved commit is reused: one Studio action sees one commit
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_BRANCH_RE = re.compile(r"[A-Za-z0-9_./-]+\Z")
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.IGNORECASE)
_IMAGE_RE = re.compile(r"\.(svg|png|jpe?g|webp)\Z", re.IGNORECASE)
_NESTED_RE = re.compile(r"^components/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/(component|demo|docs|faq|preview)/(.+)$")
_FLAT_RE = re.compile(r"^(?:components/)?([A-Za-z0-9_-]+)/(component|demo|docs|faq|preview)/(.+)$")

Fetcher = Callable[[str], "dict[str, Any]"]


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to the same owner and repository on the same host. Elsewhere could be a server of the
    network this machine is in, or somebody else's repository (GitHub redirects a transferred one to a numeric id)."""

    @staticmethod
    def _repository(path: str) -> list[str]:
        return [p.lower() for p in path.split("/") if p and p != "repos"][:2]

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        to = urlsplit(str(newurl))
        if to.scheme != "https" or to.netloc.lower() != urlsplit(req.full_url).netloc.lower():
            raise urllib.error.HTTPError(newurl, code, "Refusing a redirect to another host", headers, fp)
        if self._repository(to.path) != self._repository(urlsplit(req.full_url).path):
            raise urllib.error.HTTPError(newurl, code, "The repository has moved: use its new name", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class RemoteRegistry:
    DEFAULT_REPO = DEFAULT_REPO
    DEFAULT_BRANCH = DEFAULT_BRANCH
    LOCK_FILE = LOCK_FILE

    _fetcher: Fetcher | None = None
    _commits: dict[str, tuple[str, float]] = {}
    _lock = threading.Lock()
    _installing = threading.Lock()

    # --- Listing -----------------------------------------------------------------------------------------

    @classmethod
    def list(
        cls,
        repo: str = DEFAULT_REPO,
        branch: str = DEFAULT_BRANCH,
        cache_dir: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """The components in a repository, with their demo, docs, faq and preview files.

        `commit` is the SHA the branch pointed at. Every listed file (and `imageUrl`) is read at that commit,
        and passing it as `branch` to preview() or install() gets exactly those files.
        """
        repo = cls.validate_repo(repo)
        branch = cls.validate_branch(branch)
        cache_file = (
            os.path.join(cache_dir, "remote-ui-" + hashlib.sha256(f"{repo}@{branch}".encode()).hexdigest() + ".json")
            if cache_dir
            else None
        )
        if not refresh and cache_file and os.path.isfile(cache_file):
            age = time.time() - os.path.getmtime(cache_file)
            if 0 <= age < CACHE_TTL:
                try:
                    with open(cache_file, "r", encoding="utf-8") as fh:
                        cached = json.load(fh)
                    if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                        cached["cached"] = True
                        return cached
                except (OSError, ValueError):
                    pass

        commit = cls.resolve_commit(repo, branch)
        if commit is None:
            # No such branch, or a repository without commits yet
            return cls._store(cache_file, cls._finalize(repo, branch, "github", [], None))

        reg = cls._fetch(f"https://raw.githubusercontent.com/{repo}/{commit}/registry.json")
        if reg["status"] == 200:
            try:
                data = json.loads(reg["body"])
            except ValueError:
                data = None
            if isinstance(data, (dict, list)):
                raw_items = data.get("components") if isinstance(data, dict) else data
                items = [cls._registry_item(e, repo, commit) for e in (raw_items if isinstance(raw_items, list) else [])]
                return cls._store(
                    cache_file, cls._finalize(repo, branch, "registry.json", [i for i in items if i], commit)
                )

        tree = cls._fetch(f"https://api.github.com/repos/{repo}/git/trees/{commit}?recursive=1")
        if tree["status"] in (404, 409):
            return cls._store(cache_file, cls._finalize(repo, branch, "github", [], commit))
        if tree["status"] != 200:
            raise UiError(f"Could not query GitHub repository {repo} (HTTP {tree['status']})")
        try:
            nodes = json.loads(tree["body"]).get("tree", [])
        except (ValueError, AttributeError):
            nodes = []
        blobs = [n["path"] for n in nodes if isinstance(n, dict) and n.get("type") == "blob" and isinstance(n.get("path"), str)]
        return cls._store(cache_file, cls._finalize(repo, branch, "github-tree", cls._tree_items(blobs, repo, commit), commit))

    @classmethod
    def _registry_item(cls, entry: Any, repo: str, commit: str) -> dict[str, Any] | None:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str) or not entry["file"]:
            return None
        file = entry["file"].lstrip("/")
        if not cls.is_component_file(file):
            return None

        def asset(key: str, check: Callable[[str], bool]) -> str | None:
            val = entry.get(key)
            if isinstance(val, str) and check(val.lstrip("/")):
                return val.lstrip("/")
            return None

        contrib = entry.get("contributor") if isinstance(entry.get("contributor"), dict) else {}
        image = asset("image", cls.is_image_file)
        tags = entry.get("tags") if isinstance(entry.get("tags"), list) else []
        return {
            "name": str(entry.get("name") or cls._base_name(file)),
            "version": str(entry.get("version") or "1.0.0"),
            "description": str(entry.get("description") or ""),
            "category": str(entry.get("category") or "General"),
            "author": str(contrib.get("name") or entry.get("author") or repo.split("/")[0]),
            "website": cls.sanitize_http_url(str(contrib.get("website") or entry.get("website") or "")),
            "contributedAt": str(contrib.get("date") or entry.get("contributedAt") or entry.get("date") or ""),
            "tags": [str(t) for t in tags],
            "file": file,
            "demo": asset("demo", cls.is_asset_file),
            "docs": asset("docs", cls.is_asset_file),
            "faq": asset("faq", cls.is_asset_file),
            "image": image,
            "imageUrl": f"https://raw.githubusercontent.com/{repo}/{commit}/{quote(image)}" if image else None,
            "kind": "bundle" if file.endswith(BUNDLE_EXTENSION) else "lyn",
        }

    @classmethod
    def _tree_items(cls, blobs: list[str], repo: str, commit: str) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        standalone: list[str] = []
        checks = {
            "component": cls.is_component_file,
            "demo": cls.is_asset_file,
            "docs": cls.is_asset_file,
            "faq": cls.is_asset_file,
            "preview": cls.is_image_file,
        }
        for path in blobs:
            m = _NESTED_RE.match(path)
            if m:
                category = m.group(1).replace("-", " ").replace("_", " ").title()
                key, name, section = f"{category}/{m.group(2)}", m.group(2), m.group(3)
            else:
                m = _FLAT_RE.match(path)
                if not m:
                    if cls.is_component_file(path):
                        standalone.append(path)
                    continue
                category, key, name, section = "Components", m.group(1), m.group(1), m.group(2)
            g = grouped.setdefault(key, {"name": name, "category": category, "file": None, "demo": None, "docs": None, "faq": None, "image": None})
            slot = "file" if section == "component" else "image" if section == "preview" else section
            if g[slot] is None and checks[section](path):
                g[slot] = path

        owner = repo.split("/")[0]
        items: list[dict[str, Any]] = []
        for g in grouped.values():
            if g["file"] is None:
                continue
            bundle = g["file"].endswith(BUNDLE_EXTENSION)
            tags = [g["category"].lower(), "bundle" if bundle else "lynpy"] + [s for s in ("demo", "docs", "faq") if g[s]]
            items.append(
                {
                    **g,
                    "version": "1.0.0",
                    "description": f"Component package from {repo}",
                    "author": owner,
                    "website": f"https://github.com/{owner}",
                    "contributedAt": "",
                    "tags": list(dict.fromkeys(tags)),
                    "imageUrl": f"https://raw.githubusercontent.com/{repo}/{commit}/{quote(g['image'])}" if g["image"] else None,
                    "kind": "bundle" if bundle else "lyn",
                }
            )
        for file in standalone:
            folder = os.path.dirname(file)
            category = os.path.basename(folder).capitalize() if folder else "General"
            bundle = file.endswith(BUNDLE_EXTENSION)
            items.append(
                {
                    "name": cls._base_name(file),
                    "version": "1.0.0",
                    "description": f"Component from {repo} ({file})",
                    "category": category,
                    "author": owner,
                    "website": None,
                    "contributedAt": "",
                    "tags": [category.lower(), "bundle" if bundle else "lynpy"],
                    "file": file,
                    "demo": None,
                    "docs": None,
                    "faq": None,
                    "image": None,
                    "imageUrl": None,
                    "kind": "bundle" if bundle else "lyn",
                }
            )
        return items

    @staticmethod
    def _finalize(repo: str, branch: str, source: str, items: list[dict[str, Any]], commit: str | None) -> dict[str, Any]:
        categories = sorted({str(i.get("category") or "General") for i in items if i.get("category") != ""})
        tags = sorted({str(t).strip().lower() for i in items for t in i.get("tags", []) if str(t).strip()})
        return {
            "repo": repo,
            "branch": branch,
            "commit": commit,
            "source": source,
            "empty": not items,
            "cached": False,
            "categories": categories,
            "tags": tags,
            "items": items,
        }

    @staticmethod
    def _store(cache_file: str | None, result: dict[str, Any]) -> dict[str, Any]:
        if cache_file:
            try:
                os.makedirs(os.path.dirname(cache_file), exist_ok=True)
                with open(cache_file, "w", encoding="utf-8") as fh:
                    json.dump(result, fh, ensure_ascii=False)
            except OSError:
                pass
        return result

    # --- Reading files -----------------------------------------------------------------------------------

    @classmethod
    def preview(cls, file: str, repo: str = DEFAULT_REPO, branch: str = DEFAULT_BRANCH) -> dict[str, Any]:
        """The text of a component, demo, docs or faq file. `branch` may be a branch or a commit SHA; `commit`
        says which commit the file was read at, and `sha256` is the hash of the downloaded bytes."""
        repo = cls.validate_repo(repo)
        branch = cls.validate_branch(branch)
        file = str(file).lstrip("/")
        if not cls.is_asset_file(file):
            raise UiError(f"Invalid remote component file path: '{file}'")
        commit = cls.resolve_commit(repo, branch)
        if commit is None:
            raise UiError(f"{repo} has no branch or commit '{branch}'")

        url = f"https://raw.githubusercontent.com/{repo}/{commit}/{quote(file)}"
        resp = cls._fetch(url)
        if resp["status"] >= 500:
            # raw.githubusercontent.com had a transient error: the contents API serves the same bytes
            api = cls._fetch(f"https://api.github.com/repos/{repo}/contents/{quote(file)}?ref={commit}")
            if api["status"] == 200:
                try:
                    content = json.loads(api["body"]).get("content")
                    if isinstance(content, str):
                        resp = {"status": 200, "body": base64.b64decode(content).decode("utf-8")}
                except (ValueError, AttributeError, UnicodeDecodeError):
                    pass
        if resp["status"] != 200:
            raise UiError(f"Could not fetch {file} from {repo} (HTTP {resp['status']})")

        body = resp["body"]
        pinned = {
            "repo": repo,
            "branch": branch,
            "commit": commit,
            "url": url,
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }
        if file.endswith(BUNDLE_EXTENSION):
            try:
                bundle = json.loads(body)
            except ValueError:
                bundle = None
            src = bundle.get("source") if isinstance(bundle, dict) and isinstance(bundle.get("source"), str) else body
            return {"file": file, "kind": "bundle", "source": src, "bundle": bundle if isinstance(bundle, dict) else None, **pinned}
        kind = "markdown" if file.endswith(".md") else "lyn"
        return {"file": file, "kind": kind, "source": body, "bundle": None, **pinned}

    @classmethod
    def resolve_commit(cls, repo: str, branch: str) -> str | None:
        """The commit SHA `branch` points at (a SHA is returned as it is, without a request), or None when there
        is no such branch or the repository has no commits yet."""
        repo = cls.validate_repo(repo)
        branch = cls.validate_branch(branch)
        if _SHA_RE.match(branch):
            return branch.lower()
        key = f"{repo}@{branch}"
        with cls._lock:
            hit = cls._commits.get(key)
            if hit and time.time() - hit[1] < COMMIT_TTL:
                return hit[0]
        resp = cls._fetch(f"https://api.github.com/repos/{repo}/commits/{quote(branch, safe='')}")
        # 404: no such repository or branch; 409: an empty repository; 422: no commit by that name
        if resp["status"] in (404, 409, 422):
            return None
        sha = None
        if resp["status"] == 200:
            try:
                sha = json.loads(resp["body"]).get("sha")
            except (ValueError, AttributeError):
                sha = None
        if not isinstance(sha, str) or not _SHA_RE.match(sha):
            # Not falling back to the branch name: then nothing would say which code was installed
            raise UiError(f"Could not resolve {repo}@{branch} to a commit (HTTP {resp['status']})")
        sha = sha.lower()
        with cls._lock:
            cls._commits[key] = (sha, time.time())
        return sha

    # --- Installing --------------------------------------------------------------------------------------

    @classmethod
    def install(
        cls,
        file: str,
        dest_dir: str,
        repo: str = DEFAULT_REPO,
        branch: str = DEFAULT_BRANCH,
        overwrite: bool = False,
        lock_file: str | None = None,
        commit: str | None = None,
        problem: Callable[[], str | None] | None = None,
        have: Iterable[str] | None = None,
        extension: str = EXTENSIONS[0],
    ) -> dict[str, Any]:
        """Downloads a component, checks that it compiles, writes it into dest_dir and records it in the lock file.

        `commit` installs that commit (say, the one a listing was read at) without looking up where the branch
        points now; the lock still records `branch`. If the lock file already has this file from the same
        repository at the same commit, the download must hash the same: a commit's content never changes, so a
        difference means the download was changed on the way, and nothing is written. `problem`, `have` and `extension`: see UiKit.install.
        Returns path, repo, branch, commit, file, url, sourceSha256, sha256, installedAt and lockFile.
        """
        file = str(file).lstrip("/")
        if not cls.is_component_file(file):
            raise UiError(f"Only {', '.join('.' + e for e in EXTENSIONS)} and {BUNDLE_EXTENSION} component files can be installed: '{file}'")
        if commit is not None and not _SHA_RE.match(str(commit)):
            raise UiError(f"Not a commit SHA: '{commit}'")
        prev = cls.preview(file, repo, commit or branch)
        if commit is not None:
            prev["branch"] = cls.validate_branch(branch)

        with cls._installing:  # one at a time: each reads the lock file, and writes it with its own entry added
            return cls._install(prev, file, dest_dir, overwrite, lock_file, problem, have, extension)

    @classmethod
    def _install(
        cls, prev: dict[str, Any], file: str, dest_dir: str, overwrite: bool, lock_file: str | None, problem: Callable[[], str | None] | None,
        have: Iterable[str] | None, extension: str,
    ) -> dict[str, Any]:  # fmt: skip
        lock_path = lock_file or os.path.join(cls.project_root(dest_dir), LOCK_FILE)
        lock = cls._read_lock(lock_path)
        for entry in lock["components"].values():
            if (
                entry.get("repo") == prev["repo"]
                and entry.get("file") == file
                and entry.get("commit") == prev["commit"]
                and entry.get("sourceSha256") != prev["sha256"]
            ):
                raise UiError(
                    f"{file} from {prev['repo']}@{prev['commit']} doesn't match the sha256 in {lock_path}: "
                    "the download was changed on the way, nothing was installed"
                )

        if prev["kind"] == "bundle":
            raw = json.dumps(prev["bundle"]) if prev["bundle"] is not None else prev["source"]
            path = UiKit.install(raw, dest_dir, overwrite=overwrite, problem=problem, have=have, extension=extension)
        else:
            name = UiKit.sanitize_name(cls._base_name(file))
            if not UiKit._component_names(prev["source"], f"{name}.{extension}"):
                raise UiError(f"{file} has no components (Capitalized functions)")
            path = UiKit._write(name, prev["source"], dest_dir, overwrite, problem, extension)

        with open(path, "rb") as fh:
            installed_sha = hashlib.sha256(fh.read()).hexdigest()
        installed = {
            "repo": prev["repo"],
            "branch": prev["branch"],
            "commit": prev["commit"],
            "file": file,
            "url": prev["url"],
            "sourceSha256": prev["sha256"],
            "sha256": installed_sha,
            "installedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        lock["components"][cls._lock_key(lock_path, path)] = installed
        lock["components"] = dict(sorted(lock["components"].items()))
        try:
            with open(lock_path, "w", encoding="utf-8") as fh:
                json.dump(lock, fh, indent=4, ensure_ascii=False)
                fh.write("\n")
        except OSError as exc:
            raise UiError(f"Installed {path}, but could not write {lock_path}: {exc}") from exc
        return {"path": path, **installed, "lockFile": lock_path}

    @classmethod
    def verify_lock(cls, lock_file: str) -> dict[str, str]:
        """Checks the installed files a lock file records. Returns the problems by path (relative to the lock
        file): 'missing' or 'modified'. An empty dict means every recorded file is as it was installed."""
        base = os.path.dirname(os.path.abspath(lock_file))
        problems: dict[str, str] = {}
        for rel, entry in cls._read_lock(lock_file)["components"].items():
            path = os.path.join(base, rel)
            if not os.path.isfile(path):
                problems[rel] = "missing"
                continue
            with open(path, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() != entry.get("sha256"):
                    problems[rel] = "modified"
        return problems

    @staticmethod
    def _read_lock(lock_file: str) -> dict[str, Any]:
        if not os.path.isfile(lock_file):
            return {"lockfileVersion": 1, "components": {}}
        try:
            with open(lock_file, "r", encoding="utf-8") as fh:
                lock = json.load(fh)
        except (OSError, ValueError):
            lock = None
        if not isinstance(lock, dict) or not isinstance(lock.get("components"), dict):
            # Never overwrite a lock file we can't read: it is the record of what was installed
            raise UiError(f"{lock_file} is not a Lyn UI lock file")
        return {"lockfileVersion": 1, "components": lock["components"]}

    @staticmethod
    def _lock_key(lock_file: str, path: str) -> str:
        """The installed file's path relative to the lock file's folder, with / (lock files are shared across OSes)."""
        base = os.path.realpath(os.path.dirname(os.path.abspath(lock_file)))
        full = os.path.realpath(path)
        rel = os.path.relpath(full, base) if full.startswith(base + os.sep) else full
        return rel.replace(os.sep, "/")

    @staticmethod
    def project_root(directory: str) -> str:
        """The nearest folder at or above `directory` with lyn.json or pyproject.toml, else `directory`."""
        start = os.path.abspath(directory)
        while not os.path.isdir(start) and os.path.dirname(start) != start:
            start = os.path.dirname(start)
        cur = start
        while True:
            if any(os.path.isfile(os.path.join(cur, m)) for m in ("lyn.json", "pyproject.toml")):
                return cur
            parent = os.path.dirname(cur)
            if parent == cur:
                return os.path.abspath(directory)
            cur = parent

    # --- Validation --------------------------------------------------------------------------------------

    @staticmethod
    def validate_repo(repo: str) -> str:
        repo = str(repo).strip()
        if not _REPO_RE.match(repo) or ".." in repo:
            raise UiError(f"Invalid GitHub repository '{repo}' (expected owner/repo)")
        return repo

    @staticmethod
    def validate_branch(branch: str) -> str:
        branch = str(branch).strip()
        if branch == "" or ".." in branch or branch.startswith("/") or not _BRANCH_RE.match(branch):
            raise UiError(f"Invalid branch name: '{branch}'")
        return branch

    @staticmethod
    def _safe_path(file: str) -> bool:
        return bool(file) and not file.startswith("/") and ".." not in file and "\\" not in file and "\x00" not in file

    @classmethod
    def is_component_file(cls, file: str) -> bool:
        return cls._safe_path(file) and (file.endswith(BUNDLE_EXTENSION) or source_extension(file) != "")

    @classmethod
    def is_asset_file(cls, file: str) -> bool:
        return cls.is_component_file(file) or (cls._safe_path(file) and file.endswith(".md"))

    @classmethod
    def is_image_file(cls, file: str) -> bool:
        return cls._safe_path(file) and bool(_IMAGE_RE.search(file))

    @staticmethod
    def sanitize_http_url(url: str) -> str | None:
        url = str(url).strip()
        return shown_address(url) if re.match(r"https?://[^\s/$.?#]", url, re.IGNORECASE) else None

    @staticmethod
    def _base_name(file: str) -> str:
        base = os.path.basename(file)
        return base[: -len(BUNDLE_EXTENSION)] if base.endswith(BUNDLE_EXTENSION) else stem(base)

    # --- HTTP --------------------------------------------------------------------------------------------

    @classmethod
    def set_fetcher(cls, fetcher: Fetcher | None) -> None:
        """Replace HTTP GETs (for tests): fetcher(url) returns {"status": int, "body": str}."""
        cls._fetcher = fetcher
        with cls._lock:
            cls._commits = {}

    @classmethod
    def reset(cls) -> None:
        cls.set_fetcher(None)

    @classmethod
    def _fetch(cls, url: str) -> dict[str, Any]:
        if cls._fetcher is not None:
            return cls._fetcher(url)
        opener = urllib.request.build_opener(_SameHostRedirects())
        last: dict[str, Any] = {"status": 503, "body": ""}
        for attempt in range(1, 4):
            req = urllib.request.Request(url, headers={"User-Agent": "lyn-studio", "Accept": "application/vnd.github+json"})
            try:
                with opener.open(req, timeout=8) as resp:
                    raw = resp.read(MAX_RESPONSE_BYTES + 1)
                    status = resp.status
            except urllib.error.HTTPError as exc:
                raw = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp else b""
                status = exc.code
            except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
                if attempt < 3:
                    time.sleep(0.15 * attempt)
                    continue
                raise UiError(f"Failed to fetch {url}: {exc}") from exc
            if len(raw) > MAX_RESPONSE_BYTES:
                raise UiError(f"{url} is larger than {MAX_RESPONSE_BYTES} bytes")
            last = {"status": status, "body": raw.decode("utf-8", errors="replace")}
            if status not in (502, 503, 504):
                return last
            if attempt < 3:
                time.sleep(0.15 * attempt)
        return last
