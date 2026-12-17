import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PYTEST_CURRENT_TEST", "check")
from apex3.config import load_config
from apex3.strategy.engine import build_active_radar
from apex3.broker.angel_data_provider import DEFAULT_ANGEL_TOKENS
cfg = load_config()
radar = build_active_radar(cfg.raw_dict)
print("Radar count:", len(radar))
print("Symbols:", radar)
missing = [s for s in radar if s not in DEFAULT_ANGEL_TOKENS]
print("Missing tokens:", missing if missing else "NONE")
