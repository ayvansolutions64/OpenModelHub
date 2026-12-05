# Security Policy

## Reporting a Vulnerability

**Status: Pending public repository setup (not yet enabled on an unpublished local workspace).**

OpenModelHub intends to use **GitHub Private Vulnerability Reporting** as its primary private security disclosure channel once the public GitHub repository is published.

* **For the repository owner (required post-creation / pre-announcement)**: After creating the GitHub repository, activate **`Settings -> Security -> Code security -> Private vulnerability reporting -> Enable`** (or, if preferred, add an approved security contact channel here before removing this notice).
* **For security researchers (once published and enabled)**: Please **do not open public GitHub issues** for suspected security vulnerabilities. Instead, submit reports privately via GitHub's **Security -> Advisories -> Report a vulnerability** workflow on the repository.

When submitting a report, please include:

- A clear description of the vulnerability and its potential impact.
- Exact steps to reproduce, along with affected versions or endpoints.
- Any relevant configuration details (without attaching private `.owner_token` or `auth.json` files).

## Security Architecture & Trust Boundaries

OpenModelHub is designed for **single-owner, local workstation execution** over loopback networking:

- **Owner Authentication**: On first run, the backend generates a 256-bit owner access token (`secrets.token_urlsafe(32)`), persists its salted HMAC-SHA256 verifier in `auth.json`, and writes the recovery token to `.owner_token` under restrictive owner-only permissions (`icacls` explicit user-SID DACL on Windows; `0o600` on POSIX) while rejecting symlinks and NTFS reparse points.
- **Session Handling**: Browser sessions use HMAC-SHA256 signed `HttpOnly`, `SameSite=Strict` cookies (`omh_session`, `Path=/api`) with epoch-based global revocation on logout or token rotation. Bearer token authentication is supported for API requests.
- **Request-Integrity Enforcement**: Middleware validates `Host` against local loopback authorities (`127.0.0.1`, `localhost`, `::1`), validates `Origin`, and enforces `Sec-Fetch-Site` Fetch Metadata checks on state-changing routes.
- **Runtime Endpoint SSRF Guard**: Candidate runtime URLs resolve and inspect destination IPs to block link-local/cloud metadata addresses (including `169.254.169.254` and `fd00:ec2::254`), unspecified addresses (`0.0.0.0/8`, `::`), multicast/broadcast ranges, embedded URL credentials, and HTTP redirects.
- **Single-Instance & Recovery Isolation**: An OS kernel lock (`.openmodelhub.lock`) prevents concurrent backend instances from corrupting SQLite WAL state inside the same data directory, and incomplete `.maintenance_rollback.json` state causes startup to fail closed until maintenance completes.

### Out of Scope / Deployment Assumptions

- OpenModelHub is **not** intended for direct exposure to untrusted public networks or multi-tenant hosting.
- An adversary with local code execution or write access as the same OS user (or Administrator/`root`) falls outside the single-owner workstation threat model.
