# -*- coding: utf-8 -*-
"""
===================================
量化交易系统 - 模拟盘（Paper Trading Broker）
===================================

本地 JSON 文件持久化的模拟盘实现。

特性：
- 账户状态持久化到 ~/.stock_quant/paper_account.json
- 买卖立即成交（模拟限价单立即成交）
- 手续费：买入万分之三 + 卖出万分之三 + 印花税万分之五（仅卖出）
- 支持完整的 BaseBroker 接口
"""

import json
import logging
import math
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from quant.broker.base import BaseBroker
from quant.models import (
    Portfolio,
    Position,
    TradeAction,
    TradeRecord,
    TradeStatus,
)

logger = logging.getLogger(__name__)

# 手续费常量
COMMISSION_RATE_BUY = 0.0003     # 买入佣金：万分之三
COMMISSION_RATE_SELL = 0.0003    # 卖出佣金：万分之三
STAMP_DUTY_RATE = 0.0005         # 印花税：万分之五（仅卖出，2023-08-28 起减半征收）
MIN_COMMISSION = 5.0             # 最低佣金：5 元


class PaperBroker(BaseBroker):
    """
    模拟盘券商实现。

    使用本地 JSON 文件持久化账户状态，模拟真实交易行为。
    适用于策略验证和回测，无需真实资金。
    """

    def __init__(
        self,
        account_path: str = None,
        initial_capital: float = 1_000_000,
        max_positions: int = 10,
        risk_per_trade_pct: float = 0.02,
        t_plus_one: bool = True,
    ):
        """
        初始化模拟券商。

        Args:
            account_path: 账户数据文件路径（默认 ~/.stock_quant/paper_account.json）
            initial_capital: 初始资金
            max_positions: 最大持仓数量
            risk_per_trade_pct: 单笔最大风险比例
            t_plus_one: 是否执行 A 股 T+1 规则（当日买入的股份当日不可卖出）
        """
        if account_path is None:
            account_path = os.path.expanduser("~/.stock_quant/paper_account.json")

        self.account_path = Path(account_path)
        self.initial_capital = _normalize_initial_capital(initial_capital)
        self.max_positions = max_positions
        self.risk_per_trade_pct = risk_per_trade_pct
        self.t_plus_one = t_plus_one

        # 确保账户数据目录存在
        self.account_path.parent.mkdir(parents=True, exist_ok=True)

        # 加载或初始化账户
        self._portfolio = self._load_or_init()

    # ===== 内部方法 =====

    def _load_or_init(self) -> Portfolio:
        """加载已有账户或初始化新账户"""
        if self.account_path.exists():
            try:
                with open(self.account_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                portfolio = Portfolio.from_dict(data['portfolio'])
                self._migrate_buy_dates(portfolio)
                self._migrate_position_keys(portfolio)
                logger.info(
                    f"模拟账户已加载: 总资产={portfolio.total_assets:.2f}, "
                    f"可用现金={portfolio.available_cash:.2f}"
                )
                return portfolio
            except OSError:
                # 权限 / I/O 故障不代表文件内容损坏，不能据此重建账户。
                logger.exception("读取模拟账户失败，已停止初始化: %s", self.account_path)
                raise
            except Exception as e:
                backup = self._backup_corrupt_file()
                if backup is None:
                    raise OSError("无法备份损坏的模拟账户文件，已停止初始化以保留原数据") from e
                logger.error(f"加载模拟账户失败，将重新初始化: {e}（原文件备份: {backup}）")

        return self._init_account()

    def _backup_corrupt_file(self) -> Optional[Path]:
        """
        把无法解析的账户文件改名备份，避免重新初始化时覆盖掉持仓和交易记录。

        Returns:
            备份文件路径，备份失败返回 None
        """
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = self.account_path.with_name(f"{self.account_path.name}.corrupt-{stamp}-{uuid.uuid4().hex}")
        try:
            os.replace(self.account_path, backup)
            return backup
        except OSError as e:
            logger.error(f"备份损坏的模拟账户文件失败: {e}")
            return None

    def _write_json(self, data: dict) -> None:
        """
        原子写入账户文件：先写同目录临时文件再 os.replace。

        直接覆盖写时进程中断/磁盘写满会留下截断的 JSON，下次启动加载失败。
        """
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.account_path.parent),
            prefix=f".{self.account_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.account_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    @staticmethod
    def _migrate_buy_dates(portfolio: Portfolio) -> None:
        """
        旧账户文件没有 last_buy_date：用建仓时间回填，保证当日建仓的持仓也受 T+1 约束。

        旧数据无法区分当日加仓股数，回填时按整笔持仓冻结（偏保守）。
        """
        for pos in portfolio.positions.values():
            if pos.last_buy_date is None and pos.open_time:
                pos.last_buy_date = pos.open_time[:10]
                pos.today_buy_qty = pos.quantity

    @staticmethod
    def _migrate_position_keys(portfolio: Portfolio) -> None:
        """
        旧账户文件按原始代码存持仓键（如 'hk00700'），统一转成大写。

        风控 / 止损 / 卖出信号都按大写代码查持仓，小写键的持仓会被当成未持有，
        止损检查能发现跌破却卖不出去。同一代码大小写各有一份时合并为一笔持仓。
        """
        merged = {}
        for code, pos in portfolio.positions.items():
            key = _normalize_code(code)
            pos.stock_code = key
            other = merged.get(key)
            if other is None:
                merged[key] = pos
                continue
            logger.warning(f"合并大小写重复的持仓: {key}")
            total_qty = other.quantity + pos.quantity
            if total_qty > 0:
                other.avg_cost = (
                    other.avg_cost * other.quantity + pos.avg_cost * pos.quantity
                ) / total_qty
            other.quantity = total_qty
            other.stop_loss_price = max(
                (v for v in (other.stop_loss_price, pos.stop_loss_price)
                 if v is not None and math.isfinite(v) and v > 0),
                default=None,
            )
            other.highest_price = max(
                (v for v in (other.highest_price, pos.highest_price)
                 if v is not None and math.isfinite(v) and v > 0),
                default=None,
            )
            if pos.last_buy_date and pos.last_buy_date == other.last_buy_date:
                other.today_buy_qty += pos.today_buy_qty
            elif pos.last_buy_date and (other.last_buy_date or '') < pos.last_buy_date:
                other.last_buy_date = pos.last_buy_date
                other.today_buy_qty = pos.today_buy_qty
            other.update_price(other.current_price or pos.current_price)
        if list(merged) != list(portfolio.positions):
            portfolio.positions = merged
            portfolio.recalculate()

    def _init_account(self) -> Portfolio:
        """初始化新账户"""
        portfolio = Portfolio(
            total_capital=self.initial_capital,
            available_cash=self.initial_capital,
            total_market_value=0.0,
            total_pnl=0.0,
            positions={},
            max_positions=self.max_positions,
            risk_per_trade_pct=self.risk_per_trade_pct,
        )
        self._write_json({
            'portfolio': portfolio.to_dict(),
            'trade_records': [],
            'last_updated': datetime.now().isoformat(),
        })
        logger.info(f"模拟账户初始化完成，初始资金: {self.initial_capital:.2f}")
        return portfolio

    def _save(self, portfolio: Optional[Portfolio] = None) -> None:
        """持久化账户数据到 JSON 文件"""
        if portfolio is None:
            portfolio = self._portfolio
        try:
            # 读取现有交易记录（不在 Portfolio 中存储）
            trade_records = []
            if self.account_path.exists():
                # 读取失败时停止保存，避免把未知的历史记录当成空列表覆盖。
                with open(self.account_path, 'r', encoding='utf-8') as f:
                    existing = json.load(f)
                    trade_records = existing.get('trade_records', [])

            data = {
                'portfolio': portfolio.to_dict(),
                'trade_records': trade_records,
                'last_updated': datetime.now().isoformat(),
            }
            self._write_json(data)
        except Exception as e:
            logger.error(f"保存模拟账户数据失败: {e}")

    def _save_trade_record(self, record: TradeRecord) -> None:
        """追加一条交易记录到 JSON 文件"""
        try:
            data = {}
            if self.account_path.exists():
                with open(self.account_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            records = data.get('trade_records', [])
            records.insert(0, record.to_dict())  # 最新记录排在最前
            data['trade_records'] = records
            data['last_updated'] = datetime.now().isoformat()

            self._write_json(data)
        except Exception as e:
            logger.error(f"保存交易记录失败: {e}")

    def _calculate_buy_commission(self, amount: float) -> float:
        """计算买入手续费（佣金，不含印花税）"""
        commission = amount * COMMISSION_RATE_BUY
        return max(commission, MIN_COMMISSION)

    def _calculate_sell_commission(self, amount: float) -> float:
        """计算卖出手续费（佣金 + 印花税）"""
        commission = amount * COMMISSION_RATE_SELL
        commission = max(commission, MIN_COMMISSION)
        stamp_duty = amount * STAMP_DUTY_RATE
        return commission + stamp_duty

    # ===== BaseBroker 接口实现 =====

    def get_account_info(self) -> dict:
        """
        获取账户基本信息。

        账户总盈亏 = 总资产 - 初始资金，含已实现盈亏和已付手续费。Portfolio.total_pnl
        只汇总当前持仓的浮动盈亏，清仓后已实现的盈亏随持仓删除而丢失、手续费也不计入，
        直接当账户总盈亏会让获利清仓后显示 0、亏损清仓后同样显示 0。浮动盈亏另以
        unrealized_pnl 返回。
        """
        p = self._portfolio
        p.recalculate()
        total_pnl = p.total_assets - p.total_capital
        pnl_pct = total_pnl / p.total_capital * 100 if p.total_capital > 0 else 0.0
        return {
            "total_assets": p.total_assets,
            "available_cash": p.available_cash,
            "market_value": p.total_market_value,
            "total_pnl": total_pnl,
            "pnl_pct": pnl_pct,
            "unrealized_pnl": p.total_pnl,
            "total_capital": p.total_capital,
            "position_count": len(p.positions),
            "max_positions": p.max_positions,
        }

    def place_order(
        self,
        stock_code: str,
        action: str,
        quantity: int,
        price: float,
        order_type: str = "LIMIT",
        stock_name: str = "",
        model: str = "",
    ) -> TradeRecord:
        """
        模拟下单（立即成交）。

        模拟盘实现：限价单按委托价立即成交（不考虑盘口深度）。
        持仓键统一为大写代码，与风控 / 止损按大写查持仓的口径一致。
        """
        stock_code = _normalize_code(stock_code)
        try:
            trade_action = TradeAction(action.upper())
        except (AttributeError, ValueError):
            logger.error(f"无效的交易动作: {action}")
            record = TradeRecord.create(
                stock_code=stock_code,
                action=TradeAction.BUY,
                quantity=quantity,
                price=price,
                commission=0.0,
                reason="无效的交易动作",
                status=TradeStatus.REJECTED,
            )
            self._save_trade_record(record)
            return record

        # 执行层最后一道防线：NaN 价格会让 total_cost > 现金 的比较恒为 False 直接成交，
        # 把 NaN 写进现金并落盘；负数量买入则会凭空增加现金
        invalid_reason = _invalid_order_reason(quantity, price)
        if invalid_reason:
            logger.warning(f"拒绝无效委托: {stock_code} {trade_action.value} {quantity}股 @ {price} - {invalid_reason}")
            record = TradeRecord.create(
                stock_code=stock_code,
                action=trade_action,
                quantity=quantity if isinstance(quantity, (int, float)) else 0,
                price=price if isinstance(price, (int, float)) else 0.0,
                commission=0.0,
                reason=invalid_reason,
                status=TradeStatus.REJECTED,
            )
            self._save_trade_record(record)
            return record

        # 校验接受可转换的数值，成交计算和持久化也必须使用规范化后的类型。
        quantity = int(float(quantity))
        price = float(price)
        amount = price * quantity

        if trade_action == TradeAction.BUY:
            commission = self._calculate_buy_commission(amount)
            total_cost = amount + commission

            # 检查可用现金
            if total_cost > self._portfolio.available_cash:
                logger.warning(
                    f"可用现金不足: 需要 {total_cost:.2f}, "
                    f"可用 {self._portfolio.available_cash:.2f}"
                )
                record = TradeRecord.create(
                    stock_code=stock_code,
                    action=trade_action,
                    quantity=quantity,
                    price=price,
                    commission=commission,
                    reason="可用现金不足",
                    status=TradeStatus.REJECTED,
                )
                self._save_trade_record(record)
                return record

            # 执行买入
            self._portfolio.available_cash -= total_cost

            if stock_code in self._portfolio.positions:
                # 已有持仓：计算新的平均成本
                pos = self._portfolio.positions[stock_code]
                total_qty = pos.quantity + quantity
                avg_cost = (pos.avg_cost * pos.quantity + price * quantity) / total_qty
                pos.quantity = total_qty
                pos.avg_cost = avg_cost
                pos.update_price(price)
                pos.record_buy(quantity)
            else:
                # 新建持仓
                self._portfolio.positions[stock_code] = Position(
                    stock_code=stock_code,
                    stock_name=stock_name or stock_code,
                    quantity=quantity,
                    avg_cost=price,
                    current_price=price,
                    market_value=amount,
                    pnl=0.0,
                    pnl_pct=0.0,
                    open_time=datetime.now().isoformat(),
                    highest_price=price,
                    model=model or None,
                )
                self._portfolio.positions[stock_code].record_buy(quantity)

            self._portfolio.recalculate()
            self._save()

            record = TradeRecord.create(
                stock_code=stock_code,
                action=trade_action,
                quantity=quantity,
                price=price,
                commission=commission,
                reason="模拟买入成功",
                status=TradeStatus.FILLED,
            )
            self._save_trade_record(record)
            logger.info(
                f"买入成交: {stock_code} x{quantity}股 @ {price:.2f}, "
                f"手续费 {commission:.2f}, 总花费 {total_cost:.2f}"
            )
            return record

        else:  # SELL
            commission = self._calculate_sell_commission(amount)

            # 检查持仓
            if stock_code not in self._portfolio.positions:
                logger.warning(f"无法卖出：未持有股票 {stock_code}")
                record = TradeRecord.create(
                    stock_code=stock_code,
                    action=trade_action,
                    quantity=quantity,
                    price=price,
                    commission=0.0,
                    reason="未持有该股票",
                    status=TradeStatus.REJECTED,
                )
                self._save_trade_record(record)
                return record

            pos = self._portfolio.positions[stock_code]
            if pos.quantity < quantity:
                logger.warning(
                    f"持仓不足: {stock_code} 持有 {pos.quantity} 股, "
                    f"尝试卖出 {quantity} 股"
                )
                record = TradeRecord.create(
                    stock_code=stock_code,
                    action=trade_action,
                    quantity=quantity,
                    price=price,
                    commission=0.0,
                    reason="持仓数量不足",
                    status=TradeStatus.REJECTED,
                )
                self._save_trade_record(record)
                return record

            sellable = pos.sellable_quantity() if self.t_plus_one else pos.quantity
            if quantity > sellable:
                logger.warning(
                    f"T+1 限制: {stock_code} 持有 {pos.quantity} 股, "
                    f"今日买入冻结 {pos.quantity - sellable} 股, "
                    f"可卖 {sellable} 股, 尝试卖出 {quantity} 股"
                )
                record = TradeRecord.create(
                    stock_code=stock_code,
                    action=trade_action,
                    quantity=quantity,
                    price=price,
                    commission=0.0,
                    reason=f"T+1 限制：今日买入股份不可卖出（可卖 {sellable} 股）",
                    status=TradeStatus.REJECTED,
                )
                self._save_trade_record(record)
                return record

            # 执行卖出
            proceeds = amount - commission
            self._portfolio.available_cash += proceeds

            if pos.quantity == quantity:
                del self._portfolio.positions[stock_code]
            else:
                pos.quantity -= quantity
                pos.current_price = price
                pos.market_value = pos.quantity * price
                pos.pnl = (price - pos.avg_cost) * pos.quantity
                pos.pnl_pct = (price - pos.avg_cost) / pos.avg_cost * 100 if pos.avg_cost > 0 else 0

            self._portfolio.recalculate()
            self._save()

            record = TradeRecord.create(
                stock_code=stock_code,
                action=trade_action,
                quantity=quantity,
                price=price,
                commission=commission,
                reason="模拟卖出成功",
                status=TradeStatus.FILLED,
            )
            self._save_trade_record(record)
            logger.info(
                f"卖出成交: {stock_code} x{quantity}股 @ {price:.2f}, "
                f"手续费 {commission:.2f}, 到账 {proceeds:.2f}"
            )
            return record

    def cancel_order(self, order_id: str) -> bool:
        """
        模拟撤单。

        模拟盘所有订单立即成交，无法撤单。
        """
        logger.warning(f"模拟盘不支持撤单（订单已立即成交）: {order_id}")
        return False

    def get_positions(self) -> List[Position]:
        """获取当前所有持仓"""
        return list(self._portfolio.positions.values())

    def get_order_status(self, order_id: str) -> str:
        """
        查询订单状态。

        模拟盘以交易记录 ID 查询；不存在的订单抛出 KeyError。
        """
        with open(self.account_path, 'r', encoding='utf-8') as f:
            records = json.load(f).get('trade_records', [])
        for record in records:
            if isinstance(record, dict) and record.get('record_id') == order_id:
                return TradeStatus(record['status']).value
        raise KeyError(f"未找到模拟盘订单: {order_id}")

    def get_trade_records(self, limit: int = 50) -> List[TradeRecord]:
        """获取历史交易记录"""
        try:
            if not self.account_path.exists():
                return []
            with open(self.account_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            records_data = data.get('trade_records', [])[:limit]
            records = []
            for row in records_data:
                try:
                    records.append(TradeRecord.from_dict(row))
                except (TypeError, ValueError, KeyError) as e:
                    logger.warning("跳过无法解析的交易记录: %s", e)
            return records
        except Exception as e:
            logger.error(f"获取交易记录失败: {e}")
            return []

    def get_portfolio(self) -> Portfolio:
        """获取完整投资组合状态"""
        self._portfolio.recalculate()
        return self._portfolio

    def reset(self, initial_capital: float = None) -> None:
        """
        重置模拟账户。

        Args:
            initial_capital: 新的初始资金（None 则使用初始化时的值）
        """
        capital = _normalize_initial_capital(self.initial_capital if initial_capital is None else initial_capital)
        portfolio = Portfolio(
            total_capital=capital,
            available_cash=capital,
            total_market_value=0.0,
            total_pnl=0.0,
            positions={},
            max_positions=self.max_positions,
            risk_per_trade_pct=self.risk_per_trade_pct,
        )
        # 账户与交易历史一次性落盘，成功后再切换内存状态。
        self._write_json({
            'portfolio': portfolio.to_dict(),
            'trade_records': [],
            'last_updated': datetime.now().isoformat(),
        })
        self.initial_capital = capital
        self._portfolio = portfolio
        logger.info(f"模拟账户已重置，初始资金: {self.initial_capital:.2f}")

    def update_position_name(self, stock_code: str, stock_name: str) -> None:
        """更新持仓中的股票名称"""
        stock_code = _normalize_code(stock_code)
        if stock_code in self._portfolio.positions:
            self._portfolio.positions[stock_code].stock_name = stock_name
            self._save()

    def update_position_prices(self, price_map: dict) -> None:
        """
        批量更新持仓价格。

        无效价格（None / 非数字 / <=0 / NaN）直接跳过、保留原价：行情失败或停牌时
        返回 0，写入后会立刻触发止损并按 0 元卖出。

        Args:
            price_map: {stock_code: current_price} 字典
        """
        updated = False
        for code, price in price_map.items():
            try:
                price = float(price)
            except (TypeError, ValueError):
                logger.warning(f"忽略无效行情价格: {code}={price!r}")
                continue
            if not math.isfinite(price) or price <= 0:
                logger.warning(f"忽略无效行情价格: {code}={price!r}")
                continue
            code = _normalize_code(code)
            if code in self._portfolio.positions:
                self._portfolio.positions[code].update_price(price)
                updated = True
        if updated:
            self._portfolio.recalculate()
            self._save()

    def update_stop_loss(self, stock_code: str, stop_loss_price: float) -> None:
        """更新持仓止损价"""
        stock_code = _normalize_code(stock_code)
        if stock_code in self._portfolio.positions:
            self._portfolio.positions[stock_code].stop_loss_price = stop_loss_price
            self._save()

    def update_take_profit(self, stock_code: str, take_profit_price: float) -> None:
        """更新持仓止盈价"""
        stock_code = _normalize_code(stock_code)
        if stock_code in self._portfolio.positions:
            self._portfolio.positions[stock_code].take_profit_price = take_profit_price
            self._save()


def _normalize_initial_capital(value) -> float:
    """Validate capital before creating or replacing account data."""
    if isinstance(value, bool):
        raise ValueError("初始资金必须为有限正数")
    try:
        capital = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("初始资金必须为有限正数") from exc
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("初始资金必须为有限正数")
    return capital


def _invalid_order_reason(quantity, price) -> str:
    """委托数量 / 价格校验，合法返回空串，否则返回拒单原因。"""
    if isinstance(quantity, bool):
        return "无效数量"
    try:
        qty = float(quantity)
    except (TypeError, ValueError):
        return "无效数量"
    if not math.isfinite(qty) or qty <= 0 or qty != int(qty):
        return "无效数量"
    try:
        price = float(price)
    except (TypeError, ValueError):
        return "无效价格"
    if not math.isfinite(price) or price <= 0:
        return "无效价格"
    return ""


def _normalize_code(stock_code) -> str:
    """持仓键统一格式：去空白转大写（'hk00700' -> 'HK00700'）"""
    return str(stock_code or '').strip().upper()
