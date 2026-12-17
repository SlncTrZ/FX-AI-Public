"""Contract and behavioral shell tests for multi-Wine / multi-Ubuntu MT5 container scripts."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from tests._posix_bash import find_posix_bash, msys_path


ROOT = Path(__file__).resolve().parents[1]
CONTAINER_SCRIPT = ROOT / "scripts" / "mt5_container.sh"
ENTRYPOINT_SCRIPT = ROOT / "scripts" / "mt5_container_entrypoint.sh"


def _setup_fake_linux_env(
    tmp_path: Path,
    *,
    docker_info_rc: int = 0,
    container_exists: bool = False,
    container_running: bool = False,
    wine_version: str = "wine-11.10 (Staging)",
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log_file = tmp_path / "docker.log"
    pw_file = tmp_path / "mt5_ui_password"
    pw_file.write_text("dummy-ui-pw\n", encoding="utf-8")

    uname = fake_bin / "uname"
    uname.write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
    uname.chmod(0o755)

    docker_script = f"""#!/bin/sh
printf '%s\\n' "$*" >> "{msys_path(log_file)}"
cmd="$1"
shift
case "$cmd" in
  info)
    exit {docker_info_rc}
    ;;
  ps)
    if [ "$1" = "-a" ]; then
      {"echo forex-mt5" if container_exists else "true"}
    else
      {"echo forex-mt5" if container_running else "true"}
    fi
    exit 0
    ;;
  inspect)
    case "$*" in
      *Config.Image*) echo "ghcr.io/example/mt5-wine11:latest" ;;
      *State.Status*) echo "{"running" if container_running else "exited"}" ;;
    esac
    exit 0
    ;;
  exec)
    case "$*" in
      *terminal64.exe*) echo "${{FAKE_TERMINALS:-1}}" ;;
      *) echo "{wine_version}" ;;
    esac
    exit 0
    ;;
  volume|create|cp|start|stop|restart|rm|logs)
    exit 0
    ;;
