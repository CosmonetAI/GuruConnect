import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { FilePlus2 } from 'lucide-react'
import { useScopedResource } from '../hooks/useScopedResource'
import '../styles/dealer.css'

type DealerInvoice = { invoice_id: string; invoice_number?: string; status?: string; updated_at?: string; total?: number; balance?: number }
type InvoiceResponse = { items: DealerInvoice[] }
type DealerConfig = { account_name?: string; discount_percent?: number; gst_group_id?: string | null }
type Tax = { tax_id: string; tax_name?: string; tax_display_name?: string; tax_percentage?: number }
type ChartFilter = 'week' | 'month' | 'year' | 'custom'
type ChartBucket = { key: string; label: string; count: number }

const money = (value: number) => new Intl.NumberFormat(undefined, { style: 'currency', currency: 'INR', maximumFractionDigits: 2 }).format(value || 0)
const isCancelledInvoice = (invoice: DealerInvoice) => ['void', 'cancelled', 'canceled'].includes(String(invoice.status || '').toLowerCase())
const isoDate = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
const parseInvoiceDate = (value?: string) => {
  const match = String(value || '').match(/^(\d{4})-(\d{2})-(\d{2})/)
  return match ? new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3])) : null
}
const addDays = (date: Date, days: number) => {
  const result = new Date(date)
  result.setDate(result.getDate() + days)
  return result
}
const formatPercent = (value: number) => `${Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 2 })}%`

function invoiceChartBuckets(filter: ChartFilter, customFrom: string, customTo: string, rows: DealerInvoice[]): { buckets: ChartBucket[]; invalidCustom: boolean } {
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  let start = new Date(today)
  let end = new Date(today)
  let grouping: 'day' | 'month' = 'day'
  if (filter === 'week') start = addDays(today, -6)
  if (filter === 'month') { start = new Date(today.getFullYear(), today.getMonth(), 1); end = new Date(today.getFullYear(), today.getMonth() + 1, 0) }
  if (filter === 'year') { start = new Date(today.getFullYear(), 0, 1); end = new Date(today.getFullYear(), 11, 31); grouping = 'month' }
  if (filter === 'custom') {
    const from = customFrom ? parseInvoiceDate(customFrom) : null
    const to = customTo ? parseInvoiceDate(customTo) : null
    if (!from || !to || from > to) return { buckets: [], invalidCustom: true }
    start = from; end = to
  }
  const buckets: ChartBucket[] = []
  for (let cursor = new Date(start); cursor <= end; cursor = grouping === 'month' ? new Date(cursor.getFullYear(), cursor.getMonth() + 1, 1) : addDays(cursor, 1)) {
    const key = grouping === 'month' ? `${cursor.getFullYear()}-${String(cursor.getMonth() + 1).padStart(2, '0')}` : isoDate(cursor)
    const label = grouping === 'month' ? cursor.toLocaleDateString(undefined, { month: 'short' }) : filter === 'week' ? cursor.toLocaleDateString(undefined, { weekday: 'short' }) : cursor.toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
    buckets.push({ key, label, count: 0 })
  }
  const counts = new Map<string, number>()
  rows.forEach(invoice => {
    const date = parseInvoiceDate(invoice.updated_at)
    if (!date || date < start || date > end) return
    const key = grouping === 'month' ? `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}` : isoDate(date)
    counts.set(key, (counts.get(key) || 0) + 1)
  })
  return { buckets: buckets.map(bucket => ({ ...bucket, count: counts.get(bucket.key) || 0 })), invalidCustom: false }
}

