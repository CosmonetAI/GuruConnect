import { useEffect, useState, type FormEvent, type KeyboardEvent } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { ArrowRight, AudioLines, Clock3, Mail, Plus, RefreshCw, X } from 'lucide-react'
import PageLoader from '../../components/PageLoader'
import { OfficeDialog, OfficeNotice } from '../../components/OfficeUi'
import FilterBar from '../../components/FilterBar/FilterBar'
import { useScopedResource } from '../../hooks/useScopedResource'
import { json, request } from '../../services/officeApi'
import { useOffice } from '../../contexts/OfficeContext'
import { enquiryListPath, type EnquiryPage } from '../../services/enquiryService'
import type { Enquiry } from '../../types/enquiry'
import { recordingStatusFromEnquiry } from '../../recording/status'
import { formatCustomerName } from '../../utils/formatCustomerName'
import WalkinRegistration from '../Walkins/WalkinRegistration'
import './EnquiriesList.css'

type MissedVisitor = {
  id: string; visitId: string; visitNumber: string; ticketNumber: string | null; ticketDate: string; ticketTime: string; customerName: string; mobileNumber: string; email: string; purpose: string; assignedAgentName: string; checkInAt: string; missedAt: string; updatedAt: string; expiresAt: string; lastFollowUpSentAt?: string | null; lastFollowUpSource?: 'automatic' | 'manual' | null; payload: Record<string, unknown>; followUp?: boolean; reason?: string
}
type MailVisitor = Pick<MissedVisitor, 'visitId' | 'customerName' | 'email' | 'reason'>
type MailSender = { name: string; email: string; phone: string }
const CC_EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
type Profile = { display_name?: string; phone?: string | null }

function startSessionUrl(enquiry: Enquiry) { const params = new URLSearchParams({ start: '1', name: enquiry.customerName, enquiryId: enquiry.id, stage: enquiry.stage ?? 'new' }); if (enquiry.phone) params.set('phone', enquiry.phone); if (enquiry.email) params.set('email', enquiry.email); return `/ai-chats?${params}` }
function formatDate(value: string) { return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value)) }
function fieldLabel(key: string) { return key.replace(/[A-Z]/g, character => ` ${character}`).replace(/_/g, ' ').replace(/^./, character => character.toUpperCase()) }
function fieldValue(value: unknown) { if (value === null || value === undefined || value === '') return 'Not provided'; if (typeof value === 'boolean') return value ? 'Yes' : 'No'; if (typeof value === 'object') return JSON.stringify(value); return String(value) }
function customerTypeLabel(value: string | undefined) { return value === 'Retail' || value === 'Retail customer' || value === 'customer' ? 'Retail customer' : value === 'Dealer' || value === 'Vendor' || value === 'vendor' ? 'Vendor' : value || 'Not provided' }
function reasonFor(visitor: Pick<MissedVisitor, 'reason' | 'followUp'>) { return visitor.reason || (visitor.followUp ? 'Nothing useful detected' : 'Session not started') }
function firstName(value: string) { return formatCustomerName(value).split(' ')[0] || 'there' }
function mailTemplate(visitor: Pick<MissedVisitor, 'customerName' | 'reason' | 'followUp'> | string, sender: MailSender = { name: 'Sales team', email: '', phone: '' }) {
  const details = typeof visitor === 'string' ? { customerName: visitor, reason: 'Session not started', followUp: false } : visitor
  const sessionNotStarted = reasonFor(details) === 'Session not started'
  const subject = sessionNotStarted ? 'Following up after your visit' : 'Following up on your enquiry'
  const body = sessionNotStarted
    ? 'We noticed that your visit ended before a session was started. If you would like to continue the conversation, reschedule, or set up a connect-back, reply to this email and our sales team will help.'
    : 'We wanted to check whether you still need help with a product, quote, invoice, or anything else. Reply with what you would like to discuss and our sales team will help.'
  const phone = sender.phone ? `\n${sender.phone}` : ''
  return { subject, content: `Hi ${firstName(details.customerName)},\n\n${body}\n\nRegards,\n${sender.name}\n${sender.email}${phone}` }
}