esac
exit 0
"""
    docker = fake_bin / "docker"
    docker.write_text(docker_script, encoding="utf-8")
    docker.chmod(0o755)

    env = dict(os.environ)
    env["FAKE_BIN"] = msys_path(fake_bin)
    env["FOREX_AI_UI_PASSWORD_FILE"] = msys_path(pw_file)
    env["FOREX_AI_CONFIG_DIR"] = msys_path(tmp_path)
    if extra_env:
        env.update(extra_env)
    return env, log_file


def _run_container_script(bash: str, action: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, "-c", 'PATH="$FAKE_BIN:$PATH" bash "$1" "$2"', "_", msys_path(CONTAINER_SCRIPT), action],
        capture_output=True, text=True, env=env, check=False, timeout=20,
    )


def test_mt5_shell_scripts_use_lf_line_endings() -> None:
    for script in (CONTAINER_SCRIPT, ENTRYPOINT_SCRIPT):
        raw = script.read_bytes()
        assert b"\r\n" not in raw, f"{script.name} must use LF line endings for Linux containers"


def test_entrypoint_guards_lprett_paths_for_alternative_wine_images() -> None:
    text = ENTRYPOINT_SCRIPT.read_text(encoding="utf-8")
    assert "[ -f /app/src/automation.sh ]" in text
    assert "[ -f /app/src/config.sh ]" in text
    assert "[ -f /app/src/main.sh ]" in text
    assert 'exec /app/src/main.sh "$@"' in text
    assert 'exec "$@"' in text
    assert "MT5_ENTRYPOINT_UNSUPPORTED_IMAGE" in text


def test_mt5_shell_scripts_pass_posix_syntax_check() -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    subprocess.run([bash, "-n", msys_path(CONTAINER_SCRIPT)], check=True, timeout=15)
    subprocess.run([bash, "-n", msys_path(ENTRYPOINT_SCRIPT)], check=True, timeout=15)


def test_mt5_container_docker_unreachable_returns_actionable_code(tmp_path: Path) -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    env, _ = _setup_fake_linux_env(tmp_path, docker_info_rc=1)
    proc = _run_container_script(bash, "status", env)
    assert proc.returncode == 4
    assert "DOCKER_DAEMON_UNREACHABLE" in proc.stderr


def test_mt5_container_start_auto_selects_lprett_wrapper_for_pinned_image(tmp_path: Path) -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    env, log_file = _setup_fake_linux_env(tmp_path)
    proc = _run_container_script(bash, "start", env)
    assert proc.returncode == 0, proc.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "--entrypoint /bin/sh" in calls
    assert "--memory 2g" in calls
    assert "--pids-limit 256" in calls
    assert "cp " in calls
    assert "/opt/forex-mt5-entrypoint.sh" in calls
    assert "start forex-mt5" in calls


def test_mt5_container_start_auto_preserves_native_entrypoint_for_wine11_image(tmp_path: Path) -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    env, log_file = _setup_fake_linux_env(
        tmp_path,
        extra_env={
            "FOREX_AI_MT5_IMAGE": "ghcr.io/example/mt5-wine11:latest",
            "FOREX_AI_MT5_PORT": "18816",
            "FOREX_AI_MT5_VOLUME": "forex-mt5-wine11-vol",
        },
    )
    proc = _run_container_script(bash, "start", env)
    assert proc.returncode == 0, proc.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "--entrypoint" not in calls
    assert "\ncp " not in calls
    assert "127.0.0.1:18816:18812" in calls
    assert "forex-mt5-wine11-vol:/opt/wineprefix" in calls


def test_mt5_container_recreate_preserves_volume_and_rebuilds_container(tmp_path: Path) -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    env, log_file = _setup_fake_linux_env(tmp_path, container_exists=True, container_running=True)
    proc = _run_container_script(bash, "recreate", env)
    assert proc.returncode == 0, proc.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "rm -f forex-mt5" in calls
    assert "volume rm" not in calls
    assert "create --name forex-mt5" in calls
    assert "start forex-mt5" in calls


def test_mt5_container_doctor_reports_image_mode_and_wine_version(tmp_path: Path) -> None:
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash available")
    env, _ = _setup_fake_linux_env(
        tmp_path,
        container_exists=True,
        container_running=True,
        wine_version="wine-11.23 (Staging)",
        extra_env={"FOREX_AI_MT5_IMAGE": "ghcr.io/example/mt5-wine11:latest"},
    )
    proc = _run_container_script(bash, "doctor", env)
    assert proc.returncode == 0, proc.stderr
    assert "container=forex-mt5" in proc.stdout
    assert "entrypoint_mode=image-default" in proc.stdout
    assert "memory_limit=2g" in proc.stdout
    assert "pids_limit=256" in proc.stdout
    assert "status=running" in proc.stdout
    assert "wine_version=wine-11.23 (Staging)" in proc.stdout
    assert "terminal64_procs=1" in proc.stdout
    assert "terminal64_state=single" in proc.stdout


@pytest.mark.parametrize(('count','state'), [('0','absent'),('122','multiple'),('n/a','unknown')])
def test_doctor_reports_multiple_or_unknown_terminals_without_mutation(tmp_path, count, state):
    bash = find_posix_bash()
    if bash is None:
        pytest.skip('no POSIX bash available')
    env, log = _setup_fake_linux_env(tmp_path, container_exists=True, container_running=True,
                                     extra_env={'FAKE_TERMINALS':count})
    proc = _run_container_script(bash, 'doctor', env)
    assert proc.returncode == 0
    assert f'terminal64_state={state}' in proc.stdout
    calls = log.read_text(encoding='utf-8')
    assert 'pgrep -xc terminal64.exe' in calls
    assert not any(line.startswith(('stop ', 'restart ', 'rm ')) for line in calls.splitlines())
