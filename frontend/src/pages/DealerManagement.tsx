import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { Search, Settings2, X } from 'lucide-react'
import { useScopedResource } from '../hooks/useScopedResource'
import { json, message, request, type Member } from '../services/officeApi'
import { useOffice } from '../contexts/OfficeContext'
import '../styles/dealer.css'

type Account = { member_id: string; name: string; role: string; connected: boolean }
type Tax = { tax_id: string; tax_name?: string; tax_display_name?: string; tax_percentage?: number }
type Mapping = { configured: boolean; account_member_id?: string; discount_percent?: number; gst_group_id?: string | null }
type Dealer = { user_id: string; display_name?: string; email?: string; role: 'dealer'; status: string; created_at?: string; member_created_at?: string; account_name?: string; mapping_configured?: boolean; discount_percent?: number }
type MappingOverride = { account_name?: string; mapping_configured?: boolean; discount_percent?: number }

const formatAddedDate = (value?: string) => {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '—' : new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' }).format(date)
}

export default function DealerManagement() {
  const { workspace, workspaces, user } = useOffice()
  const team = useScopedResource<{items: Member[]}>(workspace?.role === 'owner' ? '/team' : null)
  const [accounts, setAccounts] = useState<Account[]>([])
  const [taxes, setTaxes] = useState<Tax[]>([])
  const [dealerId, setDealerId] = useState('')
  const [search, setSearch] = useState('')
  const [configOpen, setConfigOpen] = useState(false)
  const [mappingLoading, setMappingLoading] = useState(false)
  const [accountsLoading, setAccountsLoading] = useState(false)
  const [accountId, setAccountId] = useState('')
  const [discount, setDiscount] = useState('0')
  const [gstId, setGstId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [mappingOverrides, setMappingOverrides] = useState<Record<string, MappingOverride>>({})
  const mappingAccountId = useRef('')

  useEffect(() => {
    let active = true
    if (workspace?.role === 'salesperson') {
      const memberId = workspace.member_id || user?.id || ''
      setAccounts(memberId ? [{ member_id: memberId, name: workspace.display_name || user?.email || 'Sales Rep', role: 'salesperson', connected: true }] : [])
      setAccountsLoading(false)
      return () => { active = false }
    }
    setAccountsLoading(true)
    void request<{items: Account[]}>('/dealer/accounts', workspace?.id, {}, workspace?.member_id)
      .then(result => { if (active) setAccounts(result.items || []) })
      .catch(failure => { if (active) setError(message(failure)) })
      .finally(() => { if (active) setAccountsLoading(false) })
    return () => { active = false }
  }, [user?.email, workspace?.display_name, workspace?.id, workspace?.member_id, workspace?.role])

  useEffect(() => {
    if (!dealerId || !workspace) { setMappingLoading(false); return }
    let active = true
    setMappingLoading(true)
    setError('')
    void request<Mapping>(`/dealer/${encodeURIComponent(dealerId)}/mapping`, workspace.id, {}, workspace.member_id)
      .then(result => {
        if (!active) return
        if (result.configured) {
          mappingAccountId.current = result.account_member_id || ''
          setAccountId(result.account_member_id || '')
          setDiscount(String(result.discount_percent ?? 0))
          setGstId(result.gst_group_id || '')
        } else {
          mappingAccountId.current = ''
          setAccountId('')
          setDiscount('0')
          setGstId('')
          setTaxes([])
        }
      }).catch(failure => { if (active) setError(message(failure)) })
      .finally(() => { if (active) setMappingLoading(false) })
    return () => { active = false }
  }, [dealerId, workspace?.id, workspace?.member_id])

  useEffect(() => {
    if (!accountId || !workspace || !dealerId) {
      setTaxes([])
      setGstId('')
      return
    }
    let active = true
    const preserveGstSelection = mappingAccountId.current === accountId
    mappingAccountId.current = ''
    setTaxes([])
    if (!preserveGstSelection) setGstId('')
    setError('')
    void request<{items: Tax[]}>(`/dealer/${encodeURIComponent(dealerId)}/accounts/${encodeURIComponent(accountId)}/gst-groups`, workspace.id, {}, workspace.member_id)
      .then(taxResult => {
        if (!active) return
        if (taxResult.items && taxResult.items.length > 0) {
          setTaxes(taxResult.items)
          setError('')
        } else {
          setTaxes([])
          setGstId('')
          setError('No GST groups found for the selected account')
        }
      })
      .catch(failure => {
        if (active) {
          setError(`Failed to load GST groups: ${message(failure)}`)
          setTaxes([])
        }
      })
    return () => { active = false }
  }, [dealerId, accountId, workspace?.id, workspace?.member_id])

  const dealers = useMemo<Dealer[]>(() => {
    const available = workspace?.role === 'salesperson'
      ? workspaces.filter(member => member.role === 'dealer').map(member => ({
          user_id: member.member_id || member.id,
          display_name: member.display_name,
          email: undefined,
          role: 'dealer' as const,
          status: 'active',
          created_at: undefined,
          member_created_at: member.member_created_at,
          account_name: member.account_name,
          mapping_configured: member.mapping_configured,
          discount_percent: member.discount_percent,
        }))
      : (team.data?.items || []).filter(member => member.role === 'dealer' && member.status === 'active').map(member => ({
          user_id: member.user_id,
          display_name: member.display_name,
          email: member.email,
          role: 'dealer' as const,
          status: member.status,
          created_at: member.created_at,
          member_created_at: undefined,
          account_name: member.account_name,
          mapping_configured: member.mapping_configured,
          discount_percent: member.discount_percent,
        }))
    return available.sort((left, right) => {
      const leftTime = new Date(left.created_at || left.member_created_at || 0).getTime()
      const rightTime = new Date(right.created_at || right.member_created_at || 0).getTime()
      return rightTime - leftTime
    })
  }, [team.data?.items, workspaces, workspace?.role])

  const filteredDealers = useMemo(() => {
    const query = search.trim().toLowerCase()
    if (!query) return dealers
    return dealers.filter(dealer => `${dealer.display_name || ''} ${dealer.email || ''} ${dealer.account_name || ''} ${dealer.status}`.toLowerCase().includes(query))
  }, [dealers, search])
  const selectedDealer = dealers.find(dealer => dealer.user_id === dealerId)

  function openConfig(id: string) {
    setError('')
    setNotice('')
    mappingAccountId.current = ''
    setAccountId('')
    setDiscount('0')
    setGstId('')
    setDealerId(id)
    setConfigOpen(true)
  }

  function closeConfig() {
    if (!busy) setConfigOpen(false)
  }

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!workspace || !dealerId || busy) return
    setBusy(true); setError(''); setNotice('')
    try {
      await request(`/dealer/${encodeURIComponent(dealerId)}/mapping`, workspace.id,
        json('PUT', { account_member_id: accountId, discount_percent: Number(discount), gst_group_id: gstId || null }), workspace.member_id)
      const accountName = accounts.find(account => account.member_id === accountId)?.name
      setMappingOverrides(current => ({ ...current, [dealerId]: { account_name: accountName, mapping_configured: true, discount_percent: Number(discount) } }))
      setNotice('Dealer account mapping saved.')
      setConfigOpen(false)
    } catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }

  return <section className="dealer-page">
    <header className="dealer-header"><div><span className="dealer-kicker">ACCOUNT MAPPING</span><h1>Dealer setup</h1><p>Connect each Dealer to a Zoho Books account and configure its invoice defaults.</p></div></header>
    {(error || team.error) && <p role="alert" className="dealer-error">{error || team.error}</p>}
    {notice && <p role="status" className="dealer-success">{notice}</p>}
    <section className="dealer-panel dealer-directory-panel">
      <div className="dealer-directory-toolbar">
        <div className="dealer-search"><Search size={17}/><input value={search} onChange={event => setSearch(event.target.value)} placeholder="Search dealers" aria-label="Search dealers"/></div>
        <span className="dealer-directory-count">{filteredDealers.length} available dealer{filteredDealers.length === 1 ? '' : 's'}</span>
      </div>
      {team.loading ? <div className="dealer-loading-state" role="status"><span className="dealer-loading-spinner"/>Loading dealer configuration…</div> : filteredDealers.length ? <div className="dealer-directory-grid">
        {filteredDealers.map(dealer => {
          const override = mappingOverrides[dealer.user_id] || {}
          const accountName = override.account_name ?? dealer.account_name
          const configured = override.mapping_configured ?? dealer.mapping_configured
          const discountPercent = override.discount_percent ?? dealer.discount_percent
          return <article className="dealer-directory-card" key={dealer.user_id}>
            <div className="dealer-card-heading"><div className="dealer-card-avatar">{(dealer.display_name || dealer.email || 'D').slice(0, 1).toUpperCase()}</div><div className="dealer-card-title"><h2>{dealer.display_name || dealer.email || 'Dealer'}</h2><small>{dealer.email || 'Dealer workspace'}</small></div><span className={`dealer-status dealer-status-${dealer.status}`}>{dealer.status}</span></div>
            <div className="dealer-card-details"><div><span>Connected account</span><strong>{accountName || 'Not configured'}</strong></div><div><span>Dealer discount</span><strong>{configured && typeof discountPercent === 'number' ? `${discountPercent}%` : 'Not configured'}</strong></div><div><span>Added</span><strong>{formatAddedDate(dealer.created_at || dealer.member_created_at)}</strong></div></div>
            <div className="dealer-card-footer"><span className={`dealer-configuration-state${configured ? ' configured' : ''}`}>{configured ? 'Account mapped' : 'Needs configuration'}</span><button type="button" className="dealer-configure-button" onClick={() => openConfig(dealer.user_id)}><Settings2 size={15}/>Configure</button></div>
          </article>
        })}
      </div> : <p className="dealer-empty">{search.trim() ? 'No dealers match your search.' : 'No active dealers are available yet.'}</p>}
    </section>
    {configOpen && selectedDealer && <div className="dealer-config-backdrop" role="presentation" onClick={closeConfig}><section className="dealer-config-modal" role="dialog" aria-modal="true" aria-labelledby="dealer-config-title" onClick={event => event.stopPropagation()}>
      <div className="dealer-config-heading"><div><span className="dealer-kicker">DEALER CONFIGURATION</span><h2 id="dealer-config-title">{selectedDealer.display_name || selectedDealer.email || 'Dealer'}</h2><p>{selectedDealer.email || 'Configure invoice defaults for this Dealer.'}</p></div><button type="button" className="dealer-close" onClick={closeConfig} aria-label="Close dealer configuration"><X size={20}/></button></div>
      {mappingLoading ? <p className="dealer-empty">Loading dealer settings…</p> : <form className="dealer-config-form" onSubmit={event => void save(event)}>
        <label>Connected account<select required value={accountId} onChange={event => setAccountId(event.target.value)} disabled={accountsLoading}><option value="">{accountsLoading ? 'Loading accounts…' : 'Select an Owner or Sales Rep'}</option>{accounts.map(account => <option key={account.member_id} value={account.member_id} disabled={!account.connected}>{account.name} · {account.role}{account.connected ? '' : ' · Zoho Books not connected'}</option>)}</select></label>
        <label>Dealer-wide discount (%)<input type="number" min="0" max="100" step="0.01" value={discount} onChange={event => setDiscount(event.target.value)} required /></label>
        <label>GST Group<select value={gstId} onChange={event => setGstId(event.target.value)}><option value="">Select GST</option>{taxes.map(tax => <option key={tax.tax_id} value={tax.tax_id}>{tax.tax_display_name || tax.tax_name} ({tax.tax_percentage ?? 0}%)</option>)}</select></label>
        <div className="dealer-config-actions"><button type="button" onClick={closeConfig} disabled={busy}>Cancel</button><button className="dealer-primary" type="submit" disabled={busy || mappingLoading || accountsLoading || !accountId}>{busy ? 'Saving…' : 'Save Dealer setup'}</button></div>
      </form>}
    </section></div>}
  </section>
}
