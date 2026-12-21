import type {
  CaptureSession,
  Comparison,
  ComparisonSummary,
  FusionResult,
  FusionRunParams,
  FusionRunSummary,
  Job,
  LocalizationDetail,
  LocalizationMap,
  LocalizationResult,
  LocalizationSummary,
  PoselessImageSet,
  Reconstruction,
  ReconstructionFrameDetail,
  ReconstructionFrames,
} from "./types";

const API_BASE = "http://localhost:8010";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${body}`);
  }
  return response.json() as Promise<T>;
}

export function listCaptures(): Promise<CaptureSession[]> {
  return request("/api/captures");
}

// `stats: false` skips each capture's mono/stereo + frame-count lookup (slow) — the tree draws from
// the fast listing and fills those columns in from a second, full one.
export function listReconstructions(stats = true): Promise<Reconstruction[]> {
  return request(`/api/reconstructions${stats ? "" : "?stats=false"}`);
}

// The maps a device can localize against. Kept as its own listing rather than derived from the
// reconstructions, so the dashboard shows the same rows the device's picker draws from.
export function listMaps(): Promise<LocalizationMap[]> {
  return request("/api/maps");
}

// Publishes at identity placement: this map's frame becomes the world frame a device localizes into.
export function publishMap(reconstructionId: string, name?: string): Promise<LocalizationMap> {
  return request("/api/maps", {
    method: "POST",
    body: JSON.stringify({ reconstruction_id: reconstructionId, name: name ?? null }),
  });
}

// Uploads a server-local reconstruction tar; the API also creates its localization map. A tar can
// only be imported once (it carries a fixed id); `newId` imports it again as a separate copy.
export function importReconstruction(tarPath: string, newId = false): Promise<Reconstruction> {
  return request("/api/reconstructions/import", {
    method: "POST",
    body: JSON.stringify({ tar_path: tarPath, new_id: newId }),
  });
}

export type ImportKind = "image_folder" | "capture_tar" | "reconstruction_tar" | "spherical_video" | "blk_job";

export interface ImportResult {
  kind: ImportKind;
  image_set?: PoselessImageSet;
  capture?: CaptureSession;
  reconstruction?: Reconstruction;
  job_id?: string; // a video: extraction and upload take minutes, and stop at the capture
  name?: string;
}

// What importing a video settles: which frames the capture holds, and how wide they are. The views
// a sphere is cut into are not here — those are chosen per reconstruction, and again when exporting
// the views themselves.
export interface VideoSettings {
  stride: number | null;
  maxWidth: number | null;
}

// A capture's kind, which lives only in its manifest — asked for one capture at a time, when a
// dialog needs it, rather than carried on the listing the tree polls.
export interface CaptureInfo {
  id: string;
  is_spherical: boolean;
  projection: string | null;
  // The frames as stored. This is what max frame width settled on at import and cannot be changed
  // by reconstructing again, only by importing the source video afresh.
  frame_width: number | null;
  frame_height: number | null;
  capture_interval_seconds: number | null;
  camera_count: number;
}

export function getCaptureInfo(captureId: string): Promise<CaptureInfo> {
  return request(`/api/captures/${captureId}/info`);
}

// The ReconstructionOptions fields that decide how a sphere is cut into views, and which of those
// views get paired across consecutive panoramas. Unlike stride and max frame width they are applied
// at reconstruction time, so a new reconstruction can change them without touching the capture.
// Rendering views for export reads only the first three.
export interface SphericalOptions {
  layout: string;
  viewFovDeg: number;
  viewSize: number;
  sequentialViews: string;
}

export interface ExportViewsResult {
  output_dir: string;
  views: string[];
  images: number;
  frames: number;
  size: number;
  layout: string;
  view_fov_deg: number;
}

// Rendering views belongs to the capture, not to a reconstruction of it: which views exist is
// decided by the layout and field of view alone, so every reconstruction of one capture would
// otherwise produce the same images.
export function exportCaptureViews(
  captureId: string,
  outputDir: string,
  spherical: SphericalOptions,
): Promise<ExportViewsResult> {
  return request(`/api/captures/${captureId}/export-views`, {
    method: "POST",
    body: JSON.stringify({
      output_dir: outputDir,
      layout: spherical.layout,
      view_fov_deg: spherical.viewFovDeg,
      size: spherical.viewSize,
    }),
  });
}

export interface CaptureEstimate {
  stride: number;
  max_width: number;
  frames: number;
  width: number;
  height: number;
  bytes_per_frame: number;
  total_bytes: number;
  over_limit: boolean;
}

export interface VideoInfo {
  width: number;
  height: number;
  fps: number;
  frame_count: number;
  projection: string | null;
  is_spherical: boolean;
  limit_bytes: number;
  capture?: CaptureEstimate;
}

// What a capture built at these settings would weigh. Asked before importing, because the API
// rejects an oversized body outright and an extraction only reveals its size once it is spent.
// Every setting importing takes changes the frames, so the estimate prices exactly what will be
// built — the layout and field of view, which do not affect a capture's size, are chosen later.
export function estimateVideoCapture(
  path: string,
  settings: Pick<VideoSettings, "stride" | "maxWidth">,
): Promise<VideoInfo> {
  return request("/api/import/estimate", {
    method: "POST",
    body: JSON.stringify({ path, stride: settings.stride, max_width: settings.maxWidth }),
  });
}

// One entry point for everything importable: the backend decides from the path
// whether it is a folder of images, a reconstruction tar, or a spherical video.
export function importPath(path: string, newId = false, settings?: VideoSettings): Promise<ImportResult> {
  return request("/api/import", {
    method: "POST",
    body: JSON.stringify({
      path,
      new_id: newId,
      stride: settings?.stride ?? null,
      max_width: settings?.maxWidth ?? null,
    }),
  });
}

export function listLocalizations(): Promise<LocalizationSummary[]> {
  return request("/api/localizations");
}

// 204 No Content on success — no JSON body, so this bypasses `request()`'s response.json() call
// (which would throw on an empty body).
async function deleteRequest(path: string): Promise<void> {
  const response = await fetch(`${API_BASE}${path}`, { method: "DELETE" });
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${body}`);
  }
}

