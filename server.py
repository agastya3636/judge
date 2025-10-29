import os
import tempfile
import uuid
import subprocess
import shlex
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

# Small mapping of supported languages to container images and commands
LANGS = {
    'python': {
        'image': 'python:3.11-slim',
        'file': 'main.py',
        'run_cmd': 'python /code/main.py'
    },
    'c': {
        'image': 'gcc:12',
        'file': 'main.c',
        'compile_cmd': 'gcc -O2 /code/main.c -o /code/a.out',
        'run_cmd': '/code/a.out'
    },
    'cpp': {
        'image': 'gcc:12',
        'file': 'main.cpp',
        'compile_cmd': 'g++ -O2 /code/main.cpp -o /code/a.out',
        'run_cmd': '/code/a.out'
    }
}

# Hard safety defaults
# Keep program execution timeout small by default but larger than zero pulls;
# callers can request a larger `timeout` per-request. Increase compile timeout
# to allow slower machines to compile and to avoid timing out while pulling images.
DEFAULT_TIMEOUT = int(os.environ.get('DEFAULT_TIMEOUT', '5'))  # seconds for program execution (host-enforced)
COMPILE_TIMEOUT = int(os.environ.get('COMPILE_TIMEOUT', '60'))  # seconds for compilation and first-image pulls

# Execution mode: 'local' runs Docker locally (default). 'remote' forwards jobs to EXECUTOR_URL
EXECUTOR_MODE = os.environ.get('EXECUTOR_MODE', 'local').lower()
EXECUTOR_URL = os.environ.get('EXECUTOR_URL')
JUDGE_API_TOKEN = os.environ.get('JUDGE_API_TOKEN')
MAX_OUTPUT_CHARS = 10000


def docker_run(image, workdir, cmd, timeout=None, interactive_input=None):
    """Run a command inside a Docker container with resource limits.

    - image: docker image name
    - workdir: absolute host path to mount at /code
    - cmd: shell command string to run inside container
    - timeout: host-side timeout in seconds (will kill docker run if exceeded)
    - interactive_input: optional bytes to send to stdin
    Returns (returncode, stdout, stderr, timed_out, error)
    """
    docker_cmd = [
        'docker', 'run', '--rm',
        '--network', 'none',
        '--cpus', '0.5',
        '--memory', '256m',
        '--pids-limit', '64',
        '--security-opt', 'no-new-privileges',
        '-v', f'{workdir}:/code:rw',
        '-w', '/code',
        image,
        'sh', '-c', cmd
    ]

    try:
        proc = subprocess.run(
            docker_cmd,
            input=interactive_input,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        # Ensure stdout/stderr are text
        stdout = proc.stdout if proc.stdout is not None else ''
        stderr = proc.stderr if proc.stderr is not None else ''
        return proc.returncode, stdout, stderr, False, None
    except subprocess.TimeoutExpired as e:
        # e.stdout/e.stderr may be bytes or str depending on Python internals; coerce to text
        so = e.stdout if getattr(e, 'stdout', None) is not None else ''
        se = e.stderr if getattr(e, 'stderr', None) is not None else ''
        try:
            if isinstance(so, bytes):
                so = so.decode('utf-8', errors='replace')
        except Exception:
            so = str(so)
        try:
            if isinstance(se, bytes):
                se = se.decode('utf-8', errors='replace')
        except Exception:
            se = str(se)
        return None, so, se, True, 'timeout'
    except FileNotFoundError:
        return None, '', '', False, 'docker-not-found'
    except Exception as e:
        return None, '', '', False, str(e)


def truncate(s):
    # Coerce bytes to string for safe JSON serialization
    if s is None:
        return ''
    if isinstance(s, bytes):
        try:
            s = s.decode('utf-8', errors='replace')
        except Exception:
            s = str(s)
    if not isinstance(s, str):
        s = str(s)
    if len(s) > MAX_OUTPUT_CHARS:
        return s[:MAX_OUTPUT_CHARS] + '\n...[truncated]'
    return s


def pull_image(image, timeout=120):
    """Pull a docker image and return (ok, stdout, stderr, error)

    This is called at startup to ensure images are available locally so the
    first run doesn't block or time out while Docker pulls large images.
    """
    try:
        proc = subprocess.run(['docker', 'pull', image], capture_output=True, text=True, timeout=timeout)
        out = proc.stdout or ''
        err = proc.stderr or ''
        ok = (proc.returncode == 0)
        return ok, out, err, None if ok else f'pull-failed:{proc.returncode}'
    except subprocess.TimeoutExpired as e:
        so = e.stdout or ''
        se = e.stderr or ''
        try:
            if isinstance(so, bytes):
                so = so.decode('utf-8', errors='replace')
        except Exception:
            so = str(so)
        try:
            if isinstance(se, bytes):
                se = se.decode('utf-8', errors='replace')
        except Exception:
            se = str(se)
        return False, so, se, 'pull-timeout'
    except FileNotFoundError:
        return False, '', '', 'docker-not-found'
    except Exception as e:
        return False, '', '', str(e)


def ensure_images_pulled():
    images = set(cfg['image'] for cfg in LANGS.values())
    for img in images:
        app.logger.info('Ensuring Docker image %s is present locally (pull if needed)...', img)
        ok, out, err, errcode = pull_image(img, timeout=120)
        if ok:
            app.logger.info('Image %s pulled/available.', img)
        else:
            app.logger.warning('Failed to pull image %s: %s %s', img, errcode, err)


def forward_to_remote_executor(payload, headers=None, timeout=120):
    """Forward the job payload to a remote executor service and return its JSON response or an error dict."""
    if not EXECUTOR_URL:
        return {'error': 'no-executor-configured', 'message': 'EXECUTOR_URL not set on server'}, 500
    try:
        req_headers = {'Content-Type': 'application/json'}
        if headers:
            req_headers.update(headers)
        # Include token for executor authentication if configured
        if JUDGE_API_TOKEN:
            req_headers['X-API-KEY'] = JUDGE_API_TOKEN
        r = requests.post(EXECUTOR_URL.rstrip('/') + '/run', json=payload, headers=req_headers, timeout=timeout)
        try:
            return r.json(), r.status_code
        except Exception:
            return {'error': 'invalid-executor-response', 'status_code': r.status_code, 'text': r.text}, 502
    except requests.Timeout:
        return {'error': 'executor-timeout'}, 504
    except requests.ConnectionError as e:
        return {'error': 'executor-unreachable', 'message': str(e)}, 502
    except Exception as e:
        return {'error': 'executor-forward-error', 'message': str(e)}, 500


@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})


