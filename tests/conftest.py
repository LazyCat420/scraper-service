"""Put this repo and its trading-service sibling on the path, from any worktree."""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_TRADING_SVC = next(
    (p / "finance" / "trading" / "trading-service" for p in _ROOT.parents
     if (p / "finance" / "trading" / "trading-service").is_dir()),
    _ROOT.parents[1] / "finance" / "trading" / "trading-service",
)
for _p in (str(_ROOT), str(_TRADING_SVC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