// `cascade` also deletes its localization map (the API refuses while one exists), this machine's
// cached tar/PNG, and its local localization runs.
export function deleteReconstruction(reconstructionId: string, cascade = false): Promise<void> {
  return deleteRequest(`/api/reconstructions/${reconstructionId}${cascade ? "?cascade=true" : ""}`);
}

// Stops a queued or running reconstruction. The row turns "cancelled" at once; a running worker
// abandons the job at its next progress tick, and the CLI restarts it so the GPU frees now.
export function cancelReconstruction(reconstructionId: string): Promise<Reconstruction> {
  return request(`/api/reconstructions/${reconstructionId}/cancel`, { method: "POST" });
}

// Withdraws the map from devices; the reconstruction and its stored artifacts are untouched.
export function unpublishMap(mapId: string): Promise<void> {
  return deleteRequest(`/api/maps/${mapId}`);
}

// Renames the capture session; a linked image folder's local name follows it.
export function renameCapture(captureId: string, name: string): Promise<CaptureSession> {
  return request(`/api/captures/${captureId}`, { method: "PATCH", body: JSON.stringify({ name }) });
}

// A name for the reconstruction, kept by the dashboard (the API can't change a reconstruction).
export function renameReconstruction(reconstructionId: string, name: string): Promise<{ id: string; label: string }> {
  return request(`/api/reconstructions/${reconstructionId}`, { method: "PATCH", body: JSON.stringify({ name }) });
}

// The capture's tar and row; `cascade` deletes its reconstructions first (each cascading as above).
export function deleteCapture(captureId: string, cascade = false): Promise<void> {
  return deleteRequest(`/api/captures/${captureId}${cascade ? "?cascade=true" : ""}`);
}

// Removes a finished (or interrupted) run's local results; the backend refuses a running one.
export function deleteLocalization(runId: string): Promise<void> {
  return deleteRequest(`/api/localizations/${runId}`);
}

// Errors of `runId`'s poses against `referenceRunId`'s, image by image (same images, any two maps).
export function createComparison(referenceRunId: string, runId: string, fit = false): Promise<ComparisonSummary> {
  return request("/api/comparisons", {
    method: "POST",
    body: JSON.stringify({ reference_run_id: referenceRunId, run_id: runId, fit }),
  });
}

