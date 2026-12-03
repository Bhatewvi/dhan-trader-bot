"""
Order Manager for SENSEX options trading.
Handles order execution, position tracking, and risk management.
"""

import asyncio
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from dhanhq import dhanhq

from config import (
    get_dhan_context,
    INDEX_SYMBOL,
    INDEX_EXCHANGE_SEGMENT,
    INDEX_SECURITY_ID,
    OPTION_EXCHANGE_SEGMENT,
    MAX_DAILY_LOSS,
    MAX_ORDERS_PER_SECOND,
    MAX_POSITIONS,
    LOT_SIZE,
    PAPER_TRADING,
    QUANTITY,
    SL_UPDATE_MIN_INTERVAL,
    SL_UPDATE_MIN_POINTS,
    SLIPPAGE_BUFFER,
    STOP_LOSS_POINTS,
    TARGET_POINTS,
    TRAILING_STOP_ACTIVATION_POINTS,
    TRAILING_STOP_DISTANCE_POINTS,
    NUM_LOTS,
    ORDER_RECONCILE_ATTEMPTS,
    ORDER_RECONCILE_INTERVAL_SECONDS,
    TRADING_END_TIME,
    TRAILING_STOP_ENABLED,
    validate_live_mode,
)
from instruments import load_scrip_master, resolve_index_security_id, resolve_option_metadata
from models import OptionType, OrderResponse, OrderStatus, Position, Signal, TradeStats
from utils import (
    SLUpdateThrottle,
    Throttle,
    get_expiry_string,
    logger,
    select_active_expiry,
    trading_deadline,
)

IST = ZoneInfo("Asia/Kolkata")
PENDING_EXIT = "PENDING_EXIT"

# DhanHQ v2 orderStatus values.
DHAN_ORDER_STATUS = {
    "TRANSIT": OrderStatus.PENDING,
    "PENDING": OrderStatus.OPEN,
    "PART_TRADED": OrderStatus.PARTIALLY_FILLED,
    "TRADED": OrderStatus.FILLED,
    "REJECTED": OrderStatus.REJECTED,
    "CANCELLED": OrderStatus.CANCELLED,
    "EXPIRED": OrderStatus.EXPIRED,
}
TERMINAL_STATUSES = {
    OrderStatus.FILLED,
    OrderStatus.REJECTED,
    OrderStatus.CANCELLED,
    OrderStatus.EXPIRED,
}


def response_rows(response: Any) -> List[Dict[str, Any]]:
    """Rows from a successful dhanhq SDK response ({status, remarks, data})."""
    if not isinstance(response, dict) or response.get("status") != "success":
        return []
    data = response.get("data")
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return []


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def confirmed_fill(
    order_id: str,
    order_row: Optional[Dict[str, Any]],
    trade_rows: List[Dict[str, Any]],
) -> Tuple[int, float]:
    """Broker-confirmed (filled quantity, average fill price) for one order.

    Trades (GET /v2/trades/{orderId}) are preferred; the order book's
    filledQty/averageTradedPrice is the fallback. Requested prices never count.
    """
    quantity = 0
    value = 0.0
    for trade in trade_rows:
        if str(trade.get("orderId", order_id)) != str(order_id):
            continue
        traded_qty = int(_number(trade.get("tradedQuantity")))
        traded_price = _number(trade.get("tradedPrice"))
        if traded_qty > 0 and traded_price > 0:
            quantity += traded_qty
            value += traded_qty * traded_price
    if quantity > 0:
        return quantity, value / quantity
    if order_row:
        filled_qty = int(_number(order_row.get("filledQty")))
        average = _number(order_row.get("averageTradedPrice"))
        if filled_qty > 0 and average > 0:
            return filled_qty, average
    return 0, 0.0


