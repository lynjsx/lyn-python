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

## Testing Emails (`Mail.fake()`)

```python
mailbox = Mail.fake()
Mail.deliver(to="user@example.com", subject="Hi", text="Hello")
assert len(mailbox.sent) == 1
assert mailbox.sent[0].subject == "Hi"
```