function FollowUpMailDialog({ visitor, sender, workspaceId, onClose, onSent }: { visitor: MailVisitor; sender: MailSender; workspaceId: string; onClose: () => void; onSent: () => void }) {
  const initial = mailTemplate(visitor, sender); const [subject, setSubject] = useState(initial.subject); const [content, setContent] = useState(initial.content); const [ccAddresses, setCcAddresses] = useState<string[]>([]); const [ccDraft, setCcDraft] = useState(''); const [busy, setBusy] = useState(false); const [error, setError] = useState(''); const [sent, setSent] = useState(false)
  function addCcAddresses(value: string) {
    const parts = value.split(/[,\s;]+/).filter(Boolean); const hasTrailingSeparator = /[,\s;]$/.test(value); const complete = hasTrailingSeparator ? parts : parts.slice(0, -1); const draft = hasTrailingSeparator ? '' : (parts.at(-1) || '')
    const valid = complete.filter(address => CC_EMAIL_RE.test(address)); if (valid.length) setCcAddresses(current => [...current, ...valid.filter(address => !current.includes(address))]); setCcDraft(draft)
  }
  function commitCcDraft() { if (CC_EMAIL_RE.test(ccDraft.trim())) addCcAddresses(`${ccDraft.trim()},`) }
  function removeCcAddress(address: string) { setCcAddresses(current => current.filter(item => item !== address)) }
  async function submit(event: FormEvent) { event.preventDefault(); if (busy) return; const addresses = [...ccAddresses]; if (CC_EMAIL_RE.test(ccDraft.trim()) && !addresses.includes(ccDraft.trim())) addresses.push(ccDraft.trim()); setBusy(true); setError(''); try { await request('/follow-up-emails', workspaceId, json('POST', { visitId: visitor.visitId, ccAddress: addresses.join(','), subject, content })); setSent(true); onSent() } catch (reason) { setError(reason instanceof Error ? reason.message : 'The email could not be sent.') } finally { setBusy(false) } }
  return <OfficeDialog title={`Email ${formatCustomerName(visitor.customerName)}`} close={onClose} busy={busy} className="follow-up-mail-dialog">{sent ? <div className="follow-up-mail-sent"><strong>Email sent</strong><span>Sent to {visitor.email}.</span><button type="button" className="button button-primary" onClick={onClose}>Done</button></div> : <form onSubmit={submit} className="follow-up-mail-form"><p className="follow-up-mail-recipient">To <strong>{visitor.email}</strong></p><label>CC <span className="follow-up-cc-input">{ccAddresses.map(address => <button type="button" className="follow-up-cc-pill" key={address} onClick={() => removeCcAddress(address)} aria-label={`Remove ${address}`}>{address}<span aria-hidden="true">×</span></button>)}<input value={ccDraft} onChange={event => addCcAddresses(event.target.value)} onBlur={commitCcDraft} onKeyDown={event => { if (event.key === 'Backspace' && !ccDraft && ccAddresses.length) removeCcAddress(ccAddresses.at(-1)!); }} placeholder={ccAddresses.length ? 'Add another address' : 'Optional, comma-separated'} /></span></label><label>Subject <input required value={subject} onChange={event => setSubject(event.target.value)} /></label><label>Body <textarea required rows={10} value={content} onChange={event => setContent(event.target.value)} /></label>{error && <OfficeNotice error>{error}</OfficeNotice>}<div className="follow-up-mail-actions"><button type="button" className="button button-secondary" disabled={busy} onClick={() => { const next = mailTemplate(visitor, sender); setSubject(next.subject); setContent(next.content) }}>Reset template</button><button type="submit" className="button button-primary" disabled={busy}>{busy ? 'Sending…' : 'Send email'}</button></div></form>}</OfficeDialog>
}