export function listComparisons(): Promise<ComparisonSummary[]> {
  return request("/api/comparisons");
}

export function getComparison(comparisonId: string): Promise<Comparison> {
  return request(`/api/comparisons/${comparisonId}`);
}

export function deleteComparison(comparisonId: string): Promise<void> {
  return deleteRequest(`/api/comparisons/${comparisonId}`);
}

export function startReconstruct(captureId: string, optionsJson: string | null): Promise<{ job_id: string }> {
  return request("/api/reconstruct", {
    method: "POST",
    body: JSON.stringify({ capture_id: captureId, options_json: optionsJson }),
  });
}

export function listPoselessSets(): Promise<PoselessImageSet[]> {
  return request("/api/poseless-sets");
}

export function registerPoselessSet(path: string): Promise<PoselessImageSet> {
  return request("/api/poseless-sets", {
    method: "POST",
    body: JSON.stringify({ path }),
  });
}

export function renamePoselessSet(id: string, name: string): Promise<PoselessImageSet> {
  return request(`/api/poseless-sets/${id}`, {
    method: "PATCH",
    body: JSON.stringify({ name }),
  });
}

export function startPoselessReconstruct(
  id: string,
  focalLength: number,
  targetKeyframes: number | null,
  optionsJson: string | null,
): Promise<{ job_id: string }> {
  return request(`/api/poseless-sets/${id}/reconstruct`, {
    method: "POST",
    body: JSON.stringify({ focal_length: focalLength, target_keyframes: targetKeyframes, options_json: optionsJson }),
  });
}

export function getJob<TResult = unknown>(jobId: string): Promise<Job<TResult>> {
  return request(`/api/jobs/${jobId}`);
}

// The align page's jobs. They start in that tab, which the operator may close at once, so the
// captures page lists them itself to show each one's progress.
export function listAlignJobs(): Promise<Job[]> {
  return request("/api/jobs");
}

export function dismissJob(jobId: string): Promise<void> {
  return deleteRequest(`/api/jobs/${jobId}`);
}

export function startLocalize(
  reconstructionId: string,
  imageDir: string,
  retrievalTopK: number | null,
  ransacThreshold: number | null,
  useChunking: boolean,
  fovDeg: number | null,
  detail = false,
): Promise<{ job_id: string; run_id: string }> {
  return request("/api/localize", {
    method: "POST",
    body: JSON.stringify({
      reconstruction_id: reconstructionId,
      image_dir: imageDir,
      retrieval_top_k: retrievalTopK,
      ransac_threshold: ransacThreshold,
      use_chunking: useChunking,
      fov_deg: fovDeg,
      detail,
    }),
  });
}

export function getReconstructionFrames(reconstructionId: string): Promise<ReconstructionFrames> {
  return request(`/api/reconstructions/${reconstructionId}/frames`);
}

// A frame's preview: the frame at up to 1600 px wide, for the frame scrubber.
export function reconstructionFrameImageUrl(reconstructionId: string, index: number): string {
  return `${API_BASE}/api/reconstructions/${reconstructionId}/frames/${index}/image`;
}

export function getLocalization(runId: string): Promise<LocalizationResult> {
  return request(`/api/localizations/${runId}`);
}

export function getLocalizationDetail(runId: string, index: number): Promise<LocalizationDetail> {
  return request(`/api/localizations/${runId}/images/${index}/detail`);
}

// Image URLs rather than fetches: the browser loads these straight into <img>/Image(), so there
// is no reason to pull the bytes through fetch() first.
export function localizationQueryImageUrl(runId: string, index: number): string {
  return `${API_BASE}/api/localizations/${runId}/images/${index}/image`;
}

export function getReconstructionFrameDetail(reconstructionId: string, index: number): Promise<ReconstructionFrameDetail> {
  return request(`/api/reconstructions/${reconstructionId}/frames/${index}/detail`);
}

// Resolved by getReconstructionFrameDetail, which must have been called for the image's frame.
export function reconstructionImageUrl(reconstructionId: string, name: string): string {
  return `${API_BASE}/api/reconstructions/${reconstructionId}/map-image?name=${encodeURIComponent(name)}`;
}

