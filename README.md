# Local Code Runner (Docker + Flask)

This repository provides a local web server that accepts code submissions, runs them inside Docker containers (network disabled, resource limits applied), and returns their output or compile errors as JSON. It's intended for local development/testing only. Do NOT expose this directly to the public without additional security controls.

## What's included

- `server.py` — Flask backend that exposes `/run` POST endpoint.
- `requirements.txt` — Python dependencies.

## Install prerequisites

1. Install Docker Engine on your laptop. See https://docs.docker.com/engine/install/ for your OS. On Linux, follow distro-specific instructions. After installing Docker, either run the server with `sudo` or add your user to the `docker` group to run docker commands without sudo:

```bash
# (run as root or with sudo)
usermod -aG docker $USER
# then log out/in for the group change to take effect
```

2. Install Python 3.8+ and pip. Then install Python dependencies:

```bash
python3 -m pip install -r requirements.txt
```

## Run the server

Start the Flask server locally:

```bash
python3 server.py
```

The server listens on port 5000 by default.

## API

POST /run

Request (JSON):

- `language` (string) — one of `python`, `c`, `cpp`.
- `code` (string) — source code to run.
- `stdin` (string, optional) — text to pipe to the program's stdin.
- `timeout` (number, optional) — seconds to allow the program to run (default 3).

Response (JSON): keys include:

- `stdout`, `stderr` — program output (truncated to 10000 chars)
- `exit_code` — process exit code (or `null` if killed)
- `timed_out` — true if host-enforced timeout occurred
- `compile_stdout`, `compile_stderr` — output from compilation step (for C/C++)
- `error` — infrastructure errors (e.g., Docker missing)

Example curl request:

```bash
curl -X POST http://localhost:5000/run \
  -H 'Content-Type: application/json' \
  -d '{"language":"python","code":"print(\"hello\")"}'
```

Example response:

```json
{
  "stdout": "hello\n",
  "stderr": "",
  "exit_code": 0,
  "timed_out": false,
  "compile_stdout": "",
  "compile_stderr": "",
  "error": null
}
```

## Security & Notes

- This solution uses Docker to isolate execution. Containers are run with `--network none`, limited CPU/memory, PID limit, and `no-new-privileges`. However, running untrusted code has inherent risk. Do not run code you don't trust on sensitive hosts.
- If you need stronger isolation, consider using a dedicated sandboxing product (Firecracker, gVisor, Kata Containers), user namespaces, seccomp policies, AppArmor/SELinux, or running inside physically isolated VMs.
- When deploying or exposing to a website, add authentication, request rate limiting, input-size limits, and robust logging.

## Extending languages

Add another entry to `LANGS` in `server.py` with an appropriate Docker image, filename, optional `compile_cmd`, and `run_cmd`.

## Troubleshooting

- If you see `docker-not-found` in `error`, Docker CLI isn't installed or not on PATH.
- If you get permission errors, ensure your user is in the `docker` group or run the server with `sudo`.

## Next steps (optional)

- Add authentication and CSRF protections if you plan to integrate with a web UI.
- Add per-request logging and persistent job IDs for auditability.
- Add a small client-side integration sample (AJAX) to post code and display results.
