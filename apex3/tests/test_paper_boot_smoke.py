"""Tests for scripts/paper_boot_smoke.py - the paper-boot smoke test.

The point of these tests is the safety claim: the smoke test cannot place an
order, and it refuses to run against a live-mode config.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from apex3.broker.paper import PaperBroker

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "paper_boot_smoke.py"


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location("paper_boot_smoke", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before executing: dataclasses resolves the defining module through
    # sys.modules, and would fail on the @dataclass Check otherwise.
    sys.modules["paper_boot_smoke"] = module
    spec.loader.exec_module(module)
    return module


def test_order_guard_blocks_every_order_method():
    smoke = _load_smoke_module()
    broker = PaperBroker(starting_margin=15_000.0)

    replaced = smoke.install_order_guard(broker)

    assert replaced == 3, "place_order, modify_order and cancel_order must all be replaced"
    for method_name in ("place_order", "modify_order", "cancel_order"):
        with pytest.raises(smoke.OrderPlacementBlocked):
            getattr(broker, method_name)(None)


def test_smoke_refuses_a_live_mode_config(tmp_path):
    smoke = _load_smoke_module()
    repo_root = Path(__file__).resolve().parents[2]
    live_config = (repo_root / "apex3" / "config.yaml").read_text(encoding="utf-8").replace(
        'mode: "paper"', 'mode: "live"'
    )
    config_path = tmp_path / "config_live.yaml"
    config_path.write_text(live_config, encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("KITE_API_KEY=unused\n", encoding="utf-8")

    exit_code = smoke.main(["--env", str(env_path), "--config", str(config_path)])

    assert exit_code == 1


def test_smoke_stops_when_the_env_file_is_missing(tmp_path):
    smoke = _load_smoke_module()
    exit_code = smoke.main(["--env", str(tmp_path / "missing.env")])
    assert exit_code == 1
