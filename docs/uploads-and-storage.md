# File Uploads, Local Disk & S3/R2 Storage

## Multipart File Uploads (`UploadedFile`)

`lyn.http.Request` includes a zero-dependency pure-bytes `multipart/form-data` parser (compatible with Python 3.10–3.15+ without `cgi`). Inject uploaded files directly into `@route` endpoints:

```python
from lyn import Storage, UploadedFile, RpcError

@route("/api/upload", method="POST")
def upload_attachment(file):
    if not isinstance(file, UploadedFile):
        raise RpcError("Missing file upload", 400)

    file.validate(
        max_bytes=5 * 1024 * 1024,
        allowed_types=["image/*", "application/pdf", "text/plain"],
        extensions=["png", "jpg", "jpeg", "webp", "pdf", "txt"],
    )
    # Stored under a random name: the client's file name is for display only.
    key = file.store("attachments", disk="local")
    return {"ok": True, "key": key, "name": file.filename, "url": Storage.temporary_url(key)}
```

## Links that expire (`Storage.temporary_url()`)

```python
Storage.temporary_url("attachments/a1b2.pdf", expires=600)                 # /_lyn/files/local/attachments/a1b2.pdf?expires=...
Storage.temporary_url("attachments/a1b2.pdf", disk="s3", expires=600)      # a presigned URL of the bucket
```

Your app answers the first one itself, so the folder stays out of `public/`. A changed, expired or unsigned link is a 404,
and HTML, SVG and script files are downloads, never pages of your site.

## What `validate()` checks

`file.content_type` and `file.filename` are whatever the client sent. `validate()` doesn't rely on them alone:

- `file.detected_type` reads the type from the content's first bytes (PNG, JPEG, GIF, WebP, PDF, ZIP, MP4,
  SVG, HTML, plain text), or is `None` when it can't tell.
- `allowed_types=` must match both the declared type and, when known, the detected one. A file declared as an
  image (other than SVG) whose bytes aren't a known image format (PNG, JPEG, GIF, WebP) is refused with `415`, even
  when its real type is allowed too: a text file sent as `image/png` is refused although `text/plain` is allowed.
- Content that would run script if served from your site (HTML, SVG, XML) is refused unless you allow that type
  by its exact name (`"image/svg+xml"`), not through `"image/*"`.
- `file.filename` is the name the browser sent, read as UTF-8 (`résumé 😀.txt`; an RFC 5987 `filename*=UTF-8''...`
  wins over `filename=`). It is reduced to a bare name (no directories, either slash, and no leading dots or control
  characters). `file.safe_name()` gives a random name with an extension that fits the detected content.

## Local Disk Storage (`Storage.LocalDisk`)

```python
from lyn import Storage

disk = Storage.LocalDisk(root="uploads", public_prefix="/uploads")  # signs with Auth.derived_key("storage")
Storage.register("local", disk)

disk.put("docs/readme.txt", b"hello")
data = disk.get("docs/readme.txt")
files = disk.list("docs")
disk.exists("docs/readme.txt")
disk.size("docs/readme.txt")     # bytes, or None
disk.delete("docs/readme.txt")
```

```python
# A signed link under `public_prefix`, for files a handler (or another server) of yours answers: check it there
url = disk.signed_url("docs/readme.txt", expires=600)
ok = disk.verify_signed_url("docs/readme.txt", query["expires"], query["sig"])
```

Keys can't leave `root`: `..`, a NUL byte, or a symlink pointing outside it raise `ValueError`. New files are
created `0600` and folders `0700`; pass `file_mode=0o644, dir_mode=0o755` when another user (a web server) serves
them. `S3Disk` refuses keys with `.` or `..` segments.

`LocalDisk` rejects `..` traversal attempts automatically. Signed URLs use a key derived from the app secret
(`LYN_APP_SECRET`, see [Auth](auth-and-middleware.md)), or from `secret=` when given. There is no built-in default.

## Pure-Python AWS SigV4 S3 / Cloudflare R2 / MinIO (`Storage.S3Disk`)

No `boto3` dependency required:

```python
r2 = Storage.S3Disk(
    bucket="assets",
    access_key=Env.require("R2_ACCESS_KEY"),
    secret_key=Env.require("R2_SECRET_KEY"),
    region="auto",
    endpoint="https://<account>.r2.cloudflarestorage.com",
)
Storage.register("s3", r2)

url = r2.signed_url("avatars/1.png", method="GET", expires=3600)
r2.put("avatars/1.png", png_bytes, content_type="image/png")
r2.list("avatars")
r2.exists("avatars/1.png")
```

```python
# AWS: no endpoint, the bucket is part of the host name
s3 = Storage.S3Disk(bucket="assets", access_key=key, secret_key=secret, region="eu-west-1")
# A service that wants the bucket in the host name on its own endpoint
do = Storage.S3Disk(bucket="assets", access_key=key, secret_key=secret, region="fra1",
                    endpoint="https://assets.fra1.digitaloceanspaces.com")
```

With `endpoint=`, requests go to `endpoint/bucket/key`, as R2 and MinIO want it, unless the endpoint names the bucket
already. `path_style=True` or `False` chooses by hand.
