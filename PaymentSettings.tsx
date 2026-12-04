import { useEffect, useState } from 'react';

const periodsOptions = [1, 3, 6, 12, 24];

export function creditReconcileOnly(task: {config: {baitiao_periods?: number | null}; submit_intent?: string | null}) {
  return task.config.baitiao_periods != null && Boolean(task.submit_intent);
}

export function paymentLabel(periods?: number | null) {
  if (periods == null) return '扫码付款（本人完成）';
  return periods === 1 ? '京东白条 · 不分期，0 服务费' : `京东白条 · ${periods} 期免息，0 服务费`;
}

export function creditOrderLabel(result: {outcome: string; settlement_state?: string} | null) {
  if (result?.outcome !== 'created') return '订单结果待核验';
  switch (result.settlement_state) {
    case 'paid_verified': return '同笔订单付款已核实';
    case 'pending_payment': return '同笔订单待付款';
    default: return '订单已生成，付款状态待核实';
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
      ? '启用后，工作台可在京东结算页点击“打白条”，可能立即成交并产生应还账单。仅在商品、数量、地址、预算、所选期数与零服务费均核对通过后提交。京东另行要求支付确认时，请本人完成。'
      : supported?.length === 0 ? '当前工作台仅提供扫码付款。升级并重启后可检查白条方案。'
      : '生成订单后，由你扫码付款。'}</p>
  </>;
}
