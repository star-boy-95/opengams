# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| The [newest release](https://pypi.org/project/opengams/) | Yes |
| Older releases | Security fixes only |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report them privately via [GitHub Security Advisories](https://github.com/star-boy-95/opengams/security/advisories) for this repository. Please include:
- A clear description of the vulnerability and impact
- Minimal reproduction steps or proof-of-concept
- Affected version / commit SHA

We aim to acknowledge reports within 48 hours and provide a remediation timeline promptly.

## OpenGAMS Studio Security Model

`opengams studio` runs a local HTTP server designed for single-user interactive modeling:
- **Loopback-only by default**: Binds strictly to `127.0.0.1` (or `localhost` / `::1`). Binding to non-loopback addresses requires explicit `--allow-remote` and `--allowed-host` configuration.
- **CSRF & DNS-rebinding defenses**: Every `POST /api/*` request requires a per-session cryptographic `X-OpenGAMS-Token`, strict `Host` allowlist validation, `Origin` verification, and `Content-Type: application/json`.
- **Sandboxed model execution**: Studio runs `GAMSRuntime(..., allow_file_io=False)`, blocking `$include`, `$onecho`, `$if exist`, `$gdxin`, `$gdxout`, `execute_load`, and `execute_unload` from accessing the host filesystem and `%sysenv.*%` from reading the process environment.
- **No external code**: `allow_exec` is permanently off in Studio, so `$call`, `execute` (including built-in `gdxxrw`), `put_utility 'exec'/'shell'`, and embedded Python/Connect code are always refused.
- **Model Library allowlist**: `/api/models/<name>` only serves registered model keys and blocks path traversal.

## Running Untrusted Models from the Command Line

`opengams run`, `check`, and `export` refuse `$call`, `execute`, `put_utility 'exec'/'shell'`, and embedded Python/Connect code unless `--allow-exec` is explicitly passed.

- **With `--allow-exec`**: Embedded Python and shell commands are **not sandboxed** and execute with your user permissions. Only use `--allow-exec` with models you trust.
- **Without `--allow-exec`**: A model can still read files you can read (via `$include`, `$gdxin`, `execute_load`, etc.) and write files (via `$onecho`, `$gdxout`, `execute_unload`, `put`) inside allowed directories. To isolate untrusted models, run them in Studio or inside a dedicated directory and unprivileged account.
