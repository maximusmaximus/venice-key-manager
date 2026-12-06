import {
  h, mount, card, pageHead, stat, kv, badge, yesNo, button, notice,
  table, field, formValues, formDialog, fmtUSD, fmtNum, relTime, errorState, skeleton, toast, busy,
} from '../ui.js';

export async function render(root, ctx) {
  const sendBtn = button('Send report to Telegram', async (e) => {
    await busy(e.currentTarget, async () => {
      try {
        const res = await ctx.post('/api/reports/send', {});
        toast(res.success ? 'Inference report delivered to Telegram' : (res.error || 'Failed to send report'), res.success ? 'ok' : 'bad');
        await load();
      } catch (err) {
        toast(err.message, 'bad');
      }
    });
  }, { variant: 'primary', size: 'sm' });

  const alertPushBtn = button('Send key alerts to Telegram', async (e) => {
    await busy(e.currentTarget, async () => {
      try {
        const res = await ctx.post('/api/keys/alerts/send', { force_all: true });
        toast(res.success ? 'Key quota & expiry alert sent to Telegram' : (res.error || 'Failed to send alert'), res.success ? 'ok' : 'bad');
        await load();
      } catch (err) {
        toast(err.message, 'bad');
      }
    });
  }, { size: 'sm' });

  const refreshBtn = button('Refresh', () => load(), { iconName: 'refresh', size: 'sm' });
  const body = h('div', { class: 'stack' }, skeleton(3));

  mount(root,
    pageHead(
      'Agent inference & key alerts',
      'True Venice wallet balance, 24h account-wide API usage, auto-grouped project spend, >=10% key quota milestones and expiration notifications.',
      [sendBtn, alertPushBtn, refreshBtn],
    ),
    body);

  async function load() {
    mount(body, skeleton(3));
    try {
      const rpt = await ctx.get('/api/reports/agent_usage');
      if (rpt.account) ctx.refreshBalance(rpt.account);
      mount(body, ...build(rpt));
    } catch (err) {
      mount(body, errorState(err, load));
    }
  }

  function build(rpt) {
    const acc = rpt.account || {};
    const summ = rpt.summary || {};
    const sched = rpt.schedule || {};
    const svc = rpt.service || {};
    const ka = rpt.key_alerts || {};
    const kaSettings = ka.settings || {};
    const quotaKeys = Array.isArray(ka.quota_keys) ? ka.quota_keys : [];
    const expiringKeys = Array.isArray(ka.expiring_keys) ? ka.expiring_keys : [];
    const agents = Array.isArray(rpt.agents) ? rpt.agents : [];
    const topKeys = Array.isArray(rpt.top_keys) ? rpt.top_keys : [];
    const history = Array.isArray(rpt.history) ? rpt.history : [];
    const out = [];

    if (acc.status === 'OUT' || acc.status === 'LOW') {
      out.push(notice(acc.warning || `Inference credits status: ${acc.status}`, acc.status === 'OUT' ? 'bad' : 'warn'));
    }

    const deltaVal = acc.usd_delta_since_last_report;
    const deltaText = (deltaVal === null || deltaVal === undefined)
      ? 'Baseline snapshot'
      : (deltaVal < 0 ? `-${fmtUSD(Math.abs(deltaVal), 4)} since last report` : `+${fmtUSD(deltaVal, 4)}`);

    const hasBotCapDiff = acc.bot_key_remaining_usd !== null
      && acc.bot_key_remaining_usd !== undefined
      && Math.abs(Number(acc.bot_key_remaining_usd) - Number(acc.usd || 0)) > 0.01;
    const walletSub = hasBotCapDiff
      ? `Bot key cap: ${fmtUSD(acc.bot_key_remaining_usd, 4)} · Tier ${String(acc.api_tier || 'paid').toUpperCase()}`
      : `Tier ${String(acc.api_tier || 'paid').toUpperCase()}`;

    const calls24 = summ.calls_24h ?? summ.local_calls_24h ?? 0;
    const tokens24 = summ.tokens_24h ?? summ.local_tokens_24h ?? 0;

    // 1. Schedule + Self-Improve Q&A Form
    const schedForm = h('form', { class: 'form' });
    const curMilestones = (kaSettings.quota_milestones || [10, 50, 80, 100]).join(',');
    const milestonePreset = curMilestones === '10' ? 'single' : (curMilestones.includes('20') ? 'fine' : 'prog');

    schedForm.append(
      field({
        name: 'milestone_mode',
        label: 'Self-Improve Q1: Key quota notification milestones (starting at 10%)',
        type: 'select',
        value: milestonePreset,
        options: [
          { value: 'prog', label: 'Progressive: 10%, 50%, 80%, 100% per period (Recommended)' },
          { value: 'single', label: 'Single alert: once at 10% per period' },
          { value: 'fine', label: 'Fine steps: every 10% (10%, 20% ... 100%)' },
        ],
      }),
      field({
        name: 'interval_hours',
        label: 'Self-Improve Q2: Scheduled Telegram report cadence',
        type: 'select',
        value: String(sched.interval_hours || 6),
        options: [
          { value: '1', label: 'Every 1 hour' },
          { value: '3', label: 'Every 3 hours' },
          { value: '6', label: 'Every 6 hours (Recommended)' },
          { value: '12', label: 'Every 12 hours' },
          { value: '24', label: 'Every 24 hours (daily)' },
        ],
      }),
      field({
        name: 'key_alerts_enabled',
        label: 'Send proactive Telegram alerts for keys >=10% quota or set to expire',
        type: 'checkbox',
        value: kaSettings.enabled !== false,
      }),
      field({
        name: 'enabled',
        label: 'Deliver automatic scheduled inference reports to Telegram (@v3n15PE_bot)',
        type: 'checkbox',
        value: sched.enabled !== false,
      }),
      h('div', { class: 'row' },
        h('button', { type: 'submit', class: 'btn btn-primary btn-sm' }, 'Apply Self-Improve & Schedule')),
    );

    schedForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const submitBtn = schedForm.querySelector('button[type="submit"]');
      const vals = formValues(schedForm);
      const msMap = {
        prog: [10, 50, 80, 100],
        single: [10],
        fine: [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
      };
      await busy(submitBtn, async () => {
        try {
          await ctx.post('/api/keys/alerts/settings', {
            enabled: Boolean(vals.key_alerts_enabled),
            quota_milestones: msMap[vals.milestone_mode] || [10, 50, 80, 100],
            notify_on_expiration_set: true,
          });
          await ctx.post('/api/reports/settings', {
            enabled: Boolean(vals.enabled),
            interval_hours: Number(vals.interval_hours || 6),
          });
          toast('Self-Improve alert & report preferences saved', 'ok');
          await load();
        } catch (err) {
          toast(err.message, 'bad');
        }
      });
    });

    out.push(h('div', { class: 'grid grid-2' },
      card({
        title: 'Balance & inference health',
        sub: `Delta: ${deltaText}`,
        actions: [badge(acc.status || 'UNKNOWN')],
        body: h('div', { class: 'stat-grid' },
          stat(acc.balance_source === 'billing_wallet' ? 'Wallet balance' : 'USD balance', fmtUSD(acc.usd, 4), walletSub),
          stat('DIEM balance', fmtNum(acc.diem), 'Venice tokens'),
          stat('7-day key spend', fmtUSD(summ.spend_7d_usd, 4), summ.remote_keys_synced ? 'Live Venice API' : 'Local vault'),
          stat('24h API activity', `${calls24}${summ.usage_24h_truncated ? '+' : ''} reqs`, `${fmtNum(tokens24)} tokens`),
          stat('Key watch (>=10%)', String(quotaKeys.length), `${expiringKeys.length} expiring`),
          stat('Keep-alive', svc.port_listening ? 'ONLINE' : 'CHECK', `Uptime ${svc.uptime_human || '—'} · ${svc.restarts_count || 0} restarts`)),
      }),
      card({
        title: 'Self-Improve Q&A & notification schedule',
        sub: `Reports sent: ${sched.reports_sent_count || 0} · Key alerts sent: ${kaSettings.alerts_sent_count || 0}`,
        actions: [yesNo(sched.enabled !== false, `Every ${sched.interval_hours || 6}h`, 'Paused')],
        body: h('div', { class: 'stack-sm' },
          kv([
            ['Next scheduled report', sched.enabled !== false ? (sched.next_report_in_human || 'Due now') : 'Paused'],
            ['Watchdog daemon', yesNo(svc.supervisor_running || svc.autostart_installed, 'Active', 'Standby')],
          ]),
          schedForm),
      })));

    async function quickAdjustWatchedKey(k) {
      const curPer = String(k.limit_period || 'MONTH').toUpperCase() === 'EPOCH' ? 'EPOCH' : 'MONTH';
      const v = await formDialog({
        title: `Adjust ${k.name} (${k.masked})`,
        description: 'Updates spend cap and reset period in-place without changing the deployed secret key.',
        fields: [
          { name: 'limit_usd', label: 'Spend limit (USD)', type: 'number', value: k.limit || 4, min: 0.05, step: '0.01', required: true },
          { name: 'limit_period', label: 'Reset period', type: 'select', value: curPer, options: [
            { value: 'EPOCH', label: 'Daily (EPOCH — resets 00:00 UTC)' },
            { value: 'MONTH', label: 'Monthly (MONTH)' },
          ] },
        ],
        submitText: 'Update in-place',
      });
      if (!v) return;
      try {
        const res = await ctx.post('/api/keys/update', {
          key_id: k.id,
          limit_usd: Number(v.limit_usd),
          limit_period: v.limit_period,
        });
        toast(res.success ? `Updated ${k.name} to $${Number(v.limit_usd).toFixed(2)}/${v.limit_period}` : (res.error || 'Update failed'), res.success ? 'ok' : 'bad');
        await load();
      } catch (err) { toast(err.message, 'bad'); }
    }

    // 2. Key Quota (>=10%) & Expiration Watch Card
    const quotaCols = [
      { label: 'Key', render: (k) => h('span', { class: 'mono', text: `${k.name} (${k.masked})` }) },
      { label: 'Project / Agent', render: (k) => k.agent || 'shared' },
      { label: 'Quota used', render: (k) => badge(k.pct_used >= 80 ? 'WARN' : 'OK', `${Number(k.pct_used || 0).toFixed(1)}%`) },
      { label: 'Period spend / limit', render: (k) => `${fmtUSD(k.used, 4)} / ${fmtUSD(k.limit, 2)} (${k.limit_period})` },
      { label: 'Remaining', render: (k) => fmtUSD(k.remaining, 4) },
      { label: 'Actions', cls: 'actions', render: (k) => button('Adjust', () => quickAdjustWatchedKey(k), { size: 'sm' }) },
    ];

    const expCols = [
      { label: 'Key', render: (k) => h('span', { class: 'mono', text: `${k.name} (${k.masked})` }) },
      { label: 'Project / Agent', render: (k) => k.agent || 'shared' },
      { label: 'Stage', render: (k) => k.stage_label || k.stage },
      { label: 'Countdown', render: (k) => k.countdown || '—' },
      { label: 'Expires at', render: (k) => k.expires_at || '—' },
    ];

    out.push(card({
      title: `Key quota (>=10%) & expiration watch (${quotaKeys.length} quota · ${expiringKeys.length} expiring)`,
      sub: 'Keys crossing >=10% of their period cap or configured with an expiration date trigger automatic Telegram notifications.',
      body: h('div', { class: 'stack' },
        table(quotaCols, quotaKeys, { caption: 'Keys at >=10% quota consumption', emptyText: 'No keys have reached 10% of their period quota.' }),
        table(expCols, expiringKeys, { caption: 'Keys with an expiration timestamp configured', emptyText: 'No keys currently have an expiration timestamp set.' }),
      ),
    }));

    // 3. Auto-Grouped Project & Agent Usage Table
    const agentCols = [
      {
        label: 'Project / Agent',
        render: (r) => h('div', null,
          h('strong', { text: r.agent }),
          r.bot_username ? h('div', { class: 'xsmall muted mono', text: r.bot_username }) : null),
      },
      {
        label: 'Tiers',
        render: (r) => (r.tiers && r.tiers.length ? r.tiers.join(', ') : '—'),
      },
      {
        label: 'Keys / sub-keys',
        render: (r) => `${r.active_keys_count || 0} / ${r.subkeys_count || 0}`,
      },
      {
        label: '7d Venice spend',
        render: (r) => fmtUSD(r.spend_7d_usd, 4),
      },
      {
        label: '24h API activity',
        render: (r) => `${r.calls_24h ?? r.local_calls_24h ?? 0} req (${fmtNum(r.tokens_24h ?? r.local_tokens_24h ?? 0)} tok)`,
      },
      {
        label: 'Allocations',
        render: (r) => r.allocations_total ? `${r.allocations_claimed || 0}/${r.allocations_total} claimed` : '—',
      },
      {
        label: 'Guard quota',
        render: (r) => r.guard
          ? `${r.guard.keys_created_1h}/${r.guard.max_keys_1h} hr · ${r.guard.keys_created_24h}/${r.guard.max_keys_24h} day`
          : (r.has_scoped_admin ? 'Authorized' : 'Inference-only'),
      },
    ];

    out.push(card({
      title: 'Auto-grouped project & agent usage',
      sub: 'Active project keys (poaswap, poa-domains, sp2a, allegory, hermes-music, etc.) grouped automatically.',
      body: table(agentCols, agents, { caption: 'Per-project and per-agent Venice inference usage' }),
    }));

    // 4. Key-level Telemetry Table
    const keyCols = [
      { label: 'Key', render: (k) => h('span', { class: 'mono', text: `${k.name} (${k.masked})` }) },
      { label: 'Project / Agent', render: (k) => k.agent || 'shared' },
      { label: '7d spend', render: (k) => fmtUSD(k.spend_7d_usd, 4) },
      { label: 'Period usage / cap', render: (k) => (k.limit_usd ? `${fmtUSD(k.spend_period_usd, 2)} / ${fmtUSD(k.limit_usd)} (${Number(k.pct_quota_used || 0).toFixed(1)}%)` : 'Unlimited') },
      { label: '24h calls', render: (k) => `${k.api_calls_24h || 0} req` },
      { label: 'Last used', render: (k) => relTime(k.last_used_at || k.created_at) },
    ];

    out.push(card({
      title: 'Top consuming keys (7d)',
      sub: 'Redacted key inventory sorted by trailing 7-day consumption.',
      body: table(keyCols, topKeys, { caption: 'Top consuming Venice keys' }),
    }));

    // 5. Recent Report History
    if (history.length > 0) {
      const histCols = [
        { label: 'Sent', render: (s) => relTime(s.iso || s.timestamp) },
        { label: 'Wallet USD', render: (s) => fmtUSD(s.usd_balance, 4) },
        { label: 'Delta', render: (s) => (s.usd_delta < 0 ? `-${fmtUSD(Math.abs(s.usd_delta), 4)}` : `+${fmtUSD(s.usd_delta || 0, 4)}`) },
        { label: '7d spend', render: (s) => fmtUSD(s.spend_7d_usd || 0, 4) },
        { label: '24h calls', render: (s) => String(s.local_calls_24h || 0) },
      ];
      out.push(card({
        title: 'Recent report snapshots',
        sub: 'Historical snapshots recorded when reports were dispatched.',
        body: table(histCols, history, { caption: 'Dispatched inference report snapshots' }),
      }));
    }

    return out;
  }

  await load();
}
