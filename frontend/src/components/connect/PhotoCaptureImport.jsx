import { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpRight,
  Camera,
  ImagePlus,
  LoaderCircle,
  Plus,
  RotateCcw,
  Trash2,
} from 'lucide-react';
import { fetchApi } from '../../api/client';
import CompanyPicker, { NEW_COMPANY } from './CompanyPicker';
import '../../styles/photoCapture.css';

const ALLOWED_TYPES = new Set(['image/jpeg', 'image/png', 'image/webp']);
const ALLOWED_EXT_RE = /\.(jpe?g|png|webp)$/i;
const MAX_PHOTO_BYTES = 10 * 1024 * 1024;

function validateClientPhoto(file) {
  if (!file) return 'Choose a photo to extract.';
  const validType = ALLOWED_TYPES.has(file.type) || ALLOWED_EXT_RE.test(file.name || '');
  if (!validType) {
    return 'Unsupported image format. Upload a JPEG, PNG, or WEBP photo.';
  }
  if (file.size > MAX_PHOTO_BYTES) {
    return 'Photo is too large. Upload a JPEG, PNG, or WEBP image under 10 MB.';
  }
  return '';
}

function buildFlagMap(lowConfidence = []) {
  const map = {};
  for (const item of lowConfidence) {
    if (typeof item?.row === 'number' && typeof item?.col === 'number') {
      map[`${item.row}:${item.col}`] = item.reason || 'Check this value';
    }
  }
  return map;
}

