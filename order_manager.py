"""
Order Manager for BANKNIFTY options trading.
Handles order execution, position tracking, and risk management.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional
from zoneinfo import ZoneInfo

from dhanhq import dhanhq

from config import (
    get_dhan_context,
    INDEX_SYMBOL,
    INDEX_EXCHANGE_SEGMENT,
    INDEX_SECURITY_ID,
    MAX_DAILY_LOSS,
    MAX_ORDERS_PER_SECOND,
    MAX_POSITIONS,
    NUM_LOTS,
    PAPER_TRADING,
    QUANTITY,
    SLIPPAGE_BUFFER,
    STOP_LOSS_POINTS,
    TARGET_POINTS,
    TRAILING_ACTIVATION_POINTS,
    TRAILING_STEP_POINTS,
    TRAILING_STOP_ENABLED,
    TRADING_END_TIME,
    validate_live_mode,
)
from models import (
    OptionType,
    OrderResponse,
    OrderStatus,
    Position,
    PositionExitState,
    Signal,
    TradeStats,
)
from instrument_master import option_contract_metadata
from utils import (
    Throttle,
    async_retry,
    get_expiry_string,
    logger,
    select_active_expiry,
    select_banknifty_monthly_expiry,
    trading_deadline,
)

IST = ZoneInfo("Asia/Kolkata")


@dataclass
class _PendingEntry:
    security_id: str
    option_type: OptionType
    strike: int
    expiry: str
    quantity: int
    order_id: str
    tick_size: float
    correlation_id: Optional[str] = None
    reconciled_quantity: int = 0
    reconciled_notional: float = 0.0
    cancel_requested: bool = False


@dataclass
class _PendingExit:
    position: Position
    order_id: str
    quantity: int
    reason: str
    correlation_id: Optional[str] = None
    reconciled_quantity: int = 0
    reconciled_notional: float = 0.0


def _is_rate_limited(value) -> bool:
    if isinstance(value, dict):
        if value.get("http_status") == 429 or value.get("status_code") == 429:
            return True
        if str(value.get("error_code", value.get("errorCode", ""))).upper() == "RL001":
            return True
        return any(_is_rate_limited(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_is_rate_limited(item) for item in value)
    if isinstance(value, BaseException):
        response = getattr(value, "response", None)
        if getattr(response, "status_code", None) == 429:
            return True
        message = str(value).upper()
        return "RL001" in message or (
            "429" in message
            and any(marker in message for marker in ("HTTP", "RATE", "TOO MANY"))
        )
    return False


class OrderManager:
    """
    Manages order execution with Dhan API.
    Features:
    - Marketable limit orders to minimize slippage
    - Rate limiting (10 orders/sec max)
    - Position tracking with SL/Target
    - Daily loss limit enforcement
    """

    def __init__(self, paper_trading: bool = PAPER_TRADING):
        """
        Initialize the order manager.

        Args:
            paper_trading: If True, simulate orders without live execution
        """
        self.paper_trading = paper_trading
        self.index_security_id = INDEX_SECURITY_ID
        self.instrument_master = None

        # Initialize Dhan client
        if not paper_trading:
            validate_live_mode("LIVE")
            dhan_context = get_dhan_context()
            self.dhan = dhanhq(dhan_context)
            logger.info("[OK] Connected to Dhan API (LIVE MODE)")
        else:
            self.dhan = None
            logger.info("[PAPER] Paper Trading Mode - Orders will be simulated")

        # Position tracking
        self._positions: Dict[str, Position] = {}  # order_id -> Position
        self._current_position: Optional[Position] = None
        self._pending_entry: Optional[_PendingEntry] = None
        self._pending_exit: Optional[_PendingExit] = None
        self._last_reconcile_at = 0.0

        # Rate limiting
        self._order_throttle = Throttle(MAX_ORDERS_PER_SECOND, 1.0)
        self._data_throttle = Throttle(5, 1.0)
        self._option_chain_throttle = Throttle(1, 3.1)
        # Daily statistics
        self._daily_stats = TradeStats(date=datetime.now().date())

        # Lock for thread safety
        self._lock = asyncio.Lock()

    async def get_option_token(
        self, strike: int, option_type: OptionType, expiry: Optional[str] = None
    ) -> Optional[str]:
        contract = await self._get_option_contract(strike, option_type, expiry)
        return contract[0] if contract else None

    async def _request_with_backoff(self, method, throttle, *args, **kwargs):
        last_error = None
        for attempt in range(3):
            await throttle.acquire()
            try:
                response = method(*args, **kwargs)
            except Exception as error:
                if not _is_rate_limited(error):
                    raise
                last_error = error
            else:
                if not _is_rate_limited(response):
                    return response
                last_error = RuntimeError("Dhan API returned RL001 or HTTP 429")

            if attempt == 2:
                raise RuntimeError(
                    "Dhan API rate limit persisted after retries"
                ) from last_error
            delay = 2 ** (attempt + 1)
            logger.warning(f"Dhan API rate limited; retrying in {delay} seconds")
            await asyncio.sleep(delay)

    async def _get_option_contract(
        self, strike: int, option_type: OptionType, expiry: Optional[str] = None
    ) -> Optional[tuple[str, str]]:
        """
        Resolve the option security ID and its broker-provided expiry.

        Args:
            strike: Strike price
            option_type: CALL or PUT
            expiry: Expiry date string (default: current BANKNIFTY monthly expiry)

        Returns:
            Security ID and expiry, or None if not found
        """
        try:
            if self.paper_trading:
                # Return mock token for paper trading
                expiry = expiry or get_expiry_string()
                mock_token = f"MOCK_{strike}_{option_type.value}_{expiry}"
                logger.debug(f"Mock token: {mock_token}")
                return mock_token, expiry

            if not self.index_security_id:
                raise RuntimeError("Index security ID was not resolved from instrument master")

            if expiry is None:
                expiry_response = await self._request_with_backoff(
                    self.dhan.expiry_list,
                    self._data_throttle,
                    int(self.index_security_id),
                    INDEX_EXCHANGE_SEGMENT,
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
                normalized_symbol = "".join(
                    character for character in INDEX_SYMBOL.upper()
                    if character.isalnum()
                )
                expiry = (
                    select_banknifty_monthly_expiry(
                        expiries, datetime.now(IST).date()
                    )
                    if normalized_symbol in {"BANKNIFTY", "NIFTYBANK"}
                    else select_active_expiry(expiries)
                )

            # Fetch option chain from Dhan
            chain = await self._request_with_backoff(
                self.dhan.option_chain,
                self._option_chain_throttle,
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
                    return str(contract["security_id"]), expiry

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
            quote = await self._request_with_backoff(
                self.dhan.ohlc_data,
                self._data_throttle,
                securities={"NSE_FNO": [security_id]},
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

    @async_retry(max_retries=2, delay=0.5)
    async def place_order(
        self,
        security_id: str,
        transaction_type: str,
        quantity: int = QUANTITY,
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
        now = datetime.now(IST)
        if transaction_type == "BUY" and now >= trading_deadline(now, TRADING_END_TIME):
            logger.warning("Entry blocked: session cutoff reached")
            return None

        async with self._lock:
            # Check daily loss limit
            if transaction_type == "BUY" and self._daily_stats.total_pnl <= -MAX_DAILY_LOSS:
                logger.error("❌ Daily loss limit reached. New entries are blocked.")
                return None

            # Check position limit
            if len(self._positions) >= MAX_POSITIONS and transaction_type == "BUY":
                logger.warning("Max positions reached. Skipping order.")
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

            correlation_id = uuid.uuid4().hex
            for attempt in range(3):
                await self._order_throttle.acquire()
                try:
                    order = await asyncio.to_thread(
                        self.dhan.place_order,
                        security_id=security_id,
                        exchange_segment=self.dhan.NSE_FNO,
                        transaction_type=(
                            self.dhan.BUY
                            if transaction_type == "BUY"
                            else self.dhan.SELL
                        ),
                        quantity=quantity,
                        order_type=self.dhan.LIMIT,
                        price=price,
                        product_type=self.dhan.INTRA,
                        validity=self.dhan.DAY,
                        tag=correlation_id,
                    )
                except Exception as error:
                    if not _is_rate_limited(error):
                        logger.error(
                            "Order submission outcome is uncertain "
                            f"({type(error).__name__}); reconciling by correlation ID"
                        )
                        return OrderResponse(
                            order_id="",
                            status=OrderStatus.PENDING,
                            security_id=security_id,
                            quantity=quantity,
                            price=price,
                            correlation_id=correlation_id,
                        )
                    if attempt == 2:
                        logger.error("Order rate limit persisted after retries")
                        return None
                else:
                    if not _is_rate_limited(order):
                        order_id = (
                            str(order.get("orderId", "")).strip()
                            if isinstance(order, dict)
                            else ""
                        )
                        if order_id:
                            self._daily_stats.orders_placed += 1
                            logger.info(f"✅ Order accepted: {order_id}")
                            return OrderResponse(
                                order_id=order_id,
                                status=OrderStatus.PENDING,
                                security_id=security_id,
                                quantity=quantity,
                                price=price,
                                filled_quantity=0,
                                correlation_id=correlation_id,
                            )
                        status = (
                            str(order.get("status", "")).lower()
                            if isinstance(order, dict)
                            else ""
                        )
                        if status in {"failure", "failed", "error"}:
                            logger.error("Order was rejected; no position state changed")
                            return OrderResponse(
                                order_id="",
                                status=OrderStatus.REJECTED,
                                security_id=security_id,
                                quantity=quantity,
                                price=price,
                                message="Broker rejected the order",
                                correlation_id=correlation_id,
                            )
                        logger.error(
                            "Order response has no order ID; reconciling by correlation ID"
                        )
                        return OrderResponse(
                            order_id="",
                            status=OrderStatus.PENDING,
                            security_id=security_id,
                            quantity=quantity,
                            price=price,
                            correlation_id=correlation_id,
                        )
                    if attempt == 2:
                        logger.error("Order rate limit persisted after retries")
                        return None

                delay = 2 ** (attempt + 1)
                logger.warning(
                    f"Order API rate limited; retrying in {delay} seconds"
                )
                await asyncio.sleep(delay)
            return None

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
        if self._current_position is not None or self._pending_entry is not None:
            logger.warning("Position already open. Ignoring signal.")
            return None

        # Determine option type
        option_type = OptionType.CALL if signal == Signal.BUY_CE else OptionType.PUT

        # Get option token
        resolved_contract = await self._get_option_contract(atm_strike, option_type)

        if not resolved_contract:
            logger.error(f"Could not get token for {atm_strike} {option_type.value}")
            return None
        token, expiry = resolved_contract

        quantity = QUANTITY
        metadata = None
        if not self.paper_trading:
            if self.instrument_master is None:
                raise RuntimeError("Live option contract cannot be checked without instrument master")
            metadata = option_contract_metadata(
                self.instrument_master,
                token,
                INDEX_SYMBOL,
                expiry=expiry,
                strike=atm_strike,
                option_type=("CE" if option_type == OptionType.CALL else "PE"),
            )
            quantity = metadata["lot_size"] * NUM_LOTS

        # Place entry order
        order = await self.place_order(
            security_id=token, transaction_type="BUY", quantity=quantity
        )

        if not order or order.status == OrderStatus.REJECTED:
            logger.error("Entry order failed")
            return None

        if not self.paper_trading:
            if not order.order_id and not order.correlation_id:
                logger.error("Entry order cannot be reconciled; blocking new entries")
                return None
            self._pending_entry = _PendingEntry(
                security_id=token,
                option_type=option_type,
                strike=atm_strike,
                expiry=expiry,
                quantity=quantity,
                order_id=str(order.order_id or ""),
                tick_size=metadata["tick_size"],
                correlation_id=order.correlation_id,
            )
            logger.info("Entry order awaiting broker-confirmed fill")
            return None

        if (
            order.status != OrderStatus.FILLED
            or order.filled_quantity != quantity
            or order.average_price <= 0
        ):
            logger.error("Paper entry fill was not fully confirmed")
            return None

        return self._create_position(
            security_id=token,
            option_type=option_type,
            strike=atm_strike,
            quantity=order.filled_quantity,
            entry_price=order.average_price,
            order_id=order.order_id,
            tick_size=metadata["tick_size"] if metadata else None,
        )

    def _create_position(
        self,
        security_id: str,
        option_type: OptionType,
        strike: int,
        quantity: int,
        entry_price: float,
        order_id: str,
        tick_size: Optional[float] = None,
    ) -> Position:
        stop_loss = max(0.05, entry_price - STOP_LOSS_POINTS)
        target = entry_price + TARGET_POINTS
        position = Position(
            security_id=security_id,
            symbol=f"{INDEX_SYMBOL} {strike} {option_type.value}",
            option_type=option_type,
            strike=strike,
            quantity=quantity,
            entry_price=entry_price,
            entry_time=datetime.now(),
            order_id=str(order_id),
            stop_loss=stop_loss,
            target=target,
            high_water_mark=entry_price,
            tick_size=tick_size,
        )
        self._current_position = position
        self._positions[position.order_id] = position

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
        if self._current_position is None or self._pending_entry is not None:
            return False

        position = self._current_position
        if position.exit_state == PositionExitState.PENDING_EXIT:
            return False
        await self.update_trailing_sl(current_ltp)

        # Check stop loss
        if position.should_exit_sl(current_ltp):
            logger.warning(f"🛑 Stop Loss Hit! LTP: {current_ltp:.2f}")
            await self._exit_position(
                current_ltp,
                "TRAILING_STOP" if position.trailing_active else "STOP_LOSS",
            )
            return not self.has_open_position

        # Check target
        if position.should_exit_target(current_ltp):
            logger.info(f"🎉 Target Hit! LTP: {current_ltp:.2f}")
            await self._exit_position(current_ltp, "TARGET")
            return not self.has_open_position

        return False

    async def _exit_position(self, exit_price: float, reason: str) -> None:
        """Exit the current position."""
        if self._current_position is None:
            return

        position = self._current_position
        if position.exit_state == PositionExitState.PENDING_EXIT:
            return

        # Place exit order
        order = await self.place_order(
            security_id=position.security_id,
            transaction_type="SELL",
            quantity=position.quantity,
            price=exit_price - SLIPPAGE_BUFFER,  # Marketable limit for exit
        )

        if order is None or order.status == OrderStatus.REJECTED:
            logger.error("Exit order was not accepted; retaining the open position")
            return

        if self.paper_trading:
            if (
                order.status != OrderStatus.FILLED
                or order.filled_quantity != position.quantity
                or order.average_price <= 0
            ):
                logger.error("Paper exit fill was not fully confirmed; retaining position")
                return
            self._apply_exit_fill(
                position, order.filled_quantity, order.average_price
            )
            return

        if not order.order_id and not order.correlation_id:
            logger.error("Exit order cannot be reconciled; retaining the open position")
            return

        position.exit_state = PositionExitState.PENDING_EXIT
        position.exit_order_id = str(order.order_id or "")
        self._pending_exit = _PendingExit(
            position=position,
            order_id=str(order.order_id or ""),
            quantity=position.quantity,
            reason=reason,
            correlation_id=order.correlation_id,
        )
        logger.info("Exit order awaiting broker-confirmed fill")

    def _apply_exit_fill(
        self, position: Position, filled_quantity: int, average_price: float
    ) -> None:
        if (
            filled_quantity <= 0
            or filled_quantity > position.quantity
            or average_price <= 0
        ):
            logger.error("Invalid confirmed exit fill; retaining the open position")
            return

        position.realized_pnl += (
            average_price - position.entry_price
        ) * filled_quantity
        position.quantity -= filled_quantity
        if position.quantity:
            return

        pnl = position.realized_pnl
        self._daily_stats.total_trades += 1
        self._daily_stats.total_pnl += pnl
        if pnl > 0:
            self._daily_stats.winning_trades += 1
        else:
            self._daily_stats.losing_trades += 1
        logger.info(
            f"Position closed: Entry: {position.entry_price:.2f} | "
            f"Confirmed P&L: {pnl:+.2f}"
        )
        self._positions.pop(position.order_id, None)
        if self._current_position is position:
            self._current_position = None

    @staticmethod
    def _response_data(response):
        data = response.get("data") if isinstance(response, dict) else response
        if isinstance(data, dict) and "data" in data:
            data = data["data"]
        if isinstance(data, list):
            return data[0] if len(data) == 1 else None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _trade_quantity(response):
        data = response.get("data") if isinstance(response, dict) else response
        if isinstance(data, dict):
            data = data.get("trades", data.get("data"))
        if isinstance(data, dict):
            rows = [data]
        elif isinstance(data, list):
            rows = data
        else:
            return None

        total = 0
        for trade in rows:
            if not isinstance(trade, dict):
                return None
            raw_quantity = next(
                (
                    trade[key]
                    for key in ("tradedQuantity", "tradeQuantity", "quantity")
                    if key in trade
                ),
                None,
            )
            try:
                quantity = int(raw_quantity)
            except (TypeError, ValueError):
                return None
            if quantity <= 0:
                return None
            total += quantity
        return total

    async def _order_snapshot(
        self,
        order_id: str,
        expected_quantity: int,
        correlation_id: Optional[str] = None,
    ):
        await self._order_throttle.acquire()
        if order_id:
            order_response = await asyncio.to_thread(
                self.dhan.get_order_by_id, order_id
            )
        elif correlation_id:
            order_response = await asyncio.to_thread(
                self.dhan.get_order_by_correlationID, correlation_id
            )
        else:
            return None
        order = self._response_data(order_response)
        if not order:
            return None
        actual_order_id = str(order.get("orderId", order_id) or "").strip()
        if not actual_order_id:
            return None

        await self._order_throttle.acquire()
        trade_response = await asyncio.to_thread(
            self.dhan.get_trade_book, actual_order_id
        )

        status = str(order.get("orderStatus", "")).upper()
        status_map = {
            "PENDING": OrderStatus.PENDING,
            "TRANSIT": OrderStatus.PENDING,
            "TRADED": OrderStatus.FILLED,
            "PART_TRADED": OrderStatus.PARTIALLY_FILLED,
            "REJECTED": OrderStatus.REJECTED,
            "CANCELLED": OrderStatus.CANCELLED,
            "EXPIRED": OrderStatus.EXPIRED,
        }
        order_status = status_map.get(status)
        try:
            filled = int(order["filledQty"])
            remaining = int(order["remainingQuantity"])
            total = int(order.get("quantity", expected_quantity))
            average_price = float(order.get("averageTradedPrice", 0) or 0)
        except (KeyError, TypeError, ValueError):
            return None
        if (
            order_status is None
            or total != expected_quantity
            or filled < 0
            or remaining < 0
            or filled + remaining != total
            or (filled > 0 and average_price <= 0)
            or (order_status == OrderStatus.FILLED and remaining != 0)
        ):
            return None

        traded_quantity = self._trade_quantity(trade_response)
        if traded_quantity is None or traded_quantity != filled:
            return None
        return order_status, filled, remaining, average_price, actual_order_id

    async def reconcile_pending_orders(self, force: bool = False) -> None:
        """Reconcile pending broker orders from order and trade records."""
        if self.paper_trading or (
            self._pending_entry is None and self._pending_exit is None
        ):
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if not force and now - self._last_reconcile_at < 1.0:
            return
        self._last_reconcile_at = now

        if self._pending_entry is not None:
            await self._reconcile_entry()
        if self._pending_exit is not None:
            await self._reconcile_exit()

    async def _reconcile_entry(self) -> None:
        pending = self._pending_entry
        if pending is None:
            return
        try:
            snapshot = await self._order_snapshot(
                pending.order_id, pending.quantity, pending.correlation_id
            )
        except Exception as error:
            logger.error(
                "Entry reconciliation failed; retaining pending state "
                f"({type(error).__name__})"
            )
            return
        if snapshot is None:
            logger.error("Entry status/fill records are incomplete; retaining pending state")
            return

        status, filled, remaining, average_price, pending.order_id = snapshot
        if filled < pending.reconciled_quantity:
            logger.error("Entry fill quantity regressed; retaining pending state")
            return
        delta_quantity = filled - pending.reconciled_quantity
        cumulative_notional = filled * average_price
        delta_notional = cumulative_notional - pending.reconciled_notional
        if delta_quantity and delta_notional <= 0:
            logger.error("Entry fill price is invalid; retaining pending state")
            return
        if delta_quantity:
            fill_price = delta_notional / delta_quantity
            position = self._current_position
            if position is None:
                position = self._create_position(
                    pending.security_id,
                    pending.option_type,
                    pending.strike,
                    delta_quantity,
                    fill_price,
                    pending.order_id,
                    pending.tick_size,
                )
            else:
                old_quantity = position.quantity
                position.quantity += delta_quantity
                position.entry_price = (
                    position.entry_price * old_quantity + delta_notional
                ) / position.quantity
                position.stop_loss = max(
                    0.05, position.entry_price - STOP_LOSS_POINTS
                )
                position.target = position.entry_price + TARGET_POINTS
            pending.reconciled_quantity = filled
            pending.reconciled_notional = cumulative_notional

        if filled > 0 and remaining > 0 and not pending.cancel_requested:
            try:
                await self._order_throttle.acquire()
                cancel_response = await asyncio.to_thread(
                    self.dhan.cancel_order, pending.order_id
                )
            except Exception as error:
                logger.error(
                    "Could not request cancellation of the unfilled entry remainder "
                    f"({type(error).__name__})"
                )
            else:
                response_status = (
                    str(cancel_response.get("status", "")).lower()
                    if isinstance(cancel_response, dict)
                    else ""
                )
                pending.cancel_requested = bool(cancel_response) and response_status not in {
                    "failure",
                    "failed",
                    "error",
                }

        terminal = status in {
            OrderStatus.FILLED,
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        } or (remaining == 0 and filled == pending.quantity)
        if terminal:
            self._pending_entry = None

    async def _reconcile_exit(self) -> None:
        pending = self._pending_exit
        if pending is None:
            return
        try:
            snapshot = await self._order_snapshot(
                pending.order_id, pending.quantity, pending.correlation_id
            )
        except Exception as error:
            logger.error(
                "Exit reconciliation failed; retaining position "
                f"({type(error).__name__})"
            )
            return
        if snapshot is None:
            logger.error("Exit status/fill records are incomplete; retaining position")
            return

        status, filled, remaining, average_price, pending.order_id = snapshot
        if filled < pending.reconciled_quantity:
            logger.error("Exit fill quantity regressed; retaining position")
            return
        delta_quantity = filled - pending.reconciled_quantity
        cumulative_notional = filled * average_price
        delta_notional = cumulative_notional - pending.reconciled_notional
        if delta_quantity and delta_notional <= 0:
            logger.error("Exit fill price is invalid; retaining position")
            return
        if delta_quantity:
            if delta_quantity > pending.position.quantity:
                logger.error("Exit fill exceeds open quantity; retaining position")
                return
            self._apply_exit_fill(
                pending.position, delta_quantity, delta_notional / delta_quantity
            )
            pending.reconciled_quantity = filled
            pending.reconciled_notional = cumulative_notional

        terminal = status in {
            OrderStatus.FILLED,
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        } or (remaining == 0 and filled == pending.quantity)
        if self._current_position is None:
            self._pending_exit = None
        elif terminal:
            pending.position.exit_state = PositionExitState.OPEN
            pending.position.exit_order_id = None
            self._pending_exit = None

    async def update_trailing_sl(self, current_ltp: float) -> None:
        """
        Update trailing stop loss if price moved favorably.

        Args:
            current_ltp: Current option LTP
        """
        if self._current_position is None or not TRAILING_STOP_ENABLED:
            return

        position = self._current_position
        high_water_mark = max(
            position.high_water_mark or position.entry_price, current_ltp
        )
        position.high_water_mark = high_water_mark
        if high_water_mark - position.entry_price < TRAILING_ACTIVATION_POINTS:
            return

        position.trailing_active = True
        new_sl = max(position.stop_loss, high_water_mark - TRAILING_STEP_POINTS)
        if new_sl <= position.stop_loss:
            return

        old_sl = position.stop_loss
        position.stop_loss = new_sl

        logger.debug(
            f"SL trailed for option {position.security_id}: "
            f"{old_sl:.2f} -> {new_sl:.2f}"
        )

    @property
    def has_open_position(self) -> bool:
        """Check if there's an open position."""
        return self._current_position is not None or self._pending_entry is not None

    @property
    def pending_entry_security_id(self) -> Optional[str]:
        if self._pending_entry is None:
            return None
        return self._pending_entry.security_id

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
