import { useCallback, useEffect, useState } from 'react';
import { Clock, ShieldAlert } from 'lucide-react';
import {
  approveTemporaryAccess,
  listTemporaryAccess,
  rejectTemporaryAccess,
  requestTemporaryAccess,
  revokeTemporaryAccess,
} from '../../api/auth';
import { useAuth } from '../../context/AuthContext';
import './temporaryAccess.css';

const DURATION_OPTIONS = [
  { minutes: 15, label: '15 min' },
  { minutes: 60, label: '1 hour' },
  { minutes: 240, label: '4 hours' },
  { minutes: 1440, label: '24 hours' },
];

function formatDuration(minutes) {
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  const rem = minutes % 60;
  return rem > 0 ? `${hours}h ${rem}m` : `${hours}h`;
}

function formatRole(role) {
  if (!role) return '';
  return role.charAt(0).toUpperCase() + role.slice(1);
}

function formatExpiry(expiresAt) {
  if (!expiresAt) return '';
  const date = new Date(expiresAt);
  if (Number.isNaN(date.getTime())) return '';
  const diffMin = Math.ceil((date.getTime() - Date.now()) / 60_000);
  if (diffMin <= 0) return 'expiring now';
  return `${formatDuration(diffMin)} left (until ${date.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  })})`;
}

