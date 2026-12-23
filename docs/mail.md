# Mailer & Component HTML Emails (`lyn.Mail`)

```python
from lyn import Mail

Mail.deliver(to="ada@example.com", subject="Hi", text="Hello")
Mail.queue(to="ada@example.com", subject="Hi", text="Hello")      # sent by a background job: the page doesn't wait
```

Without a driver, development keeps messages in memory (`Mail.sent()`); in production sending raises until you choose one.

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

## Resend, Postmark or Mailgun

```python
# app/bootstrap.py
Mail.use(Mail.HttpApiDriver(provider="resend", api_key=Env.require("RESEND_API_KEY")))
```

```python
Mail.use(Mail.HttpApiDriver(provider="postmark", api_key=Env.require("POSTMARK_TOKEN")))
```

```python
Mail.use(Mail.HttpApiDriver(provider="mailgun", api_key=Env.require("MAILGUN_KEY"), domain="mg.example.com"))
```

A message the service refuses raises `RuntimeError` with its answer. `endpoint=` sends to another address, such as
Mailgun's EU one (`https://api.eu.mailgun.net/v3/mg.example.com/messages`).

## Sending in the background

```python
def sign_up(email: str):
    Mail.queue(to=email, subject="Welcome", html="<p>Glad you're here.</p>")
    Mail.queue(to=email, subject="How is it going?", text="Any questions?", delay=3 * 86_400)
```

A worker sends it and tries again when that fails (see [Queue & Schedule](queue-and-schedule.md)): run `lynpy queue:work`
with the same bootstrap file. A wrong address raises right away, in the code that queued it.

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

## Copies, answers and other headers

```python
Mail.deliver(
    to=["ada@example.com", "grace@example.com"],
    subject="Minutes",
    text="The minutes are on the wiki.",
    headers={"Cc": "team@example.com", "Bcc": "archive@example.com", "Reply-To": "office@example.com", "X-Entity-Ref-ID": "m-41"},
)
```

- `Cc` and `Bcc` take a list with commas, reach everybody in it with every driver, and nobody sees who is in `Bcc`. `To` adds
  recipients to those of `to=`.
- `From` and `Subject` raise `ValueError` there: they are `from_addr=` and `subject=`.
- When a mail server takes the message but refuses some of its recipients, the others have it, so it isn't sent again. The log names
  those it refused, Studio shows them, and `Message.refused` has the server's reason for each. When it refuses all, sending raises.

## Seeing mail in development

[Lyn Studio](studio-lsp-testing.md#the-activity-tab) → **Activity → Sent Mail** shows the last 50 mails that the app sent, or failed to
send, from the server and from `lynpy queue:work`. Without a driver, mail stays in the process's memory: it is listed as `logged`, so you can
follow its links without sending it. (`Mail.use(Mail.LogDriver())` prints a line for each instead.) Nothing is kept in production, nor in tests
([what is kept](studio-lsp-testing.md#what-is-kept-for-these-pages)).

## Testing Emails (`Mail.fake()`)

```python
Mail.fake()
Mail.deliver(to="user@example.com", subject="Welcome to Lyn", text="Hello")

Mail.assert_sent(to="user@example.com", subject="Welcome", count=1)
assert Mail.sent()[0].text == "Hello"
```

```python
Queue.work_all()             # runs queued mail too
Mail.assert_nothing_sent()
```
