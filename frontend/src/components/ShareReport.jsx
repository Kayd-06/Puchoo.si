import { useRef, useState } from 'react';
import { renderReportPdf } from '../utils/reportExport';
import { reportTable } from '../utils/reportDocument';

const REPORT_LIMIT = 950;

function clip(text, limit) {
  const characters = Array.from(text);
  if (characters.length <= limit) return text;
  if (limit <= 0) return '';
  return characters.slice(0, limit - 1).join('') + '…';
}

function shortReport(result, verification) {
  const { record, presentation } = result;
  const table = reportTable(result);
  // Warnings about the answer come first, but they must not push the question
  // and the rows out of a shortened report.
  const warnings = [
    verification,
    record.answer_status === 'partial' && 'Partial answer',
    record.truncated &&
      'Partial result: only the first ' +
        (record.row_count ?? table.rows.length) +
        ' rows are shown because the row limit was reached.',
    record.scope_warning,
    ...(record.limitations || []),
  ].filter(Boolean);
  const main = [
    record.question,
    presentation?.headline,
    !table.rows.length && presentation?.detail,
  ];
  if (table.rows.length) {
    if (table.rows.length > 3) main.push('First 3 rows');
    for (const row of table.rows.slice(0, 3)) {
      main.push(row.map((value, i) => table.labels[i] + ': ' + value).join(' · '));
    }
  }
  const mainText = main.filter(Boolean).join('\n');
  const warningText = warnings.join('\n');
  const text = [warningText, mainText].filter(Boolean).join('\n');
  if (Array.from(text).length <= REPORT_LIMIT) return text;
  if (!warningText) return clip(mainText, REPORT_LIMIT);
  const mainLength = Array.from(mainText).length;
  // Keep at least half of the report for the question and rows.
  const keptMain = clip(
    mainText,
    mainLength > REPORT_LIMIT / 2 ? Math.ceil(REPORT_LIMIT / 2) : mainLength,
  );
  const warningBudget =
    REPORT_LIMIT - Array.from(keptMain).length - (keptMain && warningText ? 1 : 0);
  return [clip(warningText, warningBudget), keptMain].filter(Boolean).join('\n');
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
