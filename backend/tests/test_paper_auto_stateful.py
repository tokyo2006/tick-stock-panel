"""自动跟单有状态规则：仅持仓买入、最多加仓次数、按持仓比例减仓。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from app.market_time import CN_TZ
from app.strategy import paper, paper_auto

SYM = "600519.SH"
DAY = date(2026, 9, 24)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture(autouse=True)
def _market_session(monkeypatch):
    now = datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper, "cn_today", lambda: now.date())


def _rule(**over) -> dict:
    base = {
        "name": "加仓",
        "match_kind": "rule",
        "match_id": "mrule_add",
        "side": "buy",
        "size_mode": "fixed_amount",
        "size_value": 10000,
        "order_type": "market",
        "cooldown_days": 0,
    }
    base.update(over)
    return base


def _ev(price: float = 10.0) -> dict:
    return {"source": "rule", "rule_id": "mrule_add", "symbol": SYM, "price": price}


def _buy_position(data_dir: Path, qty: int = 3800, price: float = 10.0) -> None:
    paper.create_account(data_dir, 1_000_000)
    _, err = paper.create_order(data_dir, SYM, "buy", qty=qty, ref_price=price)
    assert err is None
    assert len(paper.evaluate_intraday(data_dir, {SYM: price})) == 1


def _next_day(monkeypatch, days: int = 1) -> None:
    now = datetime.combine(DAY + timedelta(days=days), time(10, 0), tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper, "cn_today", lambda: now.date())


def test_require_holding_blocks_buy_without_position(data_dir: Path):
    paper.create_account(data_dir, 1_000_000)
    paper_auto.create_auto_rule(data_dir, _rule(require_holding=True, max_adds=2))

    assert paper_auto.on_rule_events(data_dir, [_ev()]) == []


def test_require_holding_allows_add_after_entry(data_dir: Path):
    _buy_position(data_dir, qty=1000)
    paper_auto.create_auto_rule(data_dir, _rule(require_holding=True, max_adds=2))

    created = paper_auto.on_rule_events(data_dir, [_ev()])
    assert len(created) == 1 and created[0]["side"] == "buy"


def test_max_adds_limits_to_two_per_holding_cycle(data_dir: Path, monkeypatch):
    _buy_position(data_dir, qty=1000)
    paper_auto.create_auto_rule(data_dir, _rule(require_holding=True, max_adds=2))

    assert len(paper_auto.on_rule_events(data_dir, [_ev()])) == 1
    paper.evaluate_intraday(data_dir, {SYM: 10.0})
    assert len(paper_auto.on_rule_events(data_dir, [_ev()])) == 1
    paper.evaluate_intraday(data_dir, {SYM: 10.0})
    assert paper.load_positions(data_dir)[SYM]["qty"] == 3000
    assert paper_auto.on_rule_events(data_dir, [_ev()]) == []

    # 清仓后重新建仓 → 新一轮持仓加仓次数重置
    _next_day(monkeypatch, 1)
    paper._materialize(data_dir)
    _, err = paper.create_order(data_dir, SYM, "sell", qty=3000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 10.0})
    assert paper.load_positions(data_dir)[SYM]["qty"] == 0
    _next_day(monkeypatch, 2)
    _, err = paper.create_order(data_dir, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 10.0})
    assert paper.load_positions(data_dir)[SYM]["qty"] == 1000
    created = paper_auto.on_rule_events(data_dir, [_ev()])
    assert len(created) == 1 and created[0]["side"] == "buy"


def test_position_fraction_sells_one_third(data_dir: Path, monkeypatch):
    _buy_position(data_dir, qty=3800)
    _next_day(monkeypatch, 1)
    paper._materialize(data_dir)
    paper_auto.create_auto_rule(
        data_dir,
        _rule(
            name="减仓",
            match_id="mrule_reduce",
            side="sell",
            size_mode="position_fraction",
            size_value=33.34,
        ),
    )

    created = paper_auto.on_rule_events(
        data_dir, [{"source": "rule", "rule_id": "mrule_reduce", "symbol": SYM, "price": 10.0}]
    )
    assert len(created) == 1
    assert created[0]["qty"] == 1200


def test_position_fraction_excludes_pending_sell(data_dir: Path, monkeypatch):
    _buy_position(data_dir, qty=3000)
    _next_day(monkeypatch, 1)
    paper._materialize(data_dir)
    _, err = paper.create_order(data_dir, SYM, "sell", qty=300, ref_price=10.0)
    assert err is None
    paper_auto.create_auto_rule(
        data_dir,
        _rule(
            name="减仓",
            match_id="mrule_reduce",
            side="sell",
            size_mode="position_fraction",
            size_value=33.34,
        ),
    )

    created = paper_auto.on_rule_events(
        data_dir, [{"source": "rule", "rule_id": "mrule_reduce", "symbol": SYM, "price": 10.0}]
    )
    # 剩余 2700 股的 1/3 = 900 股
    assert [o["qty"] for o in created] == [900]


def test_validation_rejects_position_fraction_on_buy(tmp_path: Path):
    with pytest.raises(ValueError, match="position_fraction"):
        paper_auto.create_auto_rule(
            tmp_path, _rule(side="buy", size_mode="position_fraction", size_value=33.34)
        )
    with pytest.raises(ValueError, match="max_adds"):
        paper_auto.create_auto_rule(tmp_path, _rule(max_adds=-1))
    with pytest.raises(ValueError, match="require_holding"):
        paper_auto.create_auto_rule(tmp_path, _rule(require_holding="yes"))


def test_risk_rule_stop_loss_triggers_full_sell(data_dir: Path, monkeypatch):
    _buy_position(data_dir, qty=1000)
    _next_day(monkeypatch, 1)
    paper._materialize(data_dir)
    now = datetime.combine(DAY + timedelta(days=1), time(10, 0), tzinfo=CN_TZ)
    monkeypatch.setattr(paper_auto, "cn_now", lambda: now)
    paper_auto.create_auto_rule(
        data_dir,
        _rule(
            name="止损",
            match_kind="risk",
            match_id="stop_loss",
            side="sell",
            size_mode="position_fraction",
            size_value=100,
            order_type="market",
            cooldown_days=1,
            stop_loss_pct=8.0,
        ),
    )
    now_ms = int(now.timestamp() * 1000)
    assert paper_auto.on_risk_rules(
        data_dir, {SYM: 9.3}, quote_times={SYM: now_ms - 1000}
    ) == []
    assert paper_auto.on_risk_rules(
        data_dir, {SYM: 9.0}, quote_times={SYM: now_ms - 200_000}
    ) == []
    created = paper_auto.on_risk_rules(
        data_dir, {SYM: 9.19}, quote_times={SYM: now_ms - 1000}
    )
    assert len(created) == 1
    assert created[0]["side"] == "sell" and created[0]["qty"] == 1000
    assert paper_auto.on_risk_rules(
        data_dir, {SYM: 9.19}, quote_times={SYM: now_ms - 1000}
    ) == []


def test_risk_rule_validation(tmp_path: Path):
    with pytest.raises(ValueError, match="sell"):
        paper_auto.create_auto_rule(
            tmp_path, _rule(match_kind="risk", side="buy", stop_loss_pct=8.0)
        )
    with pytest.raises(ValueError, match="stop_loss_pct"):
        paper_auto.create_auto_rule(tmp_path, _rule(match_kind="risk", side="sell", stop_loss_pct=0))
    with pytest.raises(ValueError, match="stop_loss_pct"):
        paper_auto.create_auto_rule(tmp_path, _rule(match_kind="risk", side="sell", stop_loss_pct=95))
