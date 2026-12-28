// Share the app's folder picker without exposing the source filesystem path.
let metadataExportDestination = "";
const metadataExportForm = document.getElementById("metadata-export-form");
const metadataExportFile = document.getElementById("metadata-export-file");
const metadataExportBrowse = document.getElementById("metadata-export-browse");
const metadataExportStatus = document.getElementById("metadata-export-status");

function setMetadataExportFolder(path, selection) {
  metadataExportDestination = selection;
  document.getElementById("metadata-export-folder").textContent = path || "No folder selected";
}

metadataExportBrowse.addEventListener("click", () => openBrowse("metadata-export"));
metadataExportFile.addEventListener("change", () => {
  metadataExportStatus.textContent = "";
});

metadataExportForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = metadataExportFile.files[0];
  if (!file || !metadataExportDestination) {
    metadataExportStatus.textContent = "Choose a photo and an output folder first.";
    return;
  }
  if (file.size > 64 * 1024 * 1024 || file.size === 0) {
    metadataExportStatus.textContent = "Choose a photo up to 64 MiB.";
    return;
  }
  const submit = document.getElementById("metadata-export-submit");
  if (submit.disabled) return;
  const selection = metadataExportDestination;
  const destination = document.getElementById("metadata-export-folder").textContent;
  for (const input of [submit, metadataExportBrowse, metadataExportFile]) input.disabled = true;
  let nextSelection = "";
  metadataExportStatus.textContent = "Checking and exporting photo…";
  try {
    const response = await fetch("/api/metadata-export", {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Fotonervic-Destination": selection,
      },
      body: file,
    });
    const result = await response.json();
    nextSelection = result.selection || "";
    if (!response.ok) {
      const retry = nextSelection ? "" : " Select the output folder again to retry.";
      metadataExportStatus.textContent = `${result.error || "Export was refused."}${retry}`;
      return;
    }
    const imageData = result.image_data_reencoded
      ? result.format === "JPEG"
        ? "JPEG image data was re-encoded at quality 95 (lossy)."
        : "PNG image data was re-encoded losslessly."
      : "Encoded image data was not re-encoded.";
    metadataExportStatus.textContent = `Saved ${result.filename} in ${destination}. ${imageData}`;
  } catch {
    metadataExportStatus.textContent =
      "Lost contact before confirming the export. Check the output folder before trying again.";
  } finally {
    setMetadataExportFolder(nextSelection ? destination : "", nextSelection);
    for (const input of [submit, metadataExportBrowse, metadataExportFile]) input.disabled = false;
  }
});
