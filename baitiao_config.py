"""将付款期数纳入工作台任务配置和京东网页适配器。"""

import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.routing import APIRoute
from pydantic import Field, field_validator, model_validator
from starlette.routing import Mount

from assistant import app as upstream_app
from assistant import engine as upstream_engine
from assistant.models import OrderResult, Status, TaskConfig
from order_history import OrderHistoryJDAdapter
from performance import save_receipt
from timing import order_ref


BAITIAO_PERIODS = (1, 3, 6, 12, 24)


class BaitiaoTaskConfig(TaskConfig):
    """缺省仍按原有扫码方式结算。1 表示所选白条方案不分期。"""

    baitiao_periods: int | None = Field(default=None, strict=True, exclude_if=lambda v: v is None)

    @field_validator("baitiao_periods")
    @classmethod
    def supported_period(cls, value):
        if value is not None and value not in BAITIAO_PERIODS:
            raise ValueError("白条期数仅支持 1（不分期）、3、6、12、24")
        return value

    @model_validator(mode="before")
    @classmethod
    def require_explicit_budget(cls, data):
        if isinstance(data, dict) and data.get("baitiao_periods") is not None:
            if type(data.get("max_total_cents")) is not int:
                raise ValueError("选择白条需要整数分表示的最高应付总额")
        return data

    @model_validator(mode="after")
    def require_checked_page(self):
        if self.baitiao_periods is not None and (self.use_api or self.skip_checks or self.ignore_price):
            raise ValueError("白条仅支持页面提交和普通核对，请设置含运费的最高应付总额")
        return self


class BaitiaoOrderResult(OrderResult):
    settlement_state: Literal["paid_verified", "pending_payment", "order_verified", "unknown"] = "unknown"
    order_list_cents: int | None = None
    checkout_quote_cents: int | None = None
    paid_verified_cents: int | None = None
    paid_observed_at: str | None = None
    merchant_paid_at: str | None = None
    paid_observed_ns: int | None = None


def _install_order_lifecycle(engine, data):
    upstream_finish = engine.finish
    upstream_start = engine.start
    upstream_reset = engine.reset

    def start(task_id, resume=False):
        task = engine.store.get(task_id)
        if task and task["config"].get("baitiao_periods") is not None and task["status"] == Status.SUCCEEDED:
            raise ValueError("此白条任务已有订单，工作台会自动核对付款状态")
        return upstream_start(task_id, resume=resume)

    async def reset(task_id):
        task = engine.store.get(task_id)
        if task and task["config"].get("baitiao_periods") is not None and task.get("submit_intent"):
            # The upstream reset only checks pending orders. A credit purchase
            # with a lost submission response may have settled immediately.
            raise ValueError("白条任务已有提交记录，只能查询原订单")
        return await upstream_reset(task_id)

    def finish(task_id, result):
        task = engine.store.get(task_id)
        if not task or task["config"].get("baitiao_periods") is None:
            return upstream_finish(task_id, result)

        config = BaitiaoTaskConfig.model_validate(task["config"])
        candidate = task.get("submission_order_id")
        confirmed = (isinstance(result, BaitiaoOrderResult) and result.outcome == "created"
                     and result.settlement_state in {"paid_verified", "pending_payment", "order_verified"}
                     and task.get("submit_intent")
                     and isinstance(task["baseline"], list) and candidate and candidate not in task["baseline"]
                     and candidate == result.order_id and task.get("payment_order_id") in (None, candidate)
                     and result.sku == config.product.sku and config.price_allowed(result.total_cents))
        if confirmed:
            pending = result.settlement_state == "pending_payment"
            paid = (result.settlement_state == "paid_verified" and result.paid_observed_at
                    and result.paid_verified_cents == result.total_cents
                    and result.paid_observed_ns is not None and result.paid_observed_ns > 0)
            if paid:
                try:
                    observed = datetime.fromisoformat(result.paid_observed_at)
                    paid = observed.utcoffset() is not None
                except ValueError:
                    paid = False
            state = "paid_verified" if paid else "pending_payment" if pending else "order_verified"
            detail = {"pending_payment": "京东显示待付款", "paid_verified": "京东详情已确认付款",
                      "order_verified": "已确认下单，京东尚未显示付款凭据"}[state]
            amounts = f"结算报价 ¥{result.total_cents / 100:.2f}"
            if result.order_list_cents is not None and result.order_list_cents != result.total_cents:
                amounts += f"，订单列表金额 ¥{result.order_list_cents / 100:.2f}"
            if paid:
                amounts = f"实付 ¥{result.paid_verified_cents / 100:.2f}"
            message = f"已核实白条订单 {candidate}，{amounts}，{detail}"
            if paid:
                save_receipt(data, task_id, order_ref(task_id, candidate), result.merchant_paid_at,
                             result.paid_observed_ns, result.paid_observed_at)
            final = result.model_copy(update={"settlement_state": state, "message": message})
            status = Status.SUCCEEDED
        else:
            reason = result.message if isinstance(result, BaitiaoOrderResult) and result.outcome == "unknown" else "本次提交与订单明细的证据不完整"
            message = reason
            final = BaitiaoOrderResult(outcome="unknown", message=message, order_id=candidate)
            status = Status.WAITING
        return engine.state(task_id, status, message, result=final.model_dump())

    engine.start, engine.finish, engine.reset = start, finish, reset


