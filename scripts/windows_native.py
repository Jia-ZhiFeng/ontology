"""Portable Windows database binaries and graceful foreground processes.

No services, registry changes, Docker, WSL, or administrator rights are used.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
import zipfile


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
PACKAGES = RUNTIME / "packages"
PG_HOME = PACKAGES / "pgsql"
JAVA_HOME = PACKAGES / "zulu21.54.201-ca-jdk21.0.13.1-win_x64"
NEO4J_HOME = PACKAGES / "neo4j-community-5.26.34"
PG_DATA = RUNTIME / "data/postgres"
GRAPH_DATA = RUNTIME / "data/neo4j"
GRAPH_CONF = RUNTIME / "neo4j-conf"
GRAPH_PENDING = GRAPH_DATA / ".initial-password-pending"
GRAPH_LAUNCHER = RUNTIME / "neo4j-launcher"
ARTIFACTS = (
    ("https://get.enterprisedb.com/postgresql/postgresql-16.16-2-windows-x64-binaries.zip",
     "add1de261b150e6923266abee293f05050795e73f5356158aee4221a2170c073", PG_HOME / "bin/postgres.exe"),
    ("https://cdn.azul.com/zulu/bin/zulu21.54.201-ca-jdk21.0.13.1-win_x64.zip",
     "14e7a0395df4f09b508d50aa65a858650d59eb8d2221df57b4742d0830f3a3a0", JAVA_HOME / "bin/java.exe"),
    ("https://dist.neo4j.org/neo4j-community-5.26.34-windows.zip",
     "b9e110ca379b06fde84baac0f0ae31ae2453d6c314e0f474f98253736beefd25", NEO4J_HOME / "bin/neo4j.bat"),
)


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def ensure_packages():
    PACKAGES.mkdir(parents=True, exist_ok=True)
    cache = RUNTIME / "downloads"
    cache.mkdir(exist_ok=True)
    for url, checksum, executable in ARTIFACTS:
        if executable.exists():
            continue
        archive = cache / url.rsplit("/", 1)[1]
        if not archive.exists() or file_digest(archive) != checksum:
            print("Downloading verified portable package: " + archive.name, flush=True)
            partial = archive.with_suffix(".partial")
            with urlopen(url, timeout=60) as response, partial.open("wb") as handle:
                shutil.copyfileobj(response, handle, 1024 * 1024)
            if file_digest(partial) != checksum:
                raise RuntimeError("Package checksum mismatch: " + archive.name)
            partial.replace(archive)
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                if not (PACKAGES / item.filename).resolve().is_relative_to(PACKAGES.resolve()):
                    raise RuntimeError("Unsafe portable archive path")
            bundle.extractall(PACKAGES)
        if not executable.exists():
            raise RuntimeError("Portable package is incomplete: " + archive.name)


def validate_config(values):
    uri = urlsplit(values.get("NEO4J_URI", ""))
    if (uri.scheme != "bolt" or uri.hostname not in {"127.0.0.1", "localhost"}
            or uri.username or uri.password or uri.path or uri.query or uri.fragment):
        raise ValueError("Native Neo4j requires a loopback bolt:// address")
    if values.get("NEO4J_USER") != "neo4j" or values.get("NEO4J_DATABASE") != "neo4j":
        raise ValueError("Native Neo4j uses user neo4j and database neo4j")
    password = values.get("NEO4J_PASSWORD", "")
    if len(password) < 12 or any(character in password for character in "\r\n\0"):
        raise ValueError("NEO4J_PASSWORD must contain at least 12 characters on one line")
    ports = [int(values["POSTGRES_PORT"]), uri.port or 7687, 8000, 8080]
    if len(set(ports)) != len(ports) or any(not 1024 <= port <= 65535 for port in ports):
        raise ValueError("Native database and web ports must be distinct, between 1024 and 65535")
    return ports[1]


def prepare(values):
    graph_port = validate_config(values)
    ensure_packages()
    GRAPH_LAUNCHER.mkdir(parents=True, exist_ok=True)
    launcher_source = ROOT / "scripts/Neo4jWindowsMain.java"
    launcher_digest = GRAPH_LAUNCHER / "source.sha256"
    if (not (GRAPH_LAUNCHER / "Neo4jWindowsMain.class").exists()
            or not launcher_digest.exists() or launcher_digest.read_text() != file_digest(launcher_source)):
        subprocess.run([
            str(JAVA_HOME / "bin/javac.exe"), "-encoding", "UTF-8",
            "-cp", str(NEO4J_HOME / "lib/*"), "-d", str(GRAPH_LAUNCHER), str(launcher_source),
        ], check=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        launcher_digest.write_text(file_digest(launcher_source), encoding="ascii")
    (RUNTIME / "logs").mkdir(parents=True, exist_ok=True)
    PG_DATA.mkdir(parents=True, exist_ok=True)
    if not (PG_DATA / "PG_VERSION").exists():
        if any(PG_DATA.iterdir()):
            raise RuntimeError("PostgreSQL data directory is nonempty but uninitialized; data was preserved")
        password_file = RUNTIME / (".pg-init-" + secrets.token_hex(12))
        try:
            password_file.write_text(values["POSTGRES_PASSWORD"] + "\n", encoding="utf-8")
            subprocess.run([
                str(PG_HOME / "bin/initdb.exe"), "-D", str(PG_DATA),
                "-U", values["POSTGRES_USER"], "--encoding=UTF8", "--locale=C",
                "--auth-host=scram-sha-256", "--auth-local=scram-sha-256",
                "--pwfile=" + str(password_file),
            ], check=True, timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
        finally:
            password_file.unlink(missing_ok=True)
    GRAPH_DATA.mkdir(parents=True, exist_ok=True)
    if not any(GRAPH_DATA.iterdir()):
        GRAPH_PENDING.touch()
    GRAPH_CONF.mkdir(parents=True, exist_ok=True)
    for name in ("server-logs.xml", "user-logs.xml"):
        target = GRAPH_CONF / name
        if not target.exists():
            shutil.copyfile(NEO4J_HOME / "conf" / name, target)
    configuration = {
        "server.default_listen_address": "127.0.0.1",
        "server.bolt.listen_address": f"127.0.0.1:{graph_port}",
        "server.bolt.advertised_address": f"127.0.0.1:{graph_port}",
        "server.bolt.enabled": "true", "server.http.enabled": "false", "server.https.enabled": "false",
        "dbms.security.auth_enabled": "true", "dbms.usage_report.enabled": "false",
        "server.directories.data": GRAPH_DATA.as_posix(),
        "server.directories.logs": (RUNTIME / "logs/neo4j").as_posix(),
        "server.directories.run": (RUNTIME / "neo4j-run").as_posix(),
        "server.directories.import": (RUNTIME / "neo4j-import").as_posix(),
        "server.memory.heap.initial_size": "256m", "server.memory.heap.max_size": "768m",
        "server.memory.pagecache.size": "256m",
    }
    # Retain the distribution's JVM/module/GC settings and change only the
    # project-specific paths, ports and resource limits.
    template = (NEO4J_HOME / "conf/neo4j.conf").read_text(encoding="utf-8")
    for key, value in configuration.items():
        pattern = rf"(?m)^{re.escape(key)}=.*$"
        line = f"{key}={value}"
        template = re.sub(pattern, lambda _: line, template) if re.search(pattern, template) else template + "\n" + line
    (GRAPH_CONF / "neo4j.conf").write_text(template + "\n", encoding="utf-8")


def graph_health(values, *, initialize=False):
    from neo4j import GraphDatabase
    from neo4j.exceptions import AuthError
    parameters = dict(connection_timeout=2, connection_acquisition_timeout=3)
    try:
        with GraphDatabase.driver(values["NEO4J_URI"], auth=("neo4j", values["NEO4J_PASSWORD"]), **parameters) as driver:
            with driver.session(database="neo4j") as session:
                session.run("RETURN 1").consume()
        if initialize:
            GRAPH_PENDING.unlink(missing_ok=True)
        return True
    except AuthError:
        if not initialize or not GRAPH_PENDING.exists():
            raise
        # Only this launcher's freshly created store may use the one-time
        # default credential. Existing stores are never reset or overwritten.
        with GraphDatabase.driver(values["NEO4J_URI"], auth=("neo4j", "neo4j"), **parameters) as driver:
            with driver.session(database="system") as session:
                session.run("ALTER CURRENT USER SET PASSWORD FROM $old TO $new",
                            old="neo4j", new=values["NEO4J_PASSWORD"]).consume()
        GRAPH_PENDING.unlink()
        return graph_health(values)


def postgres_health(values):
    import psycopg
    with psycopg.connect(host=values["POSTGRES_HOST"], port=int(values["POSTGRES_PORT"]),
                        user=values["POSTGRES_USER"], password=values["POSTGRES_PASSWORD"],
                        dbname="postgres", connect_timeout=2) as connection:
        data = connection.execute("SHOW data_directory").fetchone()[0]
        return Path(data).resolve() == PG_DATA.resolve()


def stop_postgres(pid):
    lines = (PG_DATA / "postmaster.pid").read_text(encoding="utf-8").splitlines()
    if int(lines[0]) != pid or Path(lines[1]).resolve() != PG_DATA.resolve():
        raise RuntimeError("PostgreSQL PID or data directory no longer matches this project")
    subprocess.run([str(PG_HOME / "bin/pg_ctl.exe"), "-D", str(PG_DATA),
                    "-m", "fast", "-w", "-t", "60", "stop"], check=True, timeout=70,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def split_windows_command(command):
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    arguments = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not arguments:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [arguments[index] for index in range(count.value)]
    finally:
        kernel = ctypes.WinDLL("kernel32")
        kernel.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel.LocalFree(ctypes.cast(arguments, wintypes.HLOCAL))


def serve_database(role, stop_file):
    values = os.environ
    environment = os.environ.copy()
    environment.update(JAVA_HOME=str(JAVA_HOME), NEO4J_HOME=str(NEO4J_HOME), NEO4J_CONF=str(GRAPH_CONF))
    if role == "postgres":
        command = [str(PG_HOME / "bin/postgres.exe"), "-D", str(PG_DATA),
                   "-h", "127.0.0.1", "-p", values["POSTGRES_PORT"]]
    else:
        # Keep the official JVM options and server entry point. The tiny Java
        # wrapper watches the same stop file and invokes normal JVM shutdown.
        result = subprocess.run(
            [str(NEO4J_HOME / "bin/neo4j.bat"), "console", "--dry-run"],
            env=environment, capture_output=True, text=True, encoding="utf-8", timeout=45,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Neo4j launcher failed")
        command = split_windows_command(result.stdout.strip())
        if Path(command[0]).resolve() != (JAVA_HOME / "bin/java.exe").resolve():
            raise RuntimeError("Neo4j launcher returned an unexpected Java executable")
        classpath_index = command.index("-cp") + 1
        command[classpath_index] += os.pathsep + str(GRAPH_LAUNCHER)
        main_index = command.index("org.neo4j.server.CommunityEntryPoint")
        command[main_index:main_index + 1] = ["Neo4jWindowsMain", str(stop_file)]
    child = subprocess.Popen(command, env=environment, cwd=ROOT,
                             stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    from windows_runtime import process_stamp, save_json
    save_json(stop_file.with_suffix(".child.json"), {
        "pid": child.pid, "stamp": process_stamp(child.pid), "stop_file": str(stop_file),
    })
    while child.poll() is None and not stop_file.exists():
        time.sleep(0.25)
    if child.poll() is not None:
        raise SystemExit(child.returncode)
    # Never forcibly kill a database: retain the supervisor and ownership
    # record while it flushes its store, even if the launcher times out.
    child.wait()
