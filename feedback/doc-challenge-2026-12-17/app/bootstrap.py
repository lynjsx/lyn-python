import sys
from lyn import Auth, Live, Storage, Cache

print("BOOTSTRAP run", file=sys.stderr)
Auth.set_secret("doc-challenge-secret-0123456789-abcdefghijklmnop")
Live.channel("feed", lambda user=None: True)
Live.channel("private:*", lambda user, ch: user is not None and ch == f"private:{user['id']}")
Storage.register("local", Storage.LocalDisk(root="data/uploads", public_prefix="/uploads"))
