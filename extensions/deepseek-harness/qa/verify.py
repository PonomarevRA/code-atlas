"""Проверить свой .tgz плагина на macOS с установленным DeepSeek Harness и локальной копией Atlas."""

import argparse
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = "dsh-code-atlas"
HARNESS = Path("/Applications/DeepSeek Harness.app/Contents")
CODE_TREE = Path.home() / "Applications/Code Atlas.app/Contents/Frameworks/ct-pilot/code-tree"

SOURCE = """def double_value(value):
    return value * 2


def order_total(value):
    return double_value(value)
"""


def profile_env(home: Path) -> dict[str, str]:
    """Ограничить окружение дочерних процессов временным профилем без ключей модели."""
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(home) + "/",
        "DSH_HOME": str(home / ".dsh"),
        "ATLAS_DATA_DIR": str(home / "atlas-data"),
        "ATLAS_CODE_TREE_BIN": os.environ.get("ATLAS_CODE_TREE_BIN", str(CODE_TREE)),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def project_api(port: int, project: Path | None = None) -> dict:
    """Зарегистрировать каталог или прочитать состояние карт именно с тестового сервера."""
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if project is None:
            connection.request("GET", "/api/projects")
        else:
            body = json.dumps({"path": str(project)})
            connection.request("POST", "/api/projects", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.load(response)
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Atlas HTTP {response.status}: {data}")
        return data
    finally:
        connection.close()


def prepare_project(server: subprocess.Popen, port: int, project: Path) -> dict:
    """Дождаться сервера, затем публикации маленького графа с одним вызовом функции."""
    deadline = time.monotonic() + 60
    submitted = False
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f"Atlas exited with {server.returncode}")
        try:
            projects = project_api(port)["projects"]
        except ConnectionRefusedError:
            time.sleep(0.1)
            continue
        if not submitted:
            if projects:
                raise RuntimeError("Expected an empty isolated Atlas")
            project_api(port, project)
            submitted = True
        for record in projects:
            if record["path"] != str(project):
                raise RuntimeError("Unexpected Atlas project")
            if record["status"] == "completed" and record.get("snapshotId"):
                return record
            if record["status"] in {"failed", "error"}:
                raise RuntimeError(record)
        time.sleep(0.2)
    raise TimeoutError("Atlas fixture was not published")


def verify_sdk(home: Path, env: dict[str, str], profile: Path) -> None:
    """Передать SDK живой тестовый Atlas, сохранив за процессом выбранный системой порт."""
    project = home / "fixture"
    project.mkdir()
    (project / "orders.py").write_text(SOURCE, encoding="utf-8")
    # Дочерний uvicorn наследует сокет, поэтому другой процесс не может занять порт между проверками.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        command = [
            sys.executable, "-B", "-m", "uvicorn", "atlas.server:create_app",
            "--factory", "--fd", str(fd), "--log-level", "warning",
        ]
        with subprocess.Popen(command, cwd=ROOT, env=env, pass_fds=(fd,)) as server:
            try:
                record = prepare_project(server, port, project)
                subprocess.run([
                    HARNESS / "MacOS/DeepSeek Harness", "--expose-internals",
                    Path(__file__).with_name("sdk.mjs").resolve(),
                    HARNESS / "Resources/app.asar/dsh/node_modules/@deepseek-ai",
                    profile, project, str(port), record["id"], record["snapshotId"],
                ], cwd=home, env={**env, "ELECTRON_RUN_AS_NODE": "1"}, timeout=60, check=True)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()


def verify(archive: Path, home: Path) -> None:
    """Установить сборку офлайн, проверить её слой и команды, затем снять регистрацию."""
    env = profile_env(home)
    profile = home / ".dsh/profiles/web"

    def dsh(*args: str) -> str:
        """Вызвать CLI из приложения с тем же изолированным домашним каталогом."""
        result = subprocess.run(
            [HARNESS / "Resources/runtime/cli/bin/dsh", *args],
            env=env, cwd=home, timeout=45, text=True, stdout=subprocess.PIPE, check=True,
        )
        return result.stdout.strip()

    version = dsh("--version")
    print(f"Harness {version}, SHA-256 {hashlib.sha256(archive.read_bytes()).hexdigest()}", flush=True)
    before = dsh("web", "--dump-config")
    dsh("plugin", "--profile", "web", "add", "--offline", "--ignore-scripts", str(archive))
    manifest = json.loads((profile / "package.json").read_text(encoding="utf-8"))
    if manifest["dsh"]["profile"]["bundles"].count(PACKAGE) != 1:
        raise RuntimeError("Expected one active Code Atlas bundle")
    if f"# == {PACKAGE}" not in dsh("web", "--dump-config"):
        raise RuntimeError("Missing Code Atlas patch")
    verify_sdk(home, env, profile)
    dsh("plugin", "--profile", "web", "remove", PACKAGE)
    if dsh("web", "--dump-config") != before or (profile / "node_modules" / PACKAGE).exists():
        raise RuntimeError("Removing the bundle did not restore the original profile")
    print("PASS: offline install, profile, SDK, Atlas, uninstall")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Доверенный локальный dsh-code-atlas-*.tgz")
    archive = parser.parse_args().archive.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="dsh-atlas-") as folder:
        verify(archive, Path(folder).resolve())