function EditMissedVisitorDialog({ visitor, workspaceId, onClose, onSaved }: { visitor: MissedVisitor; workspaceId: string; onClose: () => void; onSaved: () => void }) {
  const [customerName, setCustomerName] = useState(visitor.customerName); const [mobileNumber, setMobileNumber] = useState(visitor.mobileNumber); const [email, setEmail] = useState(visitor.email); const [busy, setBusy] = useState(false); const [error, setError] = useState('')
  async function submit(event: FormEvent) { event.preventDefault(); if (busy) return; setBusy(true); setError(''); try { await request(`/walkins/${encodeURIComponent(visitor.visitId)}/contact`, workspaceId, json('PATCH', { expectedUpdatedAt: visitor.updatedAt, customerName, mobileNumber, email })); onSaved(); onClose() } catch (reason) { setError(reason instanceof Error ? reason.message : 'The ticket could not be updated.') } finally { setBusy(false) } }
  return <OfficeDialog title={`Edit ${visitor.ticketNumber || visitor.visitNumber}`} close={onClose} busy={busy} className="follow-up-edit-dialog"><p className="follow-up-edit-intro">Only the customer name, phone, and email can be changed. Ticket timing, purpose, assignment, and status stay locked.</p><form onSubmit={submit} className="follow-up-edit-form"><label>Customer name<input required minLength={2} maxLength={150} value={customerName} onChange={event => setCustomerName(event.target.value)} /></label><label>Phone<input required minLength={7} maxLength={20} value={mobileNumber} onChange={event => setMobileNumber(event.target.value)} /></label><label>Email<input type="email" maxLength={320} value={email} onChange={event => setEmail(event.target.value)} placeholder="Optional" /></label>{error && <OfficeNotice error>{error}</OfficeNotice>}<div className="follow-up-mail-actions"><button type="button" className="button button-secondary" disabled={busy} onClick={onClose}>Cancel</button><button type="submit" className="button button-primary" disabled={busy}>{busy ? 'Saving…' : 'Save changes'}</button></div></form></OfficeDialog>
}

function MissedVisitorDetailsDialog({ visitor, onClose, onMail, onEdit }: { visitor: MissedVisitor; onClose: () => void; onMail: (visitor: MailVisitor) => void; onEdit: (visitor: MissedVisitor) => void }) {
  const payload = Object.entries(visitor.payload || {}).filter(([key, value]) => value !== '' && value !== null && value !== undefined && !['customerName', 'mobileNumber', 'email', 'purpose'].includes(key))
  return <OfficeDialog title={<span className="missed-visitor-details-title"><span>{formatCustomerName(visitor.customerName)}</span><strong>{reasonFor(visitor)}</strong></span>} close={onClose} className="missed-visitor-details-dialog">
    <div className="missed-visitor-details-heading"><span>{visitor.visitNumber}</span></div>
    <dl className="missed-visitor-details-grid"><div><dt>Ticket number</dt><dd>{visitor.ticketNumber ?? visitor.visitNumber}</dd></div><div><dt>Ticket date</dt><dd>{visitor.ticketDate}</dd></div><div><dt>Ticket time</dt><dd>{visitor.ticketTime}</dd></div><div><dt>Mobile</dt><dd>{visitor.mobileNumber || 'Not provided'}</dd></div><div><dt>Email</dt><dd>{visitor.email || 'Not provided'}</dd></div><div><dt>Purpose</dt><dd>{visitor.purpose || 'Not provided'}</dd></div><div><dt>Assigned salesperson</dt><dd>{visitor.assignedAgentName || 'Not assigned'}</dd></div><div><dt>Follow-up window ends</dt><dd>{visitor.expiresAt ? formatDate(visitor.expiresAt) : 'Not provided'}</dd></div><div><dt>Last follow-up sent</dt><dd>{visitor.lastFollowUpSentAt ? `${formatDate(visitor.lastFollowUpSentAt)} · ${visitor.lastFollowUpSource === 'manual' ? 'Manual' : 'Automatic'}` : 'Not sent'}</dd></div><div><dt>Appointment status</dt><dd>{fieldValue(visitor.payload?.appointmentStatus || visitor.payload?.appointment_status || 'Walk-in')}</dd></div></dl>
    {!!payload.length && <div className="missed-visitor-details-fields">{payload.map(([key, value]) => <div key={key}><span>{fieldLabel(key)}</span><strong>{fieldValue(value)}</strong></div>)}</div>}
    <div className="missed-visitor-details-actions">{!visitor.followUp && <button type="button" className="button button-secondary" onClick={() => onEdit(visitor)}>Edit contact</button>}{!visitor.followUp && <button type="button" className="missed-visitor-mail" disabled={!visitor.email} onClick={() => onMail({ visitId: visitor.visitId, customerName: visitor.customerName, email: visitor.email, reason: visitor.reason })}><Mail size={14} />{visitor.email ? 'Mail customer' : 'Email not provided'}</button>}</div>
  </OfficeDialog>
}