export default function TemporaryAccessPanel() {
  const { user, refreshUser } = useAuth();
  const [data, setData] = useState({
    items: [],
    audit_logs: [],
    eligible_target_role: null,
    can_approve_editor: false,
    can_approve_admin: false,
  });
  const [loading, setLoading] = useState(true);
  const [durationMinutes, setDurationMinutes] = useState(60);
  const [reason, setReason] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [busyGrantId, setBusyGrantId] = useState('');
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const loadGrants = useCallback(async () => {
    try {
      const next = await listTemporaryAccess();
      if (next) setData(next);
    } catch (err) {
      setError(err.message || 'Could not load temporary access requests.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let current = true;
    listTemporaryAccess()
      .then((next) => {
        if (current && next) setData(next);
      })
      .catch((err) => {
        if (current) setError(err.message || 'Could not load temporary access requests.');
      })
      .finally(() => {
        if (current) setLoading(false);
      });
    return () => {
      current = false;
    };
  }, []);

  if (!user || user.workspace_type === 'personal') {
    return null;
  }

  const canReview = data.can_approve_editor || data.can_approve_admin;
  const ownGrants = data.items.filter((item) => item.user_id === user.id);
  const ownActive = ownGrants.find((item) => item.status === 'active');
  const ownPending = ownGrants.find((item) => item.status === 'pending');

  const pendingRequests = data.items.filter((item) => item.status === 'pending');
  const activeGrants = data.items.filter((item) => item.status === 'active');
  const recentHistory = data.items
    .filter((item) => item.status !== 'pending' && item.status !== 'active')
    .slice(0, 5);

  function canDecideGrant(grant) {
    if (grant.user_id === user.id) return false;
    if (grant.requested_role === 'admin') return data.can_approve_admin;
    if (grant.requested_role === 'editor') return data.can_approve_editor;
    return false;
  }

  async function handleRequestSubmit(event) {
    event.preventDefault();
    if (!data.eligible_target_role) return;
    const trimmed = reason.trim();
    if (trimmed.length < 3) {
      setError('Add a short reason (at least 3 characters) before submitting.');
      return;
    }
    setSubmitting(true);
    setError('');
    setNotice('');
    try {
      await requestTemporaryAccess({
        requested_role: data.eligible_target_role,
        duration_minutes: durationMinutes,
        reason: trimmed,
      });
      setReason('');
      setNotice(`Requested temporary ${data.eligible_target_role} access.`);
      await loadGrants();
    } catch (err) {
      setError(err.message || 'Could not submit temporary access request.');
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDecision(grantId, action) {
    setBusyGrantId(grantId);
    setError('');
    setNotice('');
    try {
      if (action === 'approve') {
        await approveTemporaryAccess(grantId);
        setNotice('Temporary access approved.');
      } else if (action === 'reject') {
        await rejectTemporaryAccess(grantId);
        setNotice('Temporary access request declined.');
      } else if (action === 'revoke') {
        await revokeTemporaryAccess(grantId);
        setNotice('Temporary access revoked.');
      }
      await loadGrants();
      if (typeof refreshUser === 'function') {
        await refreshUser().catch(() => {});
      }
    } catch (err) {
      setError(err.message || 'Could not update temporary access.');
    } finally {
      setBusyGrantId('');
    }
  }

  return (
    <section
      className="settings-section temp-access-panel"
      aria-labelledby="temporary-access-title"
    >
      <div className="temp-access-header">
        <div>
          <span className="settings-section-kicker">Just-in-time permissions</span>
          <h2 id="temporary-access-title">Temporary role access</h2>
          <p>
            Time-limited role upgrades with approval, automatic downgrade on expiry, and an audit
            trail.
          </p>
        </div>
        <Clock size={18} aria-hidden="true" />
      </div>

      {notice && <p className="temp-access-feedback">{notice}</p>}
      {error && <p className="temp-access-error">{error}</p>}

      {loading ? (
        <p className="temp-access-empty">Loading temporary access...</p>
      ) : (
        <>
          {data.eligible_target_role && (
            <div className="temp-access-group">
              {ownActive ? (
                <div className="temp-access-banner">
                  <ShieldAlert size={16} aria-hidden="true" />
                  <span>
                    Temporary <strong>{formatRole(ownActive.requested_role)}</strong> access is
                    active: {formatExpiry(ownActive.expires_at)}.
                  </span>
                </div>
              ) : ownPending ? (
                <div className="temp-access-banner is-pending">
                  <Clock size={16} aria-hidden="true" />
                  <span>
                    Your request for temporary{' '}
                    <strong>{formatRole(ownPending.requested_role)}</strong> access (
                    {formatDuration(ownPending.duration_minutes)}) is awaiting approval.
                  </span>
                </div>
              ) : (
                <form className="temp-access-form" onSubmit={handleRequestSubmit}>
                  <div>
                    <strong>
                      Request temporary {formatRole(data.eligible_target_role)} access
                    </strong>
                  </div>
                  <div className="temp-access-durations" role="group" aria-label="Duration">
                    {DURATION_OPTIONS.map((option) => (
                      <button
                        key={option.minutes}
                        type="button"
                        className={`temp-access-duration-btn${durationMinutes === option.minutes ? ' is-selected' : ''}`}
                        onClick={() => setDurationMinutes(option.minutes)}
                      >
                        {option.label}
                      </button>
                    ))}
                  </div>
                  <label>
                    <span className="sr-only">Reason for temporary access</span>
                    <textarea
                      className="temp-access-reason"
                      placeholder="Why do you need temporary access? (e.g., Run monthly fee report)"
                      value={reason}
                      maxLength={300}
                      onChange={(event) => setReason(event.target.value)}
                    />
                  </label>
                  <button type="submit" className="temp-access-submit" disabled={submitting}>
                    {submitting
                      ? 'Submitting...'
                      : `Request ${formatRole(data.eligible_target_role)} access`}
                  </button>
                </form>
              )}
            </div>
          )}

          {canReview && (
            <>
              <div className="temp-access-group">
                <h3>Pending requests ({pendingRequests.length})</h3>
                {pendingRequests.length === 0 ? (
                  <p className="temp-access-empty">No pending temporary access requests.</p>
                ) : (
                  pendingRequests.map((grant) => (
                    <div key={grant.id} className="temp-access-item">
                      <div className="temp-access-item-copy">
                        <strong>
                          {grant.member_name} ({formatRole(grant.base_role)} →{' '}
                          {formatRole(grant.requested_role)})
                        </strong>
                        <span>
                          {grant.member_email} · {formatDuration(grant.duration_minutes)} ·{' '}
                          {grant.reason}
                        </span>
                      </div>
                      {canDecideGrant(grant) && (
                        <div className="temp-access-actions">
                          <button
                            type="button"
                            className="temp-access-btn is-approve"
                            disabled={busyGrantId === grant.id}
                            onClick={() => handleDecision(grant.id, 'approve')}
                          >
                            Approve
                          </button>
                          <button
                            type="button"
                            className="temp-access-btn is-reject"
                            disabled={busyGrantId === grant.id}
                            onClick={() => handleDecision(grant.id, 'reject')}
                          >
                            Reject
                          </button>
                        </div>
                      )}
                    </div>
                  ))
                )}
              </div>

              <div className="temp-access-group">
                <h3>Active temporary grants ({activeGrants.length})</h3>
                {activeGrants.length === 0 ? (
                  <p className="temp-access-empty">No active temporary grants right now.</p>
                ) : (
                  activeGrants.map((grant) => (
                    <div key={grant.id} className="temp-access-item">
                      <div className="temp-access-item-copy">
                        <strong>
                          {grant.member_name} · Temp {formatRole(grant.requested_role)}
                        </strong>
                        <span>
                          {grant.member_email} · {formatExpiry(grant.expires_at)}
                        </span>
                      </div>
                      {canDecideGrant(grant) && (
                        <div className="temp-access-actions">
                          <button
                            type="button"
                            className="temp-access-btn is-revoke"
                            disabled={busyGrantId === grant.id}
                            onClick={() => handleDecision(grant.id, 'revoke')}
                          >
                            Revoke early
                          </button>
                        </div>
                      )}
                    </div>
                  ))
                )}
              </div>
            </>
          )}

          {recentHistory.length > 0 && (
            <div className="temp-access-group">
              <h3>Recent history</h3>
              {recentHistory.map((grant) => (
                <div key={grant.id} className="temp-access-item">
                  <div className="temp-access-item-copy">
                    <strong>
                      {grant.member_name} ({formatRole(grant.base_role)} →{' '}
                      {formatRole(grant.requested_role)})
                    </strong>
                    <span>
                      {formatDuration(grant.duration_minutes)} · {grant.reason}
                    </span>
                  </div>
                  <span className={`temp-access-status-pill is-${grant.status}`}>
                    {grant.status}
                  </span>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  );
}