export function localizationPairImageUrl(runId: string, index: number, rank: number): string {
  return `${API_BASE}/api/localizations/${runId}/images/${index}/pairs/${rank}/image`;
}

export interface LocalizationProgress {
  completed: number;
  total: number;
}

export function getLocalizationProgress(runId: string): Promise<LocalizationProgress> {
  return request(`/api/localizations/${runId}/progress`);
}

export function saveLocalizationTable(runId: string, outputPath: string): Promise<{ output_path: string; count: number }> {
  return request(`/api/localizations/${runId}/save-table`, {
    method: "POST",
    body: JSON.stringify({ output_path: outputPath }),
  });
}

export function saveLocalizationImages(
  runId: string,
  outputDir: string,
): Promise<{ output_dir: string; count: number; missing: number }> {
  return request(`/api/localizations/${runId}/save-images`, {
    method: "POST",
    body: JSON.stringify({ output_dir: outputDir }),
  });
}

export function exportPoses(reconstructionId: string, outputPath: string): Promise<{ output_path: string; count: number }> {
  return request("/api/tools/export-poses", {
    method: "POST",
    body: JSON.stringify({ reconstruction_id: reconstructionId, output_path: outputPath }),
  });
}

export function exportReconstructionZip(
  reconstructionId: string,
  outputPath: string,
): Promise<{ output_path: string; file_count: number; size_bytes: number }> {
  return request(`/api/reconstructions/${reconstructionId}/export-zip`, {
    method: "POST",
    body: JSON.stringify({ output_path: outputPath }),
  });
}

export interface BrowseDirectoryEntry {
  name: string;
  path: string;
}

export interface BrowseDirectoryResult {
  path: string;
  parent: string | null;
  entries: BrowseDirectoryEntry[];
  files: BrowseDirectoryEntry[]; // only populated when fileExtensions is given
  // The path that was asked for, set only when it no longer exists and the server opened the
  // nearest existing ancestor instead. Null on a normal browse.
  requested: string | null;
}

// `path` omitted starts the browse at the server's home directory. `fileExtensions` (e.g.
// [".tar"]) also lists matching files, for picking a file rather than a folder.
export function browseDirectories(path?: string, fileExtensions?: string[]): Promise<BrowseDirectoryResult> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  if (fileExtensions?.length) params.set("files", fileExtensions.join(","));
  const query = params.toString();
  return request(`/api/browse-directories${query ? `?${query}` : ""}`);
}

export interface PointCloud {
  positions: Float32Array;
  colors: Uint8Array;
  count: number;
  posePositions: Float32Array;
  poseOrientations: Float32Array; // xyzw quaternions, world_from_rig
  poseCount: number;
  // Capture frame id of each pose, or null for reconstructions written before poses were ordered.
  frameIds: Float64Array | null;
  // Which capture each pose belongs to. Poses are in capture order, but nothing in the ids marks
  // where one capture ends — several recorded in one session number straight through.
  rigIndices: Float64Array | null;
}

