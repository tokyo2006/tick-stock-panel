"""自动跟单规则域 — 监控事件触发模拟盘自动下单 (V2)。

规则匹配: 事件 source=="strategy" 且 strategy_id 相等 (跟策略), 或 rule_id 相等
(跟任意监控规则, 含信号/价格规则)。仓位: 固定金额、账户权益百分比或持仓比例。
买入可选「仅已有持仓时触发」(require_holding) 和「本轮持仓最多买入次数」
(max_adds, 0 = 不限); 卖出可按当前可卖持仓比例 (position_fraction) 精确卖出。
风控规则 match_kind="risk": 盘中按最新价相对持仓均价跌幅 (stop_loss_pct) 触发卖出,
不依赖监控事件, 由 quote_service 每轮行情刷新时调用 on_risk_rules。
冷却: 同规则同 symbol 最近一次自动下单后 N 个交易日内不再触发 (按订单
created_at 日期判断, 无独立状态文件 — 可由订单列表重放推导)。

规则按账户存放 (accounts/{account_id}/auto_rules/), 账户间隔离;
on_rule_events 由钩子对每个账户各调一次。

触发链路: quote_service._evaluate_monitors 产出的 rule_events →
paper_auto.on_rule_events → paper.create_order(source=f"auto:{rule_id}")。
所有下单走 paper 域的同一把锁与校验, 账户冻结/资金/涨跌停等约束自动生效。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import date as _date
from datetime import datetime
from pathlib import Path

from app.etf_rules import etf_rules
from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text
from app.strategy import paper

logger = logging.getLogger(__name__)


def _dir(data_dir: Path, account_id: str) -> Path:
    d = paper._root(data_dir, account_id) / "auto_rules"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now_iso() -> str:
    return cn_now().isoformat()


def _new_id() -> str:
    return f"arule_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def validate_rule(rule: dict) -> None:
    """校验规则字段, 非法抛 ValueError (中文信息)。"""
    if (rule.get("name") or "").strip() == "":
        raise ValueError("规则名称不能为空")
    if rule.get("match_kind") not in ("strategy", "rule", "risk"):
        raise ValueError(f"match_kind 非法: {rule.get('match_kind')!r} (应为 strategy / rule / risk)")
    if rule.get("match_kind") != "risk" and not (rule.get("match_id") or "").strip():
        raise ValueError("match_id 不能为空")
    if rule.get("side") not in ("buy", "sell", "auto"):
        raise ValueError(f"side 非法: {rule.get('side')!r}")
    if rule.get("side") == "auto" and rule.get("match_kind") != "strategy":
        raise ValueError("side=auto (跟信号方向) 仅支持匹配策略 — 监控规则事件无方向语义")
    if rule.get("match_kind") == "risk" and rule.get("side") != "sell":
        raise ValueError("risk (风控止损) 规则仅支持卖出方向 sell")
    stop_loss_pct = rule.get("stop_loss_pct", 0)
    if isinstance(stop_loss_pct, bool) or not isinstance(stop_loss_pct, (int, float)) or stop_loss_pct < 0 or stop_loss_pct > 90:
        raise ValueError("stop_loss_pct 必须在 0 到 90 之间 (%)")
    if rule.get("match_kind") == "risk" and stop_loss_pct <= 0:
        raise ValueError("risk (风控止损) 规则必须设置 stop_loss_pct > 0")
    if rule.get("size_mode") not in ("fixed_amount", "pct_equity", "position_fraction"):
        raise ValueError(f"size_mode 非法: {rule.get('size_mode')!r}")
    value = rule.get("size_value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError("size_value 必须是正数")
    if rule.get("size_mode") == "pct_equity" and value > 100:
        raise ValueError("pct_equity 的 size_value 不能超过 100 (%)")
    if rule.get("size_mode") == "position_fraction":
        if value > 100:
            raise ValueError("position_fraction 的 size_value 不能超过 100 (%)")
        if rule.get("side") != "sell":
            raise ValueError("position_fraction (持仓比例) 仅支持卖出规则")
    if rule.get("order_type") not in ("market", "next_open", "close"):
        raise ValueError(f"order_type 非法: {rule.get('order_type')!r}")
    cooldown = rule.get("cooldown_days", 0)
    if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0:
        raise ValueError("cooldown_days 必须是非负整数")
    max_positions = rule.get("max_positions", 0)
    if isinstance(max_positions, bool) or not isinstance(max_positions, int) or max_positions < 0:
        raise ValueError("max_positions 必须是非负整数 (0 = 不限制)")
    if not isinstance(rule.get("require_holding", False), bool):
        raise ValueError("require_holding 必须是布尔值")
    max_adds = rule.get("max_adds", 0)
    if isinstance(max_adds, bool) or not isinstance(max_adds, int) or max_adds < 0:
        raise ValueError("max_adds 必须是非负整数 (0 = 不限制)")


def normalize_rule(rule: dict) -> dict:
    d = dict(rule)
    d["name"] = (d.get("name") or "").strip()
    d["match_id"] = (d.get("match_id") or "").strip()
    # side=auto: 跟随策略信号方向 (入场/进池 → 买入, 出场/移出 → 卖出)。
    # 存量规则缺 side 时按 buy 兼容 (原语义), 新建默认 auto。
    if d.get("match_kind") == "strategy":
        d.setdefault("side", "auto")
    elif d.get("match_kind") == "risk":
        d.setdefault("side", "sell")
        d.setdefault("match_id", "stop_loss")
    else:
        d.setdefault("side", "buy")
    d.setdefault("size_mode", "fixed_amount")
    d.setdefault("order_type", "next_open")
    d.setdefault("cooldown_days", 5)
    d.setdefault("max_positions", 0)   # 0 = 不限制 (对齐回测 max_positions 语义)
    d.setdefault("require_holding", False)
    d.setdefault("max_adds", 0)        # 0 = 不限制; 仅统计当前持仓周期内本规则买入次数
    d.setdefault("stop_loss_pct", 0.0)
    d.setdefault("enabled", True)
    d.setdefault("created_at", _now_iso())
    return d


def load_auto_rules(data_dir: Path, account_id: str = paper.DEFAULT_ACCOUNT_ID, enabled_only: bool = False) -> list[dict]:
    out: list[dict] = []
    for f in sorted(_dir(data_dir, account_id).glob("arule_*.json")):
        try:
            r = normalize_rule(json.loads(f.read_text(encoding="utf-8")))
            if enabled_only and not r.get("enabled"):
                continue
            out.append(r)
        except Exception as e:
            logger.warning("paper auto rule load failed %s: %s", f.name, e)
    return out


def save_auto_rule(data_dir: Path, rule: dict, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    validate_rule(rule)
    atomic_write_text(_dir(data_dir, account_id) / f"{rule['id']}.json", json.dumps(rule, ensure_ascii=False, indent=2))
    return rule


def create_auto_rule(data_dir: Path, rule: dict, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    rule = normalize_rule({**rule, "id": _new_id()})
    validate_rule(rule)
    return save_auto_rule(data_dir, rule, account_id)


def delete_auto_rule(data_dir: Path, rule_id: str, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> bool:
    p = _dir(data_dir, account_id) / f"{rule_id}.json"
    if p.exists():
        p.unlink()
        return True
    return False


def set_enabled(data_dir: Path, rule_id: str, enabled: bool, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict | None:
    p = _dir(data_dir, account_id) / f"{rule_id}.json"
    if not p.exists():
        return None
    rule = normalize_rule(json.loads(p.read_text(encoding="utf-8")))
    rule["enabled"] = enabled
    return save_auto_rule(data_dir, rule, account_id)


def _matches(rule: dict, ev: dict) -> bool:
    if rule["match_kind"] == "strategy":
        return ev.get("source") == "strategy" and ev.get("strategy_id") == rule["match_id"]
    return ev.get("rule_id") == rule["match_id"]


def _in_cooldown(
    data_dir: Path, rule: dict, symbol: str, cooldown_days: int, account_id: str, *, etf_exit: bool = False,
) -> bool:
    """同规则同 symbol 最近一次自动下单是否仍在冷却期 (按日历日, 含当日)。"""
    if cooldown_days <= 0:
        return False
    prefix = f"auto:{rule['id']}"
    today = cn_now().date()
    for order in paper.load_orders(data_dir, account_id):
        if order.get("source") != prefix or order.get("symbol") != symbol:
            continue
        if etf_exit and order.get("side") == "buy":
            continue  # 同一自动规则的买入冷却不能压掉 ETF 出场信号
        try:
            created = _date.fromisoformat(order["created_at"][:10])
        except (KeyError, ValueError):
            continue
        if (today - created).days < cooldown_days:
            return True
    return False


def _sizing_qty(data_dir: Path, rule: dict, ref_price: float, account_id: str) -> int:
    if ref_price <= 0:
        return 0
    if rule["size_mode"] == "fixed_amount":
        amount = float(rule["size_value"])
    else:  # pct_equity: 按账户总权益 (现金 + 最新定版持仓市值)
        acc = paper.get_account(data_dir, account_id)
        if acc is None:
            return 0
        nav_rows = paper.load_nav(data_dir, account_id)
        equity = nav_rows[-1]["nav"] if nav_rows else float(acc["cash"])
        amount = equity * float(rule["size_value"]) / 100.0
    return paper.qty_from_amount(amount, ref_price)


def _position_slots_used(data_dir: Path, account_id: str) -> set[str]:
    """已占用的持仓槽: 当前持仓标的 + 待成交买单标的 (去重)。
    模拟盘 next_open 单未成交也占槽, 防同日多信号重复开仓超限。"""
    used: set[str] = set()
    for symbol, p in paper.load_positions(data_dir, account_id).items():
        if p["qty"] > 0:
            used.add(symbol)
    for o in paper.load_orders(data_dir, account_id):
        if o.get("status") == "pending" and o["side"] == "buy":
            used.add(o["symbol"])
    return used


_AUTO_BUY_TYPES = {"buy_signal", "pool_entry"}


def _resolve_side(rule: dict, ev: dict) -> str | None:
    """规则方向 → 本次事件实际方向。side=auto (跟策略信号): 入场/进池买,
    出场/移出卖; 其余按规则固定方向。返回 None 表示该事件不适用 (如 auto
    收到无方向语义的事件类型)。"""
    side = rule.get("side", "buy")
    if side != "auto":
        return side
    etype = str(ev.get("type") or "")
    if etype in _AUTO_BUY_TYPES:
        return "buy"
    if etype in ("sell_signal", "pool_exit"):
        return "sell"
    return None


def _held_qty(data_dir: Path, symbol: str, account_id: str) -> int:
    p = paper.load_positions(data_dir, account_id).get(symbol)
    return int(p["qty"]) if p else 0


def _position_opened_date(data_dir: Path, symbol: str, account_id: str) -> str | None:
    """当前持仓周期的最早建仓日期 (positions lots); 无持仓返回 None。"""
    p = paper.load_positions(data_dir, account_id).get(symbol)
    if not p or int(p.get("qty") or 0) <= 0:
        return None
    dates = [
        str(lot.get("date"))
        for lot in (p.get("lots") or [])
        if int(lot.get("qty") or 0) > 0 and lot.get("date")
    ]
    return min(dates) if dates else None


def _rule_buy_count(data_dir: Path, rule: dict, symbol: str, account_id: str) -> int:
    """本轮持仓周期内本规则已提交 (待成交/已成交) 的买入次数。"""
    opened = _position_opened_date(data_dir, symbol, account_id)
    if opened is None:
        return 0
    prefix = f"auto:{rule['id']}"
    count = 0
    for order in paper.load_orders(data_dir, account_id):
        if (
            order.get("source") != prefix
            or order.get("symbol") != symbol
            or order.get("side") != "buy"
            or order.get("status") not in ("pending", "filled")
        ):
            continue
        created = str(order.get("created_at") or "")[:10]
        if created and created >= opened:
            count += 1
    return count


def _sell_qty(
    data_dir: Path, rule: dict, symbol: str, asset_type: str | None,
    price: float, account_id: str,
) -> int:
    """卖出股数: 金额/权益换算封顶可卖余量; position_fraction 按可卖余量比例取整手。"""
    held = paper.sell_capacity(data_dir, symbol, account_id)
    if held is None:
        return 0
    available, pending_sell = held
    remaining = available - pending_sell
    if remaining <= 0:
        return 0
    if rule["size_mode"] == "position_fraction":
        lots = int(remaining // paper.LOT_SIZE)
        want_lots = int(lots * float(rule["size_value"]) / 100.0)
        if want_lots == 0 and lots >= 2 and float(rule["size_value"]) > 0:
            want_lots = 1
        return min(want_lots * paper.LOT_SIZE, remaining)
    qty = _sizing_qty(data_dir, rule, price, account_id)
    return min(qty, remaining if asset_type == "etf" else paper.normalize_qty(remaining))


def on_rule_events(data_dir: Path, events: list[dict], account_id: str = paper.DEFAULT_ACCOUNT_ID) -> list[dict]:
    """监控事件 → 自动下单。返回本次创建的订单列表 (被拒订单只记日志)。

    触发条件: 事件带 symbol 与价格、有规则匹配、未冷却; 下单复用 paper.create_order
    (冻结/资金/可卖数量/涨跌停等校验自动生效), ref_price 用事件价格 (当前快照价)。
    买入信号受 max_positions 约束 (对齐回测口径): 已持仓 + 待成交买单的标的数
    达到上限后, 新标的开仓被跳过; 已持仓标的加仓与卖出信号不受限。
    """
    created: list[dict] = []
    if not events:
        return created
    rules = load_auto_rules(data_dir, account_id, enabled_only=True)
    if not rules:
        return created
    with paper.PAPER_LOCK:
        # 同一批事件内复用快照, 由 create_order 后的持仓变化反映 (循环内重取)
        for ev in events:
            symbol = (ev.get("symbol") or "").strip()
            asset_type = ev.get("asset_type")
            if asset_type not in (None, "stock", "etf"):
                continue
            price = ev.get("price")
            if not symbol or price is None or price <= 0:
                continue
            for rule in rules:
                if not _matches(rule, ev):
                    continue
                side = _resolve_side(rule, ev)
                if side is None:
                    continue
                if _in_cooldown(
                    data_dir, rule, symbol, int(rule.get("cooldown_days", 0)), account_id,
                    etf_exit=(
                        side == "sell" and asset_type == "etf" and rule.get("side") == "auto"
                        and etf_rules(data_dir).resolve(symbol, cn_now().date()).sell_lag_sessions == 0
                    ),
                ):
                    continue
                if side == "buy":
                    if rule.get("require_holding") and _held_qty(data_dir, symbol, account_id) <= 0:
                        logger.info("paper auto %s: %s 跳过买入 — 当前无持仓", rule["name"], symbol)
                        continue
                    max_adds = int(rule.get("max_adds") or 0)
                    if max_adds > 0 and _rule_buy_count(data_dir, rule, symbol, account_id) >= max_adds:
                        logger.info("paper auto %s: %s 跳过买入 — 已达最多买入次数 %d", rule["name"], symbol, max_adds)
                        continue
                    max_positions = int(rule.get("max_positions", 0))
                    if max_positions > 0:
                        used = _position_slots_used(data_dir, account_id)
                        if len(used) >= max_positions and symbol not in used:
                            logger.info(
                                "paper auto %s: %s 跳过开仓 — 已达最大持仓 %d (%s)",
                                rule["name"], symbol, max_positions, ", ".join(sorted(used)) or "空",
                            )
                            continue
                    qty = _sizing_qty(data_dir, rule, float(price), account_id)
                else:
                    # auto 的出场卖出 = 全平该标的 (策略出场语义); 固定 sell 规则仍按 sizing。
                    if rule.get("side") == "auto":
                        qty = _held_qty(data_dir, symbol, account_id)
                        if qty <= 0:
                            continue  # 未持仓, 出场信号无意义
                    else:
                        qty = _sell_qty(data_dir, rule, symbol, asset_type, float(price), account_id)
                if qty <= 0:
                    logger.info("paper auto %s: %s 金额不足以一手 (价 %s)", rule["name"], symbol, price)
                    continue
                order, err = paper.create_order(
                    data_dir, symbol, side,
                    account_id=account_id,
                    qty=qty,
                    order_type=rule["order_type"],
                    asset_type=asset_type,
                    ref_price=float(price),
                    source=f"auto:{rule['id']}",
                )
                if err:
                    logger.info("paper auto %s: %s 下单被拒: %s", rule["name"], symbol, err)
                    continue
                created.append({
                    **order,
                    # 推送正文要用的展示字段: 名称/涨跌幅来自触发事件 (行情快照),
                    # 规则名来自规则本身。放在 order 上而不是推送层现查, 是因为
                    # 推送是异步投递 —— 等它跑时本轮行情快照已过期。
                    "_event_name": ev.get("name"),
                    "_event_change_pct": ev.get("change_pct"),
                    "_rule_name": rule.get("name"),
                    "_rule_strategy_id": rule.get("strategy_id"),
                })
                logger.info("paper auto %s: %s 触发 %s %d 股 (%s)", rule["name"], symbol, side, qty, order["id"])
    return created


def on_risk_rules(
    data_dir: Path,
    snapshot: dict[str, float],
    account_id: str = paper.DEFAULT_ACCOUNT_ID,
    *,
    quote_times: dict[str, int] | None = None,
    max_quote_age_ms: int = 90_000,
) -> list[dict]:
    """盘中成本价止损规则: 持仓最新价相对持仓均价跌幅达到阈值时触发卖出。

    由 quote_service 在连续竞价行情轮中调用 (与监控同频)。仅使用新鲜行情;
    quote_times 提供时要求该 symbol 的 quote_ts 在有效期内, 避免陈旧快照误触发。
    """
    created: list[dict] = []
    if not snapshot:
        return created
    rules = [
        rule for rule in load_auto_rules(data_dir, account_id, enabled_only=True)
        if rule.get("match_kind") == "risk" and float(rule.get("stop_loss_pct") or 0) > 0
    ]
    if not rules:
        return created
    now_ms = int(cn_now().timestamp() * 1000)
    with paper.PAPER_LOCK:
        for rule in rules:
            positions = paper.load_positions(data_dir, account_id)
            for symbol, pos in positions.items():
                if int(pos.get("qty") or 0) <= 0:
                    continue
                price = snapshot.get(symbol)
                if not isinstance(price, (int, float)) or not (price > 0):
                    continue
                if quote_times is not None:
                    stamp = quote_times.get(symbol)
                    if not isinstance(stamp, (int, float)) or not (0 <= now_ms - int(stamp) <= max_quote_age_ms):
                        continue
                avg_cost = float(pos.get("avg_cost") or 0)
                if avg_cost <= 0:
                    continue
                pct = float(rule["stop_loss_pct"]) / 100.0
                if float(price) > avg_cost * (1.0 - pct):
                    continue
                if _in_cooldown(data_dir, rule, symbol, int(rule.get("cooldown_days", 0)), account_id):
                    continue
                asset_type = pos.get("asset_type") or "stock"
                qty = _sell_qty(data_dir, rule, symbol, asset_type, float(price), account_id)
                if qty <= 0:
                    logger.info("paper auto %s: %s 止损可卖数量不足", rule["name"], symbol)
                    continue
                order, err = paper.create_order(
                    data_dir, symbol, "sell",
                    account_id=account_id,
                    qty=qty,
                    order_type=rule["order_type"],
                    asset_type=asset_type,
                    ref_price=float(price),
                    source=f"auto:{rule['id']}",
                )
                if err:
                    logger.info("paper auto %s: %s 止损下单被拒: %s", rule["name"], symbol, err)
                    continue
                created.append({**order, "_rule_name": rule.get("name")})
                logger.info(
                    "paper auto %s: %s 止损触发 (现价 %.3f <= 均价 %.3f 跌幅 %.1f%%) 卖出 %d 股 (%s)",
                    rule["name"], symbol, float(price), avg_cost, pct * 100, qty, order["id"],
                )
    return created


_ORDER_TYPE_LABEL = {"market": "即时", "next_open": "次日开盘", "close": "当日收盘"}


def auto_order_events(created: list[dict], account_id: str = paper.DEFAULT_ACCOUNT_ID) -> list[dict]:
    """自动跟单创建的订单 → 推送事件。与成交事件同构 (source=paper 对齐
    AlertEvent), 走同一推送通道; rule_id 从 order.source (auto:{rule_id}) 还原。
    """
    events: list[dict] = []
    for o in created:
        source = str(o.get("source", ""))
        rule_id = source.removeprefix("auto:") if source.startswith("auto:") else ""
        side_label = "买入" if o["side"] == "buy" else "卖出"
        type_label = _ORDER_TYPE_LABEL.get(o["order_type"], o["order_type"])
        events.append({
            "source": "paper",
            "type": "auto_order",
            "severity": "info",
            "ts": int(cn_now().timestamp() * 1000),
            "symbol": o["symbol"],
            # 名称/涨跌幅/策略名: 与告警事件同构, 让每个输出渠道 (SSE toast /
            # 系统通知 / webhook) 都能直接展示「哪只票、什么策略、什么价位」,
            # 不必各渠道自己回查 (异步投递时行情快照已过期)。
            "name": o.get("_event_name") or "",
            "change_pct": o.get("_event_change_pct"),
            "price": o.get("ref_price"),
            "rule_name": o.get("_rule_name") or "",
            "strategy_id": o.get("_rule_strategy_id"),
            "rule_id": rule_id,
            "side": o["side"],
            "qty": o["qty"],
            "account_id": account_id,
            "message": f"模拟盘自动跟单触发{side_label}下单 ({type_label}) {o['qty']}{'份' if o.get('asset_type') == 'etf' else '股'}",
        })
    return events
