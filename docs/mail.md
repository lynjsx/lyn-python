# Mailer & Component HTML Emails (`lyn.Mail`)

Render `.lynpy` components directly into HTML emails and deliver via `ArrayDriver` (tests), `LogDriver` (dev), or stdlib `smtplib` `SmtpDriver` (STARTTLS / SSL / AUTH).

## Rendering `.lynpy` Email Templates

```python
# ui/emails/welcome.lynpy
def WelcomeEmail(name: str, verify_url: str):
    return (
        <div style="font-family:sans-serif;padding:24px">
            <h1>Welcome, {name}!</h1>
            <p><a href={verify_url}>Confirm your email address</a></p>
        </div>
    )
```

```python
from lyn import Mail, Project

project = Project.from_config(".")
Mail.default_from = "hello@example.com"

Mail.deliver_component(
    project=project,
    component="WelcomeEmail",
    props={"name": "Ada", "verify_url": "https://example.com/verify/abc"},
    to="ada@example.com",
    subject="Welcome to Lyn Python!",
)
```

## Configuring SMTP

```python
Mail.use(
    Mail.SmtpDriver(
        host="smtp.example.com",
        port=587,
        username="apikey",
        password="secret",
        use_tls=True,
    )
)
```

`use_tls=True` (STARTTLS, port 587) and `use_ssl=True` (port 465) verify the server's certificate and host name
with `ssl.create_default_context()`; pass `ssl_context=` to use your own (a private CA, say). If the server
doesn't offer STARTTLS, sending fails rather than going on in plain text. The driver also refuses to send a
username and password over an unencrypted connection unless the host is loopback (a local relay such as
Mailpit), or you set `allow_plaintext_auth=True`.

## Addresses with display names

Build `"Name <email>"` strings with `Mail.address(name, email)`. It quotes the name, so a user-supplied name such
as `Eve, <x@evil.com>` can't add a recipient:

```python
Mail.deliver(to=Mail.address(user["name"], user["email"]), subject="Welcome", text="Hi!")
```

`to` is one address, or a list of them. `Mail.deliver(to="a@x.io, b@y.io")` raises `ValueError`, so a form field can't
add recipients. `from_addr` is checked the same way.

## Testing Emails (`Mail.fake()`)

```python
mailbox = Mail.fake()
Mail.deliver(to="user@example.com", subject="Hi", text="Hello")
assert len(mailbox.sent) == 1
assert mailbox.sent[0].subject == "Hi"
```
