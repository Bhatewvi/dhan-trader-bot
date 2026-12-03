"""
Order Manager for BANKNIFTY options trading.
Handles order execution, position tracking, and risk management.
"""

import asyncio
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
from models import OptionType, OrderResponse, OrderStatus, Position, Signal, TradeStats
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

            for attempt in range(3):
                await self._order_throttle.acquire()
                try:
                    order = self.dhan.place_order(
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
                    )
                except Exception as error:
                    if not _is_rate_limited(error):
                        logger.error(f"Order execution failed: {error}")
                        return None
                    if attempt == 2:
                        logger.error("Order rate limit persisted after retries")
                        return None
                else:
                    if not _is_rate_limited(order):
                        if order and "orderId" in order:
                            self._daily_stats.orders_placed += 1
                            logger.info(f"✅ Order placed: {order['orderId']}")
                            return OrderResponse(
                                order_id=order["orderId"],
                                status=OrderStatus.OPEN,
                                security_id=security_id,
                                quantity=quantity,
                                price=price,
                                filled_quantity=0,
                            )
                        logger.error("Order failed; response has no orderId")
                        return None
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
        if self._current_position is not None:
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

        # Calculate SL and Target
        entry_price = order.average_price or order.price

        # For options, SL/Target are based on option premium
        stop_loss = max(0.05, entry_price - STOP_LOSS_POINTS)
        target = entry_price + TARGET_POINTS

        # Create position
        position = Position(
            security_id=token,
            symbol=f"{INDEX_SYMBOL} {atm_strike} {option_type.value}",
            option_type=option_type,
            strike=atm_strike,
            quantity=quantity,
            entry_price=entry_price,
            entry_time=datetime.now(),
            order_id=order.order_id,
            stop_loss=stop_loss,
            target=target,
            high_water_mark=entry_price,
            tick_size=metadata["tick_size"] if metadata else None,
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

        # Place exit order
        order = await self.place_order(
            security_id=position.security_id,
            transaction_type="SELL",
            quantity=position.quantity,
            price=exit_price - SLIPPAGE_BUFFER,  # Marketable limit for exit
        )

        if (order is None or order.status != OrderStatus.FILLED
                or order.filled_quantity != position.quantity):
            logger.error("Exit fill not confirmed; retaining the open position")
            return

        if order:
            # Calculate P&L
            pnl = (exit_price - position.entry_price) * position.quantity

            # Update stats
            self._daily_stats.total_trades += 1
            self._daily_stats.total_pnl += pnl

            if pnl > 0:
                self._daily_stats.winning_trades += 1
            else:
                self._daily_stats.losing_trades += 1

            logger.info(
                f"📊 Position closed ({reason}): "
                f"Entry: {position.entry_price:.2f} | "
                f"Exit: {exit_price:.2f} | "
                f"P&L: {pnl:+.2f}"
            )

        # Clear position
        if position.order_id in self._positions:
            del self._positions[position.order_id]
        self._current_position = None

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