function MissedVisitorCard({ visitor, onOpen }: { visitor: MissedVisitor; onOpen: (visitor: MissedVisitor) => void }) {
  function open(event?: KeyboardEvent<HTMLElement>) { if (event && event.key !== 'Enter' && event.key !== ' ') return; event?.preventDefault(); onOpen(visitor) }
  return <article className="missed-visitor-card" role="button" tabIndex={0} onClick={() => onOpen(visitor)} onKeyDown={open} aria-label={`Open details for ${formatCustomerName(visitor.customerName)}`}><span className="missed-visitor-ticket-number">{visitor.ticketNumber ?? visitor.visitNumber}</span><h3>{formatCustomerName(visitor.customerName)}</h3><dl className="missed-visitor-summary"><div><dt>Ticket date</dt><dd>{visitor.ticketDate}</dd></div><div><dt>Ticket time</dt><dd>{visitor.ticketTime}</dd></div><div><dt>Mobile</dt><dd>{visitor.mobileNumber || 'Not provided'}</dd></div><div><dt>Email</dt><dd>{visitor.email || 'Not provided'}</dd></div><div className="missed-visitor-reason"><dt>Reason</dt><dd>{visitor.reason || (visitor.followUp ? 'Nothing useful detected' : 'Session not started')}</dd></div></dl></article>
}