export default function DealerDashboard() {
  const navigate = useNavigate()
  const invoices = useScopedResource<InvoiceResponse>('/dealer/invoices')
  const config = useScopedResource<DealerConfig>('/dealer/config')
  const taxes = useScopedResource<{ taxes: Tax[] }>('/dealer/gst-groups')
  const [chartFilter, setChartFilter] = useState<ChartFilter>('month')
  const [customFrom, setCustomFrom] = useState('')
  const [customTo, setCustomTo] = useState('')
  const stats = useMemo(() => {
    const rows = invoices.data?.items || []
    return {
      count: rows.length,
      total: rows.reduce((sum, item) => sum + (Number(item.total) || 0), 0),
      // Keep this in sync with the invoice list: Zoho's balance is the
      // A Void/cancelled invoice is no longer collectible, even if Zoho
      // still reports its original balance.
      outstanding: rows.filter(item => !isCancelledInvoice(item))
        .reduce((sum, item) => sum + (Number(item.balance) || 0), 0),
    }
  }, [invoices.data])
  const chart = useMemo(() => invoiceChartBuckets(chartFilter, customFrom, customTo, invoices.data?.items || []), [chartFilter, customFrom, customTo, invoices.data])
  const maxCount = Math.max(1, ...chart.buckets.map(bucket => bucket.count))
  const gst = taxes.data?.taxes.find(tax => String(tax.tax_id) === String(config.data?.gst_group_id))
  return <section className="dealer-page">
    <header className="dealer-header"><div><span className="dealer-kicker">DEALER WORKSPACE</span><h1>Dashboard</h1><p>Your invoices and outstanding balance at a glance.</p></div>
      <button className="dealer-primary" onClick={() => navigate('/dealer/add-to-cart')}><FilePlus2 size={17} />Create invoice</button>
    </header>
    {invoices.error && <p className="dealer-error" role="alert">{invoices.error}</p>}
    <div className="dealer-kpis" aria-label="Invoice summary" aria-busy={invoices.loading}>
      <article><span>Total invoices</span><strong>{invoices.loading ? <span className="dealer-kpi-skeleton dealer-kpi-skeleton-count" aria-label="Loading total invoices" /> : stats.count}</strong></article>
      <article><span>Total invoice amount</span><strong>{invoices.loading ? <span className="dealer-kpi-skeleton dealer-kpi-skeleton-money" aria-label="Loading total invoice amount" /> : money(stats.total)}</strong></article>
      <article><span>Outstanding amount</span><strong>{invoices.loading ? <span className="dealer-kpi-skeleton dealer-kpi-skeleton-money" aria-label="Loading outstanding amount" /> : money(stats.outstanding)}</strong></article>
    </div>
    <div className="dealer-dashboard-insights">
      <section className="dealer-panel dealer-dashboard-chart" aria-busy={invoices.loading}>
        <div className="dealer-dashboard-section-heading"><div><span className="dealer-kicker">ACTIVITY</span><h2>Invoice activity</h2><p>Daily invoice updates for the selected period.</p></div>
          <label className="dealer-chart-filter">Range<select value={chartFilter} onChange={event => setChartFilter(event.target.value as ChartFilter)}><option value="week">Week</option><option value="month">Month</option><option value="year">Year</option><option value="custom">Custom</option></select></label>
        </div>
        {chartFilter === 'custom' && <div className="dealer-custom-range"><label>From<input type="date" value={customFrom} onChange={event => setCustomFrom(event.target.value)} /></label><label>To<input type="date" value={customTo} onChange={event => setCustomTo(event.target.value)} /></label></div>}
        {invoices.loading && !invoices.data ? <div className="dealer-chart-loading" role="status">Loading invoice activity…</div> : chart.invalidCustom ? <div className="dealer-chart-empty">Choose a valid custom date range to view invoice counts.</div> : chart.buckets.length === 0 ? <div className="dealer-chart-empty">No invoice activity for this period.</div> :
          <div className="dealer-chart-scroll"><div className="dealer-chart-grid">{chart.buckets.map(bucket => <div className="dealer-chart-column" key={bucket.key} title={`${bucket.label}: ${bucket.count} invoice${bucket.count === 1 ? '' : 's'}`}><div className="dealer-chart-value">{bucket.count || ''}</div><div className="dealer-chart-bar-wrap"><div className={`dealer-chart-bar${bucket.count === 0 ? ' is-empty' : ''}`} style={{ height: `${bucket.count ? Math.max(8, (bucket.count / maxCount) * 100) : 4}%` }} aria-label={`${bucket.label}: ${bucket.count} invoices`} /></div><span>{bucket.label}</span></div>)}</div></div>}
      </section>
      <aside className="dealer-panel dealer-dashboard-config" aria-busy={config.loading || taxes.loading}>
        <div className="dealer-dashboard-section-heading"><div><span className="dealer-kicker">ASSIGNEE SETTINGS</span><h2>Invoice defaults</h2><p>Applied to new Dealer invoices.</p></div></div>
        {(config.error || taxes.error) ? <p className="dealer-error" role="alert">Configuration could not be loaded.</p> : config.loading || (config.data?.gst_group_id && taxes.loading) ? <div className="dealer-config-skeletons"><span /><span /></div> : <div className="dealer-dashboard-config-list"><div><span>GST configured by assignee</span><strong>{gst ? `${gst.tax_display_name || gst.tax_name || 'GST'} (${formatPercent(Number(gst.tax_percentage) || 0)})` : config.data?.gst_group_id ? 'Configured tax group' : 'No GST configured'}</strong></div><div><span>Discount given</span><strong>{formatPercent(Number(config.data?.discount_percent) || 0)}</strong></div></div>}
      </aside>
    </div>
  </section>
}
