import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { KeyRound, LogOut } from 'lucide-react'
import { json, message, request, supabase, type Workspace } from '../services/officeApi'
import { useOffice } from '../contexts/OfficeContext'
import { useScopedResource } from '../hooks/useScopedResource'
import PageLoader from '../components/PageLoader'
import '../styles/dealer.css'

type Config = { account_member_id: string; account_name?: string; books_contact_id: string; discount_percent: number; gst_group_id?: string | null }
type Tax = { tax_id: string; tax_name?: string; tax_display_name?: string; tax_percentage?: number }
type Profile = { display_name?: string; phone?: string; avatar_path?: string; availability_status?: string; leave_end_date?: string | null; final_status?: string; final_status_until?: string | null; preferences?: Record<string, unknown> }
type AvailabilityStatus = 'active' | 'inactive' | 'on_leave' | 'be_right_back'
const call = <T,>(workspace: Workspace, path: string, method = 'GET', body?: unknown) =>
  request<T>(path, workspace.id, { method, body: body === undefined ? undefined : JSON.stringify(body) }, workspace.member_id)

export default function DealerSettings() {
  const { workspace, user, readOnly } = useOffice()
  const isOperator = !!workspace && (workspace.actor_role === 'owner' || workspace.actor_role === 'salesperson') && workspace.member_id !== user?.id
  const profile = useScopedResource<Profile>(
    !isOperator ? '/profile' : null,
  )
  const [name, setName] = useState('')
  const [phone, setPhone] = useState('')
  const [status, setStatus] = useState<AvailabilityStatus>('active')
  const [leaveEndDate, setLeaveEndDate] = useState('')
  const [avatarFile, setAvatarFile] = useState<File | null>(null)
  const [config, setConfig] = useState<Config | null>(null)
  const [taxes, setTaxes] = useState<Tax[]>([])
  const [discount, setDiscount] = useState('0')
  const [gstId, setGstId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  useEffect(() => {
    setName(profile.data?.display_name || user?.user_metadata?.display_name || '')
    setPhone(profile.data?.phone || '')
    const profileStatus = profile.data?.final_status || profile.data?.availability_status
    setStatus(profileStatus === 'inactive' || profileStatus === 'on_leave' || profileStatus === 'be_right_back' ? profileStatus : 'active')
    setLeaveEndDate(profile.data?.final_status_until || profile.data?.leave_end_date || '')
    setAvatarFile(null)
  }, [profile.data, user?.id])
  useEffect(() => {
    if (!workspace || !isOperator) return
    let active = true
    void call<Config>(workspace, '/dealer/config').then(result => {
      if (active) { setConfig(result); setDiscount(String(result.discount_percent ?? 0)); setGstId(result.gst_group_id || '') }
    }).catch(failure => { if (active) setError(message(failure)) })
    return () => { active = false }
  }, [workspace?.id, workspace?.member_id, isOperator])
  useEffect(() => {
    if (!workspace || !config) return
    let active = true
    void call<{items: Tax[]}>(workspace, `/dealer/accounts/${encodeURIComponent(config.account_member_id)}/gst-groups`)
      .then(result => { if (active) setTaxes(result.items || []) })
      .catch(failure => { if (active) setError(message(failure)) })
    return () => { active = false }
  }, [workspace?.id, workspace?.member_id, config?.account_member_id])
  async function save(event: FormEvent) {
    event.preventDefault()
    if (!workspace || !config || busy) return
    setBusy(true); setError(''); setNotice('')
    try {
      await call(workspace, `/dealer/${encodeURIComponent(workspace.member_id || workspace.id)}/mapping`, 'PUT',
        {...config, discount_percent: Number(discount), gst_group_id: gstId || null})
      setNotice('Dealer defaults saved.')
    } catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }
  async function saveProfile(event: FormEvent) {
    event.preventDefault()
    if (!workspace || busy || readOnly) return
    if (status === 'on_leave' && !leaveEndDate) { setError('Choose a leave end date.'); return }
    setBusy(true); setError(''); setNotice('')
    try {
      let avatarPath = profile.data?.avatar_path || null
      if (avatarFile && (!['image/png', 'image/jpeg', 'image/webp'].includes(avatarFile.type) || avatarFile.size > 5 * 1024 * 1024)) {
        throw new Error('Profile picture must be PNG, JPG, or WebP and no larger than 5 MB.')
      }
      if (avatarFile && supabase && user) {
        avatarPath = `${user.id}/avatar.${avatarFile.name.split('.').pop() || 'jpg'}`
        const upload = await supabase.storage.from('profile-avatars').upload(avatarPath, avatarFile, { upsert: true, contentType: avatarFile.type })
        if (upload.error) throw upload.error
      }
      await request('/profile', workspace.id, json('PATCH', {
        display_name: name.trim(), phone: phone.trim() || null, avatar_path: avatarPath,
        availability_status: status, leave_end_date: status === 'on_leave' ? leaveEndDate : null,
        final_status: status, final_status_until: status === 'on_leave' ? leaveEndDate : null,
        preferences: profile.data?.preferences || {},
      }))
      setNotice('Your profile was updated.')
      await profile.reload()
      window.dispatchEvent(new Event('guruconnect-profile-updated'))
    } catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }
  async function resetPassword() {
    if (!supabase || !user?.email || busy) return
    setBusy(true); setError(''); setNotice('')
    try {
      const result = await supabase.auth.resetPasswordForEmail(user.email, { redirectTo: `${window.location.origin}/reset` })
      if (result.error) throw result.error
      setNotice('Password reset instructions have been sent to your email.')
    } catch (failure) { setError(message(failure)) }
    finally { setBusy(false) }
  }
  async function logout() {
    if (!supabase || busy) return
    setBusy(true); setError('')
    try {
      const result = await supabase.auth.signOut()
      if (result.error) throw result.error
    } catch (failure) { setError(message(failure)); setBusy(false) }
  }
  const profileChanged = useMemo(() => !!avatarFile || name.trim() !== (profile.data?.display_name || '') || phone.trim() !== (profile.data?.phone || '') || status !== (profile.data?.final_status || profile.data?.availability_status || 'active') || leaveEndDate !== (profile.data?.final_status_until || profile.data?.leave_end_date || ''), [avatarFile, name, phone, status, leaveEndDate, profile.data])
  if (!isOperator) return <section className="settings-page">
    <header className="flow-page-header"><div><div className="page-kicker">ACCOUNT</div><h1 className="page-title">Settings</h1><p>Manage your profile, password and account access.</p></div></header>
    {(error || profile.error) && <p role="alert" className="flow-error">{error || profile.error}</p>}
    {notice && <p role="status" className="flow-note">{notice}</p>}
    <section className="flow-panel">
      <div className="settings-profile-heading"><div><h2>Your profile</h2><p>{user?.email} · {workspace?.name} · {workspace?.role}</p></div><div className="settings-account-actions"><button type="button" className="button button-secondary" disabled={busy} onClick={() => void resetPassword()}><KeyRound size={16} /> Reset password</button><button type="button" className="button button-quiet" disabled={busy} onClick={() => void logout()} aria-label="Log out"><LogOut size={18} /></button></div></div>
      {profile.loading && <PageLoader kind="settings" label="Loading your profile" detail="Preparing your account preferences." />}
      <form className="settings-form" onSubmit={event => void saveProfile(event)}>
      <label>Display name<input name="name" required minLength={2} maxLength={120} value={name} onChange={event => setName(event.target.value)} /></label>
      <label>Phone number<input name="phone" type="tel" pattern="\+?[0-9][0-9 ()-]{7,19}" value={phone} onChange={event => setPhone(event.target.value)} placeholder="+91 98765 43210" /></label>
      <label>Status<select name="availability_status" value={status} onChange={event => setStatus(event.target.value as AvailabilityStatus)}><option value="active">Active</option><option value="inactive">Inactive</option><option value="on_leave">On leave</option><option value="be_right_back">Be right back</option></select></label>
      {status === 'on_leave' && <label>Leave ends<input name="leave_end_date" type="date" required min={new Date().toISOString().slice(0, 10)} value={leaveEndDate} onChange={event => setLeaveEndDate(event.target.value)} /></label>}
      <label>Profile picture<input name="avatar" type="file" accept="image/png,image/jpeg,image/webp" onChange={event => setAvatarFile(event.target.files?.[0] || null)} />{avatarFile && <small>{avatarFile.name}</small>}</label>
      <button className="button button-primary" disabled={busy || profile.loading || !profileChanged || readOnly}>{busy ? 'Updating…' : 'Update profile'}</button>
      </form>
    </section>
  </section>
  return <section className="dealer-page">
    <header className="dealer-header"><div><span className="dealer-kicker">DEALER CONFIGURATION</span><h1>Settings</h1><p>Manage this Dealer’s invoice account, discount and GST defaults.</p></div></header>
    {(error) && <p role="alert" className="dealer-error">{error}</p>}
    {notice && <p role="status" className="dealer-success">{notice}</p>}
    {config && <form className="dealer-panel dealer-setup-panel" onSubmit={event => void save(event)}>
      <label>Zoho Books account<input value={config.account_name || config.account_member_id} readOnly /></label>
      <label>Dealer contact<input value={config.books_contact_id} readOnly /></label>
      <label>Dealer-wide discount (%)<input type="number" min="0" max="100" step="0.01" value={discount} onChange={event => setDiscount(event.target.value)} required /></label>
      <label>GST Group<select value={gstId} onChange={event => setGstId(event.target.value)}><option value="">No GST Group</option>{taxes.map(tax =>
        <option key={tax.tax_id} value={tax.tax_id}>{tax.tax_display_name || tax.tax_name} ({tax.tax_percentage ?? 0}%)</option>)}</select></label>
      <button className="dealer-primary" disabled={busy}>{busy ? 'Saving…' : 'Save invoice defaults'}</button>
    </form>}
  </section>
}
