# Security policy

## Reporting a vulnerability

Please do **not** open a public issue for a security vulnerability. Report it privately to the
maintainer (via GitHub's *Report a vulnerability* / security advisory feature on this repository),
including:

- the version you tested (`GET /api/v1/ping` returns it),
- the exact request or workflow that triggers the problem,
- what you expected and what actually happened.

We will acknowledge the report, reproduce it, and credit you in the fix commit unless you prefer
otherwise.

## Before the first account exists

A freshly created database has no users. In that state the API treats an anonymous caller as a
system administrator of every application, because otherwise nobody could configure the first one.
The window closes the moment the first account registers — but it is a window: a service started on
a public interface before that registration belongs to whoever reaches it first.

Start it on `127.0.0.1` (what `start.sh` and `deploy/install.sh` do), register, and only then put
the reverse proxy in front. Setting `CLEARFLIGHT_AUTH_TOKEN` removes anonymous access entirely;
that mode is API-only, since a browser cannot send the header.

## Scope notes

The most valuable reports for this project are in its own trust boundaries:

- authentication, sessions, CSRF, CORS, and the tenant (application) boundary;
- credential storage, encryption and log redaction;
- the `clearflight_python_script` sandbox (writes, subprocesses, network);
- YAML / JSON parsing and template rendering;
- path handling (artifacts, downloads, workspaces).

Out of scope: vulnerabilities in upstream Ansible itself, in your own custom modules, and the
documented trust boundary around run isolation — **all steps of all runs on one instance execute as
the same OS account**, so a step can read another run's workspace, its `.clearflight-tmp` directory
and its script context (`script-context/<step>/context.json`, which carries that run's variables after
redaction). Credential values are not in that file: the module writes them to a 0600 file only until
it has read them, then passes them to the script over a file descriptor and unlinks the copy before
any user code runs.
This is the same model as a CI agent that runs every job as one user; the objects of one application
are separated by authorization, not by the kernel. Hard isolation (containers, a uid per run) is not
what this version implements.

Deployment hardening belongs to the operator: run the service behind a reverse proxy with TLS, and do
not give workflow submission rights to people you do not trust.

## Supported versions

Only the latest minor release receives security fixes. Upgrade notes live in
[`docs/UPGRADE.md`](docs/UPGRADE.md).