// Parses the fixed binary layout `points` writes (see howard_test.py's `points` command docstring
// and dashboard/backend's /points passthrough):
//   point_count:u32, positions:f32[point_count*3], colors:u8[point_count*3],
//   pose_count:u32, pose_positions:f32[pose_count*3], pose_orientations(xyzw):f32[pose_count*4],
//   frame_ids:f64[pose_count], rig_indices:f64[pose_count]
// Both are later additions and sit last, so a payload from an older reconstruction ends after the
// orientations and is read without them.
export async function fetchPoints(reconstructionId: string): Promise<PointCloud> {
  const response = await fetch(`${API_BASE}/api/reconstructions/${reconstructionId}/points`);
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${body}`);
  }
  const buffer = await response.arrayBuffer();
  const view = new DataView(buffer);

  const count = view.getUint32(0, true);
  const positionsStart = 4;
  const positionsEnd = positionsStart + count * 3 * 4;
  const colorsEnd = positionsEnd + count * 3;

  const poseCount = view.getUint32(colorsEnd, true);
  const posePositionsStart = colorsEnd + 4;
  const posePositionsEnd = posePositionsStart + poseCount * 3 * 4;
  const poseOrientationsEnd = posePositionsEnd + poseCount * 4 * 4;
  const frameIdsEnd = poseOrientationsEnd + poseCount * 8;
  const rigIndicesEnd = frameIdsEnd + poseCount * 8;
  const hasFrameIds = buffer.byteLength >= frameIdsEnd && poseCount > 0;
  const hasRigIndices = buffer.byteLength >= rigIndicesEnd && poseCount > 0;

  return {
    count,
    positions: new Float32Array(buffer.slice(positionsStart, positionsEnd)),
    colors: new Uint8Array(buffer.slice(positionsEnd, colorsEnd)),
    poseCount,
    posePositions: new Float32Array(buffer.slice(posePositionsStart, posePositionsEnd)),
    poseOrientations: new Float32Array(buffer.slice(posePositionsEnd, poseOrientationsEnd)),
    frameIds: hasFrameIds ? new Float64Array(buffer.slice(poseOrientationsEnd, frameIdsEnd)) : null,
    rigIndices: hasRigIndices ? new Float64Array(buffer.slice(frameIdsEnd, rigIndicesEnd)) : null,
  };
}

export interface AlignedMap {
  reconstruction_id: string;
  yaw_deg: number;
  translation: [number, number, number];
  scale: number;
}

// A coarse alignment is a starting placement, not a result: it is saved for inspection and for
// whatever consumes it next, rather than being applied to the maps here.
export function saveAlignment(
  maps: AlignedMap[],
  referenceId: string,
  name: string | null,
  reconstruct = false,
): Promise<{ id: string; created_at: string; job_id?: string }> {
  return request("/api/alignments", {
    method: "POST",
    body: JSON.stringify({ maps, reference_id: referenceId, name, reconstruct }),
  });
}

export interface IcpMatchRequest {
  reference_id: string;
  candidate_id: string;
  yaw_deg: number;
  translation: [number, number, number];
  scale: number;
  fit_scale: boolean;
  candidate_capture_session_id: string | null;
  candidate_label: string;
  reference_label: string;
}

// Refines the candidate's placement against the reference by ICP and imports the candidate, moved,
// as a new reconstruction. Returns at once; the job carries on in the backend.
export function startIcpMatch(body: IcpMatchRequest): Promise<{ job_id: string; alignment_id: string }> {
  return request("/api/icp-matches", { method: "POST", body: JSON.stringify(body) });
}

// Fits the .insv's IMU to a spherical map and imports the map, scaled to metres and levelled, as a
// new reconstruction under the same capture. `insvPath` null uses the video recorded at import.
export function startImuScale(
  reconstructionId: string,
  insvPath: string | null,
  captureSessionId: string | null,
): Promise<{ job_id: string }> {
  return request(`/api/reconstructions/${reconstructionId}/imu-scale`, {
    method: "POST",
    body: JSON.stringify({ insv_path: insvPath, capture_session_id: captureSessionId }),
  });
}

export interface ScreenshotResult {
  path: string;
}

export function saveScreenshot(
  plotTitle: string,
  imageBase64: string,
  localizationId?: string | null,
): Promise<ScreenshotResult> {
  return request("/api/screenshots", {
    method: "POST",
    body: JSON.stringify({ plot_title: plotTitle, image_base64: imageBase64, localization_id: localizationId ?? null }),
  });
}

// ── Offline fusion ──────────────────────────────────────────────────────────

export function startFusion(
  reconstructionId: string,
  tarPath: string,
  params: FusionRunParams,
): Promise<{ job_id: string; run_id: string }> {
  return request("/api/fusion", {
    method: "POST",
    body: JSON.stringify({ reconstruction_id: reconstructionId, tar_path: tarPath, params }),
  });
}

export function listFusionRuns(): Promise<FusionRunSummary[]> {
  return request("/api/fusion-runs");
}

export function getFusionRun(runId: string): Promise<FusionResult> {
  return request(`/api/fusion-runs/${runId}`);
}

export function fusionFrameUrl(runId: string, index: number): string {
  return `${API_BASE}/api/fusion-runs/${runId}/frames/${index}`;
}

export function deleteFusionRun(runId: string): Promise<void> {
  return deleteRequest(`/api/fusion-runs/${runId}`);
}
