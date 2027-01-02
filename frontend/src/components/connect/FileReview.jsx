export default function FileReview({ reports, selected = [], onChange, busy }) {
  if (!reports?.length) return null;
  return (
    <section className="file-review" aria-label="File review">
      <strong>Before you import</strong>
      {reports.map((report, index) => (
        <article key={index}>
          <p>{report.summary}</p>
          {report.checked < report.total && (
            <p>
              Checks cover only the first {report.checked.toLocaleString('en-IN')} rows. Corrections
              are disabled for partial checks.
            </p>
          )}
          {report.alerts.length > 0 && (
            <p className="file-review-note">
              These alerts describe the original file, before any corrections.
            </p>
          )}
          {report.alerts.map((alert) => (
            <p key={alert}>
              <strong>Worth checking</strong> · {alert}
            </p>
          ))}
          {report.issues.length > 0 && (
            <ul>
              {report.issues.map((issue) => (
                <li key={issue}>{issue}</li>
              ))}
            </ul>
          )}
          {report.fixes.length > 0 && (
            <fieldset disabled={busy}>
              <legend>Optional corrections · only checked changes will apply</legend>
              {report.fixes.map(({ id, label }) => (
                <label key={id}>
                  <input
                    type="checkbox"
                    checked={selected.includes(id)}
                    onChange={(e) =>
                      onChange(
                        e.target.checked ? [...selected, id] : selected.filter((key) => key !== id),
                      )
                    }
                  />
                  {label}
                </label>
              ))}
              {report.fixes.length === 24 && <small>Showing up to 24 changes per sheet.</small>}
            </fieldset>
          )}
        </article>
      ))}
    </section>
  );
}