class OrderManager:
    """
    Manages order execution with Dhan API.
    Features:
    - Marketable limit orders to minimize slippage
    - Rate limiting (MAX_ORDERS_PER_SECOND, capped at the DhanHQ v2 limit of 10)
    - Confirmed-fill accounting: positions open/close only on broker fills
    - Position tracking with SL/Target
    - Daily loss limit enforcement
    """

    def __init__(
        self,
        paper_trading: bool = PAPER_TRADING,
        *,
        index_security_id: Optional[str] = None,
        instrument_master=None,
    ):
        """
        Initialize the order manager.

        Args:
            paper_trading: If True, simulate orders without live execution
        """
        self.paper_trading = paper_trading
        self.master = instrument_master
        self.index_security_id = index_security_id or INDEX_SECURITY_ID

        # Initialize Dhan client
        if not paper_trading:
            validate_live_mode("LIVE")
            if self.master is None:
                self.master = load_scrip_master()
            self.index_security_id = resolve_index_security_id(
                self.master, INDEX_SYMBOL
            )
            dhan_context = get_dhan_context()
            self.dhan = dhanhq(dhan_context)
            logger.info("[OK] Connected to Dhan API (LIVE MODE)")
        else:
            self.dhan = None
            logger.info("[PAPER] Paper Trading Mode - Orders will be simulated")

        # Position tracking
        self._positions: Dict[str, Position] = {}  # order_id -> Position
        self._current_position: Optional[Position] = None

        # Rate limiting
        self._order_throttle = Throttle(MAX_ORDERS_PER_SECOND, 1.0)
        self._sl_update_throttle = SLUpdateThrottle(
            SL_UPDATE_MIN_POINTS, SL_UPDATE_MIN_INTERVAL
        )

        # Orders whose final state could not be confirmed; entries stay blocked.
        self._unresolved_orders: set[str] = set()

        # Daily statistics
        self._daily_stats = TradeStats(date=datetime.now().date())

        # Lock for thread safety
        self._lock = asyncio.Lock()

    async def get_option_token(
        self, strike: int, option_type: OptionType, expiry: Optional[str] = None
    ) -> Optional[str]:
        """
        Fetch the security ID for a specific option contract.

        Args:
            strike: Strike price
            option_type: CALL or PUT
            expiry: Expiry date string (default: next weekly expiry)

        Returns:
            Security ID or None if not found
        """
        try:
            if self.paper_trading:
                # Return mock token for paper trading
                expiry = expiry or get_expiry_string()
                mock_token = f"MOCK_{strike}_{option_type.value}_{expiry}"
                logger.debug(f"Mock token: {mock_token}")
                return mock_token

            if expiry is None:
                expiry_response = self.dhan.expiry_list(
                    int(self.index_security_id), INDEX_EXCHANGE_SEGMENT
                )
                expiry_data = (
                    expiry_response.get("data")
                    if isinstance(expiry_response, dict)
                    else None
                )
                expiries = (
                    expiry_data.get("data")
                    if isinstance(expiry_data, dict)
                    else None
                )
                expiry = select_active_expiry(expiries)

            # Fetch option chain from Dhan
            chain = self.dhan.option_chain(
                under_security_id=self.index_security_id,
                under_exchange_segment=INDEX_EXCHANGE_SEGMENT,
                expiry=expiry,
            )

            chain_data = chain.get("data") if isinstance(chain, dict) else None
            option_chain = (
                chain_data.get("oc") if isinstance(chain_data, dict) else None
            )
            if not isinstance(option_chain, dict):
                logger.error(f"Invalid option chain response: {chain}")
                return None

            chain_option_type = "ce" if option_type == OptionType.CALL else "pe"
            for contract_strike, options in option_chain.items():
                if (
                    float(contract_strike) != float(strike)
                    or not isinstance(options, dict)
                ):
                    continue
                contract = options.get(chain_option_type)
                if (
                    isinstance(contract, dict)
                    and contract.get("security_id") is not None
                ):
                    return str(contract["security_id"])

            logger.warning(f"Contract not found: {strike} {option_type.value}")
            return None

        except Exception as e:
            logger.error(f"Error fetching option token: {e}")
            return None

    async def get_option_ltp(self, security_id: str) -> Optional[float]:
        """
        Get the last traded price of an option.

        Args:
            security_id: Option security ID

        Returns:
            LTP or None
        """
        if self.paper_trading:
            # Return mock LTP for paper trading
            return 150.0  # Placeholder

        try:
            quote = self.dhan.ohlc_data(
                securities={OPTION_EXCHANGE_SEGMENT: [security_id]}
            )

            if quote and "data" in quote:
                # Parse LTP from response
                for item in quote["data"]:
                    if str(item.get("security_id")) == security_id:
                        return float(item.get("ltp", 0))

            return None

        except Exception as e:
            logger.error(f"Error fetching LTP: {e}")
            return None

    async def place_order(
        self,
        security_id: str,
        transaction_type: str,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        is_sl_order: bool = False,
    ) -> Optional[OrderResponse]:
        """
        Place a marketable limit order.

        Args:
            security_id: Option security ID
            transaction_type: 'BUY' or 'SELL'
            quantity: Order quantity
            price: Limit price (if None, fetches LTP + buffer)
            is_sl_order: If True, this is a stop loss order

        Returns:
            OrderResponse or None if failed
        """
        if quantity is None:
            if self.master is not None:
                metadata = resolve_option_metadata(
                    self.master, security_id, INDEX_SYMBOL
                )
                quantity = metadata["lot_size"] * NUM_LOTS
            elif self.paper_trading:
                quantity = QUANTITY or NUM_LOTS
            else:
                raise RuntimeError("Live option quantity requires instrument metadata")
        if quantity <= 0:
            raise ValueError("Order quantity must be positive")

        now = datetime.now(IST)
        if transaction_type == "BUY" and now >= trading_deadline(now, TRADING_END_TIME):
            logger.warning("Entry blocked: session cutoff reached")
            return None

        # Enforce rate limiting
        await self._order_throttle.acquire()

        async with self._lock:
            # Check daily loss limit
            if transaction_type == "BUY" and self._daily_stats.total_pnl <= -MAX_DAILY_LOSS:
                logger.error("❌ Daily loss limit reached. New entries are blocked.")
                return None

            # Check position limit
            if len(self._positions) >= MAX_POSITIONS and transaction_type == "BUY":
                logger.warning("Max positions reached. Skipping order.")
                return None

            if transaction_type == "BUY" and self._unresolved_orders:
                logger.error(
                    "Entry blocked: unresolved broker orders "
                    f"{sorted(self._unresolved_orders)} need manual review"
                )
                return None

            # Get LTP for marketable limit price
            if price is None:
                ltp = await self.get_option_ltp(security_id)
                if ltp is None:
                    logger.error("Could not fetch LTP for order")
                    return None

                # Marketable limit: LTP + buffer for BUY, LTP - buffer for SELL
                if transaction_type == "BUY":
                    price = ltp + SLIPPAGE_BUFFER
                else:
                    price = max(0.05, ltp - SLIPPAGE_BUFFER)  # Min tick size

            now = datetime.now(IST)
            if transaction_type == "BUY" and now >= trading_deadline(now, TRADING_END_TIME):
                logger.warning("Entry blocked: session cutoff reached while preparing order")
                return None

            logger.info(
                f"📝 Placing order: {transaction_type} {quantity} @ {price:.2f} "
                f"(Security: {security_id})"
            )

            if self.paper_trading:
                # Simulate order execution
                return await self._simulate_order(
                    security_id, transaction_type, quantity, price
                )

            correlation_id = f"SX{transaction_type[0]}{uuid.uuid4().hex[:16]}"
            order_id: Optional[str] = None
            try:
                response = await asyncio.to_thread(
                    self.dhan.place_order,
                    security_id=security_id,
                    exchange_segment=OPTION_EXCHANGE_SEGMENT,
                    transaction_type=(
                        self.dhan.BUY if transaction_type == "BUY" else self.dhan.SELL
                    ),
                    quantity=quantity,
                    order_type=self.dhan.LIMIT,
                    price=price,
                    product_type=self.dhan.INTRA,
                    validity=self.dhan.DAY,
                    tag=correlation_id,
                )
                self._daily_stats.orders_placed += 1
                rows = response_rows(response)
                if rows and rows[0].get("orderId"):
                    order_id = str(rows[0]["orderId"])
                else:
                    remarks = (
                        response.get("remarks") if isinstance(response, dict) else None
                    )
                    logger.error(f"Order not acknowledged: {remarks}")
            except Exception as e:
                logger.error(f"Order request failed: {type(e).__name__}: {e}")

            if order_id is None:
                # The request may still have reached the exchange; look it up.
                order_id = await self._order_id_by_correlation(correlation_id)
                if order_id is None:
                    return None

            logger.info(f"✅ Order acknowledged: {order_id} ({correlation_id})")
            return await self.reconcile_order(
                order_id, security_id, quantity, price, correlation_id
            )

    async def _order_id_by_correlation(self, correlation_id: str) -> Optional[str]:
        """GET /v2/orders/external/{correlationId}; None if no order exists."""
        try:
            response = await asyncio.to_thread(
                self.dhan.get_order_by_correlationID, correlation_id
            )
        except Exception as e:
            logger.error(f"Correlation lookup failed: {type(e).__name__}")
            return None
        rows = response_rows(response)
        if rows and rows[0].get("orderId"):
            order_id = str(rows[0]["orderId"])
            logger.warning(f"Found order {order_id} via correlationId {correlation_id}")
            return order_id
        return None

    async def reconcile_order(
        self,
        order_id: str,
        security_id: str,
        quantity: int,
        price: float,
        correlation_id: Optional[str] = None,
    ) -> OrderResponse:
        """Poll GET /v2/orders/{id} until terminal, then read confirmed fills."""
        status = OrderStatus.PENDING
        order_row: Optional[Dict[str, Any]] = None
        remaining: Optional[int] = None
        message: Optional[str] = None
        for attempt in range(ORDER_RECONCILE_ATTEMPTS):
            try:
                rows = response_rows(
                    await asyncio.to_thread(self.dhan.get_order_by_id, order_id)
                )
            except Exception as e:
                logger.warning(f"Order status read failed: {type(e).__name__}")
                rows = []
            if rows:
                order_row = rows[0]
                raw_status = str(order_row.get("orderStatus", "")).upper()
                status = DHAN_ORDER_STATUS.get(raw_status, OrderStatus.PENDING)
                if order_row.get("remainingQuantity") is not None:
                    remaining = int(_number(order_row.get("remainingQuantity")))
                message = order_row.get("omsErrorDescription") or message
            if status in TERMINAL_STATUSES:
                break
            if attempt + 1 < ORDER_RECONCILE_ATTEMPTS:
                await asyncio.sleep(ORDER_RECONCILE_INTERVAL_SECONDS)

        trade_rows: List[Dict[str, Any]] = []
        if status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED) or (
            order_row and _number(order_row.get("filledQty")) > 0
        ):
            try:
                trade_rows = response_rows(
                    await asyncio.to_thread(self.dhan.get_trade_book, order_id)
                )
            except Exception as e:
                logger.warning(f"Trade book read failed: {type(e).__name__}")
        filled_qty, average = confirmed_fill(order_id, order_row, trade_rows)

        if status in TERMINAL_STATUSES:
            self._unresolved_orders.discard(order_id)
        else:
            self._unresolved_orders.add(order_id)
        logger.info(
            f"Order {order_id}: {status.name} filled={filled_qty} "
            f"avg={average:.2f} remaining={remaining}"
        )
        return OrderResponse(
            order_id=order_id,
            status=status,
            security_id=security_id,
            quantity=quantity,
            price=price,
            filled_quantity=filled_qty,
            average_price=average,
            message=message,
            correlation_id=correlation_id,
            remaining_quantity=remaining,
        )

    async def cancel_order(self, order: OrderResponse) -> OrderResponse:
        """DELETE /v2/orders/{id}, then reconcile the final state and fills."""
        if self.paper_trading:
            order.status = OrderStatus.CANCELLED
            return order
        await self._order_throttle.acquire()
        try:
            response = await asyncio.to_thread(self.dhan.cancel_order, order.order_id)
            if not (isinstance(response, dict) and response.get("status") == "success"):
                remarks = response.get("remarks") if isinstance(response, dict) else None
                logger.error(f"Cancel not acknowledged for {order.order_id}: {remarks}")
        except Exception as e:
            logger.error(f"Cancel request failed: {type(e).__name__}")
        return await self.reconcile_order(
            order.order_id, order.security_id, order.quantity, order.price,
            order.correlation_id,
        )

    async def _simulate_order(
        self, security_id: str, transaction_type: str, quantity: int, price: float
    ) -> OrderResponse:
        """Simulate order for paper trading."""
        import uuid

        order_id = f"PAPER_{uuid.uuid4().hex[:8]}"

        logger.info(f"📋 [PAPER] Order executed: {order_id}")

        self._daily_stats.orders_placed += 1

        return OrderResponse(
            order_id=order_id,
            status=OrderStatus.FILLED,
            security_id=security_id,
            quantity=quantity,
            price=price,
            filled_quantity=quantity,
            average_price=price,
        )

    async def execute_signal(
        self, signal: Signal, spot_price: float, atm_strike: int
    ) -> Optional[Position]:
        """
        Execute a trading signal.

        Args:
            signal: BUY_CE or BUY_PE signal
            spot_price: Current spot price
            atm_strike: ATM strike price

        Returns:
            Position if order filled, None otherwise
        """
        if self._current_position is not None:
            logger.warning("Position already open. Ignoring signal.")
            return None

        # Determine option type
        option_type = OptionType.CALL if signal == Signal.BUY_CE else OptionType.PUT

        # Get option token
        token = await self.get_option_token(atm_strike, option_type)

        if not token:
            logger.error(f"Could not get token for {atm_strike} {option_type.value}")
            return None

        contract = resolve_option_metadata(
            self.master if self.master is not None else {},
            token,
            INDEX_SYMBOL,
            expected_strike=atm_strike,
            expected_option_type=("CE" if option_type == OptionType.CALL else "PE"),
        ) if self.master is not None else {
            "lot_size": LOT_SIZE or 1,
            "tick_size": 0.05,
            "expiry": None,
        }
        quantity = contract["lot_size"] * (NUM_LOTS if self.master is not None else 1)

        # Place entry order
        order = await self.place_order(
            security_id=token, transaction_type="BUY", quantity=quantity
        )

        if order is None:
            logger.error("Entry order failed")
            return None
        if order.status not in TERMINAL_STATUSES:
            # Never leave a resting entry behind; keep only confirmed fills.
            order = await self.cancel_order(order)
        if order.filled_quantity <= 0 or order.average_price <= 0:
            logger.error(f"Entry not filled ({order.status.name}); no position opened")
            return None

        # Confirmed broker fill only; never the requested limit price.
        entry_price = order.average_price

        # For options, SL/Target are based on option premium
        stop_loss = max(contract["tick_size"], entry_price - STOP_LOSS_POINTS)
        target = entry_price + TARGET_POINTS

        # Create position
        position = Position(
            security_id=token,
            symbol=f"{INDEX_SYMBOL} {atm_strike} {option_type.value}",
            option_type=option_type,
            strike=atm_strike,
            quantity=order.filled_quantity,
            entry_price=entry_price,
            entry_time=datetime.now(),
            order_id=order.order_id,
            stop_loss=stop_loss,
            target=target,
            lot_size=contract["lot_size"],
            tick_size=contract["tick_size"],
            expiry=contract["expiry"],
        )

        self._current_position = position
        self._positions[order.order_id] = position

        logger.info(
            f"🎯 Position opened: {position.symbol} @ {entry_price:.2f} | "
            f"SL: {stop_loss:.2f} | Target: {target:.2f}"
        )

        return position

    async def check_exit_conditions(self, current_ltp: float) -> bool:
        """
        Check if current position should be exited.

        Args:
            current_ltp: Current option LTP

        Returns:
            True if position was exited
        """
        if self._current_position is None:
            return False

        position = self._current_position
        if getattr(position, "exit_state", None) == PENDING_EXIT:
            # Reconcile the outstanding exit order; never send a duplicate.
            await self._exit_position(current_ltp, position.exit_reason or "PENDING_EXIT")
            return not self.has_open_position

        await self.update_trailing_sl(current_ltp)

        # Check stop loss
        if position.should_exit_sl(current_ltp):
            logger.warning(f"🛑 Stop Loss Hit! LTP: {current_ltp:.2f}")
            await self._exit_position(current_ltp, "STOP_LOSS")
            return not self.has_open_position

        # Check target
        if position.should_exit_target(current_ltp):
            logger.info(f"🎉 Target Hit! LTP: {current_ltp:.2f}")
            await self._exit_position(current_ltp, "TARGET")
            return not self.has_open_position

        return False

    async def _exit_position(self, exit_price: float, reason: str) -> None:
        """Exit the current position using broker-confirmed fills only.

        The position stays open (state PENDING_EXIT) until the exit order's
        fills are confirmed. Empty, rejected, or unconfirmed responses never
        clear it, and P&L uses confirmed fill prices, not ``exit_price``.
        """
        if self._current_position is None:
            return

        position = self._current_position
        if getattr(position, "exit_state", None) == PENDING_EXIT and position.exit_order_id:
            if self.paper_trading:
                return
            order = await self.reconcile_order(
                position.exit_order_id, position.security_id,
                position.quantity, exit_price,
            )
        else:
            position.exit_state = PENDING_EXIT
            position.exit_reason = reason
            position.exit_applied_qty = 0
            position.exit_applied_value = 0.0
            order = await self.place_order(
                security_id=position.security_id,
                transaction_type="SELL",
                quantity=position.quantity,
                price=exit_price - SLIPPAGE_BUFFER,  # Marketable limit for exit
            )
            if order is None:
                position.exit_state = None
                logger.error("Exit order not placed; retaining the open position")
                return
            position.exit_order_id = order.order_id

        # Apply only fills not yet counted for this exit order.
        filled_qty = min(order.filled_quantity, position.quantity + position.exit_applied_qty)
        new_qty = filled_qty - position.exit_applied_qty
        if new_qty > 0 and order.average_price > 0:
            total_value = order.average_price * filled_qty
            new_value = total_value - position.exit_applied_value
            position.realized_pnl += new_value - position.entry_price * new_qty
            position.quantity -= new_qty
            position.exit_applied_qty = filled_qty
            position.exit_applied_value = total_value

        if position.quantity > 0:
            if order.status in TERMINAL_STATUSES:
                # Rejected/cancelled/expired (or partial then closed): retry later.
                position.exit_state = None
                position.exit_order_id = None
                logger.error(
                    f"Exit {order.status.name}; retaining {position.quantity} open qty"
                )
            else:
                logger.error(
                    f"Exit fill not confirmed ({order.status.name}); "
                    f"{position.quantity} qty remains PENDING_EXIT"
                )
            return

        pnl = position.realized_pnl
        self._daily_stats.total_trades += 1
        self._daily_stats.total_pnl += pnl
        if pnl > 0:
            self._daily_stats.winning_trades += 1
        else:
            self._daily_stats.losing_trades += 1
        logger.info(
            f"📊 Position closed ({position.exit_reason or reason}): "
            f"Entry: {position.entry_price:.2f} | "
            f"Exit fill: {order.average_price:.2f} | P&L: {pnl:+.2f}"
        )

        if position.order_id in self._positions:
            del self._positions[position.order_id]
        self._current_position = None

    async def update_trailing_sl(self, current_ltp: float) -> None:
        """
        Update trailing stop loss if price moved favorably.

        Args:
            current_ltp: Current option LTP
        """
        if self._current_position is None:
            return

        position = self._current_position
        if not TRAILING_STOP_ENABLED:
            return

        peak = max(position.trailing_peak or position.entry_price, current_ltp)
        position.trailing_peak = peak
        if peak - position.entry_price < TRAILING_STOP_ACTIVATION_POINTS:
            return
        new_sl = peak - TRAILING_STOP_DISTANCE_POINTS
        if new_sl <= position.stop_loss:
            return

        old_sl = position.stop_loss
        position.stop_loss = new_sl

        logger.debug(f"📈 SL Updated: {old_sl:.2f} → {new_sl:.2f}")

    @property
    def has_open_position(self) -> bool:
        """Check if there's an open position."""
        return self._current_position is not None

    @property
    def current_position(self) -> Optional[Position]:
        """Get current open position."""
        return self._current_position

    @property
    def daily_stats(self) -> TradeStats:
        """Get daily trading statistics."""
        return self._daily_stats

    def reset_daily_stats(self) -> None:
        """Reset daily statistics (call at start of new trading day)."""
        self._daily_stats = TradeStats(date=datetime.now().date())
        logger.info("Daily statistics reset")

    async def close_all_positions(self, reason: str = "MANUAL") -> None:
        """Emergency close all positions."""
        if self._current_position:
            # Get current LTP
            ltp = await self.get_option_ltp(self._current_position.security_id)
            if ltp:
                await self._exit_position(ltp, reason)
            else:
                logger.error("Could not get LTP for emergency exit")
