import { useRef, useState } from 'react';
import { renderReportPdf } from '../utils/reportExport';
import { reportTable } from '../utils/reportDocument';

function shortReport(result, verification) {
  const { record, presentation } = result;
  const table = reportTable(result);
  const lines = [
    verification,
    record.answer_status === 'partial' && 'Partial answer',
    record.scope_warning,
    ...(record.limitations || []),
    record.question,
    presentation?.headline,
    !table.rows.length && presentation?.detail,
  ];
  if (table.rows.length) {
    if (table.rows.length > 3) lines.push('First 3 rows');
    for (const row of table.rows.slice(0, 3)) {
      lines.push(row.map((value, i) => `${table.labels[i]}: ${value}`).join(' · '));
    }
  }
  const text = lines.filter(Boolean).join('\n');
  return text.length > 950 ? Array.from(text).slice(0, 945).join('') + '…' : text;
}

export default function ShareReport({ result, verification }) {
  const dialog = useRef(null);
  const [text, setText] = useState('');
  const [status, setStatus] = useState('');
  const [saving, setSaving] = useState(false);
  async function download() {
    const report = document.createElement('article');
    setSaving(true);
    setStatus('');
    try {
      const [{ jsPDF }, { default: capture }] = await Promise.all([
        import('jspdf'),
        import('html2canvas'),
      ]);
      report.style.cssText =
        'position:fixed;left:-100000px;top:0;width:720px;padding:32px;color:#172b36;background:white;font:18px/1.6 Arial,sans-serif;white-space:pre-wrap;overflow-wrap:anywhere';
      report.dir = 'auto';
      report.textContent = text;
      document.body.append(report);
      const pdf = await renderReportPdf(new jsPDF({ unit: 'pt', format: 'a4' }), report, capture);
      pdf.save('puchoo-summary.pdf');
    } catch {
      setStatus('Could not save this PDF. You can still copy the report.');
    } finally {
      report.remove();
      setSaving(false);
    }
  }
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setStatus('Report copied.');
    } catch {
      setStatus('Select the report text and copy it manually.');
    }
  }
  return (
    <>
      <button
        type="button"
        onClick={() => {
          setStatus('');
          setText(shortReport(result, verification));
          if (dialog.current.showModal) dialog.current.showModal();
          else dialog.current.open = true;
        }}
      >
        Share report
      </button>
      <dialog ref={dialog} className="share-report" aria-label="Share report">
        <h3>Share report</h3>
        <p>
          Remove private information before sharing. Opening WhatsApp passes this text to WhatsApp.
          You choose who receives it.
        </p>
        <textarea
          aria-label="Report text"
          dir="auto"
          value={text}
          maxLength={1900}
          onChange={(e) => {
            setText(e.target.value);
            setStatus('');
          }}
        />
        <p role="status">{status}</p>
        <footer>
          <button
            type="button"
            onClick={() => {
              if (dialog.current.close) dialog.current.close();
              else dialog.current.open = false;
            }}
          >
            Close
          </button>
          <button type="button" disabled={!text.trim() || saving} onClick={download}>
            {saving ? 'Preparing…' : 'Save summary PDF'}
          </button>
          <button type="button" disabled={!text.trim()} onClick={copy}>
            Copy report
          </button>
          <button
            type="button"
            disabled={!text.trim()}
            onClick={() =>
              window.open(
                'https://wa.me/?text=' + encodeURIComponent(text.toWellFormed?.() ?? text),
                '_blank',
                'noopener,noreferrer',
              )
            }
          >
            Open WhatsApp
          </button>
        </footer>
      </dialog>
    </>
  );
}
