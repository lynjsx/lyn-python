# Security Policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue or pull request.

Use GitHub's private vulnerability reporting for this repository: open
<https://github.com/lynjsx/lyn-python/security/advisories/new> (the **Security** tab, then
**Report a vulnerability**). Include the lyn-python version, what an attacker can do, and the smallest `.lynpy`
file, request or script that shows it.

We aim to acknowledge a report within 5 working days and to tell you what we plan to do within 14. Once a fix is
released we publish an advisory and credit you, unless you would rather not be named.

## Supported versions

| Version | Supported |
| --- | --- |
| Latest minor release (0.x) | Yes: security fixes |
| Older releases | No: upgrade to the latest release |

Lyn is pre-1.0. Security fixes go into the latest release only.

## Scope

In scope: the `lyn-python` package (the WSGI/ASGI app, framework integrations, compiler, Studio, Admin console,
batteries) and the browser runtime in `runtime/`. Lyn Studio and the hot-reload endpoint are development tools
that are off in production and answer only loopback clients; reports about them are welcome, but running them
exposed on a network is a misconfiguration.