export default function PhotoCaptureImport({
  companies = [],
  initialTarget = NEW_COMPANY,
  onSaved,
  onBusyChange,
  onReviewChange,
}) {
  const [photoFile, setPhotoFile] = useState(null);
  const [hint, setHint] = useState('');
  const [extracting, setExtracting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const [reviewReady, setReviewReady] = useState(false);
  const [columns, setColumns] = useState([]);
  const [rows, setRows] = useState([]);
  const [flagMap, setFlagMap] = useState({});
  const [notes, setNotes] = useState([]);
  const [tableName, setTableName] = useState('');
  const [companyTarget, setCompanyTarget] = useState(null);
  const [workspaceName, setWorkspaceName] = useState('');

  const busy = extracting || saving;

  useEffect(() => {
    onBusyChange?.(busy);
  }, [busy, onBusyChange]);

  useEffect(() => {
    onReviewChange?.(reviewReady);
  }, [reviewReady, onReviewChange]);

  const selectedCompanyTarget = companyTarget ?? initialTarget;

  const previewUrl = useMemo(() => {
    if (!photoFile || typeof URL?.createObjectURL !== 'function') return '';
    return URL.createObjectURL(photoFile);
  }, [photoFile]);

  useEffect(() => {
    if (!previewUrl || typeof URL?.revokeObjectURL !== 'function') return undefined;
    return () => URL.revokeObjectURL(previewUrl);
  }, [previewUrl]);

  const handleFileChange = (event) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    const validationError = validateClientPhoto(file);
    if (validationError) {
      setError(validationError);
      return;
    }
    setError('');
    setPhotoFile(file);
    setReviewReady(false);
  };

  const resetAll = () => {
    setPhotoFile(null);
    setHint('');
    setError('');
    setReviewReady(false);
    setColumns([]);
    setRows([]);
    setFlagMap({});
    setNotes([]);
    setTableName('');
    setWorkspaceName('');
  };

  const extractTable = async () => {
    if (!photoFile) return;
    setExtracting(true);
    setError('');
    try {
      const form = new FormData();
      form.append('file', photoFile);
      if (hint.trim()) form.append('hint', hint.trim());
      const data = await fetchApi('/workspaces/photo/extract', {
        method: 'POST',
        body: form,
      });
      const nextCols = Array.isArray(data.columns) ? data.columns : [];
      const nextRows = Array.isArray(data.rows) ? data.rows : [];
      setColumns(nextCols);
      setRows(nextRows.length ? nextRows : [nextCols.map(() => '')]);
      setFlagMap(buildFlagMap(data.low_confidence));
      setNotes(Array.isArray(data.notes) ? data.notes : []);
      setTableName(data.suggested_table_name || 'notebook_register');
      if (!workspaceName.trim()) {
        setWorkspaceName((data.suggested_table_name || 'Notebook register').replace(/_/g, ' '));
      }
      setReviewReady(true);
    } catch (err) {
      setError(err.message || 'Could not extract a table from that photo.');
    } finally {
      setExtracting(false);
    }
  };

  const updateColumn = (colIndex, value) => {
    setColumns((current) => current.map((col, idx) => (idx === colIndex ? value : col)));
  };

  const updateCell = (rowIndex, colIndex, value) => {
    setRows((current) =>
      current.map((row, rIdx) =>
        rIdx === rowIndex ? row.map((cell, cIdx) => (cIdx === colIndex ? value : cell)) : row,
      ),
    );
    const key = `${rowIndex}:${colIndex}`;
    if (flagMap[key]) {
      setFlagMap((current) => {
        const next = { ...current };
        delete next[key];
        return next;
      });
    }
  };

  const addRow = () => {
    setRows((current) => [...current, columns.map(() => '')]);
  };

  const deleteRow = (rowIndex) => {
    setRows((current) => current.filter((_, idx) => idx !== rowIndex));
    setFlagMap((current) => {
      const next = {};
      Object.entries(current).forEach(([key, reason]) => {
        const [rStr, cStr] = key.split(':');
        const r = Number(rStr);
        if (r < rowIndex) next[key] = reason;
        else if (r > rowIndex) next[`${r - 1}:${cStr}`] = reason;
      });
      return next;
    });
  };

  const saveTable = async () => {
    if (!columns.length || columns.some((col) => !col.trim())) {
      setError('Every column needs a name before saving.');
      return;
    }
    if (!rows.some((row) => row.some((cell) => String(cell || '').trim() !== ''))) {
      setError('Add at least one non-empty row before saving.');
      return;
    }
    setSaving(true);
    setError('');
    try {
      const targetId = selectedCompanyTarget === NEW_COMPANY ? '' : selectedCompanyTarget;
      const saved = await fetchApi('/workspaces/photo/confirm', {
        method: 'POST',
        body: JSON.stringify({
          name: targetId ? '' : workspaceName.trim() || tableName.trim() || 'Notebook register',
          target_workspace_id: targetId,
          table_name: tableName.trim() || 'notebook_register',
          columns,
          rows,
        }),
      });
      onSaved?.(saved, { addedToCompany: Boolean(targetId) });
      resetAll();
    } catch (err) {
      setError(err.message || 'Could not save the reviewed table.');
    } finally {
      setSaving(false);
    }
  };

  const flaggedCount = Object.keys(flagMap).length;

  return (
    <div className="photo-capture">
      <div className="photo-capture-header">
        <h1>{reviewReady ? 'Review extracted table' : 'Capture a notebook or register photo'}</h1>
        <p>
          {reviewReady
            ? 'Check every column and amount against your photo, fix any unclear cells, then save it as a normal workspace table.'
            : 'Snap a photo on mobile or upload a clear picture of a handwritten register. Nothing is saved until you review and confirm.'}
        </p>
      </div>

      {!reviewReady ? (
        <>
          <div className="photo-capture-dropzone">
            <Camera size={24} />
            <div className="photo-capture-actions">
              <label htmlFor="photoUpload" className="photo-capture-btn">
                <ImagePlus size={16} /> Choose photo
                <input
                  id="photoUpload"
                  className="photo-capture-input"
                  type="file"
                  accept="image/jpeg,image/png,image/webp"
                  onChange={handleFileChange}
                  disabled={busy}
                />
              </label>
              <label htmlFor="photoCamera" className="photo-capture-btn">
                <Camera size={16} /> Take photo
                <input
                  id="photoCamera"
                  className="photo-capture-input"
                  type="file"
                  accept="image/*"
                  capture="environment"
                  onChange={handleFileChange}
                  disabled={busy}
                />
              </label>
            </div>
            <p className="photo-capture-privacy-note">
              JPEG, PNG, or WEBP up to 10 MB. Your photo is sent to the vision provider only to read
              the table and is not stored.
            </p>
          </div>

          {photoFile && (
            <div className="photo-capture-selected">
              {previewUrl && (
                <img
                  src={previewUrl}
                  alt={`Preview of ${photoFile.name}`}
                  className="photo-capture-preview-thumb"
                />
              )}
              <div className="photo-capture-meta">
                <span>{photoFile.name}</span>
                <button
                  type="button"
                  className="photo-capture-btn"
                  onClick={resetAll}
                  disabled={busy}
                >
                  <RotateCcw size={14} /> Change photo
                </button>
              </div>
              <label className="photo-capture-hint" htmlFor="photo-hint">
                <span>Optional note (helps with messy handwriting)</span>
                <input
                  id="photo-hint"
                  type="text"
                  maxLength={200}
                  placeholder="e.g. Daily kirana sales register in Hindi and English"
                  value={hint}
                  onChange={(event) => setHint(event.target.value)}
                  disabled={busy}
                />
              </label>
              <button
                type="button"
                className="connect-submit"
                onClick={extractTable}
                disabled={busy}
              >
                {extracting ? (
                  <>
                    <LoaderCircle size={17} className="spin" /> Reading notebook photo…
                  </>
                ) : (
                  <>
                    Extract table <ArrowUpRight size={17} />
                  </>
                )}
              </button>
            </div>
          )}
        </>
      ) : (
        <div className="photo-review-layout">
          <div className="photo-review-image-pane">
            {previewUrl ? (
              <img src={previewUrl} alt="Uploaded notebook or register page" />
            ) : (
              <span className="photo-review-caption">{photoFile?.name || 'Uploaded photo'}</span>
            )}
            <span className="photo-review-caption">
              Compare numbers, dates (dd/mm/yyyy), and names against this page before saving.
            </span>
          </div>

          <div className="photo-review-editor">
            {flaggedCount > 0 && (
              <div className="photo-review-banner" role="status">
                <AlertTriangle size={16} />
                <span>
                  {flaggedCount} cell{flaggedCount === 1 ? '' : 's'} looked unclear in the photo and{' '}
                  {flaggedCount === 1 ? 'is' : 'are'} highlighted below. Hover a highlighted cell to
                  see why.
                </span>
              </div>
            )}

            {notes.length > 0 && (
              <ul className="photo-review-notes">
                {notes.map((note, idx) => (
                  <li key={idx}>{note}</li>
                ))}
              </ul>
            )}

            <div className="photo-review-table-wrap">
              <table className="photo-review-table">
                <thead>
                  <tr>
                    {columns.map((col, colIndex) => (
                      <th key={colIndex}>
                        <input
                          type="text"
                          value={col}
                          aria-label={`Column ${colIndex + 1} name`}
                          onChange={(event) => updateColumn(colIndex, event.target.value)}
                          disabled={saving}
                        />
                      </th>
                    ))}
                    <th aria-label="Row actions" />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, rowIndex) => (
                    <tr key={rowIndex}>
                      {columns.map((colName, colIndex) => {
                        const flagReason = flagMap[`${rowIndex}:${colIndex}`];
                        return (
                          <td
                            key={colIndex}
                            className={flagReason ? 'photo-review-cell-flagged' : ''}
                            title={flagReason || undefined}
                          >
                            <input
                              type="text"
                              value={row[colIndex] ?? ''}
                              aria-label={`Row ${rowIndex + 1}, ${colName || `Column ${colIndex + 1}`}`}
                              data-low-confidence={flagReason ? 'true' : undefined}
                              onChange={(event) =>
                                updateCell(rowIndex, colIndex, event.target.value)
                              }
                              disabled={saving}
                            />
                          </td>
                        );
                      })}
                      <td>
                        <button
                          type="button"
                          className="photo-review-row-delete"
                          aria-label={`Delete row ${rowIndex + 1}`}
                          onClick={() => deleteRow(rowIndex)}
                          disabled={saving || rows.length <= 1}
                        >
                          <Trash2 size={14} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="photo-review-toolbar">
              <button
                type="button"
                className="photo-capture-btn"
                onClick={addRow}
                disabled={saving}
              >
                <Plus size={15} /> Add row
              </button>
              <button
                type="button"
                className="photo-capture-btn"
                onClick={resetAll}
                disabled={saving}
              >
                <RotateCcw size={15} /> Start over
              </button>
            </div>

            <CompanyPicker
              idPrefix="photo-company"
              companies={companies}
              value={selectedCompanyTarget}
              onChange={setCompanyTarget}
              newName={workspaceName}
              onNewNameChange={setWorkspaceName}
              disabled={saving}
            />

            <label className="photo-capture-table-field" htmlFor="photo-table-name">
              <span>Table name</span>
              <input
                id="photo-table-name"
                type="text"
                maxLength={63}
                value={tableName}
                onChange={(event) => setTableName(event.target.value)}
                disabled={saving}
              />
            </label>

            <div className="photo-review-footer">
              <button
                type="button"
                className="connect-submit"
                onClick={saveTable}
                disabled={saving}
              >
                {saving ? (
                  <>
                    <LoaderCircle size={17} className="spin" /> Saving table…
                  </>
                ) : (
                  <>
                    Save as table <ArrowUpRight size={17} />
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {error && (
        <p className="connect-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
