const EMAIL_HINT_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export function detectEmailColumn(columns = [], rows = []) {
  if (!Array.isArray(columns) || columns.length === 0) return '';
  const byName = columns.find((col) => {
    const lower = String(col).toLowerCase();
    return (
      lower === 'email' ||
      lower.includes('email') ||
      lower.includes('e_mail') ||
      lower.endsWith('_mail')
    );
  });
  if (byName) return byName;

  const sampleRows = Array.isArray(rows) ? rows.slice(0, 15) : [];
  for (const col of columns) {
    const hits = sampleRows.filter((row) =>
      EMAIL_HINT_RE.test(String(row?.[col] ?? '').trim()),
    ).length;
    if (hits > 0) return col;
  }
  return columns[0] || '';
}

export function countRemindableRows(columns = [], rows = []) {
  if (!Array.isArray(rows) || rows.length === 0) return 0;
  const emailCol = detectEmailColumn(columns, rows);
  if (!emailCol) return rows.length;
  const nonEmpty = rows.filter((row) => String(row?.[emailCol] ?? '').trim().length > 0).length;
  return nonEmpty > 0 ? nonEmpty : rows.length;
}
