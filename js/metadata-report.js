// Metadata report (#111): report-only inspection of one JPEG, PNG, or HEIC/HEIF photo.
// Shows the metadata it carries, its integrity result, and what a later
// scrub export would remove. This slice writes nothing and makes no copy.

async function showMetadataReport(token) {
  const panel = document.getElementById("metadata-report");
  panel.hidden = false;
  panel.innerHTML = '<p class="metadata-report-note">Reading metadata…</p>';
  panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  let report;
  try {
    // The token travels in a header, never the URL, so it stays out of logs.
    const r = await fetch("/api/metadata-report", {
      headers: { "X-Fotonervic-Report": token },
    });
    report = await r.json();
    if (!r.ok) throw new Error(report.error || "Metadata report failed");
  } catch (e) {
    panel.innerHTML = `<p class="metadata-report-note">${escHtml(e.message)}</p>`;
    return;
  }
  const rows = report.fields
    .map(
      (f) =>
        `<tr><td>${escHtml(f.field)}</td><td>${escHtml(String(f.value))}</td>` +
        `<td>${escHtml(f.category)}</td><td>${f.scrub === "undecided" ? "Export handling undecided" : f.removable ? "Would remove" : "Would keep"}</td></tr>`,
    )
    .join("");
  const containers = report.containers
    .map(
      (c) =>
        `<tr><td>${escHtml(c.name)}</td><td>${escHtml(c.kind)}${c.detail ? `: ${escHtml(c.detail)}` : ""}</td>` +
        `<td>${formatSize(c.bytes)}</td><td>${c.removable ? "Would remove" : "Would keep"}</td></tr>`,
    )
    .join("");
  const list = (items) => items.map((i) => `<li>${escHtml(i)}</li>`).join("");
  const incomplete = report.metadata_available === false;
  const exportUnavailable = report.export_supported === false;
  panel.innerHTML = `
    <div class="metadata-report-head">
      <h3>Metadata report: ${escHtml(report.filename)}</h3>
      <button class="btn-outline" onclick="closeMetadataReport()">Close</button>
    </div>
    <p class="metadata-report-note">
      ${escHtml(report.format)}, ${formatSize(report.file_size)}.
      Integrity: <strong>${escHtml(report.integrity)}</strong>${report.integrity_reason ? ` (${escHtml(report.integrity_reason)})` : ""}.
      ${exportUnavailable ? "HEIC/HEIF clean-copy export is not available." : report.export_ready ? "This file passed its integrity check." : "This file did not pass its integrity check, so a scrub export must not produce output for it."}
      ${report.has_embedded_thumbnail ? "It carries an embedded EXIF thumbnail." : ""}
      Report only: nothing was written and no copy was made.
    </p>
    ${incomplete ? '<p class="metadata-report-note">Some or all photo metadata could not be read.</p>' : ""}
    ${rows ? `<table class="metadata-report-table"><thead><tr><th>Field</th><th>Value</th><th>Category</th><th>Scrub</th></tr></thead><tbody>${rows}</tbody></table>` : incomplete ? "" : '<p class="metadata-report-note">No supported camera or location fields found.</p>'}
    ${containers ? `<table class="metadata-report-table"><thead><tr><th>Segment</th><th>Contents</th><th>Size</th><th>Scrub</th></tr></thead><tbody>${containers}</tbody></table>` : ""}
    <p class="metadata-report-note">${exportUnavailable ? "A future HEIC/HEIF scrub would target:" : "A scrub export would remove by default:"}</p>
    <ul class="metadata-report-list">${report.would_remove.length ? list(report.would_remove) : incomplete ? "<li>Unknown: the metadata could not be fully read.</li>" : "<li>No supported embedded personal metadata found.</li>"}</ul>
    <p class="metadata-report-note">${exportUnavailable ? "A future export should preserve:" : "It would keep:"}</p>
    <ul class="metadata-report-list">${list(report.would_keep)}</ul>
    <p class="metadata-report-note">Limits:</p>
    <ul class="metadata-report-list">${list(report.limits)}</ul>
  `;
}

function closeMetadataReport() {
  const panel = document.getElementById("metadata-report");
  panel.hidden = true;
  panel.innerHTML = "";
}
