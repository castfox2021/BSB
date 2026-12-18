import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .automation import Automation
from .engine import Engine
from .history import envelope, history
from .history import snapshot as history_snapshot
from .ledger import amount, decimal_text, rebuild, time_at
from .manual_orders import ManualOrders
from .market import Market
from .private_client import PrivateError
from .private_sync import PrivateSync, now, number
from .storage import Storage

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bsb.manual")
ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    initial_capital_krw: str = "150000"
    max_entry_krw: str = "50000"
    minimum_cash_reserve_krw: str = "50000"
    max_positions: int = 2
    stop_loss_rate: str = "0.015"
    take_profit_rate: str = "0.02"
    daily_loss_alert_krw: str = "3000"
    max_holding_seconds: int = 900
    consecutive_losses_limit: int = 3
    execution_fee_rate: str = "0.0004"
    execution_slippage_rate: str = "0.001"
    costs_confirmed: bool = False
    sound_enabled: bool = False
    browser_alerts_enabled: bool = False
    exclude_major_coins: bool = False
    auto_buy_only: bool = False

    @model_validator(mode="after")
    def validate_policy(self):
        for key in (
            "initial_capital_krw",
            "max_entry_krw",
            "minimum_cash_reserve_krw",
            "daily_loss_alert_krw",
            "stop_loss_rate",
            "take_profit_rate",
        ):
            text = getattr(self, key)
            pattern = (
                r"(0|[1-9][0-9]*)"
                if key.endswith("_krw")
                else r"(0|[1-9][0-9]*)(\.[0-9]+)?"
            )
            if len(text) > 32 or not re.fullmatch(pattern, text):
                raise ValueError(f"non-canonical decimal: {key}")
            try:
                value = Decimal(text)
            except InvalidOperation as error:
                raise ValueError(f"invalid decimal: {key}") from error
            if (
                not value.is_finite()
                or (value < 0 if key == "minimum_cash_reserve_krw" else value <= 0)
                or len(getattr(self, key)) > 32
            ):
                raise ValueError(f"invalid amount: {key}")
            if key.endswith("_krw") and value != value.to_integral_value():
                raise ValueError("KRW settings must be whole won")
        if (
            not 1 <= self.max_positions <= 10
            or not 60 <= self.max_holding_seconds <= 86400
        ):
            raise ValueError("invalid position or holding limit")
        if not 1 <= self.consecutive_losses_limit <= 20:
            raise ValueError("invalid loss streak")
        if (
            not Decimal(self.stop_loss_rate) < 1
            or not Decimal(self.take_profit_rate) < 1
        ):
            raise ValueError("rates must be less than 1")
        available = Decimal(self.initial_capital_krw) - Decimal(
            self.minimum_cash_reserve_krw
        )
        if Decimal(self.max_entry_krw) * self.max_positions > available:
            raise ValueError(
                "entry and position limits exceed capital after cash reserve"
            )
        if Decimal(self.daily_loss_alert_krw) >= Decimal(self.initial_capital_krw):
            raise ValueError("daily loss alert must be below capital")
        for key in ("execution_fee_rate", "execution_slippage_rate"):
            value = amount(getattr(self, key), zero=True)
            if value > Decimal("0.05"):
                raise ValueError("비용 가정은 5% 이하")
        return self


