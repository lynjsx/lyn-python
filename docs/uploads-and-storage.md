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
    key = Storage.disk("local").put(f"attachments/{file.filename}", file)
    return {"ok": True, "key": key, "url": Storage.disk("local").url(key)}
```

## Local Disk Storage (`Storage.LocalDisk`)

```python
from lyn import Storage

disk = Storage.LocalDisk(root="uploads", public_prefix="/uploads", secret="my-secret")
Storage.register("local", disk)

disk.put("docs/readme.txt", b"hello")
data = disk.get("docs/readme.txt")
files = disk.list("docs")

# HMAC-signed temporary URLs
temp_url = disk.signed_url("docs/readme.txt", expires=600)
```

`LocalDisk` rejects `..` traversal attempts automatically.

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
```
