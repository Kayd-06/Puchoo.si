import { useEffect, useMemo, useState } from 'react';
import { Mail, Send, X } from 'lucide-react';
import { fetchApi } from '../api/client';
import { detectEmailColumn } from '../utils/reminders';
import '../styles/remindAll.css';

function buildDefaultBody(columns) {
  const nameCol = columns.find((c) => /name|student|customer|party|client/i.test(c));
  const amountCol = columns.find((c) => /amount|due|balance|fee|total|pending/i.test(c));
  const greeting = nameCol ? `Hi {${nameCol}},` : 'Hello,';
  const detail = amountCol
    ? `This is a friendly reminder regarding your pending amount of {${amountCol}}.`
    : 'This is a friendly reminder from our team.';
  return `${greeting}\n\n${detail}\n\nThank you.`;
}

function statusLabel(status) {
  switch (status) {
    case 'valid':
      return 'Ready';
    case 'invalid':
      return 'Invalid email';
    case 'opted_out':
      return 'Opted out';
    case 'duplicate':
      return 'Duplicate';
    case 'unchecked':
      return 'Excluded';
    default:
      return status;
  }
}

export default function RemindAllModal({ workspaceId, columns = [], rows = [], onClose }) {
  const initialEmailCol = useMemo(() => detectEmailColumn(columns, rows), [columns, rows]);
  const [emailColumn, setEmailColumn] = useState(initialEmailCol);
  const [subjectTemplate, setSubjectTemplate] = useState('Friendly reminder');
  const [bodyTemplate, setBodyTemplate] = useState(() => buildDefaultBody(columns));
  const [selectedSet, setSelectedSet] = useState(() => new Set(rows.map((_, idx) => idx)));
  const [previewState, setPreviewState] = useState({ data: null, loading: false, error: '' });
  const [confirmed, setConfirmed] = useState(false);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState('');
  const [sendResult, setSendResult] = useState(null);

  const selectedIndices = useMemo(
    () => Array.from(selectedSet).sort((a, b) => a - b),
    [selectedSet],
  );

  const canPreview = Boolean(
    workspaceId && emailColumn && subjectTemplate.trim() && bodyTemplate.trim() && rows.length > 0,
  );

  useEffect(() => {
    if (!canPreview) {
      return undefined;
    }

    let cancelled = false;
    fetchApi('/v1/reminders/preview', {
      method: 'POST',
      body: JSON.stringify({
        workspace_id: workspaceId,
        email_column: emailColumn,
        subject_template: subjectTemplate,
        body_template: bodyTemplate,
        rows,
        selected_indices: selectedIndices,
      }),
    })
      .then((data) => {
        if (!cancelled) {
          setPreviewState({ data, loading: false, error: '' });
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setPreviewState({
            data: null,
            loading: false,
            error: err?.message || 'Could not load reminder preview.',
          });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [canPreview, workspaceId, emailColumn, subjectTemplate, bodyTemplate, rows, selectedIndices]);

  const preview = canPreview ? previewState.data : null;
  const previewError = canPreview ? previewState.error : '';

  function toggleRow(index) {
    setSendResult(null);
    setSelectedSet((prev) => {
      const next = new Set(prev);
      if (next.has(index)) {
        next.delete(index);
      } else {
        next.add(index);
      }
      return next;
    });
  }

  function insertPlaceholder(col) {
    setBodyTemplate((prev) => `${prev}{${col}}`);
  }

  async function handleSend() {
    if (!confirmed || sending) return;
    setSending(true);
    setSendError('');
    setSendResult(null);
    try {
      const data = await fetchApi('/v1/reminders/send', {
        method: 'POST',
        body: JSON.stringify({
          workspace_id: workspaceId,
          email_column: emailColumn,
          subject_template: subjectTemplate,
          body_template: bodyTemplate,
          rows,
          selected_indices: selectedIndices,
          confirmed: true,
        }),
      });
      setSendResult(data);
      setConfirmed(false);
    } catch (err) {
      setSendError(err?.message || 'Could not send reminder emails.');
    } finally {
      setSending(false);
    }
  }

  const validCount = preview?.valid_count ?? 0;
  const canSend = confirmed && !sending && validCount > 0 && !preview?.exceeds_batch_limit;

  return (
    <div className="remind-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="remind-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="remind-all-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="remind-modal-header">
          <h3 id="remind-all-modal-title">
            <Mail size={16} style={{ verticalAlign: 'text-bottom', marginRight: 6 }} />
            Remind all by email
          </h3>
          <button
            type="button"
            className="remind-modal-close"
            onClick={onClose}
            aria-label="Close reminder modal"
          >
            <X size={18} />
          </button>
        </div>

        <div className="remind-modal-body">
          <div className="remind-field">
            <label htmlFor="remind-email-column">Email column</label>
            <select
              id="remind-email-column"
              value={emailColumn}
              onChange={(event) => {
                setEmailColumn(event.target.value);
                setSendResult(null);
              }}
            >
              {columns.map((col) => (
                <option key={col} value={col}>
                  {col}
                </option>
              ))}
            </select>
          </div>

          <div className="remind-field">
            <label htmlFor="remind-subject">Subject</label>
            <input
              id="remind-subject"
              type="text"
              value={subjectTemplate}
              maxLength={200}
              onChange={(event) => {
                setSubjectTemplate(event.target.value);
                setSendResult(null);
              }}
              placeholder="e.g. Fee reminder for {name}"
            />
          </div>

          <div className="remind-field">
            <label htmlFor="remind-body">Message template</label>
            <textarea
              id="remind-body"
              rows={4}
              value={bodyTemplate}
              maxLength={4000}
              onChange={(event) => {
                setBodyTemplate(event.target.value);
                setSendResult(null);
              }}
              placeholder="Hi {name}, Rs {amount} is due."
            />
            <div className="remind-placeholders">
              <span>Insert column:</span>
              {columns.map((col) => (
                <button
                  key={col}
                  type="button"
                  className="remind-placeholder-chip"
                  onClick={() => insertPlaceholder(col)}
                >
                  {`{${col}}`}
                </button>
              ))}
            </div>
          </div>

          {previewError && (
            <div className="remind-alert remind-alert-error" role="alert">
              {previewError}
            </div>
          )}

          {preview && (
            <>
              <div className="remind-summary-bar" aria-label="Recipient summary">
                <span className="remind-pill remind-pill-valid">Ready: {preview.valid_count}</span>
                {preview.invalid_count > 0 && (
                  <span className="remind-pill remind-pill-warn">
                    Invalid: {preview.invalid_count}
                  </span>
                )}
                {preview.opted_out_count > 0 && (
                  <span className="remind-pill remind-pill-warn">
                    Opted out: {preview.opted_out_count}
                  </span>
                )}
                {preview.duplicate_count > 0 && (
                  <span className="remind-pill remind-pill-warn">
                    Duplicate: {preview.duplicate_count}
                  </span>
                )}
                {preview.unchecked_count > 0 && (
                  <span className="remind-pill">Excluded: {preview.unchecked_count}</span>
                )}
              </div>

              {preview.exceeds_batch_limit && (
                <div className="remind-alert remind-alert-error" role="alert">
                  At most {preview.max_batch_size} recipients can be reminded in one batch. Untick
                  some rows below before sending.
                </div>
              )}

              <div className="remind-samples">
                <strong>Preview samples (up to 3)</strong>
                {preview.samples.length === 0 ? (
                  <p className="remind-all-footer-hint">No valid recipients selected to preview.</p>
                ) : (
                  preview.samples.map((sample) => (
                    <div key={sample.row_index} className="remind-sample-card">
                      <div className="remind-sample-meta">
                        To: <strong>{sample.recipient}</strong> | Subject:{' '}
                        <strong>{sample.subject}</strong>
                      </div>
                      <p className="remind-sample-body">{sample.body}</p>
                    </div>
                  ))
                )}
              </div>

              <div>
                <strong style={{ display: 'block', marginBottom: 6 }}>
                  Recipients ({preview.recipients.length})
                </strong>
                <div className="remind-recipient-list">
                  {preview.recipients.map((recipient) => {
                    const checked = selectedSet.has(recipient.row_index);
                    const displayEmail = recipient.raw_email || '(missing email)';
                    return (
                      <div key={recipient.row_index} className="remind-recipient-row">
                        <label className="remind-recipient-label">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => toggleRow(recipient.row_index)}
                            aria-label={`Include row ${recipient.row_index + 1} (${displayEmail})`}
                          />
                          <span>{displayEmail}</span>
                        </label>
                        <span className={`remind-status-badge remind-status-${recipient.status}`}>
                          {statusLabel(recipient.status)}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            </>
          )}

          {sendError && (
            <div className="remind-alert remind-alert-error" role="alert">
              {sendError}
            </div>
          )}

          {sendResult && (
            <div className="remind-alert remind-alert-success" role="status">
              Sent: {sendResult.sent_count} | Failed: {sendResult.failed_count} | Skipped:{' '}
              {(sendResult.skipped_invalid_count || 0) +
                (sendResult.skipped_opted_out_count || 0) +
                (sendResult.skipped_duplicate_count || 0) +
                (sendResult.skipped_unchecked_count || 0)}
            </div>
          )}

          <label className="remind-confirm-row">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            <span>I reviewed the preview and want to send these reminder emails.</span>
          </label>
        </div>

        <div className="remind-modal-footer">
          <button type="button" className="remind-btn-secondary" onClick={onClose}>
            Close
          </button>
          <button
            type="button"
            className="remind-btn-primary"
            disabled={!canSend}
            onClick={handleSend}
          >
            <Send size={14} style={{ verticalAlign: 'text-bottom', marginRight: 6 }} />
            {sending ? 'Sending...' : `Send reminders (${validCount})`}
          </button>
        </div>
      </div>
    </div>
  );
}
