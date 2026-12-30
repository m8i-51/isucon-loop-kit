"""Real docker compose coverage for binary-only and source-bearing images."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from isuctl.config import (
    ComposeConfig,
    Host,
    IsuconConfig,
    ProjectConfig,
    SshConfig,
    save_config,
)
from isuctl.sync_down import run_sync_down

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="docker が無い",
)


def _docker_ok() -> bool:
    probe = subprocess.run(
        ["docker", "info"],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def _write_stack(root: Path, *, copy_source: bool, project_name: str) -> Path:
    project = root / "stack"
    src = project / "webapp" / "go"
    src.mkdir(parents=True)
    (src / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    (src / "go.mod").write_text("module example.com/app\n\ngo 1.23\n", encoding="utf-8")
    docker_dir = project / "docker"
    docker_dir.mkdir()
    runtime_copy = (
        "COPY --from=build /src /app\n" if copy_source else "COPY --from=build /out/app /app/app\n"
    )
    (docker_dir / "Dockerfile").write_text(
        "\n".join(
            [
                "FROM alpine:3.20 AS build",
                "WORKDIR /src",
                "COPY webapp/go ./",
                "RUN mkdir -p /out && printf '#!/bin/sh\\nexec sleep 3600\\n' > /out/app && chmod +x /out/app",
                "FROM alpine:3.20",
                runtime_copy.rstrip("\n"),
                "WORKDIR /app",
                'CMD ["/app/app"]' if not copy_source else 'CMD ["sleep", "3600"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (project / "compose.yaml").write_text(
        "services:\n"
        "  app:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile\n",
        encoding="utf-8",
    )
    cfg = root / "isucon.toml"
    save_config(
        cfg,
        IsuconConfig(
            project=ProjectConfig(name="practice", local_dir="./work"),
            ssh=SshConfig(user="isucon", key="/tmp/k"),
            compose=ComposeConfig(
                project_dir=str(project),
                file="compose.yaml",
                project_name=project_name,
                build=["app"],
                up=["app"],
                source_dest="webapp/go",
            ),
            hosts=[
                Host(
                    name="app1",
                    host="app",
                    role=["app"],
                    transport="compose",
                    service="app",
                    remote_app_dir="/app",
                )
            ],
        ),
    )
    return cfg


def _compose(project: Path, project_name: str, *args: str) -> None:
    subprocess.run(
        [
            "docker",
            "compose",
            "--project-directory",
            str(project),
            "-f",
            str(project / "compose.yaml"),
            "-p",
            project_name,
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def docker_ready() -> None:
    if not _docker_ok():
        pytest.skip("docker daemon が使えない")


def test_real_multistage_binary_image_syncs_host_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_ready: None
) -> None:
    monkeypatch.chdir(tmp_path)
    name = f"isuctl-sync-bin-{tmp_path.name[-8:]}"
    cfg = _write_stack(tmp_path, copy_source=False, project_name=name)
    project = tmp_path / "stack"
    try:
        _compose(project, name, "up", "-d", "--build", "--wait")
        local = run_sync_down(cfg)
        assert (local / "main.go").read_text(encoding="utf-8") == "package main\nfunc main() {}\n"
        assert (local / "go.mod").is_file()
        assert not (local / "app").exists()
        listed = subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(project),
                "-p",
                name,
                "exec",
                "-T",
                "app",
                "ls",
                "/app",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "main.go" not in listed.stdout
    finally:
        subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(project),
                "-p",
                name,
                "down",
                "--rmi",
                "local",
                "--volumes",
            ],
            check=False,
            capture_output=True,
            text=True,
        )


def test_real_image_with_source_still_copies_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_ready: None
) -> None:
    monkeypatch.chdir(tmp_path)
    name = f"isuctl-sync-src-{tmp_path.name[-8:]}"
    cfg = _write_stack(tmp_path, copy_source=True, project_name=name)
    project = tmp_path / "stack"
    (project / "webapp" / "go" / "main.go").write_text(
        "package main\nfunc hostOnly() {}\n", encoding="utf-8"
    )
    try:
        _compose(project, name, "up", "-d", "--build", "--wait")
        # After the image is built, change host source so a container copy is distinguishable.
        (project / "webapp" / "go" / "main.go").write_text(
            "package main\nfunc hostChanged() {}\n", encoding="utf-8"
        )
        local = run_sync_down(cfg)
        text = (local / "main.go").read_text(encoding="utf-8")
        assert "hostOnly" in text
        assert "hostChanged" not in text
    finally:
        subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(project),
                "-p",
                name,
                "down",
                "--rmi",
                "local",
                "--volumes",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
