import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ANSIBLE = REPO / "ansible"


def test_group_vars_live_next_to_inventory():
    assert (ANSIBLE / "inventory" / "group_vars" / "all.yml").is_file()
    assert not (ANSIBLE / "group_vars" / "all.yml").exists()
    text = (ANSIBLE / "inventory" / "group_vars" / "all.yml").read_text(encoding="utf-8")
    assert "unit_name:" in text


def test_ansible_cfg_does_not_use_removed_yaml_callback():
    text = (ANSIBLE / "ansible.cfg").read_text(encoding="utf-8")
    assert "stdout_callback = yaml" not in text
    assert "stdout_callback = default" in text
    deploy = (ANSIBLE / "playbooks" / "deploy.yml").read_text(encoding="utf-8")
    assert "executable: /bin/bash" in deploy
    assert "set -euo pipefail" in deploy


def _ansible_playbook() -> str | None:
    return shutil.which("ansible-playbook")


@pytest.mark.skipif(_ansible_playbook() is None, reason="ansible-playbook が PATH にない")
def test_inventory_vars_visible_from_playbook_dir():
    proc = subprocess.run(
        [
            "ansible-inventory",
            "-i",
            "inventory/hosts.example.yml",
            "--playbook-dir",
            "playbooks",
            "--host",
            "s1",
        ],
        cwd=ANSIBLE,
        text=True,
        capture_output=True,
        check=False,
        env=os.environ.copy(),
    )
    assert proc.returncode == 0, proc.stderr
    assert "unit_name" in proc.stdout


@pytest.mark.skipif(_ansible_playbook() is None, reason="ansible-playbook が PATH にない")
def test_playbooks_syntax_check_with_shipped_cfg():
    for name in ("deploy.yml", "check.yml", "init.yml"):
        proc = subprocess.run(
            [
                "ansible-playbook",
                "-i",
                "inventory/hosts.example.yml",
                f"playbooks/{name}",
                "--syntax-check",
            ],
            cwd=ANSIBLE,
            text=True,
            capture_output=True,
            check=False,
        )
        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "community.general.yaml" not in combined
        assert "has been removed" not in combined
