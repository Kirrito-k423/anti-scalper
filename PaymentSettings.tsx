import { useEffect, useState } from 'react';

const periodsOptions = [1, 3, 6, 12, 24];

type RearmCandidate = {
  id: string; updated_at: string; submit_intent: string | null; status: string;
  config: {baitiao_periods?: number | null}; submission_order_id?: string | null;
  result: {outcome: string; order_id?: string | null} | null;
};

export function useCanRearm(task?: RearmCandidate) {
  const [approved, setApproved] = useState('');
  const id = task?.id;
  const version = task?.config.baitiao_periods && task.submit_intent && !task.submission_order_id &&
    !task.result?.order_id && task.result?.outcome !== 'created' &&
    ['waiting_human', 'failed', 'interrupted', 'stopped'].includes(task.status)
    ? JSON.stringify([id, task.submit_intent, task.updated_at]) : '';
  useEffect(() => {
    setApproved('');
    if (!version || !id) return;
    const controller = new AbortController();
    fetch(`/api/tasks/${encodeURIComponent(id)}/rearm-unsubmitted`, {signal: controller.signal, credentials: 'same-origin'})
      .then(async response => response.ok && (await response.json()).eligible === true)
      .then(ok => { if (ok && !controller.signal.aborted) setApproved(version); })
      .catch(() => {});
    return () => controller.abort();
  }, [id, version]);
  return Boolean(version) && approved === version;
}

export function creditReconcileOnly(task: {config: {baitiao_periods?: number | null}; submit_intent?: string | null}) {
  return task.config.baitiao_periods != null && Boolean(task.submit_intent);
}

export function paymentLabel(periods?: number | null) {
  if (periods == null) return '扫码付款（本人完成）';
  return periods === 1 ? '京东白条 · 不分期，0 服务费' : `京东白条 · ${periods} 期免息，0 服务费`;
}

export function creditOrderLabel(result: {outcome: string; settlement_state?: string} | null) {
  if (result?.outcome !== 'created') return '订单结果未确认';
  switch (result.settlement_state) {
    case 'paid_verified': return '白条订单已支付';
    case 'pending_payment': return '已下单，京东显示待付款';
    default: return '已下单，付款状态未确认';
  }
}

export function useTaskPayment(initial?: number | null) {
  const [periods, setPeriods] = useState<number | null>(initial ?? null);
  const [supported, setSupported] = useState<number[] | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch('/api/payment-options', {
          credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        if (response.status === 401) {
          window.dispatchEvent(new Event('session-expired'));
          return;
        }
        const body = response.ok ? await response.json() : {};
        const allowed = Array.isArray(body.baitiao_periods) ? periodsOptions.filter(n => body.baitiao_periods.includes(n)) : [];
        if (!controller.signal.aborted) setSupported(allowed);
      } catch {
        if (!controller.signal.aborted) setSupported([]);
      }
    }
    void load();
    return () => controller.abort();
  }, []);

  function validate(useApi: boolean, skipChecks: boolean, ignorePrice: boolean, cap: string) {
    if (periods === null) return '';
    if (!supported?.includes(periods)) return '当前工作台无法保存所选白条方案，请刷新工作台后重试。';
    if (useApi || skipChecks || ignorePrice) return '白条仅支持普通核对、限额和页面提交。';
    if (!Number.isFinite(Number(cap)) || Number(cap) <= 0) return '请填写白条订单的最高应付总额（含运费）。';
    return '';
  }
  // Older servers reject unknown config fields. A previously selected credit plan
  // always sends an explicit null when the user switches back to QR payment.
  const payload = supported?.length || periods !== null || initial != null ? { baitiao_periods: periods } : {};
  return {periods, setPeriods, supported, payload, validate};
}

type Payment = ReturnType<typeof useTaskPayment>;

export function PaymentSettings({ payment, clearOverrides }: {payment: Payment; clearOverrides: () => void}) {
  const {periods, supported} = payment;
  return <>
    <label htmlFor="task-payment-plan">付款方式</label>
    <select id="task-payment-plan" aria-describedby="task-payment-help" value={periods ?? ''}
      onChange={event => {
        const next = event.target.value ? Number(event.target.value) : null;
        if (next !== null) clearOverrides();
        payment.setPeriods(next);
      }}>
      <option value="">{paymentLabel()}</option>
      {periodsOptions.map(n => <option key={n} value={n} disabled={!supported?.includes(n)}>{paymentLabel(n)}</option>)}
    </select>
    <p className="field-hint" id="task-payment-help">{periods !== null
      ? '工作台核对商品、数量、地址、预算和所选期数的零服务费后，自动提交并查询订单。打白条可能立即成交并产生应还账单。京东要求身份验证时，请在京东页面完成。'
      : supported?.length === 0 ? '当前工作台仅提供扫码付款。升级并重启后可检查白条方案。'
      : '生成订单后，由你扫码付款。'}</p>
  </>;
}