def create_app(
    database_path: Path | None = None,
    origins: list[str] | None = None,
    market_enabled: bool | None = None,
    credential_path: Path | None = None,
    enforce_admin_auth: bool | None = None,
):
    if enforce_admin_auth is None:
        enforce_admin_auth = not bool(os.getenv("PYTEST_CURRENT_TEST"))
    path = database_path or Path(
        os.getenv("BSB_MANUAL_DB", decimal_text(ROOT / "data/manual-assistant.sqlite3"))
    )
    allowed = origins or os.getenv(
        "BSB_MANUAL_ORIGINS",
        "http://127.0.0.1:13000,http://localhost:13000,https://careerbook.kr,http://careerbook.kr,http://careerbook.kr:13000,https://careerbook.kr:13000,http://www.careerbook.kr:13000,https://www.careerbook.kr:13000",
    ).split(",")
    extra_hosts = [h.strip() for h in os.getenv("BSB_ALLOWED_HOSTS", "").split(",") if h.strip()]
    trusted_hosts = {"127.0.0.1", "localhost", "careerbook.kr", "www.careerbook.kr", *extra_hosts}
    if any(
        urlparse(origin).hostname not in trusted_hosts
        or urlparse(origin).scheme not in ("http", "https")
        for origin in allowed
    ):
        raise ValueError("only local or trusted origins are allowed")
    store = Storage(path)
    jobs: set[asyncio.Task] = set()
    semaphore = asyncio.Semaphore(1)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.initialize(Settings().model_dump())
        market_store = Storage(path.parent / "market.sqlite3")
        market_store.initialize_market()
        store.market_store = market_store
        with store.connect() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS paper_board_history ON paper_trades(version_id,created_at DESC,id DESC)"
            )
        from .quiet_board import QuietBoard

        QuietBoard(store, None).preferences()
        Settings.model_validate(store.settings())
        market = Market(
            store,
            market_enabled
            if market_enabled is not None
            else os.getenv("BSB_MARKET_ENABLED", "1") == "1",
            market_store=market_store,
        )
        private = PrivateSync(
            store,
            credential_path
            or (database_path.parent / ".env" if database_path else ROOT / ".env"),
        )
        engine = Engine(store, market)
        engine.private_guard = private.guard
        engine.private_sync = private
        app.state.private = private
        from .strategy_report import StrategyReportBuilder

        report_builder = StrategyReportBuilder(
            store,
            (database_path.parent / "reports") if database_path else (ROOT / "data/reports"),
        )
        app.state.report_builder = report_builder
        from .analytics_ledger import AnalyticsLedger
        from .analytics_sync import AnalyticsSyncService

        analytics_env = (
            database_path.parent / ".analytics.env"
            if database_path
            else ROOT / ".analytics.env"
        )
        analytics_sync = AnalyticsSyncService(store, private, analytics_env)
        analytics_ledger = AnalyticsLedger(store, market)
        app.state.analytics_sync = analytics_sync
        app.state.analytics_ledger = analytics_ledger
        from .pg_migration import ensure_pg_schema

        ensure_pg_schema(store)
        from .public_api import AdminAuthService

        app.state.admin_auth = AdminAuthService(store)
        from .auth_phase2 import Phase2IdentityService
        from .exchange_adapter import BithumbAdapter, UpbitAdapter

        app.state.identity = Phase2IdentityService(store)
        app.state.bithumb_adapter = BithumbAdapter(market)
        app.state.upbit_adapter = UpbitAdapter()
        app.state.orders = ManualOrders(store, market, private, engine)
        private.orders = app.state.orders
        app.state.orders.live_execution_disabled = True
        app.state.automation = Automation(app.state.orders)
        engine.private_guard = app.state.automation.account_guard
        with store.connect() as conn:
            conn.execute(
                "UPDATE trading_control SET state='STOPPED',mode='MANUAL_APPROVAL',updated_at=? WHERE id=1",
                (now(),),
            )
        if os.getenv("BSB_AUTO_BUY_PERSIST_ON_BOOT") != "1":
            cur_settings = store.settings()
            if cur_settings.get("auto_buy_only"):
                cur_settings["auto_buy_only"] = False
                store.save_settings(cur_settings)
        app.state.storage = store
        app.state.market = market
        app.state.engine = engine
        with store.connect() as conn:
            conn.execute(
                "UPDATE manual_orders SET status='EXPIRED',updated_at=? WHERE status='PREVIEW'",
                (now(),),
            )
            conn.execute(
                "UPDATE auto_signal_claims SET status='INTERRUPTED',message='프로그램 재시작' WHERE status='CLAIMED'"
            )
            conn.execute(
                "UPDATE lab_jobs SET status='INTERRUPTED',error='프로그램 재시작으로 중단됨' WHERE status IN ('QUEUED','RUNNING')"
            )
        async with market.start(), private.start():
            import ctypes
            import gc
            from concurrent.futures import ThreadPoolExecutor

            loop = asyncio.get_running_loop()
            io_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="bsb-io")
            loop.set_default_executor(io_executor)

            async def _memory_trim_loop():
                while True:
                    await asyncio.sleep(300)
                    gc.collect()
                    try:
                        ctypes.CDLL("libc.so.6").malloc_trim(0)
                    except Exception:
                        pass

            async def _member_auto_sync_loop():
                import time as _time

                last_run: dict[str, float] = {}
                while True:
                    await asyncio.sleep(15)
                    try:
                        with store.connect() as conn:
                            pref_rows = conn.execute(
                                "SELECT key, value FROM settings WHERE key LIKE 'member_prefs:%'"
                            ).fetchall()
                        now_mono = _time.monotonic()
                        for prow in pref_rows:
                            uid = str(prow["key"]).split(":", 1)[1]
                            try:
                                prefs = json.loads(prow["value"])
                            except Exception:
                                continue
                            if not isinstance(prefs, dict) or not prefs.get("auto_sync_enabled"):
                                continue
                            interval = int(prefs.get("auto_sync_interval_sec") or 60)
                            if interval < 30:
                                interval = 30
                            if now_mono - last_run.get(uid, 0.0) < interval:
                                continue
                            last_run[uid] = now_mono
                            try:
                                await _sync_member_uid(uid)
                            except Exception:
                                pass
                    except Exception:
                        pass

            evaluator = asyncio.create_task(engine.run())
            order_monitor = asyncio.create_task(app.state.orders.run())
            automation_runner = asyncio.create_task(app.state.automation.run())
            analytics_task = asyncio.create_task(analytics_sync.run())
            trim_task = asyncio.create_task(_memory_trim_loop())
            member_sync_task = asyncio.create_task(_member_auto_sync_loop())
            try:
                yield
            finally:
                evaluator.cancel()
                order_monitor.cancel()
                automation_runner.cancel()
                analytics_task.cancel()
                trim_task.cancel()
                member_sync_task.cancel()
                for task in jobs:
                    task.cancel()
                await asyncio.gather(
                    evaluator,
                    order_monitor,
                    automation_runner,
                    analytics_task,
                    trim_task,
                    member_sync_task,
                    *jobs,
                    return_exceptions=True,
                )
                io_executor.shutdown(wait=False)
                store.close_pools()

    app = FastAPI(title="Bithumb Manual Trading Strategy Lab", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-BSB-Local", "X-BSB-Admin-Session"],
    )

    @app.middleware("http")
    async def guard(request, call_next):
        req_path = request.url.path
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if (
                request.headers.get("origin") not in allowed
                or request.headers.get("x-bsb-local") != "1"
            ):
                return JSONResponse(
                    {"error": "local origin and X-BSB-Local required"}, status_code=403
                )
            if request.method != "DELETE" and (
                request.headers.get("content-type", "").split(";")[0]
                != "application/json"
            ):
                return JSONResponse(
                    {"error": "application/json required"}, status_code=415
                )
        if enforce_admin_auth and req_path.startswith("/api/"):
            is_open = (
                req_path == "/api/health"
                or req_path.startswith("/api/public/")
                or req_path in ("/api/auth/login", "/api/auth/register", "/api/auth/logout", "/api/auth/session")
            )
            if not is_open:
                token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
                admin_auth = getattr(app.state, "admin_auth", None)
                identity = getattr(app.state, "identity", None)
                is_admin = bool(admin_auth and admin_auth.validate(token))
                member_sess = identity.validate_session(token) if identity else None
                if req_path.startswith("/api/member/") or req_path.startswith("/api/auth/mfa/"):
                    if not (is_admin or member_sess):
                        return JSONResponse({"error": "로그인이 필요합니다."}, status_code=401)
                elif not is_admin:
                    return JSONResponse({"error": "운영자 권한이 필요합니다."}, status_code=401)
        return await call_next(request)

    @app.exception_handler(ValueError)
    @app.exception_handler(ArithmeticError)
    @app.exception_handler(KeyError)
    async def invalid(request, error):
        return JSONResponse({"error": decimal_text(error)}, status_code=422)

    async def body(request):
        raw = await request.body()
        if len(raw) > 65536:
            raise HTTPException(413, "request too large")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data

    def engine():
        return app.state.engine

    def market():
        return app.state.market

    def signal_rows(limit=50):
        with store.connect() as conn:
            rows = [
                json.loads(row[0])
                for row in conn.execute(
                    """SELECT payload FROM signals ORDER BY CASE WHEN expires_at>? THEN CASE type WHEN 'RISK_EXIT' THEN 0 WHEN 'SELL_CANDIDATE' THEN 1 WHEN 'BUY_CANDIDATE' THEN 2 ELSE 3 END ELSE 4 END,generated_at DESC LIMIT ?""",
                    (now(), limit),
                )
            ]
        return signal_status(rows)

    def signal_status(rows):
        risk = engine().risk()
        for signal in rows:
            fresh = datetime.fromisoformat(signal["expires_at"]) > datetime.now(UTC)
            if signal["type"] == "BUY_CANDIDATE":
                fresh = (
                    fresh
                    and risk["buy_signals_enabled"]
                    and market().safe(signal["symbol"])[0]
                    and signal["strategy_version"] == risk["active_version"]
                )
            elif signal["type"] != "STALE":
                fresh = fresh and market().quote(signal["symbol"]) is not None
            signal["status"] = "ACTIVE" if fresh else "INVALIDATED"
        return rows

    @app.get("/api/health")
    def health():
        with store.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        return {
            "status": "ok",
            "mode": "MANUAL LIVE",
            "data_status": "WEBSOCKET" if market().enabled else "OFFLINE",
            "signals_enabled": engine().risk()["buy_signals_enabled"],
            "orders_supported": True,
            "manual_orders_active": app.state.orders.active,
            "auto_orders_supported": True,
            "auto_orders_active": app.state.automation.active,
            "credentials_required": False,
            "schema_version": version,
            "server_time": datetime.now(UTC).isoformat(),
        }

    @app.exception_handler(PrivateError)
    async def private_error(request, error):
        return JSONResponse({"error": str(error), "code": error.code}, status_code=503)

    @app.get("/api/private/status")
    def private_status():
        return {
            **app.state.private.status(),
            "read_only": not app.state.orders.active,
            "live_order_enabled": app.state.orders.active,
        }

    @app.get("/api/private/accounts")
    def private_accounts():
        return {
            "items": app.state.private.rows("private_accounts"),
            "strategy_capital_krw": store.settings()["initial_capital_krw"],
            "allocated_to_strategy": False,
        }

    @app.get("/api/admin/holdings/trend")
    def admin_holdings_trend():
        from .reversion import _compute_trend_guidance

        accs = app.state.private.rows("private_accounts")
        mkt = market()
        out: dict[str, dict] = {}
        for acc in accs:
            cur = str(acc.get("currency") or "").upper()
            if not cur or cur == "KRW":
                continue
            sym = f"KRW-{cur}"
            try:
                avg_p = Decimal(str(acc.get("average_price") or "0")) if acc.get("average_price") else None
            except InvalidOperation:
                avg_p = None
            ticker = mkt.latest.get(sym, {}).get("ticker") if getattr(mkt, "latest", None) else None
            raw_cur = (ticker.get("trade_price") or ticker.get("price")) if isinstance(ticker, dict) else None
            try:
                cur_p = Decimal(str(raw_cur)) if raw_cur else None
            except InvalidOperation:
                cur_p = None
            bars = mkt.book.load_contiguous(sym, limit=30) if getattr(mkt, "book", None) else []
            out[sym] = _compute_trend_guidance(bars, avg_price=avg_p, current_price=cur_p)
        return {"items": out}

    @app.get("/api/private/orders")
    def private_orders():
        return {"items": app.state.private.rows("private_orders")}

    @app.get("/api/private/journal")
    def private_journal(day: str | None = None):
        if day is not None:
            datetime.strptime(day, "%Y-%m-%d")
        return {
            "items": app.state.private.rows("private_fills", day=day),
            "timezone": "Asia/Seoul",
            "limit": 200,
            "merged_into_manual_ledger": False,
        }

    @app.get("/api/private/chance")
    async def private_chance(market: str):
        if not re.fullmatch(r"KRW-[A-Z0-9]+", market):
            raise ValueError("invalid market")
        private = app.state.private
        if private.client is None:
            raise PrivateError("network_error")
        try:
            data = await private.client.get("/v1/orders/chance", {"market": market})
        except PrivateError as error:
            private.error = error.code
            private.rest_at = None
            raise
        # Only whitelisted numeric values, never raw exchange fields.
        result = {
            k: number(data[k])
            for k in ("bid_fee", "ask_fee", "maker_bid_fee", "maker_ask_fee")
            if k in data
        }
        result["market"] = market
        rules = data.get("market", {})
        for side in ("bid", "ask"):
            result[side] = {
                k: number(rules.get(side, {})[k])
                for k in ("min_total", "price")
                if rules.get(side, {}).get(k) is not None
            }
        if rules.get("max_total") is not None:
            result["max_total"] = number(rules["max_total"])
        return result

    @app.post("/api/private/sync")
    async def private_refresh(request: Request):
        await body(request)
        app.state.private.wake.set()
        return {"queued": app.state.private.client is not None, "orders_sent": False}

    @app.post("/api/private/reconcile")
    async def reconcile_private(request: Request):
        data = await body(request)
        private = app.state.private
        status = private.status()
        if (
            data.get("approval") != "계좌·전략원장 대조 완료"
            or not status["rest_fresh"]
            or not status["ws_connected"]
            or not status["history_complete"]
            or status["error_code"]
            or status["pending_orders"]
        ):
            raise HTTPException(
                409, "최신 계좌·체결 동기화 및 명시적 원장 대조가 필요합니다."
            )
        # Check registered strategy holdings/cash against available actual balances.
        balances = {
            r["currency"]: Decimal(r["balance"]) + Decimal(r["locked"])
            for r in private.rows("private_accounts")
        }
        ledger = engine().ledger()
        if any(
            Decimal(p["quantity"]) > balances.get(p["symbol"].split("-")[1], Decimal(0))
            for p in ledger["positions"]
        ):
            raise HTTPException(409, "전략 보유 수량이 실제 계좌 수량을 초과합니다.")
        available_krw = next(
            (
                Decimal(r["balance"])
                for r in private.rows("private_accounts")
                if r["currency"] == "KRW"
            ),
            Decimal(0),
        )
        if Decimal(ledger["cash_krw"]) > available_krw:
            raise HTTPException(409, "전략 현금이 실제 주문 가능 KRW를 초과합니다.")
        with store.connect() as conn:
            conn.execute(
                "UPDATE private_state SET reconciled=1 WHERE account_id=?",
                (private.account,),
            )
            store.audit(conn, "PRIVATE_LEDGER_RECONCILED", {"manual_allocation": True})
        return {"reconciled": True, "orders_sent": False}

    @app.post("/api/private/notes")
    async def private_note(request: Request):
        data = await body(request)
        tid, note = data.get("trade_id"), data.get("notes")
        if not isinstance(tid, str) or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("invalid note")
        with store.connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM private_fills WHERE account_id=? AND trade_id=?",
                (app.state.private.account, tid),
            ).fetchone():
                raise HTTPException(404, "체결 없음")
            conn.execute(
                "INSERT INTO private_notes VALUES(?,?,?) ON CONFLICT(account_id,trade_id) DO UPDATE SET notes=excluded.notes",
                (app.state.private.account, tid, note),
            )
        return {"saved": True}

    @app.get("/api/trading/control")
    def trading_control():
        with store.connect() as conn:
            state = dict(
                conn.execute(
                    "SELECT mode,state,updated_at FROM trading_control WHERE id=1"
                ).fetchone()
            )
        return {
            **state,
            "execution_mode": "LIVE_TRADING",
            "live_order_enabled": app.state.orders.active,
            "order_transport_implemented": True,
            "initial_capital_krw": "150000",
            "max_entry_krw": "50000",
            "daily_loss_limit_krw": "3000",
            "automatic_size_increase": False,
        }

    @app.post("/api/trading/control")
    async def change_control(request: Request):
        data = await body(request)
        mode = data.get("mode")
        action = data.get("action")
        if action == "start":
            raise HTTPException(
                409,
                "전역 자동 시작은 지원하지 않습니다. 직접 주문 탭에서 수동 주문을 활성화하세요.",
            )
        if mode is not None and mode not in ("MANUAL_APPROVAL", "AUTO_APPROVAL"):
            raise ValueError("invalid planning mode")
        if action not in (None, "stop", "emergency-stop"):
            raise ValueError("invalid action")
        app.state.orders.stop()
        with store.connect() as conn:
            current = conn.execute(
                "SELECT mode FROM trading_control WHERE id=1"
            ).fetchone()[0]
            conn.execute(
                "UPDATE trading_control SET mode=?,state=?,updated_at=? WHERE id=1",
                (
                    mode or current,
                    "EMERGENCY_STOP" if action == "emergency-stop" else "STOPPED",
                    now(),
                ),
            )
            store.audit(
                conn,
                "TRADING_DESIGN_CONTROL",
                {"mode": mode or current, "action": action, "orders_sent": False},
            )
        return {**trading_control(), "cancel_attempted": False}

    from .review_api import register_review

    register_review(app, store, body)
    from .quiet_board import register_board

    register_board(app, store, body)

    @app.get("/api/automation/status")
    def automation_status():
        return app.state.automation.state()

    @app.post("/api/automation/activate")
    async def automation_activate(request: Request):
        data = await body(request)
        async with app.state.automation.lock:
            async with app.state.orders.lock:
                return app.state.automation.activate(
                    data.get("approval"),
                    data.get("version"),
                    data.get("budget_krw"),
                    data.get("permissions_confirmed"),
                )

    @app.post("/api/automation/stop")
    async def automation_stop(request: Request):
        await body(request)
        # Stop immediately, including while a transport is waiting for its rate limit.
        return app.state.automation.stop()

    @app.get("/api/history/{kind}")
    def paged_history(
        kind: str,
        page: int = Query(1, ge=1, le=1000000),
        page_size: int = Query(10, ge=1, le=50),
        before: str | None = None,
        day: str | None = None,
    ):
        if kind == "trades":
            at = history_snapshot(before)
            rows = [
                r for r in engine().ledger()["executions"] if r["recorded_at"] <= at
            ]
            rows.sort(key=lambda r: (r["recorded_at"], r["id"]), reverse=True)
            total = len(rows)
            page = min(page, max(1, (total + page_size - 1) // page_size))
            return envelope(
                rows[(page - 1) * page_size : page * page_size],
                total,
                page,
                page_size,
                at,
            )
        result = history(
            store, app.state.private.account, kind, page, page_size, before, day
        )
        if kind == "signals":
            result["items"] = signal_status(result["items"])
        return result

    @app.get("/api/orders/status")
    def manual_order_status():
        return app.state.orders.state()

    @app.post("/api/orders/activate")
    async def manual_order_activate(request: Request):
        data = await body(request)
        return app.state.orders.activate(data.get("approval"))

    @app.post("/api/orders/stop")
    async def manual_order_stop(request: Request):
        await body(request)
        app.state.orders.stop()
        return app.state.orders.state()

    @app.post("/api/orders/preview")
    async def manual_order_preview(request: Request):
        data = await body(request)
        if not isinstance(data.get("market"), str) or not re.fullmatch(
            r"KRW-[A-Z0-9]+", data["market"]
        ):
            raise ValueError("invalid market")
        return await app.state.orders.preview(
            data["market"], data["side"], data["value"], data.get("signal_id")
        )

    @app.post("/api/orders/submit")
    async def manual_order_submit(request: Request):
        data = await body(request)
        return await app.state.orders.submit(data.get("id"), data.get("confirmation"))

    @app.post("/api/orders/recover")
    async def manual_order_recover(request: Request):
        await body(request)
        async with app.state.orders.lock:
            await app.state.orders.recover()
        return app.state.orders.state()

    @app.get("/api/settings")
    def settings():
        return store.settings()

    @app.post("/api/admin/safety-reset")
    async def admin_safety_reset(request: Request):
        await body(request)
        safe_defaults = Settings().model_dump()
        safe_defaults["max_entry_krw"] = "6000"
        safe_defaults["stop_loss_rate"] = "0.015"
        safe_defaults["auto_buy_only"] = False
        store.save_settings(safe_defaults)
        with store.connect() as conn:
            conn.execute(
                "UPDATE trading_control SET state='STOPPED',mode='MANUAL_APPROVAL',updated_at=? WHERE id=1",
                (now(),),
            )
        store.audit_event(
            "admin_safety_reset",
            {
                "initial_capital_krw": safe_defaults["initial_capital_krw"],
                "max_entry_krw": safe_defaults["max_entry_krw"],
            },
        )
        return {"reset": True, "settings": safe_defaults}

    @app.patch("/api/settings")
    async def change_settings(request: Request):
        patch = await body(request)
        if not patch:
            raise ValueError("empty patch")
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before = {
                row["key"]: json.loads(row["value"])
                for row in conn.execute("SELECT key,value FROM settings")
            }
            if (
                any(
                    k in patch and patch[k] != before.get(k)
                    for k in ("execution_fee_rate", "execution_slippage_rate")
                )
                and patch.get("costs_confirmed") is not True
            ):
                patch["costs_confirmed"] = False
            updated = Settings.model_validate({**before, **patch}).model_dump()
            at = datetime.now(UTC).isoformat()
            for key, value in updated.items():
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?,?,?)",
                    (key, json.dumps(value), at),
                )
            store.audit(conn, "settings_changed", {"before": before, "after": updated})
        return updated

    @app.get("/api/market/status")
    def market_status():
        return {
            **market().status(),
            "new_buy_signals_enabled": engine().risk()["buy_signals_enabled"],
        }

    @app.get("/api/market/scanner")
    def scanner_rows(
        page: int = Query(1, ge=1, le=100000),
        page_size: int = Query(20, ge=1, le=100),
        candidates_only: bool = False,
    ):
        rows = [r for r in market().rows if not candidates_only or r["candidate"]]
        total = len(rows)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        return {
            **envelope(
                rows[(page - 1) * page_size : page * page_size],
                total,
                page,
                page_size,
                now(),
            ),
            "status": market().status()["scanner"],
            "live_ranking": True,
        }

    @app.get("/api/market/candidates")
    def candidates():
        return {
            "source": "bithumb_public" if market().enabled else "OFFLINE",
            "items": market().candidates()[:5],
            "experimental": True,
        }

    @app.get("/api/market/candles/{symbol}")
    def candles(
        symbol: str, timeframe: int = 60, limit: int = Query(200, ge=1, le=5000)
    ):
        if timeframe not in (60, 180, 300) or not re.fullmatch(
            r"KRW-[A-Z0-9]+", symbol
        ):
            raise ValueError("invalid symbol/timeframe")
        return {
            "items": market().book.load(symbol, timeframe, limit, complete=False),
            "source": "bithumb_public",
        }

    @app.get("/api/signals")
    def signals(limit: int = Query(50, ge=1, le=200)):
        return {
            "items": signal_rows(limit),
            "enabled": engine().risk()["buy_signals_enabled"],
        }

    @app.get("/api/positions")
    def positions():
        data = engine().ledger()
        policy = store.settings()
        for p in data["positions"]:
            p["stop_reference"] = decimal_text(
                Decimal(p["average_entry_price"])
                * (1 - Decimal(policy["stop_loss_rate"]))
            )
            p["target_reference"] = decimal_text(
                Decimal(p["average_entry_price"])
                * (1 + Decimal(policy["take_profit_rate"]))
            )
            p["net_estimate_krw"] = (
                decimal_text(
                    Decimal(p["unrealized_before_exit_fee_krw"])
                    - Decimal(p["quantity"])
                    * Decimal(p["mark_price"])
                    * Decimal(policy["execution_fee_rate"])
                )
                if policy["costs_confirmed"] and p["mark_price"]
                else None
            )
        return {**data, "items": data["positions"], "manual_fill_entry_supported": True}

    @app.get("/api/trades")
    def trades():
        return {
            "items": engine().ledger()["executions"],
            "manual_fill_entry_supported": True,
        }

    @app.post("/api/manual-fills")
    async def fill(request: Request):
        data = await body(request)
        if (
            set(data)
            - {
                "id",
                "symbol",
                "side",
                "quantity",
                "price",
                "fee_krw",
                "filled_at",
                "notes",
                "signal_id",
                "paper_trade_id",
                "confirmed",
            }
            or data.get("confirmed") is not True
        ):
            raise ValueError("사용자가 실제 체결을 확인해야 합니다.")
        identifier = data.get("id")
        symbol = data.get("symbol", "")
        side = data.get("side")
        if (
            not isinstance(identifier, str)
            or not 1 <= len(identifier) <= 100
            or not re.fullmatch(r"KRW-[A-Z0-9]+", symbol)
            or side not in ("BUY", "SELL")
        ):
            raise ValueError("invalid fill envelope")
        for key in ("quantity", "price", "fee_krw"):
            amount(data.get(key), zero=key == "fee_krw")
        filled = time_at(data["filled_at"]).isoformat()
        notes = data.get("notes", "")
        if not isinstance(notes, str) or len(notes) > 2000:
            raise ValueError("notes too long")
        normalized = {
            "id": identifier,
            "symbol": symbol,
            "side": side,
            "quantity": data["quantity"],
            "price": data["price"],
            "fee_krw": data["fee_krw"],
            "filled_at": filled,
            "notes": notes,
        }
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            paper_link = None
            paper_id = data.get("paper_trade_id")
            if paper_id is not None and (
                not isinstance(paper_id, str)
                or not re.fullmatch(r"[a-f0-9]{64}", paper_id)
            ):
                raise ValueError("유효한 가상 체결 ID가 필요합니다.")
            if paper_id:
                if data.get("signal_id"):
                    raise ValueError(
                        "실전 신호와 가상 체결 귀속을 동시에 지정할 수 없습니다."
                    )
                paper_row = conn.execute(
                    "SELECT payload FROM paper_trades WHERE id=?", (paper_id,)
                ).fetchone()
                paper = json.loads(paper_row[0]) if paper_row else None
                if (
                    not paper
                    or paper.get("simulated") is not True
                    or paper.get("channel") != "PAPER"
                    or paper.get("symbol") != symbol
                    or paper.get("side") != side
                ):
                    raise ValueError(
                        "종목·매수/매도 방향이 일치하는 실제 저장된 가상 체결을 선택하세요."
                    )
                if datetime.fromisoformat(filled) < datetime.fromisoformat(
                    (paper.get("signal_at") or paper["at"]).replace("Z", "+00:00")
                ):
                    raise ValueError(
                        "가상 신호 발생 이전의 실제 체결을 수동 추종 결과로 연결할 수 없습니다."
                    )
                paper_link = {
                    "paper_trade_id": paper_id,
                    "version_id": paper["version_id"],
                    "symbol": symbol,
                    "side": side,
                }
            existing = conn.execute(
                "SELECT * FROM manual_fills WHERE id=?", (identifier,)
            ).fetchone()
            if existing:
                if any(existing[key] != value for key, value in normalized.items()):
                    raise ValueError("같은 등록 ID에 다른 체결 내용")
                previous = conn.execute(
                    "SELECT payload FROM decision_events WHERE entity_type='PAPER_FOLLOW_LINK' AND entity_id=?",
                    (identifier,),
                ).fetchone()
                if (json.loads(previous[0]) if previous else None) != paper_link:
                    raise ValueError(
                        "이미 기록한 실제 체결의 가상 전략 귀속은 변경할 수 없습니다."
                    )
                return {"id": identifier, "duplicate": True}
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM manual_fills ORDER BY filled_at,recorded_at,id"
                )
            ]
            if rows and filled < rows[-1]["filled_at"]:
                raise ValueError(
                    "체결 시각은 마지막 등록 이후여야 합니다. 과거 정정은 원장 대조가 필요합니다."
                )
            recorded = datetime.now(UTC).isoformat()
            normalized["recorded_at"] = recorded
            result = rebuild(
                [*rows, normalized], store.settings()["initial_capital_krw"]
            )
            signal_id = data.get("signal_id")
            if (
                signal_id
                and not conn.execute(
                    "SELECT 1 FROM signals WHERE id=? AND symbol=?", (signal_id, symbol)
                ).fetchone()
            ):
                raise ValueError("signal not found for this symbol")
            conn.execute(
                "INSERT INTO manual_fills VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    symbol,
                    side,
                    data["quantity"],
                    data["price"],
                    data["fee_krw"],
                    filled,
                    recorded,
                    notes,
                ),
            )
            conn.execute(
                "INSERT INTO fill_links VALUES (?,?,?)",
                (identifier, signal_id, "MANUAL"),
            )
            from .review_events import append_event, capture_fill

            if paper_link:
                append_event(
                    conn, "PAPER_FOLLOW_LINK", identifier, symbol, recorded, paper_link
                )

            capture_fill(
                conn,
                identifier,
                symbol,
                filled,
                side,
                data["quantity"],
                data["price"],
                data["fee_krw"],
                source="MANUAL_RECORDED",
            )
            conn.execute("DELETE FROM positions")
            for p in result["positions"]:
                conn.execute(
                    "INSERT INTO positions VALUES (?,?,?,?)",
                    (p["symbol"], p["quantity"], p["average_entry_price"], recorded),
                )
            conn.execute("UPDATE private_state SET reconciled=0")
            store.audit(
                conn, "user_confirmed_fill", {**normalized, "signal_id": signal_id}
            )
        market().seed_later(symbol)
        return {
            "id": identifier,
            "duplicate": False,
            "cash_krw": result["cash_krw"],
            "balance_warning": Decimal(result["cash_krw"]) < 0,
        }

    @app.get("/api/risk/status")
    def risk():
        return engine().risk()

    @app.get("/api/lab/overview")
    def lab_overview():
        with store.connect() as conn:
            datasets = [
                {k: r[k] for k in ("id", "symbol", "created_at", "source")}
                for r in conn.execute(
                    "SELECT * FROM lab_datasets ORDER BY created_at DESC LIMIT 20"
                )
            ]
            paper = [
                {**dict(r), "position": json.loads(r["position"])}
                for r in conn.execute("SELECT * FROM paper_accounts")
            ]
            jobs_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id,status,error,created_at FROM lab_jobs ORDER BY created_at DESC LIMIT 10"
                )
            ]
        return {
            "versions": engine().lab.versions(),
            "active_version": engine().lab.active(),
            "datasets": datasets,
            "reports": [
                {
                    **r,
                    "training": {
                        k: v
                        for k, v in r["training"].items()
                        if k not in ("trades", "equity_curve")
                    },
                    "validation": {
                        k: v
                        for k, v in r["validation"].items()
                        if k not in ("trades", "equity_curve")
                    },
                }
                for r in engine().lab.reports()
            ],
            "paper_accounts": paper,
            "jobs": jobs_rows,
            "paper_initial_capital": "150000",
            "manual_initial_capital": store.settings()["initial_capital_krw"],
            "comparison": engine().lab.compare(),
            "automatic_promotion": False,
        }

    @app.post("/api/lab/versions")
    async def add_version(request: Request):
        data = await body(request)
        return {"id": engine().lab.add_version(data["kind"], data["params"])}

    @app.post("/api/lab/datasets")
    async def dataset(request: Request):
        data = await body(request)
        symbol = data.get("symbol", "")
        if not re.fullmatch(r"KRW-[A-Z0-9]+", symbol):
            raise ValueError("invalid symbol")
        bars = market().book.load(symbol, limit=5000)
        chunks: list[list[dict]] = []
        current: list[dict] = []
        for b in bars:
            if not b.get("complete") or not b.get("closed"):
                continue
            if current and b["start"] - current[-1]["start"] != 60:
                if len(current) >= 40:
                    chunks.append(current)
                current = []
            current.append(b)
        if len(current) >= 40:
            chunks.append(current)
        if not chunks:
            raise ValueError("40개 이상의 연속 완료 1분봉이 없습니다.")
        chosen = max(chunks, key=len)
        return {
            "id": engine().lab.dataset(symbol, chosen),
            "candles_count": len(chosen),
        }

    async def job(identifier, data):
        async with semaphore:
            with store.connect() as conn:
                conn.execute(
                    "UPDATE lab_jobs SET status='RUNNING' WHERE id=?", (identifier,)
                )
            try:
                if data.get("operation") == "history":
                    symbol = data.get("symbol", "")
                    pages = data.get("pages", 5)
                    if (
                        not re.fullmatch(r"KRW-[A-Z0-9]+", symbol)
                        or type(pages) is not int
                        or not 1 <= pages <= 25
                    ):
                        raise ValueError("invalid history request")
                    cursor = None
                    loaded = 0
                    for _ in range(pages):
                        query = {"market": symbol, "count": 200}
                        if cursor:
                            query["to"] = cursor
                        raw = await market().request("/v1/candles/minutes/1", query)
                        if not raw:
                            break
                        loaded += len(
                            market().book.seed(
                                symbol, raw, datetime.now(UTC).timestamp()
                            )
                        )
                        oldest = min(row["candle_date_time_utc"] for row in raw)
                        cursor = (
                            datetime.fromisoformat(oldest)
                            .replace(tzinfo=UTC)
                            .astimezone(ZoneInfo("Asia/Seoul"))
                            .strftime("%Y-%m-%dT%H:%M:%S")
                        )
                    report = {
                        "operation": "history",
                        "symbol": symbol,
                        "loaded": loaded,
                        "source": "bithumb_public",
                    }
                else:
                    report = await asyncio.to_thread(
                        engine().lab.evaluate,
                        data["version_id"],
                        data["dataset_id"],
                        data.get("fee_rate", "0.0004"),
                        data.get("slippage", "0.001"),
                        data.get("grid"),
                    )
                with store.connect() as conn:
                    conn.execute(
                        "UPDATE lab_jobs SET status='DONE',result=? WHERE id=?",
                        (json.dumps(report), identifier),
                    )
            except Exception as error:
                with store.connect() as conn:
                    conn.execute(
                        "UPDATE lab_jobs SET status='FAILED',error=? WHERE id=?",
                        (decimal_text(error), identifier),
                    )

    @app.post("/api/lab/runs")
    async def lab_run(request: Request):
        data = await body(request)
        if len(jobs) >= 5:
            raise HTTPException(429, "lab queue full")
        identifier = decimal_text(uuid4())
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO lab_jobs VALUES (?,?,?,?,?,?)",
                (
                    identifier,
                    "QUEUED",
                    json.dumps(data),
                    None,
                    None,
                    datetime.now(UTC).isoformat(),
                ),
            )
        task = asyncio.create_task(job(identifier, data))
        jobs.add(task)
        task.add_done_callback(jobs.discard)
        return {"job_id": identifier, "status": "QUEUED"}

    @app.get("/api/lab/jobs/{identifier}")
    def lab_job(identifier: str):
        with store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM lab_jobs WHERE id=?", (identifier,)
            ).fetchone()
        if not row:
            raise HTTPException(404, "job not found")
        return {
            **dict(row),
            "result": json.loads(row["result"]) if row["result"] else None,
        }

    @app.post("/api/lab/promote")
    async def promote(request: Request):
        data = await body(request)
        return {
            "active_version": engine().lab.promote(
                data["version_id"], data["report_id"], data.get("approval")
            )
        }

    @app.post("/api/lab/pause")
    async def pause(request: Request):
        await body(request)
        with store.connect() as conn:
            conn.execute("DELETE FROM strategy_state WHERE key='active_version'")
            store.audit(conn, "user_paused_live_signals", {})
        return {"active_version": None}

    @app.get("/api/reversion/config")
    def get_reversion_config():
        return engine().reversion.config()

    @app.patch("/api/reversion/config")
    async def patch_reversion_config(request: Request):
        data = await body(request)
        try:
            return engine().reversion.update_config(data)
        except (ValueError, InvalidOperation) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/trading/exit-policy")
    def get_exit_policy():
        return engine().reversion.exit_policy()

    @app.put("/api/trading/exit-policy")
    async def put_exit_policy(request: Request):
        data = await body(request)
        try:
            return engine().reversion.update_exit_policy(data)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/trading/positions/{position_id}/exit-state")
    def get_position_exit_state(position_id: str):
        state = engine().reversion.get_exit_state(position_id)
        if not state:
            raise HTTPException(status_code=404, detail="포지션을 찾을 수 없습니다.")
        return state

    @app.get("/api/trading/exit-events")
    def get_exit_events(positionId: str | None = None, limit: int = 50):
        return {
            "items": engine().reversion.get_exit_events(
                position_id=positionId, limit=max(1, min(limit, 200))
            )
        }

    @app.get("/api/trading/exit-comparison")
    def get_exit_comparison():
        return engine().reversion.get_exit_comparison()

    @app.get("/api/admin/audit-logs")
    def get_admin_audit_logs(limit: int = 50):
        lim = max(1, min(limit, 200))
        with store.identity_connect() as conn:
            rows = [
                {
                    "id": r["id"],
                    "type": r["type"],
                    "details": (
                        r["details_json"]
                        if isinstance(r["details_json"], (dict, list))
                        else json.loads(r["details_json"])
                    ),
                    "created_at": str(r["created_at"]),
                }
                for r in conn.execute(
                    "SELECT id, type, details_json, created_at FROM system_events ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            ]
        return {"items": rows}

    @app.get("/api/admin/sessions")
    def get_admin_sessions(request: Request):
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        return {"items": app.state.admin_auth.list_sessions(token)}

    @app.post("/api/admin/sessions/revoke-others")
    async def revoke_admin_other_sessions(request: Request):
        await body(request)
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        revoked = app.state.admin_auth.revoke_other_sessions(token)
        return {"revoked": revoked}

    @app.get("/api/admin/members")
    def get_admin_members(limit: int = 100):
        lim = max(1, min(limit, 500))
        with store.identity_connect() as conn:
            users = conn.execute(
                "SELECT id, email, role, mfa_enabled, created_at FROM users ORDER BY created_at DESC LIMIT ?",
                (lim,),
            ).fetchall()
            cred_rows = conn.execute(
                "SELECT user_id, exchange FROM user_exchange_credentials"
            ).fetchall()
        by_user: dict[str, list[str]] = {}
        for cr in cred_rows:
            by_user.setdefault(cr["user_id"], []).append(cr["exchange"])
        items = [
            {
                "id": u["id"],
                "email": u["email"],
                "role": u["role"],
                "mfa_enabled": bool(u["mfa_enabled"]),
                "exchanges": sorted(set(by_user.get(u["id"], []))),
                "credentials_count": len(by_user.get(u["id"], [])),
                "created_at": u["created_at"],
            }
            for u in users
        ]
        return {"items": items}

    @app.get("/api/admin/pg-migration/preview")
    def get_pg_migration_preview():
        from .pg_migration import generate_pg_ddl, inspect_sqlite_counts

        return {
            "counts": inspect_sqlite_counts(store),
            "ddl_preview": generate_pg_ddl(),
        }

    @app.get("/api/admin/pg-migration/status")
    def get_pg_migration_status():
        from .pg_migration import check_pg_connection_and_parity

        return check_pg_connection_and_parity(store)

    @app.get("/api/admin/system/memory")
    def get_admin_system_memory():
        import gc
        import resource
        import sys
        import threading

        proc_status: dict[str, str] = {}
        try:
            with open("/proc/self/status", encoding="utf-8") as fh:
                for line in fh:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        proc_status[k.strip()] = v.strip()
        except OSError:
            pass

        def _kb_to_mb(key: str) -> float | None:
            raw = proc_status.get(key)
            if not raw:
                return None
            parts = raw.split()
            try:
                return round(int(parts[0]) / 1024, 2)
            except ValueError:
                return None

        rss_mb = _kb_to_mb("VmRSS")
        if rss_mb is None:
            ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_mb = round(ru / (1048576 if sys.platform == "darwin" else 1024), 2)

        m = market()
        return {
            "vm_rss_mb": rss_mb,
            "vm_hwm_mb": _kb_to_mb("VmHWM"),
            "vm_swap_mb": _kb_to_mb("VmSwap"),
            "threads": int(proc_status["Threads"]) if "Threads" in proc_status else threading.active_count(),
            "trade_queue_size": m.trade_queue.qsize(),
            "seen_events_count": len(m.rolling.seen),
            "detail_cache_count": len(m.detail_cache),
            "latest_symbols_count": len(m.latest),
            "universe_count": len(m.universe),
            "gc_counts": list(gc.get_count()),
            "postgres_identity_enabled": store.is_postgres_enabled(),
        }

    @app.post("/api/admin/system/prune-archive")
    async def prune_admin_archive(request: Request):
        data = await body(request)
        days = int(data.get("retention_days") or 7)
        res = await asyncio.to_thread(store.prune_old_market_data, days)
        store.audit_event("archive_pruned", res)
        return res

    @app.post("/api/admin/pg-migration/apply")
    async def apply_pg_migration(request: Request):
        await body(request)
        from .pg_migration import apply_sqlite_to_pg

        res = apply_sqlite_to_pg(store)
        if not res.get("applied"):
            raise HTTPException(status_code=400, detail=res.get("error") or "PostgreSQL 이관 실패")
        store.audit_event("pg_migration_applied", {"counts": res.get("exported_counts", {})})
        return res

    @app.get("/api/admin/pg-migration/export")
    def export_pg_migration_sql():
        from .pg_migration import export_sqlite_to_pg_sql

        sql_text, counts = export_sqlite_to_pg_sql(store)
        store.audit_event("pg_migration_exported", {"counts": counts})
        return Response(
            content=sql_text.encode("utf-8"),
            media_type="application/sql; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="bsb-pg-migration.sql"'},
        )

    @app.post("/api/admin/strategy-reports/preview")
    async def preview_strategy_report(request: Request):
        data = await body(request)
        return app.state.report_builder.preview(data)

    @app.post("/api/admin/strategy-reports")
    async def create_strategy_report(request: Request):
        data = await body(request)
        try:
            return app.state.report_builder.create_report(data)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/admin/strategy-reports")
    def list_strategy_reports(limit: int = 20):
        return {"items": app.state.report_builder.list_reports(limit=max(1, min(limit, 100)))}

    @app.get("/api/admin/strategy-reports/{report_id}")
    def get_strategy_report(report_id: str):
        report = app.state.report_builder.get_report(report_id)
        if not report:
            raise HTTPException(status_code=404, detail="리포트를 찾을 수 없습니다.")
        return report

    @app.get("/api/admin/strategy-reports/{report_id}/download")
    def download_strategy_report(report_id: str):
        zip_path = app.state.report_builder.get_zip_path(report_id)
        if not zip_path:
            raise HTTPException(status_code=404, detail="만료되었거나 존재하지 않는 리포트입니다.")
        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            filename=f"bsb-strategy-report-{report_id[:12]}.zip",
        )

    @app.post("/api/admin/strategy-comparisons")
    async def compare_strategies(request: Request):
        await body(request)
        return engine().reversion.get_exit_comparison()

    @app.post("/api/admin/strategy-proposals/preview")
    async def preview_strategy_proposal(request: Request):
        data = await body(request)
        try:
            return app.state.report_builder.preview_proposal(data)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post("/api/analytics/sync")
    async def analytics_sync_trigger(request: Request):
        data = await body(request)
        res = await app.state.analytics_sync.sync_history(
            start_iso=data.get("start_iso"), end_iso=data.get("end_iso")
        )
        app.state.analytics_ledger.recalculate()
        return res

    @app.get("/api/analytics/sync/status")
    def analytics_sync_status():
        return app.state.analytics_sync.status()

    @app.post("/api/analytics/import")
    async def analytics_import(request: Request):
        import base64

        data = await body(request)
        filename = str(data.get("filename") or "import.csv")
        b64 = str(data.get("content_base64") or "")
        if not b64:
            raise HTTPException(status_code=400, detail="파일 내용이 비어 있습니다.")
        try:
            raw = base64.b64decode(b64, validate=True)
            res = app.state.analytics_sync.import_file(
                filename, raw, preview_only=bool(data.get("preview_only", False))
            )
            if not res.get("preview"):
                app.state.analytics_ledger.recalculate()
            return res
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    def _analytics_filters(request: Request) -> dict:
        q = request.query_params
        return {
            "period": q.get("period", "all"),
            "start_kst": q.get("start_kst"),
            "end_kst": q.get("end_kst"),
            "market": q.get("market", "ALL"),
            "origin": q.get("origin", "ALL"),
            "strategy": q.get("strategy", "ALL"),
            "outcome": q.get("outcome", "ALL"),
            "mode": q.get("mode", "LIVE"),
        }

    @app.get("/api/analytics/summary")
    def analytics_summary(request: Request):
        return app.state.analytics_ledger.query_analytics(_analytics_filters(request))

    @app.get("/api/analytics/trades")
    def analytics_trades(request: Request, page: int = 1, page_size: int = 50):
        data = app.state.analytics_ledger.query_analytics(_analytics_filters(request))
        items = data["trades"]
        total = len(items)
        start = max(0, (page - 1) * page_size)
        return {
            "items": items[start : start + page_size],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @app.get("/api/analytics/trades/{trade_id}")
    def analytics_trade_detail(trade_id: str):
        with store.connect() as conn:
            lot = conn.execute(
                "SELECT * FROM trade_lot_allocations WHERE id=?", (trade_id,)
            ).fetchone()
            if not lot:
                raise HTTPException(status_code=404, detail="거래를 찾을 수 없습니다.")
            d = dict(lot)
            buy_fill = conn.execute(
                "SELECT * FROM exchange_fills WHERE id=?", (d["buy_fill_id"],)
            ).fetchone()
            sell_fill = conn.execute(
                "SELECT * FROM exchange_fills WHERE id=?", (d["sell_fill_id"],)
            ).fetchone()
        return {
            "lot": d,
            "buy_fill": dict(buy_fill) if buy_fill else None,
            "sell_fill": dict(sell_fill) if sell_fill else None,
        }

    @app.get("/api/analytics/performance")
    def analytics_performance(request: Request):
        return app.state.analytics_ledger.query_analytics(_analytics_filters(request))["charts"]

    @app.get("/api/analytics/strategies")
    def analytics_strategies(request: Request):
        data = app.state.analytics_ledger.query_analytics(_analytics_filters(request))
        return {
            "by_strategy": data["charts"]["by_strategy"],
            "by_origin": data["charts"]["by_origin"],
            "reversion_comparison": engine().reversion.get_exit_comparison(),
        }

    @app.get("/api/analytics/risk")
    def analytics_risk(request: Request):
        data = app.state.analytics_ledger.query_analytics(_analytics_filters(request))
        return {"summary": data["summary"], "issues": data["issues"]}

    @app.get("/api/analytics/reconciliation")
    def analytics_reconciliation():
        with store.connect() as conn:
            issues = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM analytics_reconciliation_issues ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            ]
        return {"items": issues}

    @app.post("/api/analytics/reconciliation/{issue_id}/resolve")
    async def analytics_resolve_issue(issue_id: str, request: Request):
        data = await body(request)
        return app.state.analytics_ledger.resolve_issue(
            issue_id, str(data.get("resolution") or "RESOLVED")
        )

    @app.post("/api/analytics/baseline")
    async def analytics_set_baseline(request: Request):
        data = await body(request)
        try:
            return app.state.analytics_ledger.set_baseline(
                str(data.get("account_id") or "default"),
                str(data.get("market") or ""),
                str(data.get("initial_quantity") or "0"),
                str(data.get("avg_cost_krw") or "0"),
                str(data.get("note") or ""),
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post("/api/analytics/recalculate")
    async def analytics_recalculate(request: Request):
        await body(request)
        return app.state.analytics_ledger.recalculate()

    @app.get("/api/analytics/export")
    def analytics_export(request: Request, format: str = "csv"):
        content, media_type, filename = app.state.analytics_ledger.export_data(
            format, _analytics_filters(request)
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _current_user(request: Request) -> tuple[str, str]:
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        admin_user = app.state.admin_auth.validate(token)
        if admin_user:
            return "admin", "ADMIN"
        sess = app.state.identity.validate_session(token)
        if sess:
            return sess["user_id"], sess["role"]
        raise HTTPException(status_code=401, detail="인증이 필요합니다.")

    @app.post("/api/auth/register")
    async def auth_register(request: Request):
        data = await body(request)
        try:
            return app.state.identity.register_member(
                str(data.get("email") or ""), str(data.get("password") or "")
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post("/api/auth/login")
    async def auth_login(request: Request):
        data = await body(request)
        ip = request.client.host if request.client else "unknown"
        uname = str(data.get("username") or "")
        pwd = str(data.get("password") or "")
        totp = str(data.get("totp_code") or "")

        token, status_code, message = app.state.admin_auth.login(uname, pwd, ip=ip)
        if token:
            if app.state.identity.is_mfa_enabled("admin") and not app.state.identity.verify_user_mfa("admin", totp):
                app.state.admin_auth.logout(token, ip=ip)
                raise HTTPException(status_code=401, detail="운영자 2단계 인증(TOTP) 코드가 필요합니다.")
            return {"authenticated": True, "username": uname, "role": "ADMIN", "token": token}

        if status_code == 429:
            raise HTTPException(status_code=429, detail=message)

        member, m_status, m_msg = app.state.identity.authenticate_member(uname, pwd, totp=totp, ip=ip)
        if member:
            return {
                "authenticated": True,
                "username": member["username"],
                "role": member["role"],
                "token": member["token"],
            }
        raise HTTPException(status_code=401, detail=m_msg if "@" in uname else message)

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request):
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        ip = request.client.host if request.client else "unknown"
        app.state.admin_auth.logout(token, ip=ip)
        app.state.identity.revoke_session(token)
        return {"authenticated": False}

    @app.get("/api/auth/session")
    def auth_session(request: Request):
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        user = app.state.admin_auth.validate(token)
        if user:
            return {
                "authenticated": True,
                "username": user,
                "role": "ADMIN",
                "mfa_enabled": app.state.identity.is_mfa_enabled("admin"),
            }
        sess = app.state.identity.validate_session(token)
        if sess:
            return {
                "authenticated": True,
                "username": sess["username"],
                "role": sess["role"],
                "mfa_enabled": app.state.identity.is_mfa_enabled(sess["user_id"]),
            }
        return {"authenticated": False, "username": None, "role": None, "mfa_enabled": False}

    @app.post("/api/auth/mfa/setup")
    async def auth_mfa_setup(request: Request):
        await body(request)
        uid, _ = _current_user(request)
        return app.state.identity.setup_mfa(uid)

    @app.post("/api/auth/mfa/enable")
    async def auth_mfa_enable(request: Request):
        data = await body(request)
        uid, _ = _current_user(request)
        if not app.state.identity.enable_mfa(uid, str(data.get("code") or "")):
            raise HTTPException(status_code=400, detail="유효하지 않은 TOTP 코드입니다.")
        return {"mfa_enabled": True}

    @app.post("/api/auth/mfa/disable")
    async def auth_mfa_disable(request: Request):
        data = await body(request)
        uid, _ = _current_user(request)
        if not app.state.identity.disable_mfa(uid, str(data.get("code") or "")):
            raise HTTPException(status_code=400, detail="유효하지 않은 TOTP 코드입니다.")
        store.audit_event("mfa_disabled", {"user_id": uid})
        return {"mfa_enabled": False}

    @app.get("/api/member/credentials")
    def member_list_credentials(request: Request):
        uid, _ = _current_user(request)
        return {"items": app.state.identity.list_credentials(uid)}

    @app.post("/api/member/credentials")
    async def member_save_credential(request: Request):
        data = await body(request)
        uid, _ = _current_user(request)
        try:
            return app.state.identity.save_credential(
                uid,
                str(data.get("exchange") or "BITHUMB"),
                str(data.get("label") or ""),
                str(data.get("access_key") or ""),
                str(data.get("secret_key") or ""),
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.delete("/api/member/credentials/{cred_id}")
    def member_delete_credential(cred_id: str, request: Request):
        uid, _ = _current_user(request)
        if not app.state.identity.delete_credential(uid, cred_id):
            raise HTTPException(status_code=404, detail="키를 찾을 수 없습니다.")
        return {"deleted": True}

    def _insert_member_exchange_fills(
        conn,
        exchange_name: str,
        data_source: str,
        member_acc: str,
        orders: list,
    ) -> int:
        inserted = 0
        for o in orders:
            if not isinstance(o, dict):
                continue
            ex_oid = str(o.get("uuid") or "")
            exec_vol = Decimal(str(o.get("executed_volume") or "0"))
            if not ex_oid or exec_vol <= 0:
                continue
            side = "BUY" if str(o.get("side", "")).lower() in ("bid", "buy") else "SELL"
            price = Decimal(str(o.get("price") or "0"))
            funds = Decimal(str(o.get("executed_funds") or (price * exec_vol)))
            fee = Decimal(str(o.get("paid_fee") or "0"))
            fill_price = price if price > 0 else (funds / exec_vol if exec_vol > 0 else Decimal("0"))
            conn.execute(
                """INSERT OR IGNORE INTO exchange_fills
                (id,exchange,account_id,exchange_fill_id,exchange_order_id,client_order_id,market,side,fill_price,fill_quantity,fill_amount,fee_amount,fee_currency,fee_krw_equiv,fee_eval_note,execution_origin,data_source,source_hash,filled_at,raw_payload)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    uuid4().hex,
                    exchange_name,
                    member_acc,
                    ex_oid,
                    ex_oid,
                    o.get("client_order_id"),
                    o.get("market", ""),
                    side,
                    str(fill_price),
                    str(exec_vol),
                    str(funds),
                    str(fee),
                    "KRW",
                    str(fee),
                    "member_sync",
                    "MANUAL",
                    data_source,
                    None,
                    o.get("created_at") or now(),
                    json.dumps({"uuid": ex_oid}),
                ),
            )
            inserted += conn.execute("SELECT changes()").fetchone()[0]
        return inserted

    async def _sync_member_uid(uid: str) -> dict | None:
        bithumb_pair = app.state.identity.get_decrypted_credential(uid, "BITHUMB")
        upbit_pair = app.state.identity.get_decrypted_credential(uid, "UPBIT")
        if not bithumb_pair and not upbit_pair:
            return None
        member_acc = f"member:{uid}"
        inserted_fills = 0
        accounts_count = 0
        sync_errors: list[str] = []
        with store.connect() as conn:
            conn.execute("DELETE FROM private_accounts WHERE account_id=?", (member_acc,))

        if bithumb_pair:
            from .private_auth import Credentials
            from .private_client import PrivateClient

            client = PrivateClient(Credentials(bithumb_pair[0], bithumb_pair[1]))
            try:
                accounts = await client.get("/v1/accounts")
                if isinstance(accounts, list):
                    accounts_count += len(accounts)
                    with store.connect() as conn:
                        for acc in accounts:
                            conn.execute(
                                "INSERT OR REPLACE INTO private_accounts VALUES (?,?,?,?,?,?,?)",
                                (
                                    member_acc,
                                    str(acc.get("currency") or ""),
                                    str(acc.get("balance") or "0"),
                                    str(acc.get("locked") or "0"),
                                    str(acc.get("avg_buy_price") or "0"),
                                    str(acc.get("unit_currency") or "KRW"),
                                    now(),
                                ),
                            )
                orders = await client.get("/v1/orders", {"states[]": "done", "page": 1, "limit": 50, "order_by": "desc"})
                if isinstance(orders, list):
                    with store.identity_connect() as conn:
                        inserted_fills += _insert_member_exchange_fills(
                            conn, "bithumb", "BITHUMB_API", member_acc, orders
                        )
            except Exception as exc:
                sync_errors.append(f"BITHUMB: {exc}")
            finally:
                await client.close()

        if upbit_pair:
            import hashlib
            from urllib.parse import urlencode

            import httpx
            import jwt as pyjwt

            up_token = pyjwt.encode({"access_key": upbit_pair[0], "nonce": str(uuid4())}, upbit_pair[1], algorithm="HS256")
            order_params = [("states[]", "done"), ("limit", "50"), ("order_by", "desc")]
            query_string = urlencode(order_params)
            qhash = hashlib.sha512(query_string.encode("utf-8")).hexdigest()
            orders_token = pyjwt.encode(
                {
                    "access_key": upbit_pair[0],
                    "nonce": str(uuid4()),
                    "query_hash": qhash,
                    "query_hash_alg": "SHA512",
                },
                upbit_pair[1],
                algorithm="HS256",
            )
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as uclient:
                    ures = await uclient.get(
                        "https://api.upbit.com/v1/accounts",
                        headers={"Authorization": f"Bearer {up_token}"},
                    )
                    if ures.status_code == 200 and isinstance(ures.json(), list):
                        u_accounts = ures.json()
                        accounts_count += len(u_accounts)
                        with store.connect() as conn:
                            for acc in u_accounts:
                                conn.execute(
                                    "INSERT OR REPLACE INTO private_accounts VALUES (?,?,?,?,?,?,?)",
                                    (
                                        member_acc,
                                        f"UPBIT:{acc.get('currency', '')}",
                                        str(acc.get("balance") or "0"),
                                        str(acc.get("locked") or "0"),
                                        str(acc.get("avg_buy_price") or "0"),
                                        str(acc.get("unit_currency") or "KRW"),
                                        now(),
                                    ),
                                )
                    else:
                        sync_errors.append(f"UPBIT 잔고 조회 실패 (HTTP {ures.status_code})")
                    ores = await uclient.get(
                        f"https://api.upbit.com/v1/orders/closed?{query_string}",
                        headers={"Authorization": f"Bearer {orders_token}"},
                    )
                    if ores.status_code == 200 and isinstance(ores.json(), list):
                        with store.identity_connect() as conn:
                            inserted_fills += _insert_member_exchange_fills(
                                conn, "upbit", "UPBIT_API", member_acc, ores.json()
                            )
                    else:
                        sync_errors.append(f"UPBIT 주문 조회 실패 (HTTP {ores.status_code})")
            except Exception as exc:
                sync_errors.append(f"UPBIT: {exc}")

        app.state.analytics_ledger.recalculate(member_acc)
        return {
            "synced": True,
            "accounts_count": accounts_count,
            "inserted_fills": inserted_fills,
            "errors": sync_errors,
        }

    @app.post("/api/member/sync")
    async def member_sync(request: Request):
        await body(request)
        uid, _ = _current_user(request)
        result = await _sync_member_uid(uid)
        if result is None:
            raise HTTPException(status_code=400, detail="저장된 BITHUMB 또는 UPBIT API 키가 없습니다.")
        return result

    @app.get("/api/member/analytics")
    def member_analytics(request: Request, exchange: str = "ALL", period: str = "all", market: str = "ALL"):
        uid, _ = _current_user(request)
        return app.state.analytics_ledger.query_analytics(
            {"mode": "LIVE", "period": period, "market": market, "account_id": f"member:{uid}", "exchange": exchange}
        )

    def _normalize_open_order(exchange_name: str, o: dict) -> dict:
        return {
            "exchange": exchange_name,
            "uuid": str(o.get("uuid") or ""),
            "market": str(o.get("market") or ""),
            "side": "BUY" if str(o.get("side", "")).lower() in ("bid", "buy") else "SELL",
            "ord_type": str(o.get("ord_type") or "limit"),
            "price": str(o.get("price") or "0"),
            "volume": str(o.get("volume") or "0"),
            "remaining_volume": str(o.get("remaining_volume") or o.get("volume") or "0"),
            "created_at": str(o.get("created_at") or ""),
        }

    @app.get("/api/member/open-orders")
    async def member_open_orders(request: Request):
        uid, _ = _current_user(request)
        bithumb_pair = app.state.identity.get_decrypted_credential(uid, "BITHUMB")
        upbit_pair = app.state.identity.get_decrypted_credential(uid, "UPBIT")
        items: list[dict] = []
        errors: list[str] = []

        if bithumb_pair:
            from .private_auth import Credentials
            from .private_client import PrivateClient

            client = PrivateClient(Credentials(bithumb_pair[0], bithumb_pair[1]))
            try:
                orders = await client.get("/v1/orders", {"states[]": "wait", "page": 1, "limit": 50, "order_by": "desc"})
                if isinstance(orders, list):
                    items.extend(_normalize_open_order("BITHUMB", o) for o in orders if isinstance(o, dict))
            except Exception as exc:
                errors.append(f"BITHUMB: {exc}")
            finally:
                await client.close()

        if upbit_pair:
            import hashlib
            from urllib.parse import urlencode

            import httpx
            import jwt as pyjwt

            query_string = urlencode([("states[]", "wait"), ("limit", "50"), ("order_by", "desc")])
            qhash = hashlib.sha512(query_string.encode("utf-8")).hexdigest()
            token = pyjwt.encode(
                {
                    "access_key": upbit_pair[0],
                    "nonce": str(uuid4()),
                    "query_hash": qhash,
                    "query_hash_alg": "SHA512",
                },
                upbit_pair[1],
                algorithm="HS256",
            )
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as uclient:
                    res = await uclient.get(
                        f"https://api.upbit.com/v1/orders/open?{query_string}",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if res.status_code == 200 and isinstance(res.json(), list):
                        items.extend(_normalize_open_order("UPBIT", o) for o in res.json() if isinstance(o, dict))
                    else:
                        errors.append(f"UPBIT 미체결 조회 실패 (HTTP {res.status_code})")
            except Exception as exc:
                errors.append(f"UPBIT: {exc}")

        return {"items": items, "errors": errors}

    @app.delete("/api/member/open-orders/{exchange}/{order_uuid}")
    async def member_cancel_open_order(request: Request, exchange: str, order_uuid: str):
        uid, _ = _current_user(request)
        ex = exchange.strip().upper()
        if ex not in ("BITHUMB", "UPBIT"):
            raise HTTPException(status_code=400, detail="지원하지 않는 거래소입니다.")
        pair = app.state.identity.get_decrypted_credential(uid, ex)
        if not pair:
            raise HTTPException(status_code=404, detail=f"{ex} API 키가 등록되어 있지 않습니다.")

        if ex == "BITHUMB":
            from .private_auth import Credentials, serialize
            from .private_client import BASE, PrivateClient

            client = PrivateClient(Credentials(pair[0], pair[1]))
            try:
                query = serialize({"uuid": order_uuid})
                token = client.auth.token(query)
                res = await client.http.delete(
                    f"{BASE}/v1/order?{query}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            finally:
                await client.close()
            if not (200 <= res.status_code < 300):
                raise HTTPException(status_code=400, detail=f"BITHUMB 주문 취소 실패 (HTTP {res.status_code})")
        else:
            import hashlib
            from urllib.parse import urlencode

            import httpx
            import jwt as pyjwt

            query_string = urlencode([("uuid", order_uuid)])
            qhash = hashlib.sha512(query_string.encode("utf-8")).hexdigest()
            token = pyjwt.encode(
                {
                    "access_key": pair[0],
                    "nonce": str(uuid4()),
                    "query_hash": qhash,
                    "query_hash_alg": "SHA512",
                },
                pair[1],
                algorithm="HS256",
            )
            async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as uclient:
                res = await uclient.delete(
                    f"https://api.upbit.com/v1/order?{query_string}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            if not (200 <= res.status_code < 300):
                raise HTTPException(status_code=400, detail=f"UPBIT 주문 취소 실패 (HTTP {res.status_code})")

        store.audit_event("member_open_order_canceled", {"user_id": uid, "exchange": ex, "uuid": order_uuid})
        return {"canceled": True, "exchange": ex, "uuid": order_uuid}

    @app.post("/api/member/orders")
    async def member_submit_order(request: Request):
        uid, _ = _current_user(request)
        payload = await body(request)
        if not payload.get("confirm"):
            raise HTTPException(status_code=400, detail="실제 주문 실행 확인(confirm)이 필요합니다.")

        ex = str(payload.get("exchange") or "").strip().upper()
        if ex not in ("BITHUMB", "UPBIT"):
            raise HTTPException(status_code=400, detail="지원하지 않는 거래소입니다.")
        pair = app.state.identity.get_decrypted_credential(uid, ex)
        if not pair:
            raise HTTPException(status_code=404, detail=f"{ex} API 키가 등록되어 있지 않습니다.")

        raw_market = str(payload.get("market") or "").strip().upper()
        if not raw_market:
            raise HTTPException(status_code=400, detail="마켓(예: KRW-BTC)을 입력하세요.")
        market_code = raw_market if "-" in raw_market else f"KRW-{raw_market}"

        side_in = str(payload.get("side") or "").strip().upper()
        if side_in not in ("BUY", "SELL"):
            raise HTTPException(status_code=400, detail="주문 구분은 BUY 또는 SELL이어야 합니다.")
        ex_side = "bid" if side_in == "BUY" else "ask"

        ord_type_in = str(payload.get("ord_type") or "limit").strip().lower()
        if ord_type_in not in ("limit", "market"):
            raise HTTPException(status_code=400, detail="주문 유형은 limit 또는 market이어야 합니다.")

        from decimal import Decimal, InvalidOperation

        def _pos_dec(val, label: str) -> Decimal:
            try:
                d = Decimal(str(val or "").strip())
            except InvalidOperation:
                raise HTTPException(status_code=400, detail=f"올바른 {label} 값을 입력하세요.") from None
            if d <= 0:
                raise HTTPException(status_code=400, detail=f"{label}은(는) 0보다 커야 합니다.")
            return d

        client_oid = f"bsbm-{uuid4().hex[:16]}"
        order_params: dict[str, str] = {"market": market_code, "side": ex_side}

        if ord_type_in == "limit":
            price_d = _pos_dec(payload.get("price"), "주문 가격")
            vol_d = _pos_dec(payload.get("volume"), "주문 수량")
            if price_d * vol_d < Decimal("5000"):
                raise HTTPException(status_code=400, detail="최소 주문 금액은 5,000원 이상이어야 합니다.")
            order_params["price"] = format(price_d.normalize(), "f")
            order_params["volume"] = format(vol_d.normalize(), "f")
            ex_ord_type = "limit"
        elif side_in == "BUY":
            price_d = _pos_dec(payload.get("price"), "주문 총액(원)")
            if price_d < Decimal("5000"):
                raise HTTPException(status_code=400, detail="시장가 매수 최소 금액은 5,000원 이상이어야 합니다.")
            order_params["price"] = format(price_d.normalize(), "f")
            ex_ord_type = "price"
        else:
            vol_d = _pos_dec(payload.get("volume"), "주문 수량")
            order_params["volume"] = format(vol_d.normalize(), "f")
            ex_ord_type = "market"

        if ex == "BITHUMB":
            from .private_auth import Credentials, serialize
            from .private_client import BASE, PrivateClient

            order_params["order_type"] = ex_ord_type
            order_params["client_order_id"] = client_oid
            client = PrivateClient(Credentials(pair[0], pair[1]))
            try:
                token = client.auth.token(serialize(order_params))
                res = await client.http.post(
                    f"{BASE}/v2/orders",
                    json=order_params,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            finally:
                await client.close()
            if res.status_code not in (200, 201):
                detail_msg = res.text[:200]
                try:
                    detail_msg = res.json().get("error", {}).get("message") or detail_msg
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail=f"BITHUMB 주문 실패 (HTTP {res.status_code}): {detail_msg}")
            resp_data = res.json() if res.text else {}
            order_id = str(resp_data.get("order_id") or resp_data.get("uuid") or client_oid)
        else:
            import hashlib
            from urllib.parse import urlencode

            import httpx
            import jwt as pyjwt

            order_params["ord_type"] = ex_ord_type
            order_params["identifier"] = client_oid
            query_string = urlencode(list(order_params.items()))
            qhash = hashlib.sha512(query_string.encode("utf-8")).hexdigest()
            token = pyjwt.encode(
                {
                    "access_key": pair[0],
                    "nonce": str(uuid4()),
                    "query_hash": qhash,
                    "query_hash_alg": "SHA512",
                },
                pair[1],
                algorithm="HS256",
            )
            async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as uclient:
                res = await uclient.post(
                    "https://api.upbit.com/v1/orders",
                    json=order_params,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            if res.status_code not in (200, 201):
                detail_msg = res.text[:200]
                try:
                    detail_msg = res.json().get("error", {}).get("message") or detail_msg
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail=f"UPBIT 주문 실패 (HTTP {res.status_code}): {detail_msg}")
            resp_data = res.json() if res.text else {}
            order_id = str(resp_data.get("uuid") or client_oid)

        store.audit_event(
            "member_manual_order_submitted",
            {"user_id": uid, "exchange": ex, "market": market_code, "side": side_in, "ord_type": ord_type_in, "order_id": order_id},
        )
        return {"submitted": True, "exchange": ex, "market": market_code, "side": side_in, "ord_type": ord_type_in, "order_id": order_id}

    @app.get("/api/member/trades")
    def member_trades(
        request: Request, page: int = 1, page_size: int = 20, exchange: str = "ALL", period: str = "all", market: str = "ALL"
    ):
        uid, _ = _current_user(request)
        data = app.state.analytics_ledger.query_analytics(
            {"mode": "LIVE", "period": period, "market": market, "account_id": f"member:{uid}", "exchange": exchange}
        )
        items = data["trades"]
        total = len(items)
        safe_size = max(1, min(page_size, 100))
        safe_page = max(1, page)
        start = (safe_page - 1) * safe_size
        return {
            "items": items[start : start + safe_size],
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
        }

    @app.get("/api/member/export")
    def member_export(request: Request, format: str = "csv", exchange: str = "ALL", period: str = "all", market: str = "ALL"):
        uid, _ = _current_user(request)
        fmt = format.strip().lower()
        if fmt not in ("csv", "json", "xlsx"):
            fmt = "csv"
        content, media_type, filename = app.state.analytics_ledger.export_data(
            fmt, {"mode": "LIVE", "period": period, "market": market, "account_id": f"member:{uid}", "exchange": exchange}
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="member-{filename}"'},
        )

    @app.post("/api/member/password")
    async def member_change_password(request: Request):
        uid, _ = _current_user(request)
        payload = await body(request)
        ok, err_msg = app.state.identity.change_password(
            uid,
            str(payload.get("current_password") or ""),
            str(payload.get("new_password") or ""),
        )
        if not ok:
            raise HTTPException(status_code=400, detail=err_msg)
        store.audit_event("member_password_changed", {"user_id": uid})
        return {"changed": True}

    @app.get("/api/member/sessions")
    def member_sessions(request: Request):
        uid, _ = _current_user(request)
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        return {"items": app.state.identity.list_active_sessions(uid, token)}

    @app.get("/api/member/audit-logs")
    def member_audit_logs(request: Request, limit: int = 30):
        uid, _ = _current_user(request)
        lim = max(1, min(limit, 100))
        items: list[dict] = []
        with store.identity_connect() as conn:
            rows = conn.execute(
                "SELECT id, type, details_json, created_at FROM system_events WHERE type LIKE 'member_%' OR type LIKE 'user_%' ORDER BY id DESC LIMIT 300"
            ).fetchall()
        for r in rows:
            raw = r["details_json"]
            try:
                details = raw if isinstance(raw, dict) else json.loads(raw)
            except Exception:
                continue
            if not isinstance(details, dict) or details.get("user_id") != uid:
                continue
            items.append(
                {
                    "id": r["id"],
                    "type": r["type"],
                    "details": {k: v for k, v in details.items() if k != "user_id"},
                    "created_at": str(r["created_at"]),
                }
            )
            if len(items) >= lim:
                break
        return {"items": items}

    @app.post("/api/member/sessions/revoke-others")
    async def member_revoke_other_sessions(request: Request):
        await body(request)
        uid, _ = _current_user(request)
        token = request.headers.get("x-bsb-admin-session") or request.cookies.get("bsb_session")
        revoked = app.state.identity.revoke_other_sessions(uid, token)
        return {"revoked": revoked}

    @app.post("/api/member/account/delete")
    async def member_delete_account(request: Request):
        data = await body(request)
        uid, _ = _current_user(request)
        ok, err_msg = app.state.identity.delete_member_account(uid, str(data.get("password") or ""))
        if not ok:
            raise HTTPException(status_code=400, detail=err_msg)
        member_acc = f"member:{uid}"
        with store.connect() as conn:
            conn.execute("DELETE FROM private_accounts WHERE account_id=?", (member_acc,))
            conn.execute("DELETE FROM exchange_fills WHERE account_id=?", (member_acc,))
            conn.execute("DELETE FROM trade_positions WHERE account_id=?", (member_acc,))
            conn.execute("DELETE FROM settings WHERE key=?", (f"member_prefs:{uid}",))
        store.audit_event("member_account_deleted", {"user_id": uid})
        resp = JSONResponse({"deleted": True})
        resp.delete_cookie("bsb_session", path="/")
        return resp

    @app.get("/api/member/accounts")
    def member_accounts(request: Request):
        uid, _ = _current_user(request)
        member_acc = f"member:{uid}"
        with store.connect() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT currency,balance,locked,average_price,unit_currency,updated_at FROM private_accounts WHERE account_id=?",
                    (member_acc,),
                ).fetchall()
            ]
        return {"items": rows}

    def _default_member_prefs() -> dict:
        return {"auto_sync_enabled": False, "auto_sync_interval_sec": 60, "watch_alerts_enabled": False}

    @app.get("/api/member/preferences")
    def member_get_preferences(request: Request):
        uid, _ = _current_user(request)
        prefs = _default_member_prefs()
        with store.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (f"member_prefs:{uid}",)).fetchone()
        if row and row["value"]:
            try:
                loaded = json.loads(row["value"])
                if isinstance(loaded, dict):
                    prefs.update({k: v for k, v in loaded.items() if k in prefs})
            except Exception:
                pass
        return prefs

    @app.put("/api/member/preferences")
    async def member_update_preferences(request: Request):
        uid, _ = _current_user(request)
        payload = await body(request)
        cur = member_get_preferences(request)
        if "auto_sync_enabled" in payload:
            cur["auto_sync_enabled"] = bool(payload["auto_sync_enabled"])
        if "auto_sync_interval_sec" in payload:
            try:
                sec = int(payload["auto_sync_interval_sec"])
            except (TypeError, ValueError):
                sec = 60
            cur["auto_sync_interval_sec"] = sec if sec in (30, 60, 180, 300) else 60
        if "watch_alerts_enabled" in payload:
            cur["watch_alerts_enabled"] = bool(payload["watch_alerts_enabled"])
        with store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES (?,?,?)",
                (f"member_prefs:{uid}", json.dumps(cur), now()),
            )
        return cur

    @app.get("/api/public/exchanges/tickers")
    async def get_public_exchange_tickers(exchange: str = "bithumb", limit: int = 100):
        ex = exchange.strip().lower()
        lim = max(1, min(limit, 200))
        if ex == "upbit":
            return {"exchange": "UPBIT", "items": await app.state.upbit_adapter.fetch_tickers(lim)}
        return {"exchange": "BITHUMB", "items": await app.state.bithumb_adapter.fetch_tickers(lim)}

    @app.get("/api/public/market/summary")
    def get_public_market_summary():
        from .public_api import public_market_summary

        return public_market_summary(market())

    @app.get("/api/public/market/tickers")
    def get_public_market_tickers(limit: int = 100):
        from .public_api import public_market_tickers

        return public_market_tickers(market(), limit=max(1, min(limit, 300)))

    @app.get("/api/public/strategies/overview")
    def get_public_strategies_overview():
        from .public_api import public_strategies_overview

        return public_strategies_overview(engine().reversion)

    @app.get("/api/public/performance/summary")
    def get_public_performance_summary():
        from .public_api import public_performance_summary

        return public_performance_summary(engine().reversion)

    @app.get("/api/public/platform/status")
    def get_public_platform_status():
        from .public_api import public_platform_status

        return public_platform_status(market(), engine())

    @app.websocket("/ws/stream")
    async def stream(ws: WebSocket):
        if ws.headers.get("origin") not in allowed or ws.headers.get("host", "").split(
            ":"
        )[0] not in ("localhost", "127.0.0.1"):
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while True:
                try:
                    await ws.send_json(
                        {
                            "type": "snapshot",
                            "at": datetime.now(UTC).isoformat(),
                            "market": market_status(),
                            "candidates": candidates(),
                            "signals": signals(20),
                            "positions": positions(),
                            "risk": risk(),
                        }
                    )
                except (WebSocketDisconnect, RuntimeError):
                    raise
                except Exception:
                    pass
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    return app


app = create_app()
