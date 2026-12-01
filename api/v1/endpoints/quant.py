# -*- coding: utf-8 -*-
"""
模拟盘接口
GET  /api/v1/quant/portfolio  - 持仓 + 账户 + 最近交易
POST /api/v1/quant/order      - 手动下单（买入/卖出）
"""

import logging
import time
import threading
from math import isfinite
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from quant.models import TradeStatus

logger = logging.getLogger(__name__)
router = APIRouter()

# ─── 价格缓存（非阻塞后台刷新，避免每次 API 请求都等外部数据源超时）─────
_price_cache: dict = {}        # {code: price}
_price_cache_ts: float = 0.0   # 上次成功更新时间戳
_PRICE_CACHE_TTL = 60          # 缓存有效期（秒），超过后触发后台刷新
_price_fetch_lock = threading.Lock()
_price_fetch_running = False    # 防止并发重复刷新


def _get_broker():
    """每次请求加载最新的模拟盘数据（从 JSON 文件读取）"""
    from quant.broker.paper_broker import PaperBroker
    return PaperBroker()


def _code_to_market(code: str) -> str:
    """使用行情数据层的沪深北交易所映射。"""
    from data_provider.akshare_fetcher import _to_sina_tx_symbol
    return _to_sina_tx_symbol(code)


def _do_fetch_prices(codes: list) -> dict:
    """
    优先取腾讯实时行情，缺失的股票使用日线收盘价。
    腾讯接口格式：qt.gtimg.cn/q=sz300422,sh600519
    返回字段第3位（index 3）为最新价。
    """
    import requests

    result = {}
    requested_codes = set(codes)
    # ── 优先：腾讯实时行情（盘中/盘后均有效）──────────────────
    try:
        symbols = ",".join(_code_to_market(c) for c in codes)
        r = requests.get(
            f"https://qt.gtimg.cn/q={symbols}",
            timeout=5,
            headers={"Referer": "https://finance.qq.com"},
        )
        r.raise_for_status()
        for line in r.text.strip().split("\n"):
            if "=" not in line:
                continue
            raw = line.split("=", 1)[1].strip().strip('"').strip(";")
            parts = raw.split("~")
            if len(parts) > 4 and parts[2] in requested_codes:
                code = parts[2]
                try:
                    price = float(parts[3])
                except ValueError:
                    continue
                if isfinite(price) and price > 0:
                    result[code] = price
    except Exception as e:
        logger.debug(f"[portfolio] 腾讯行情失败，fallback 到日线数据: {e}")

    # ── fallback：日线收盘价（无内部缓存问题）─────────────────
    missing_codes = [code for code in codes if code not in result]
    if not missing_codes:
        return result
    try:
        import akshare as ak
        for code in missing_codes:
            try:
                df = ak.stock_zh_a_hist(
                    symbol=code, period="daily",
                    adjust="qfq", timeout=5,
                )
                if df is not None and not df.empty:
                    price = float(df.iloc[-1]["收盘"])
                    if isfinite(price) and price > 0:
                        result[code] = price
            except Exception:
                pass
    except Exception:
        logger.debug("[portfolio] 日线行情不可用", exc_info=True)
    return result


def _bg_refresh(codes: list) -> None:
    """后台线程：拉价格并更新缓存，完成后清除刷新标记。"""
    global _price_cache_ts, _price_fetch_running
    try:
        prices = _do_fetch_prices(codes)
        if prices:
            with _price_fetch_lock:
                _price_cache.update(prices)
                _price_cache_ts = time.time()
            logger.info(f"[portfolio] 价格缓存刷新: {prices}")
    except Exception as e:
        logger.debug(f"[portfolio] 后台价格刷新失败: {e}")
    finally:
        with _price_fetch_lock:
            _price_fetch_running = False


def _get_prices_nonblocking(codes: list) -> dict:
    """
    立即返回缓存价格；若缓存已过期或缺少请求的股票，触发后台线程更新。
    调用方永远不会阻塞等待外部数据源。
    """
    global _price_fetch_running
    now = time.time()

    with _price_fetch_lock:
        cached = {c: _price_cache[c] for c in codes if c in _price_cache}
        cache_age = now - _price_cache_ts
        missing_prices = any(c not in cached for c in codes)
        should_refresh = bool(codes) and not _price_fetch_running and (
            cache_age > _PRICE_CACHE_TTL or missing_prices
        )
        if should_refresh:
            _price_fetch_running = True

    if should_refresh:
        try:
            t = threading.Thread(target=_bg_refresh, args=(codes,), daemon=True)
            t.start()
        except RuntimeError:
            with _price_fetch_lock:
                _price_fetch_running = False
            logger.exception("[portfolio] 无法启动行情刷新线程")

    return cached


