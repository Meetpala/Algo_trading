"""The deploy script must refuse to restart the engine during market hours.

On 2026-12-22 the engine was rebuilt at 14:39 IST, went 502 mid-session and stayed down
through the flatten window. This guard is the cheap prevention: a rebuild takes the
container down, so it may only run outside 09:15-15:35 on a weekday.
"""
import pathlib
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "market_hours_guard.sh"


def _run(*args, env=None):
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True, text=True, timeout=30, env=env,
    )


def test_refuses_inside_market_hours():
    for hhmm in ("0915", "1000", "1425", "1530", "1535"):
        result = _run("--now", hhmm, "--dow", "2")
        assert result.returncode == 1, hhmm
        assert "REFUSING TO DEPLOY DURING MARKET HOURS" in result.stderr


def test_allows_outside_market_hours():
    for hhmm in ("0005", "0800", "0914", "1536", "2000"):
        result = _run("--now", hhmm, "--dow", "2")
        assert result.returncode == 0, hhmm


def test_weekend_is_always_allowed():
    for dow in ("6", "7"):
        result = _run("--now", "1200", "--dow", dow)
        assert result.returncode == 0, dow


def test_force_overrides_with_a_warning():
    result = _run("--now", "1200", "--dow", "2", "--force")
    assert result.returncode == 0
    assert "APEX3_FORCE_DEPLOY=1" in result.stderr


def test_bad_arguments_are_rejected_not_ignored():
    assert _run("--now", "noon", "--dow", "2").returncode == 2
    assert _run("--now", "1200", "--dow", "8").returncode == 2


def test_deploy_script_calls_the_guard_before_it_does_anything():
    script = (pathlib.Path(__file__).resolve().parents[2] / "deploy_cloud.sh").read_text(encoding="utf-8")
    guard_at = script.index("market_hours_guard.sh")
    first_step = script.index("[1/6]")
    assert guard_at < first_step, "the guard must run before the first deploy step"
