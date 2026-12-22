"""Windows supervisor for the local StackPilot processes."""

import ctypes
from ctypes import wintypes as w
import errno
import hashlib
import html
import json
import msvcrt
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urljoin
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parent.parent
KEY = hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()[:24]
MUTEX = "Local\\StackPilot-" + KEY
STOP_EVENT = MUTEX + "-stop"
STOP_CONFIRMED = MUTEX + "-stop-confirmed"
OPEN_EVENT = MUTEX + "-open"
LOOPBACK_HTTP = build_opener(ProxyHandler({}))
DEFAULT_PORTS = (8000, 3000)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def winapi(name, result, *args):
    function = getattr(k32, name)
    function.restype = result
    function.argtypes = args
    return function


create_mutex = winapi("CreateMutexW", w.HANDLE, w.LPVOID, w.BOOL, w.LPCWSTR)
release_mutex = winapi("ReleaseMutex", w.BOOL, w.HANDLE)
create_event = winapi("CreateEventW", w.HANDLE, w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR)
open_event = winapi("OpenEventW", w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
set_event = winapi("SetEvent", w.BOOL, w.HANDLE)
wait = winapi("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
close = winapi("CloseHandle", w.BOOL, w.HANDLE)
create_job = winapi("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
assign_job = winapi("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
current_process = winapi("GetCurrentProcess", w.HANDLE)
set_job = winapi("SetInformationJobObject", w.BOOL, w.HANDLE, w.INT, w.LPVOID, w.DWORD)
query_job = winapi("QueryInformationJobObject", w.BOOL, w.HANDLE, w.INT, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
terminate_job = winapi("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)

WAIT_OBJECT = 0
WAIT_ABANDONED = 128
WAIT_TIMEOUT = 258


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_processes", w.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
                ("memory", ctypes.c_size_t * 4)]


class JobAccounting(ctypes.Structure):
    _fields_ = [(name, ctypes.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
        (name, w.DWORD) for name in ("faults", "total", "active", "terminated")
    ]


class Stopped(Exception):
    pass


def checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def child(job, command, cwd, name, directory, env):
    # The wrapper joins the job before it starts the server and its descendants.
    startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [job]})
    os.set_handle_inheritable(job, True)
    try:
        with (directory / f"{name}.log").open("wb") as log:
            # The Windows venv redirector retains inherited handles while waiting
            # for Python. Run the stdlib-only wrapper directly so closing the
            # supervisor releases the last job handle. Servers still use the venv.
            return subprocess.Popen(
                [sys._base_executable, "-I", "-S", __file__, "_worker", str(job), *command],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, startupinfo=startup, close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
    finally:
        os.set_handle_inheritable(job, False)


def worker(handle, command):
    try:
        if not assign_job(handle, current_process()):
            error = ctypes.WinError(ctypes.get_last_error())
            raise RuntimeError(f"Could not attach server to the Windows job. {error}")
    finally:
        close(handle)
    return subprocess.call(command)


def available_port(port, *, browser=False):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))
        selected = sock.getsockname()[1]
        if browser and socket.has_ipv6:
            try:
                with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as ipv6:
                    ipv6.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    ipv6.bind(("::1", selected))
            except OSError as exc:
                if exc.errno not in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, 10047, 10049}:
                    raise
        return selected


def require_free_port(port, *, browser=False):
    # A just-closed Windows listener can take a moment to release its binding.
    deadline = time.monotonic() + 2
    while True:
        try:
            return available_port(port, browser=browser)
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Port {port} is already in use or unavailable. "
                                   "If another app owns it, close that app normally before retrying.") from None
            time.sleep(.15)


def configured_ports(environ):
    api = int(environ.get("STACKPILOT_API_PORT", DEFAULT_PORTS[0]))
    ui = int(environ.get("STACKPILOT_UI_PORT", DEFAULT_PORTS[1]))
    if api == ui or not all(1024 <= p <= 65535 for p in (api, ui)):
        raise RuntimeError("Choose two different ports between 1024 and 65535.")
    return api, ui


def choose_ports(environ):
    api, ui = configured_ports(environ)
    return require_free_port(api), require_free_port(ui, browser=True)


def has_listener(port, *, ipv6=False):
    # Windows TCP_TABLE_OWNER_PID_LISTENER returns only listening sockets.
    # MIB_TCPROW_OWNER_PID / MIB_TCP6ROW_OWNER_PID use network byte order.
    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    table.argtypes = [w.LPVOID, ctypes.POINTER(w.DWORD), w.BOOL, w.DWORD, w.DWORD, w.DWORD]
    table.restype = w.DWORD
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    size = w.DWORD()
    buffer = None
    for _ in range(4):
        result = table(buffer, ctypes.byref(size), False, family, 3, 0)
        if result == 122:  # ERROR_INSUFFICIENT_BUFFER, including the initial size query
            buffer = ctypes.create_string_buffer(size.value)
            continue
        if result:
            raise ctypes.WinError(result)
        count = w.DWORD.from_buffer(buffer).value
        stride, offset = (56, 20) if ipv6 else (24, 8)
        for i in range(count):
            start = 4 + i * stride
            address = buffer[start:start+16] if ipv6 else buffer[start+4:start+8]
            if address in (bytes(len(address)), socket.inet_pton(family, "::1" if ipv6 else "127.0.0.1")):
                if int.from_bytes(buffer[start+offset:start+offset+2], "big") == port:
                    return True
        return False
    raise RuntimeError("Windows could not confirm the listening ports.")


def verify_ports_released(ports):
    api, ui = ports
    busy = []
    for port in (api, ui):
        try:
            require_free_port(port, browser=port == ui)
        except RuntimeError:
            # Windows may temporarily reject an exclusive bind after the
            # listener exits. Check without sending any application data.
            if has_listener(port) or (port == ui and socket.has_ipv6 and has_listener(port, ipv6=True)):
                busy.append(str(port))
    if busy:
        raise RuntimeError("Shutdown could not be verified. Local ports still unavailable: "
                           + ", ".join(busy) + ". No unknown processes were closed.")


def lock_data_directory(path):
    stream = (path / "launcher.lock").open("a+b")
    try:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        stream.close()
        raise RuntimeError("Another StackPilot launcher is using this data directory.") from None
    return stream


def stop_jobs(jobs):
    def active(job):
        info = JobAccounting()
        checked(query_job(job, 1, ctypes.byref(info), ctypes.sizeof(info), None))
        return info.active

    for job in jobs:
        # Still signal every job if one is slow or has already exited.
        terminate_job(job, 0)
    deadline = time.monotonic() + 10
    try:
        while any(active(job) for job in jobs):
            if time.monotonic() >= deadline:
                raise RuntimeError("Windows has not confirmed that StackPilot's server processes stopped.")
            time.sleep(.05)
    finally:
        for job in jobs:
            close(job)


def check_running(stopped, processes):
    if wait(stopped, 0) == WAIT_OBJECT:
        raise Stopped
    for name, process in processes.items():
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited (code {process.returncode}). See its launcher log.")


def wait_health(url, stopped, processes, name, launch_id, *, via_proxy=False):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        check_running(stopped, processes)
        try:
            with LOOPBACK_HTTP.open(url, timeout=2) as response:
                result = json.load(response)
            if result.get("launch_id") != launch_id:
                raise RuntimeError(f"{name} was answered by a different local backend.")
            if via_proxy:
                with LOOPBACK_HTTP.open(urljoin(url, "/__stackpilot_ready"), timeout=2) as response:
                    if json.load(response).get("launch_id") != launch_id:
                        raise RuntimeError(f"{name} was answered by a different local frontend.")
            if result.get("api") == "ok" and result.get("database") == "ok":
                return
            if result.get("database") == "error":
                raise RuntimeError(f"{name} reached FastAPI but SQLite health failed. See backend.log.")
        except (OSError, ValueError):
            pass
        time.sleep(.3)
    raise RuntimeError(f"{name} did not become ready within 120 seconds. See its launcher log.")


def choose_owner(path):
    with sqlite3.connect(path) as db:
        owners = db.execute("SELECT id, username FROM users ORDER BY username").fetchall()
    if len(owners) <= 1:
        return owners[0][0] if owners else None
    print("Select the StackPilot account to open on this Windows session:", flush=True)
    for index, (_, name) in enumerate(owners, 1):
        print(f"  {index}. {name}", flush=True)
    try:
        index = int(input("Account number: "))
        if 1 <= index <= len(owners):
            return owners[index - 1][0]
    except (ValueError, EOFError):
        pass
    raise RuntimeError("Start StackPilot again and choose an existing local owner.")


def bootstrap_files(directory, boot_id, public_origin, owner):
    token = secrets.token_urlsafe(32)
    expire = time.time() + 90
    manifest = directory / f".bootstrap-{boot_id}.json"
    page = directory / f".bootstrap-{boot_id}.html"
    suffix = f".{secrets.token_hex(8)}.pending"
    pending_manifest = manifest.with_suffix(".json" + suffix)
    pending_page = page.with_suffix(".html" + suffix)
    try:
        with pending_manifest.open("x", encoding="utf-8") as stream:
            json.dump({"digest": hashlib.sha256(token.encode()).hexdigest(), "expires": expire, "owner": owner}, stream)
        with pending_page.open("x", encoding="utf-8") as stream:
            action = html.escape(public_origin + "/api/v1/auth/bootstrap", quote=True)
            stream.write(f'<!doctype html><html lang="en"><meta charset="utf-8">'
                         f'<meta name="referrer" content="no-referrer">'
                         f'<title>Open StackPilot</title><form method="post" action="{action}">'
                         f'<input type="hidden" name="grant" value="{token}">'
                         '<button>Open StackPilot</button></form><script>document.forms[0].submit()</script></html>')
        pending_page.replace(page)
        # Activate the grant only after both files were fully written.
        pending_manifest.replace(manifest)
    finally:
        for temporary in (pending_manifest, pending_page):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return manifest, page, expire


def start():
    mutex = checked(create_mutex(None, True, MUTEX))
    if ctypes.get_last_error() == 183:
        if wait(mutex, 0) not in (WAIT_OBJECT, WAIT_ABANDONED):
            event = open_event(2, False, OPEN_EVENT)
            try:
                if event:
                    checked(set_event(event))
                    print("StackPilot is already starting or running. Requested the dashboard.")
                else:
                    print("StackPilot is already starting, running, or stopping. If it is open, use its browser tab.")
            finally:
                if event:
                    close(event)
                close(mutex)
            return 0
    stopped = None
    stop_confirmed = None
    open_requested = None
    data_lock = None
    shutdown_requested = False
    jobs = []
    processes = {}
    bootstrap = None
    monitor_marker = None
    try:
        stop_confirmed = checked(create_event(None, True, False, STOP_CONFIRMED))
        stopped = checked(create_event(None, True, False, STOP_EVENT))
        open_requested = checked(create_event(None, False, False, OPEN_EVENT))
        os.chdir(ROOT / "backend")
        from app.config import settings

        logs = settings.data_dir / "launcher-logs"
        api_port, ui_port = choose_ports(os.environ)

        node = shutil.which("node")
        next_cli = ROOT / "frontend/node_modules/next/dist/bin/next"
        if not node or not next_cli.is_file():
            raise RuntimeError("Node.js or the frontend dependencies are missing. See README.md.")
        logs.mkdir(parents=True, exist_ok=True)
        data_lock = lock_data_directory(settings.data_dir)
        def launch(command, cwd, name):
            job = checked(create_job(None, None))
            jobs.append(job)
            limit = ExtendedLimits()
            limit.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            checked(set_job(job, 9, ctypes.byref(limit), ctypes.sizeof(limit)))
            return child(job, command, cwd, name, logs, env)
        url = f"http://localhost:{ui_port}"
        api_url = f"http://127.0.0.1:{api_port}"
        automatic = (os.environ.get("STACKPILOT_DEV_LOGIN") != "1"
                     and (os.environ.get("STACKPILOT_NO_BROWSER") != "1" or os.environ.get("STACKPILOT_LOCAL_SESSION") == "1"))
        boot_id = secrets.token_hex(16) if automatic else ""
        monitor_id = secrets.token_hex(16)
        monitor_marker = settings.data_dir / f".monitor-{monitor_id}.stop"
        env = dict(os.environ, STACKPILOT_DATA_DIR=str(settings.data_dir),
                   STACKPILOT_PUBLIC_ORIGIN=url, STACKPILOT_API_ORIGIN=api_url,
                   STACKPILOT_API_PORT=str(api_port), STACKPILOT_UI_PORT=str(ui_port),
                   STACKPILOT_LAUNCHER="1", STACKPILOT_BOOT_ID=boot_id, STACKPILOT_MONITOR_ID=monitor_id,
                   PYTHONUNBUFFERED="1")

        print(f"Starting StackPilot. Logs: {logs}", flush=True)
        migration = launch([sys.executable, "-m", "alembic", "upgrade", "head"],
                           ROOT / "backend", "migration")
        deadline = time.monotonic() + 90
        while migration.poll() is None:
            check_running(stopped, {})
            if time.monotonic() > deadline:
                raise RuntimeError("Database migration timed out. See migration.log.")
            time.sleep(.2)
        if migration.returncode:
            raise RuntimeError("Database migration failed. See migration.log.")
        owner = choose_owner(settings.db_path) if automatic else None
        cleanup_db = pending_shutdown_db()
        if cleanup_db and cleanup_db != settings.db_path:
            with lock_data_directory(cleanup_db.parent):
                confirm_public_shutdown(cleanup_db, require_database=True)
        remember_shutdown_db(settings.db_path, (api_port, ui_port))

        processes["backend"] = launch([
            sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
            "--port", str(api_port),
        ], ROOT / "backend", "backend")
        wait_health(api_url + "/api/v1/health", stopped, processes, "Backend", monitor_id)
        processes["frontend"] = launch([
            node, str(next_cli), "dev", "--hostname", "127.0.0.1", "--port", str(ui_port),
        ], ROOT / "frontend", "frontend")
        wait_health(f"http://127.0.0.1:{ui_port}/api/v1/health", stopped, processes, "Next.js proxy", monitor_id, via_proxy=True)

        def open_dashboard():
            nonlocal bootstrap, owner
            try:
                if automatic and not bootstrap:
                    if owner is None:
                        owner = choose_owner(settings.db_path)
                    bootstrap = bootstrap_files(settings.data_dir, boot_id, url, owner)
                if os.environ.get("STACKPILOT_NO_BROWSER") != "1":
                    os.startfile(str(bootstrap[1]) if bootstrap else url)
                    print(f"Requested browser launch: {url}", flush=True)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                print("StackPilot is running, but the dashboard could not be opened. Run Start-StackPilot.bat again to retry.", flush=True)

        wait(open_requested, 0)  # Requests received during startup share the first browser launch.
        open_dashboard()
        print(f"StackPilot ready: {url}", flush=True)
        reopen_requested = False
        while True:
            check_running(stopped, processes)
            if bootstrap and (not bootstrap[0].exists() or time.time() > bootstrap[2]):
                for path in bootstrap[:2]:
                    try:
                        path.unlink(missing_ok=True)
                    except PermissionError:
                        pass
                if all(not path.exists() for path in bootstrap[:2]):
                    bootstrap = None
            if wait(open_requested, 0) == WAIT_OBJECT:
                reopen_requested = True
            if reopen_requested and (not bootstrap or (bootstrap[0].exists() and time.time() <= bootstrap[2])):
                open_dashboard()
                reopen_requested = False
            time.sleep(.25)
    except (Stopped, KeyboardInterrupt):
        shutdown_requested = True
        print("Stopping StackPilot.", flush=True)
        if monitor_marker and "backend" in processes and processes["backend"].poll() is None:
            try:
                monitor_marker.touch()
                acknowledgment = monitor_marker.with_suffix(".done")
                tunnel_ack = monitor_marker.with_suffix(".tunnels-done")
                deadline = time.monotonic() + 25
                while not (acknowledgment.exists() and tunnel_ack.exists()) and time.monotonic() < deadline:
                    time.sleep(.1)
                if acknowledgment.exists():
                    print("Monitoring collector stopped.", flush=True)
                if not tunnel_ack.exists():
                    print("Docker tunnel cleanup could not be confirmed before shutdown.", flush=True)
            except OSError:
                pass
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"StackPilot could not run: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if bootstrap:
            for path in bootstrap[:2]:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        shutdown_error = None
        try:
            stop_jobs(jobs)
            for process in processes.values():
                process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            shutdown_error = RuntimeError("A StackPilot launcher process did not exit after Windows closed the server jobs.")
        except (OSError, RuntimeError) as exc:
            shutdown_error = exc
        if monitor_marker:
            for path in (monitor_marker, monitor_marker.with_suffix(".done"),
                         monitor_marker.with_suffix(".tunnels-done")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        if shutdown_requested or "backend" in processes:
            try:
                complete_public_shutdown(settings.db_path if "backend" in processes else None,
                                         locked_directory=settings.data_dir if data_lock else None)
            except (OSError, RuntimeError) as exc:
                shutdown_error = shutdown_error or exc
        if (shutdown_requested or "backend" in processes) and not shutdown_error and not set_event(stop_confirmed):
            shutdown_error = RuntimeError("Could not send the public shutdown confirmation.")
        if stopped:
            close(stopped)
        if stop_confirmed:
            close(stop_confirmed)
        if open_requested:
            close(open_requested)
        if data_lock:
            data_lock.close()
        release_mutex(mutex)
        close(mutex)
        if shutdown_error:
            raise shutdown_error


def shutdown_record():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    return base / "StackPilot" / f"launcher-{KEY}.cleanup"


def pending_shutdown():
    try:
        path, _, ports = shutdown_record().read_text(encoding="utf-8").partition("\n")
    except FileNotFoundError:
        return None, None
    value = Path(path)
    if not value.is_absolute() or value.name != "stackpilot.db":
        raise RuntimeError("The StackPilot shutdown record is invalid.")
    if not ports:  # Older launchers recorded only the database path.
        return value, None
    api, ui = ports.split()
    return value, configured_ports({"STACKPILOT_API_PORT": api, "STACKPILOT_UI_PORT": ui})


def pending_shutdown_db():
    return pending_shutdown()[0]


def remember_shutdown_db(db_path, ports=None):
    record = shutdown_record()
    record.parent.mkdir(parents=True, exist_ok=True)
    temporary = record.with_suffix(".pending")
    suffix = f"\n{ports[0]} {ports[1]}" if ports else ""
    temporary.write_text(str(db_path) + suffix, encoding="utf-8")
    temporary.replace(record)


def confirm_public_shutdown(db_path, *, require_database=False):
    from app.services.local_docker import DockerError
    from app.services.public_tunnels import remove_saved_tunnels

    try:
        if require_database and not db_path.is_file():
            raise DockerError("PUBLIC_REVOCATION_PENDING")
        remove_saved_tunnels(db_path)
    except (DockerError, sqlite3.Error):
        raise RuntimeError("StackPilot closed, but could not confirm public access stopped. "
                           "Start Docker Desktop and run Stop-StackPilot.bat again.") from None


def complete_public_shutdown(fallback=None, *, locked_directory=None):
    recorded = pending_shutdown_db()
    target = recorded or fallback
    if target:
        if target.parent == locked_directory or not target.parent.is_dir():
            confirm_public_shutdown(target, require_database=recorded is not None)
        else:
            with lock_data_directory(target.parent):
                confirm_public_shutdown(target, require_database=recorded is not None)
    if recorded:
        shutdown_record().unlink(missing_ok=True)


def stop():
    mutex = checked(create_mutex(None, False, MUTEX))
    confirmation = None
    ports = None
    try:
        # Start may still be creating the event. Also handle shutdown already in progress.
        for _ in range(40):
            result = wait(mutex, 0)
            if result in (WAIT_OBJECT, WAIT_ABANDONED):
                ports = pending_shutdown()[1]
                break
            event = open_event(2, False, STOP_EVENT)
            if event:
                try:
                    confirmation = checked(open_event(0x00100000, False, STOP_CONFIRMED))
                    ports = pending_shutdown()[1]
                    checked(set_event(event))
                finally:
                    close(event)
                break
            time.sleep(.05)
        else:
            raise RuntimeError("The StackPilot launcher did not initialize its stop signal.")
        if result not in (WAIT_OBJECT, WAIT_ABANDONED):
            result = wait(mutex, 60000)
            if result not in (WAIT_OBJECT, WAIT_ABANDONED):
                raise RuntimeError("StackPilot did not finish stopping. Check the startup window.")
        try:
            if confirmation:
                if wait(confirmation, 0) != WAIT_OBJECT:
                    raise RuntimeError("StackPilot closed, but public access could not be confirmed stopped. See the startup window.")
            else:
                # A different checkout may be using the default data directory.
                # Reconcile only a shutdown this copy recorded.
                complete_public_shutdown()
            verify_ports_released(ports or configured_ports(os.environ))
            print("StackPilot stopped.")
        finally:
            release_mutex(mutex)
        return 0
    finally:
        if confirmation:
            close(confirmation)
        close(mutex)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "_worker":
            sys.exit(worker(int(sys.argv[2]), sys.argv[3:]))
        sys.exit(start() if sys.argv[1] == "start" else stop())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"StackPilot launcher error: {exc}", file=sys.stderr)
        sys.exit(1)
