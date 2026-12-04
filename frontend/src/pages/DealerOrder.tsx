import { useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { ArrowRight, CheckCircle2, Minus, Plus, Search, ShoppingCart, Trash2 } from 'lucide-react'
import { message, request, requestStream, type Workspace } from '../services/officeApi'
import { useOffice } from '../contexts/OfficeContext'
import '../styles/dealer.css'

type Product = { item_id: string; name?: string; item_name?: string; sku?: string; rate?: number; description?: string; image_url?: string | null; image?: string | { url?: string } | null; image_id?: string | number; image_document_id?: string | number; image_name?: string; image_type?: string }
type CartRow = { product: Product; quantity: number }
type Preview = { lines: Array<{item_id: string; name: string; quantity: number; rate: number; subtotal: number; discount_percent?: number; discount: number; gst: number; total: number}>; subtotal: number; discount: number; gst: number; total: number; gst_group?: { tax_name?: string; tax_display_name?: string } }
type GenerationResult = { invoiceId: string; emailStatus?: 'accepted' | 'failed'; sendStatus?: 'accepted' | 'failed' | 'skipped'; pdfStatus: 'downloaded' | 'failed' }
const money = (value: number) => new Intl.NumberFormat(undefined, { style: 'currency', currency: 'INR', maximumFractionDigits: 2 }).format(value || 0)
const call = <T,>(workspace: Workspace, path: string, method = 'GET', body?: unknown) =>
  request<T>(path, workspace.id, { method, body: body === undefined ? undefined : JSON.stringify(body) }, workspace.member_id)

function ProductImage({ product, workspace }: { product: Product; workspace: Workspace | null }) {
  const directImage = product.image_url || (typeof product.image === 'string' ? product.image : product.image?.url) || ''
  const [src, setSrc] = useState(directImage)
  useEffect(() => {
    let active = true
    let objectUrl = ''
    setSrc(directImage)
    const imageId = product.image_document_id || product.image_id
    if (directImage || !imageId || !workspace) return () => { active = false }
    const controller = new AbortController()
    void requestStream(`/dealer/products/${encodeURIComponent(product.item_id)}/image`, workspace.id, { signal: controller.signal }, workspace.member_id)
      .then(response => response.blob())
      .then(blob => {
        if (!active) return
        objectUrl = URL.createObjectURL(blob)
        setSrc(objectUrl)
      })
      .catch(() => {})
    return () => { active = false; controller.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [directImage, product.image_document_id, product.image_id, product.image_url, product.item_id, workspace?.id, workspace?.member_id])
  return <div className="dealer-product-image" aria-hidden={!src}>{src ? <img src={src} alt="" loading="lazy" /> : <span />}</div>
}

export default function DealerOrder() {
  const { workspace } = useOffice()
  const navigate = useNavigate()
  const [query, setQuery] = useState('')
  const [products, setProducts] = useState<Product[]>([])
  const [cart, setCart] = useState<Record<string, CartRow>>({})
  const [preview, setPreview] = useState<Preview | null>(null)
  const [cartSummary, setCartSummary] = useState<Preview | null>(null)
  const [generationResult, setGenerationResult] = useState<GenerationResult | null>(null)
  const [loadingProducts, setLoadingProducts] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [params, setParams] = useSearchParams()
  const invoiceId = params.get('invoice')
  const [invoiceReady, setInvoiceReady] = useState(false)
  const [invoiceStatus, setInvoiceStatus] = useState('')
  const [invoiceLoading, setInvoiceLoading] = useState(false)
  const [invoiceError, setInvoiceError] = useState('')
  const [invoiceRetry, setInvoiceRetry] = useState(0)
  const [actionKey, setActionKey] = useState(() => crypto.randomUUID())
  const lines = useMemo(() => Object.values(cart).map(row => ({ item_id: row.product.item_id, quantity: row.quantity })), [cart])
  const invoiceItemsPending = Boolean(invoiceId && !invoiceReady && !invoiceError) || invoiceLoading

  useEffect(() => {
    if (!workspace) return
    let active = true
    const timer = window.setTimeout(() => {
      setLoadingProducts(true)
      void call<{items: Product[]}>(workspace, `/dealer/products?search=${encodeURIComponent(query)}`)
        .then(result => { if (active) setProducts(result.items || []) })
        .catch(failure => { if (active) setError(message(failure)) })
        .finally(() => { if (active) setLoadingProducts(false) })
    }, 180)
    return () => { active = false; window.clearTimeout(timer) }
  }, [workspace?.id, workspace?.member_id, query])

  useEffect(() => {
    setInvoiceReady(false); setInvoiceStatus(''); setInvoiceError(''); setCart({}); setPreview(null)
    if (!invoiceId || !workspace) { setInvoiceLoading(false); return }
    let active = true
    setInvoiceLoading(true); setError(''); setNotice('')
    void call<{invoice: {status?: string; line_items?: Array<{item_id: string; item_name?: string; name?: string; sku?: string; rate?: number; quantity: number}>}}>(workspace, `/dealer/invoices/${encodeURIComponent(invoiceId)}`)
      .then(result => {
        if (!active) return
        const next: Record<string, CartRow> = {}
        for (const [index, line] of (result.invoice?.line_items || []).entries()) {
          if (!line.item_id || !Number.isFinite(Number(line.quantity)) || Number(line.quantity) <= 0) {
            throw new Error('This invoice contains items that cannot be edited in the cart. Contact your administrator.')
          }
          const item = { item_id: line.item_id, name: line.item_name || line.name, sku: line.sku, rate: line.rate }
          next[`invoice-${index}`] = { product: item, quantity: Number(line.quantity) }
        }
        if (!Object.keys(next).length) throw new Error('This invoice has no editable items. Contact your administrator.')
        setCart(next)
        setInvoiceStatus(String(result.invoice.status || '').toLowerCase())
        setInvoiceReady(true)
      }).catch(failure => { if (active) setInvoiceError(message(failure)) })
      .finally(() => { if (active) setInvoiceLoading(false) })
    return () => { active = false }
  }, [invoiceId, workspace?.id, workspace?.member_id, invoiceRetry])

  useEffect(() => {
    if (!workspace || !lines.length || (invoiceId && !invoiceReady)) {
      setCartSummary(null)
      return
    }
    let active = true
    setCartSummary(null)
    const timer = window.setTimeout(() => {
      void call<Preview>(workspace, '/dealer/preview', 'POST', { action_key: actionKey, lines })
        .then(result => { if (active) setCartSummary(result) })
        .catch(() => {})
    }, 140)
    return () => { active = false; window.clearTimeout(timer) }
  }, [workspace?.id, workspace?.member_id, invoiceId, invoiceReady, actionKey, lines])

  function add(product: Product) {
    setCart(current => {
      const key = Object.keys(current).find(id => current[id].product.item_id === product.item_id) || `product-${product.item_id}`
      return { ...current, [key]: { product, quantity: (current[key]?.quantity || 0) + 1 } }
    })
  }
  function quantity(id: string, delta: number) {
    setCart(current => {
      const row = current[id]
      if (!row) return current
      const next = row.quantity + delta
      if (next < 1) { const result = {...current}; delete result[id]; return result }
      return {...current, [id]: {...row, quantity: next}}
    })
  }
  async function submitPreview() {
    if (!workspace || !lines.length || (invoiceId && !invoiceReady)) return
    setBusy(true); setError(''); setNotice('')
    try { setGenerationResult(null); setPreview(await call<Preview>(workspace, '/dealer/preview', 'POST', { action_key: actionKey, lines })) }
    catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }
  async function confirmOrder() {
    if (!workspace || !preview) return
    setBusy(true); setError(''); setNotice('')
    try {
      const path = invoiceId ? `/dealer/invoices/${encodeURIComponent(invoiceId)}/replace` : '/dealer/invoices'
      const result = await call<{invoice_id: string; email_status?: 'accepted' | 'failed'; send_status?: 'accepted' | 'failed' | 'skipped'}>(workspace, path, 'POST', { action_key: actionKey, lines })
      setActionKey(crypto.randomUUID()); setCart({})
      setGenerationResult({ invoiceId: result.invoice_id, emailStatus: result.email_status, sendStatus: result.send_status, pdfStatus: 'failed' })
      try {
        const response = await requestStream(`/dealer/invoices/${encodeURIComponent(result.invoice_id)}/pdf`, workspace.id, {}, workspace.member_id)
        const url = URL.createObjectURL(await response.blob())
        const anchor = document.createElement('a'); anchor.href = url; anchor.download = `invoice-${result.invoice_id}.pdf`; anchor.click()
        URL.revokeObjectURL(url)
        setGenerationResult(current => current ? { ...current, pdfStatus: 'downloaded' } : current)
        setNotice(result.email_status === 'failed'
          ? `Invoice ${invoiceId ? 'updated' : 'created'} and PDF downloaded, but it could not be emailed to the Dealer. Check Zoho Books.`
          : `Invoice ${invoiceId ? 'updated' : 'created'} and emailed to the Dealer. The PDF has been downloaded.`)
      } catch (failure) {
        setNotice(`Invoice ${invoiceId ? 'updated' : 'created'}, but the PDF could not be downloaded: ${message(failure)}. Download it from the Invoices screen.`)
      }
    } catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }
  function closePreview() {
    if (busy) return
    setPreview(null)
    if (generationResult) {
      setGenerationResult(null)
      if (invoiceId) setParams({}, { replace: true })
    }
  }
  function viewInvoices() {
    if (busy) return
    setPreview(null)
    setGenerationResult(null)
    navigate('/dealer/invoices')
  }
  return <section className="dealer-page dealer-order-page">
    <header className="dealer-header"><div><span className="dealer-kicker">ORDERING</span><h1>{invoiceId ? 'Update invoice' : 'Add to Cart'}</h1><p>Choose products, review the order, then generate an invoice.</p></div></header>
    {error && !preview && <p role="alert" className="dealer-error">{error}</p>}
    {notice && <p role="status" className="dealer-success">{notice}</p>}
    <div className="dealer-order-grid">
      <section className="dealer-panel dealer-product-panel"><div className="dealer-search"><Search size={17}/><input value={query} onChange={event => setQuery(event.target.value)} placeholder="Search products" aria-label="Search products"/></div>
        <div className="dealer-product-list">{loadingProducts ? <p className="dealer-empty">Loading products…</p> : products.map(product => <article className="dealer-product" key={product.item_id}>
          <ProductImage product={product} workspace={workspace} /><div><strong>{product.name || product.item_name || 'Product'}</strong><span>{product.sku || product.description || 'Zoho Books item'}</span></div>
          <b>{money(Number(product.rate) || 0)}</b><button disabled={busy || (!!invoiceId && !invoiceReady)} aria-label={`Add ${product.name || product.item_name}`} onClick={() => add(product)}><Plus size={17}/></button>
        </article>)}</div></section>
      <section className="dealer-panel dealer-cart-panel"><div className="dealer-panel-heading"><div><h2><ShoppingCart size={18}/> Your cart</h2><p>{invoiceItemsPending ? 'Loading invoice items…' : `${lines.length} product${lines.length === 1 ? '' : 's'}`}</p></div></div>
        {invoiceError && <div role="alert" className="dealer-error">{invoiceError} <button type="button" onClick={() => setInvoiceRetry(value => value + 1)}>Retry</button></div>}
        <div className="dealer-cart-list">{invoiceItemsPending ? <p className="dealer-empty" role="status">Loading invoice items…</p> : Object.entries(cart).map(([key, row]) => <article className="dealer-cart-row" key={key}>
          <ProductImage product={row.product} workspace={workspace} /><div className="dealer-cart-copy"><strong>{row.product.name || row.product.item_name || 'Product'}</strong><span>{money(Number(row.product.rate) || 0)} each</span></div>
          <div className="dealer-quantity"><button disabled={busy} aria-label="Decrease quantity" onClick={() => quantity(key, -1)}><Minus size={14}/></button><span>{row.quantity}</span><button disabled={busy} aria-label="Increase quantity" onClick={() => quantity(key, 1)}><Plus size={14}/></button></div>
          <button disabled={busy} className="dealer-remove" aria-label="Remove item" onClick={() => quantity(key, -row.quantity)}><Trash2 size={16}/></button>
        </article>)}</div>
        <div className="dealer-cart-footer">
          {lines.length > 0 && <div className="dealer-cart-summary" aria-label="Cart price summary">
            {cartSummary ? <>
              <div className="dealer-cart-summary-totals">
                <span>Discount <b>− {money(cartSummary.discount)}</b></span>
                <span>GST{cartSummary.gst_group ? ` · ${cartSummary.gst_group.tax_display_name || cartSummary.gst_group.tax_name}` : ''} <b>{money(cartSummary.gst)}</b></span>
                <span className="dealer-cart-summary-total">Total <b>{money(cartSummary.total)}</b></span>
              </div>
            </> : <p className="dealer-cart-summary-loading" aria-live="polite">Calculating discount and GST…</p>}
          </div>}
          <button className="dealer-primary dealer-submit" disabled={!lines.length || busy || (!!invoiceId && !invoiceReady)} onClick={() => void submitPreview()}>{busy ? 'Please wait…' : 'Submit order'}</button>
        </div>
      </section>
    </div>
    {preview && <div className="dealer-preview-backdrop"><section className={`dealer-preview${busy ? ' is-generating' : generationResult ? ' is-complete' : ''}`} role="dialog" aria-modal="true" aria-labelledby="dealer-preview-title">
      <div className="dealer-panel-heading"><div><span className="dealer-kicker">{busy ? 'PROCESSING ORDER' : generationResult ? 'COMPLETE' : 'FINAL REVIEW'}</span><h2 id="dealer-preview-title">{busy ? 'Creating invoice' : generationResult ? 'Invoice created' : 'Order preview'}</h2>{busy ? <p>Your cart is being added and the invoice is being emailed to the Dealer.</p> : generationResult ? <p>The invoice is ready and available from the Invoices page.</p> : <><p>Discount and GST are applied from this Dealer’s settings.</p>{invoiceId && invoiceStatus === 'due' && <p>Updating creates a replacement invoice and voids the original.</p>}</>}</div><button disabled={busy} className="dealer-close" onClick={closePreview} aria-label="Close preview">×</button></div>
      {busy ? <div className="dealer-generation-progress" role="status" aria-live="polite"><div className="dealer-generation-cart"><ShoppingCart size={30}/><span /></div><strong>Adding items to cart</strong><small>Creating invoice, emailing Dealer, and marking it as sent…</small><div className="dealer-generation-track"><span /></div></div> : generationResult ? <div className="dealer-generation-success" role="status" aria-live="polite"><CheckCircle2 size={48}/><strong>{invoiceId ? 'Updated invoice created' : 'Invoice created successfully'}</strong><p>{generationResult.emailStatus === 'failed' ? 'The invoice was created, but email delivery needs attention.' : generationResult.sendStatus === 'failed' ? 'The invoice was emailed, but Zoho could not mark it as Sent. It may still show as Draft.' : 'The invoice was emailed to the Dealer and marked as Sent.'}{generationResult.pdfStatus === 'downloaded' ? ' The PDF has also been downloaded.' : ' You can download the PDF from the Invoices page.'}</p><div className="dealer-generation-actions"><button type="button" onClick={viewInvoices}>View invoices <ArrowRight size={15}/></button><button type="button" onClick={closePreview}>Close</button></div></div> : <><div className="dealer-preview-lines">{preview.lines.map((line, index) => <div key={`${line.item_id}-${index}`}><span><strong>{line.name}</strong><small>{line.quantity} × {money(line.rate)} · Discount {line.discount_percent ?? 0}% ({money(line.discount)}) · GST {money(line.gst)}</small></span><b>{money(line.total)}</b></div>)}</div>
      <dl className="dealer-totals"><div><dt>Subtotal</dt><dd>{money(preview.subtotal)}</dd></div><div><dt>Discount ({preview.lines[0]?.discount_percent ?? 0}%)</dt><dd>− {money(preview.discount)}</dd></div><div><dt>GST{preview.gst_group ? ` · ${preview.gst_group.tax_display_name || preview.gst_group.tax_name}` : ''}</dt><dd>{money(preview.gst)}</dd></div><div className="dealer-total"><dt>Payable amount</dt><dd>{money(preview.total)}</dd></div></dl>
      {error && <p role="alert" className="dealer-error">{error}</p>}<button className="dealer-primary dealer-confirm" disabled={busy} onClick={() => void confirmOrder()}>{invoiceId ? 'Update Invoice' : 'Generate Invoice'}</button></>}
    </section></div>}
  </section>
}