export default function EnquiriesList() {
  const location = useLocation(); const confirmation = (location.state as { confirmation?: string } | null)?.confirmation; const [filters, setFilters] = useState<{ query?: string; channel?: string; branch?: string }>({}); const [debounced, setDebounced] = useState(filters); const [page, setPage] = useState(1); const { workspace, user } = useOffice(); const profile = useScopedResource<Profile>('/profile'); const result = useScopedResource<EnquiryPage>(enquiryListPath({ page, ...debounced })); const data = result.data
  const sender: MailSender = { name: formatCustomerName(profile.data?.display_name || user?.user_metadata?.display_name || 'Sales team'), email: user?.email || '', phone: profile.data?.phone || '' }
  const showRegisterVisitor = workspace?.role === 'owner' || workspace?.role === 'salesperson'
  const [missedOpen, setMissedOpen] = useState(false); const [missedLoading, setMissedLoading] = useState(false); const [missedError, setMissedError] = useState(''); const [missedVisitors, setMissedVisitors] = useState<MissedVisitor[]>([]); const [detailVisitor, setDetailVisitor] = useState<MissedVisitor | null>(null); const [mailVisitor, setMailVisitor] = useState<MailVisitor | null>(null); const [editVisitor, setEditVisitor] = useState<MissedVisitor | null>(null); const [registerVisitorOpen, setRegisterVisitorOpen] = useState(false); const [isPhoneViewport, setIsPhoneViewport] = useState(() => typeof window !== 'undefined' && window.matchMedia('(max-width: 760px)').matches)
  useEffect(() => { const timer = setTimeout(() => setDebounced(filters), 250); return () => clearTimeout(timer) }, [filters])
  useEffect(() => {
    const media = window.matchMedia('(max-width: 760px)')
    const syncViewport = () => { setIsPhoneViewport(media.matches); if (!media.matches) setRegisterVisitorOpen(false) }
    syncViewport()
    media.addEventListener?.('change', syncViewport)
    return () => media.removeEventListener?.('change', syncViewport)
  }, [])
  useEffect(() => {
    if (!registerVisitorOpen) return
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => { document.body.style.overflow = previousOverflow }
  }, [registerVisitorOpen])
  async function loadMissedVisitors() { if (!workspace) return; setMissedLoading(true); setMissedError(''); try { const response = await request<{ items: MissedVisitor[] }>('/walkins/missed-visitors', workspace.id); setMissedVisitors(response.items || []) } catch (reason) { setMissedError(reason instanceof Error ? reason.message : 'Missed visitors could not be loaded.') } finally { setMissedLoading(false) } }
  function openMissedVisitors() { setMissedOpen(true); void loadMissedVisitors() }
  const registerVisitorAction = showRegisterVisitor ? (isPhoneViewport
    ? <button type="button" className="button button-primary" onClick={() => setRegisterVisitorOpen(true)}><Plus size={16} /> Register visitor</button>
    : <Link className="button button-primary" to="/enquiries/register"><Plus size={16} /> Register visitor</Link>) : null

  return <div>
    <header className="flow-page-header"><div><div className="page-kicker">SALES INBOX</div><h1 className="page-title">Enquiries</h1><p>Capture, qualify, and progress every customer opportunity from first conversation to next action.</p></div><div className="enquiries-header-actions"><button type="button" className="button button-secondary" onClick={openMissedVisitors}><Clock3 size={16} /> Missed visitors</button>{registerVisitorAction}</div></header>
    {confirmation && <p role="status" className="flow-note">{confirmation}</p>}
    <section className="flow-panel"><FilterBar channels={['Incoming Call', 'Outgoing Call', 'Retail Walk-in', 'Dealership', 'Project', 'Supported WhatsApp', 'Email', 'Other']} branches={[...new Set(data?.items.map(item => item.branch) ?? [])]} onChange={next => { setFilters(previous => ({ ...previous, ...next })); setPage(1) }} /></section>
    {result.error && <div className="flow-error" role="alert">{result.error} <button type="button" onClick={() => void result.reload()}>Try again</button></div>}
    {result.loading && <PageLoader kind="enquiries" label={data ? 'Refreshing sales inbox' : 'Loading sales inbox'} detail="Organising customer conversations and next actions." />}
    <div className="enquiries-grid">{data?.items.map(enquiry => { const status = recordingStatusFromEnquiry(enquiry.recording); return <article key={enquiry.id} className="enquiry-card" aria-labelledby={`enquiry-${enquiry.id}`}>
      <div className="enquiry-card-header"><Link id={`enquiry-${enquiry.id}`} className="enquiry-id" to={`/enquiries/${enquiry.id}`}>{enquiry.enquiryNumber ?? enquiry.id}</Link>{enquiry.conversationId && <span className={`recording-state-pill status-${status.key}`}><AudioLines size={14} /> {status.label}</span>}</div>
      <h2 className="enquiry-customer">{formatCustomerName(enquiry.customerName)}</h2><div className="enquiry-contact-row"><p className="muted">{enquiry.phone || 'Phone not provided'}</p><p className="muted">{enquiry.email || 'Email not provided'}</p></div>
      {enquiry.forwardedBy && <div className="enquiry-forwarded-detail"><span className="enquiry-detail-label">Forwarded by</span><span className="enquiry-forwarded-pill">{formatCustomerName(enquiry.forwardedBy)}</span></div>}
      <dl className="enquiry-list-meta"><div><dt>Assigned executive</dt><dd>{enquiry.assignedSalesperson || enquiry.assignedSalespersonEmail || enquiry.assignedExecutive || 'Assigned executive'}</dd></div><div><dt>Source</dt><dd>{enquiry.channel || 'Not provided'}</dd></div><div><dt>Customer type</dt><dd>{customerTypeLabel(enquiry.customerType)}</dd></div>{enquiry.company && <div><dt>Organisation</dt><dd>{enquiry.company}</dd></div>}</dl>
      <div className="enquiry-card-actions"><Link className="button button-secondary" to={`/enquiries/${enquiry.id}`}>View enquiry <ArrowRight size={15} /></Link><Link className="button button-primary" to={startSessionUrl(enquiry)}>Continue conversation</Link></div>
    </article> })}</div>
    {!result.loading && !result.error && !data?.items.length && <div className="flow-empty"><h2>No enquiries found</h2><p>{filters.query || filters.channel || filters.branch ? 'Try adjusting the filters.' : 'Capture your first customer conversation to start the sales workflow.'}</p>{registerVisitorAction}</div>}
    <footer className="list-pagination"><span>{data?.total ?? 0} enquiries · Page {page} of {Math.max(1, data?.totalPages ?? 1)}</span><div><button disabled={page === 1 || result.loading} onClick={() => setPage(value => value - 1)}>Previous</button><button disabled={result.loading || !data || page >= data.totalPages} onClick={() => setPage(value => value + 1)}>Next</button><button aria-label="Refresh enquiries" disabled={result.loading} onClick={() => void result.reload()}><RefreshCw size={16} /></button></div></footer>
    {missedOpen && <OfficeDialog title="Missed visitors" close={() => setMissedOpen(false)} className="missed-visitors-dialog"><p className="missed-visitors-intro">Visitors registered at reception who left without a started conversation. Follow-up details remain available for 14 days.</p>{missedError && <OfficeNotice error>{missedError}</OfficeNotice>}{missedLoading ? <PageLoader kind="walkins" label="Reviewing missed visitors" detail="Checking today’s visitor registrations and follow-up window." compact /> : missedVisitors.length ? <div className="missed-visitors-grid">{missedVisitors.map(visitor => <MissedVisitorCard key={visitor.id} visitor={visitor} onOpen={setDetailVisitor} />)}</div> : <div className="missed-visitors-empty"><Clock3 size={24} /><strong>No missed visitors</strong><span>Everyone currently has a started conversation or has been cleared from the follow-up window.</span></div>}</OfficeDialog>}
    {detailVisitor && <MissedVisitorDetailsDialog visitor={detailVisitor} onClose={() => setDetailVisitor(null)} onMail={visitor => { setDetailVisitor(null); setMailVisitor(visitor) }} onEdit={visitor => { setDetailVisitor(null); setEditVisitor(visitor) }} />}
    {mailVisitor && workspace && <FollowUpMailDialog visitor={mailVisitor} sender={sender} workspaceId={workspace.id} onClose={() => setMailVisitor(null)} onSent={() => void loadMissedVisitors()} />}
    {editVisitor && workspace && <EditMissedVisitorDialog visitor={editVisitor} workspaceId={workspace.id} onClose={() => setEditVisitor(null)} onSaved={() => void loadMissedVisitors()} />}
    {registerVisitorOpen && isPhoneViewport && <div className="mobile-registration-backdrop" role="presentation">
      <section className="mobile-registration-modal" role="dialog" aria-modal="true" aria-labelledby="mobile-registration-title">
        <div className="mobile-registration-modal-heading"><div><span>VISITOR REGISTRATION</span><h2 id="mobile-registration-title">Register a visitor</h2></div><button type="button" aria-label="Close visitor registration" onClick={() => setRegisterVisitorOpen(false)}><X size={19} /></button></div>
        <div className="mobile-registration-modal-body"><WalkinRegistration enquiryMode embedded onClose={() => setRegisterVisitorOpen(false)} /></div>
      </section>
    </div>}
  </div>
}