def create_checkout_app(data, adapter_factory=None):
    """创建本地工作台。adapter_factory 供离线验收替换商城页面。"""
    data = Path(data)
    def make_adapter(task_id=None):
        if adapter_factory is None:
            from baitiao_checkout import BaitiaoJDAdapter
            adapter = BaitiaoJDAdapter(app.state.browser, data)
        else:
            adapter = adapter_factory()
        if adapter_factory is None or hasattr(adapter, "baitiao_task_id"):
            # Capture this task rather than looking up the current worker ID
            # when an older browser callback arrives.
            task_id = task_id if task_id is not None else app.state.engine.task_id
            adapter.baitiao_task_id = task_id
            adapter.baitiao_stop_event = app.state.engine.stop_event
            adapter.baitiao_submit_intent = lambda: (app.state.store.get(task_id) or {}).get("submit_intent")
            store = app.state.store
            adapter.baitiao_saved_baseline = lambda: (store.get(task_id) or {}).get("baseline")

            def record_history_order(oid):
                task = store.get(task_id)
                if (not task or not task["submit_intent"] or not re.fullmatch(r"[0-9]{8,24}", oid)
                        or not isinstance(task["baseline"], list) or oid in task["baseline"]
                        or task["submission_order_id"] not in (None, oid)
                        or task["payment_order_id"] not in (None, oid)):
                    return False
                for other in [*store.tasks(), *store.tasks(deleted=True)]:
                    if other["id"] != task_id and oid in (other["submission_order_id"], other["payment_order_id"],
                                                         (other["result"] or {}).get("order_id")):
                        return False
                store.update(task_id, submission_order_id=oid)
                app.state.engine.log(task_id, "已在京东订单列表与白条订单详情自动核实本次新增订单号")
                return True

            adapter.baitiao_on_history_order = record_history_order
        return adapter

    # The pinned Engine validates persisted config again at start, resume,
    # finish and reset. Store already serializes the passed Pydantic model.
    upstream_engine.TaskConfig = BaitiaoTaskConfig
    # The upstream preflight route constructs its adapter directly.
    upstream_app.JDAdapter = OrderHistoryJDAdapter
    app = upstream_app.create_app(data=data, adapter_factory=make_adapter)
    _install_order_lifecycle(app.state.engine, data)
    routes = app.router.routes
    create_route = next(r for r in routes if isinstance(r, APIRoute) and r.path == "/api/tasks" and "POST" in r.methods)
    edit_route = next(r for r in routes if isinstance(r, APIRoute) and r.path == "/api/tasks/{task_id}" and "PUT" in r.methods)
    router = APIRouter()

    @router.get("/api/payment-options")
    async def payment_options():
        return {"baitiao_periods": BAITIAO_PERIODS}

    @router.post("/api/tasks", status_code=201)
    async def create(config: BaitiaoTaskConfig):
        return await create_route.endpoint(config)

    @router.put("/api/tasks/{task_id}")
    async def edit(task_id: str, config: BaitiaoTaskConfig):
        if "baitiao_periods" not in config.model_fields_set:
            task = app.state.store.get(task_id)
            if task and task["config"].get("baitiao_periods") is not None:
                raise HTTPException(409, "该任务已选白条，请刷新工作台后明确选择付款方式")
        return await edit_route.endpoint(task_id, config)

    # Reuse upstream time, activity and submitted-order guards. Only these
    # two HTTP request schemas and the explicit payment-choice guard differ.
    mount = next(r for r in routes if isinstance(r, Mount) and r.path == "")
    routes.remove(create_route)
    routes.remove(edit_route)
    routes.remove(mount)
    app.include_router(router)
    routes.append(mount)
    from credit_followup import install_credit_followup
    install_credit_followup(app, make_adapter)
    from task_archive import install_task_archive
    install_task_archive(app)
    return app