# ─────────────────────────────────────────────
# GET /portfolio
# ─────────────────────────────────────────────

@router.get("/portfolio")
def get_portfolio():
    """返回账户概况、持仓列表、最近 30 笔交易"""
    try:
        broker = _get_broker()

        # 非阻塞价格更新：立即用缓存，后台刷新不影响响应时间
        positions_raw = broker.get_positions()
        if positions_raw:
            codes = [p.stock_code for p in positions_raw]
            price_map = _get_prices_nonblocking(codes)
            if price_map:
                broker.update_position_prices(price_map)

        account = broker.get_account_info()
        positions = broker.get_positions()
        trades = broker.get_trade_records(limit=30)

        return {
            "account": account,
            "positions": [
                {
                    "stock_code": p.stock_code,
                    "stock_name": p.stock_name or p.stock_code,
                    "quantity": p.quantity,
                    "avg_cost": round(p.avg_cost, 3),
                    "current_price": round(p.current_price, 3),
                    "market_value": round(p.market_value, 2),
                    "pnl": round(p.pnl, 2),
                    "pnl_pct": round(p.pnl_pct, 2),
                    "stop_loss_price": p.stop_loss_price,
                    "open_time": p.open_time,
                }
                for p in positions
            ],
            "trades": [t.to_dict() for t in trades],
        }
    except Exception as e:
        logger.error(f"获取持仓失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ─────────────────────────────────────────────
# GET /quote
# ─────────────────────────────────────────────

@router.get("/quote")
def get_quote(code: str):
    """获取单只股票的实时价格和名称（供下单表单自动填价用）"""
    try:
        import requests as _req
        from data_provider.base import normalize_stock_code

        code = normalize_stock_code(code)
        r = _req.get(
            f"https://qt.gtimg.cn/q={_code_to_market(code)}",
            timeout=5,
            headers={"Referer": "https://finance.qq.com"},
        )
        r.raise_for_status()
        for line in r.text.strip().split("\n"):
            if "=" not in line:
                continue
            raw = line.split("=", 1)[1].strip().strip('"').strip(";")
            parts = raw.split("~")
            if len(parts) > 4 and parts[2] == code:
                name = parts[1] if parts[1] else code
                try:
                    price = float(parts[3])
                except ValueError:
                    continue
                if isfinite(price) and price > 0:
                    return {"code": code, "name": name, "price": price}
        raise HTTPException(status_code=404, detail="无法获取该股票行情")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─────────────────────────────────────────────
# POST /order
# ─────────────────────────────────────────────

class OrderRequest(BaseModel):
    stock_code: str = Field(..., description="股票代码，如 600519")
    action: Literal["BUY", "SELL"] = Field(..., description="买入或卖出")
    quantity: int = Field(..., gt=0, description="交易股数（须为 100 的整数倍）")
    price: float = Field(..., gt=0, allow_inf_nan=False, description="委托价格")
    stop_loss_price: float = Field(0.0, ge=0, allow_inf_nan=False, description="止损价（仅买入时有效）")


@router.post("/order")
def place_order(req: OrderRequest):
    """手动下单"""
    if req.quantity % 100 != 0:
        raise HTTPException(status_code=400, detail="股数须为 100 的整数倍")
    if req.action == "BUY" and req.stop_loss_price >= req.price:
        raise HTTPException(status_code=400, detail="买入止损价须低于委托价格")

    try:
        broker = _get_broker()
        existing_stop = 0.0
        if req.action == "BUY":
            for pos in broker.get_positions():
                if pos.stock_code.upper() == req.stock_code.strip().upper():
                    if pos.stop_loss_price is not None and isfinite(pos.stop_loss_price):
                        existing_stop = max(0.0, pos.stop_loss_price)
                    break
            if existing_stop >= req.price:
                raise HTTPException(status_code=400, detail="已有持仓止损价不低于委托价格，拒绝加仓")
        record = broker.place_order(
            stock_code=req.stock_code,
            action=req.action,
            quantity=req.quantity,
            price=req.price,
        )

        # 成交后仅上调止损，防止加仓信号扩大原持仓风险。
        if (
            req.action == "BUY"
            and record.status == TradeStatus.FILLED
            and req.stop_loss_price > existing_stop
        ):
            try:
                broker.update_stop_loss(req.stock_code, req.stop_loss_price)
            except Exception:
                pass

        return {"status": record.status.value, "trade": record.to_dict()}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"下单失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))
