"""将付款期数纳入工作台任务配置和京东网页适配器。"""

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


def _install_order_lifecycle(engine):
    upstream_finish = engine.finish
    upstream_start = engine.start
    upstream_reset = engine.reset

    def start(task_id, resume=False):
        task = engine.store.get(task_id)
        if task and task["config"].get("baitiao_periods") is not None and task["status"] == Status.SUCCEEDED:
            raise ValueError("此白条任务已有订单，请在京东同一订单详情核对付款状态")
        return upstream_start(task_id, resume=resume)

    async def reset(task_id):
        task = engine.store.get(task_id)
        if task and task["config"].get("baitiao_periods") is not None and task.get("submit_intent"):
            # The upstream reset only checks pending orders. A credit purchase
            # with a lost submission response may have settled immediately.
            raise ValueError("白条任务已有提交记录，不能重置或再次下单；请使用恢复核验并检查京东订单及白条账单")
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
            # Order matching alone proves creation. The payment-evidence API
            # observes an official paid detail separately, including its amount.
            pending = result.settlement_state == "pending_payment"
            detail = "京东显示待付款" if pending else "付款状态待核验"
            message = f"已核实白条订单 {candidate}，核验总额 ¥{result.total_cents / 100:.2f}，{detail}"
            final = result.model_copy(update={"settlement_state": "pending_payment" if pending else "order_verified",
                                              "message": message})
            status = Status.SUCCEEDED
        else:
            reason = result.message if isinstance(result, BaitiaoOrderResult) and result.outcome == "unknown" else "本次提交与订单明细的证据不完整"
            message = f"白条订单待人工核对。{reason}"
            final = BaitiaoOrderResult(outcome="unknown", message=message, order_id=candidate)
            status = Status.WAITING
        return engine.state(task_id, status, message, result=final.model_dump())

    engine.start, engine.finish, engine.reset = start, finish, reset


def create_checkout_app(data, adapter_factory=None):
    """创建本地工作台。adapter_factory 供离线验收替换商城页面。"""
    data = Path(data)
    def make_adapter():
        if adapter_factory is None:
            from baitiao_checkout import BaitiaoJDAdapter
            adapter = BaitiaoJDAdapter(app.state.browser, data)
        else:
            adapter = adapter_factory()
        if adapter_factory is None or hasattr(adapter, "baitiao_task_id"):
            # Capture this task rather than looking up the current worker ID
            # when an older browser callback arrives.
            task_id = app.state.engine.task_id
            adapter.baitiao_task_id = task_id
            adapter.baitiao_stop_event = app.state.engine.stop_event
            adapter.baitiao_submit_intent = lambda: (app.state.store.get(task_id) or {}).get("submit_intent")
        return adapter

    # The pinned Engine validates persisted config again at start, resume,
    # finish and reset. Store already serializes the passed Pydantic model.
    upstream_engine.TaskConfig = BaitiaoTaskConfig
    # The upstream preflight route constructs its adapter directly.
    upstream_app.JDAdapter = OrderHistoryJDAdapter
    app = upstream_app.create_app(data=data, adapter_factory=make_adapter)
    _install_order_lifecycle(app.state.engine)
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
    return app
