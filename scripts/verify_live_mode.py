import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["APEX3_MODE"] = "live"
os.environ["LIVE_TRADING_ENABLED"] = "true"
os.environ["STATIC_IP_CONFIGURED"] = "true"
os.environ["SEBI_COMPLIANCE_ACKNOWLEDGED"] = "true"
os.environ["KITE_API_KEY"] = os.environ.get("KITE_API_KEY", "test_key")
os.environ["KITE_API_SECRET"] = os.environ.get("KITE_API_SECRET", "test_secret")

from apex3.config import load_config
from apex3.main import resolve_operating_mode

cfg = load_config()
mode = resolve_operating_mode(cfg, cli_mode=None, env_mode="live", simulate=False)
print("Resolved mode:", mode)
print("Live gates:")
print("  LIVE_TRADING_ENABLED :", cfg.secrets.live_trading_enabled)
print("  STATIC_IP_CONFIGURED  :", cfg.secrets.static_ip_configured)
print("  SEBI_ACKNOWLEDGED     :", cfg.secrets.sebi_compliance_acknowledged)
print("  KITE_API_KEY set      :", bool(cfg.secrets.kite_api_key))
print("All live gates PASS" if all([cfg.secrets.live_trading_enabled, cfg.secrets.static_ip_configured, cfg.secrets.sebi_compliance_acknowledged]) else "MISSING GATES")
