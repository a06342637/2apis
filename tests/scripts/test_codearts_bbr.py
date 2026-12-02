import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "codearts-bbr.sh"


@pytest.mark.skipif(os.name == "nt", reason="The helper operates Linux network namespaces")
def test_bbr_routes_reconcile_dns_and_preserve_other_routes(tmp_path):
    commands = {
        "docker": "printf '123\n'",
        "getent": "printf '192.0.2.1 STREAM\n192.0.2.1 DGRAM\n192.0.2.2 STREAM\n'",
        "modprobe": "exit 0",
        "nsenter": r'''
printf '%s\n' "$*" >> "$CALLS"
case "$*" in
  *"show default") echo 'default via 172.20.0.1 dev eth0' ;;
  *"show to 192.0.2.1/32 proto 186") echo '192.0.2.1 proto 186 congctl lock bbr' ;;
  *"show proto 186") printf '192.0.2.1 proto 186\n192.0.2.2 proto 186\n192.0.2.3 proto 186\n' ;;
esac
''',
    }
    for command, body in commands.items():
        executable = tmp_path / command
        executable.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        executable.chmod(0o755)
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
           "CALLS": str(calls)}
    subprocess.run(["sh", str(SCRIPT)], env=env, check=True, capture_output=True)
    recorded = calls.read_text().splitlines()
    replacements = [line for line in recorded if "route replace" in line]
    assert replacements == ["-t 123 -n ip -4 route replace 192.0.2.2/32 via 172.20.0.1 "
                            "dev eth0 proto 186 congctl lock bbr"]
    deletes = [line for line in recorded if "route del" in line]
    assert deletes == ["-t 123 -n ip -4 route del 192.0.2.3 proto 186"]


@pytest.mark.skipif(os.name == "nt", reason="The helper operates Linux network namespaces")
@pytest.mark.parametrize("docker_body", ["exit 1", "echo 0"])
def test_bbr_helper_waits_for_a_running_container(tmp_path, docker_body):
    executable = tmp_path / "docker"
    executable.write_text("#!/bin/sh\n" + docker_body + "\n", encoding="utf-8")
    executable.chmod(0o755)
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    subprocess.run(["sh", str(SCRIPT)], env=env, check=True, capture_output=True)