@app.route('/run', methods=['POST'])
def run_code():
    # Read raw body for improved diagnostics and logging
    raw_body = request.get_data(as_text=True)
    app.logger.info('POST /run headers: %s', dict(request.headers))
    app.logger.info('POST /run raw body: %s', raw_body)

    try:
        # force=True raises a BadRequest on invalid JSON; capture that and return a clear error
        data = request.get_json(force=True)
    except Exception as e:
        app.logger.exception('Failed to parse JSON')
        return jsonify({'error': 'invalid-json', 'message': str(e), 'raw': raw_body}), 400

    # If a shared API token is configured, require it for all requests
    if JUDGE_API_TOKEN:
        token = request.headers.get('X-API-KEY') or request.args.get('api_key')
        if not token or token != JUDGE_API_TOKEN:
            return jsonify({'error': 'unauthorized'}), 401

    if not data:
        return jsonify({'error': 'expected JSON body', 'raw': raw_body}), 400

    lang = (data.get('language') or '').lower()
    code = data.get('code')
    stdin = data.get('stdin')
    timeout = data.get('timeout', DEFAULT_TIMEOUT)

    if not lang or lang not in LANGS:
        return jsonify({'error': f'unsupported or missing language; supported: {list(LANGS.keys())}'}), 400
    if code is None:
        return jsonify({'error': 'missing code in request body'}), 400

    cfg = LANGS[lang]

    # If we're running in remote executor mode, forward the payload to the executor service
    if EXECUTOR_MODE == 'remote':
        # Forward original JSON payload; include caller's IP in headers for auditing
        hdrs = {}
        caller_ip = request.remote_addr
        if caller_ip:
            hdrs['X-Forwarded-For'] = caller_ip
        resp_json, status = forward_to_remote_executor(data, headers=hdrs, timeout=max(timeout, DEFAULT_TIMEOUT))
        return jsonify(resp_json), status

    # Create temporary working directory
    workdir = tempfile.mkdtemp(prefix='judge-')
    try:
        filename = cfg['file']
        file_path = os.path.join(workdir, filename)
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(code)

        result = {
            'language': lang,
            'timeout': timeout,
            'stdout': '',
            'stderr': '',
            'exit_code': None,
            'timed_out': False,
            'compile_stdout': '',
            'compile_stderr': '',
            'error': None
        }

        # Compilation step if required
        if 'compile_cmd' in cfg:
            rc, cout, cerr, timed_out, err = docker_run(cfg['image'], workdir, cfg['compile_cmd'], timeout=COMPILE_TIMEOUT)
            result['compile_stdout'] = truncate(cout)
            result['compile_stderr'] = truncate(cerr)
            if err:
                result['error'] = err
                return jsonify(result)
            if timed_out:
                result['error'] = 'compilation-timeout'
                return jsonify(result)
            if rc is None or rc != 0:
                result['exit_code'] = rc
                # compilation failed; return compile output
                return jsonify(result)

        # Run step
        run_cmd = cfg['run_cmd']
        input_bytes = None
        if stdin is not None:
            if isinstance(stdin, str):
                input_bytes = stdin
            else:
                input_bytes = str(stdin)

        rc, cout, cerr, timed_out, err = docker_run(cfg['image'], workdir, run_cmd, timeout=timeout, interactive_input=input_bytes)
        result['stdout'] = truncate(cout)
        result['stderr'] = truncate(cerr)
        result['timed_out'] = bool(timed_out)
        result['error'] = err
        result['exit_code'] = rc

        return jsonify(result)

    finally:
        # Cleanup files — keep directory for a short time for debugging if needed
        try:
            for fname in os.listdir(workdir):
                try:
                    os.remove(os.path.join(workdir, fname))
                except Exception:
                    pass
            os.rmdir(workdir)
        except Exception:
            pass


if __name__ == '__main__':
    # If running in local mode, attempt to pre-pull images.
    if EXECUTOR_MODE == 'local':
        try:
            ensure_images_pulled()
        except Exception:
            app.logger.exception('Image pre-pull encountered an error')

    # When run directly (not via gunicorn), bind to PORT env var if present.
    bind_port = int(os.environ.get('PORT', '5000'))
    # For local testing only. In Render we'll use gunicorn (Procfile).
    app.run(host='0.0.0.0', port=bind_port, debug=False)
