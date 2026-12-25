# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.3.x` | Yes |
| `0.2.x` | Yes |
| `0.1.x` | Yes |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report them privately via GitHub Security Advisories for this repository or by contacting the maintainer directly. Please include:
- A clear description of the vulnerability and impact
- Minimal reproduction steps or proof-of-concept
- Affected version / commit SHA

We aim to acknowledge reports within 48 hours and provide a remediation timeline promptly.

## OpenGAMS Studio Security Model

`opengams studio` runs a local HTTP server designed for single-user interactive modeling:
- **Loopback-only by default**: Binds strictly to `127.0.0.1` (or `localhost` / `::1`). Binding to non-loopback addresses requires explicit `--allow-remote` and `--allowed-host` configuration.
- **CSRF & DNS-rebinding defenses**: Every `POST /api/*` request requires a per-session cryptographic `X-OpenGAMS-Token`, strict `Host` allowlist validation, `Origin` verification, and `Content-Type: application/json`.
- **Sandboxed model execution**: Studio runs `GAMSRuntime(..., allow_file_io=False)`, blocking `$include`, `$onecho`, `$if exist`, `$gdxin`, `$gdxout`, `execute_load`, and `execute_unload` from accessing the host filesystem and `%sysenv.*%` from reading the process environment.
- **No external code**: `allow_exec` is always off in Studio, so `$call`, `execute` (including the built-in `gdxxrw`) and embedded code are refused.
- **Model Library allowlist**: `/api/models/<name>` only serves registered model keys and blocks path traversal.

## Running Untrusted Models from the Command Line

`opengams run`, `check` and `export` refuse `$call`, `execute` and embedded code unless `--allow-exec` is given. Embedded Python is not sandboxed: with `--allow-exec` it can do whatever you can. Without the option a model can still read any file you can read, and `$onecho`, `$gdxout` and `execute_unload` can write files, so run models you do not trust in Studio or in a separate directory and account.
