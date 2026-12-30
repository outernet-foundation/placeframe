import { useEffect, useRef, useState } from "react";
import { fetchPoints, getLocalization, getLocalizationDetail, listReconstructions, saveScreenshot } from "../api";
import type { LocalizationDetail, Reconstruction } from "../types";
import {
  DEFAULT_POINT_SIZE,
  PAIR_POSE_COLOR,
  PointCloudScene,
  QUERY_POSE_COLOR,
  overlayCameraColor,
  poseFromCameraFromMap,
  type LabelledPose,
  type CameraMode,
  type LocCameraMode,
  type MeasureOverlay,
  type PointSize,
  type Projection,
} from "./PointCloudScene";
import { ScaleBar, SegmentOverlay } from "./MeasureOverlay";
import "./viewer.css";

const POINT_SIZE_LEVELS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

// One id, or several comma-separated: `?reconstruction=a,b` overlays both in the frame they share.
function reconstructionIdsFromUrl(): string[] {
  const raw = new URLSearchParams(window.location.search).get("reconstruction") ?? "";
  return raw
    .split(",")
    .map((id) => id.trim())
    .filter(Boolean);
}

function localizationIdFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get("localization");
}

// `&image=<index>` (with a localization run): that query's candidates, from its Details dialog.
function imageIndexFromUrl(): number | null {
  const raw = new URLSearchParams(window.location.search).get("image");
  const index = raw === null ? NaN : Number(raw);
  return Number.isInteger(index) ? index : null;
}

function hex(color: number): string {
  return `#${color.toString(16).padStart(6, "0")}`;
}

// What the legend says about one query's candidates.
interface QuerySummary {
  index: number;
  posed: number;
  retrieved: number;
  // Null when the attempt failed before PnP produced any pooled pose at all.
  final: "accepted" | "rejected" | null;
}

// The query's candidates as poses to draw. Pair labels are the Details table's rank column, so a
// frustum can be looked up there; the pooled one is labelled with the query's own index.
function queryPoses(detail: LocalizationDetail, index: number): { pairs: LabelledPose[]; final: LabelledPose | null } {
  const pairs = detail.pairs.flatMap((pair) => {
    const t = pair.camera_from_map_transform;
    return t ? [poseFromCameraFromMap(t.translation, t.rotation, `#${pair.rank}`)] : [];
  });
  const t = detail.camera_from_map_transform;
  return { pairs, final: t ? poseFromCameraFromMap(t.translation, t.rotation, `query ${index}`) : null };
}

// What the legend calls a map: its capture, then its label (an aligned copy says what it was
// aligned to) or the short id.
function layerName(id: string, reconstructions: Reconstruction[]): string {
  const r = reconstructions.find((x) => x.id === id);
  if (!r) return id.slice(0, 8);
  const capture = r.capture_name ?? "";
  const label = r.label ?? r.id.slice(0, 8);
  return capture ? `${capture} · ${label}` : label;
}

interface Layer {
  id: string;
  name: string;
  points: number;
  poses: number;
  showPoints: boolean;
  showCameras: boolean;
  cameraColor: string;
}

export function ViewerPage() {
  const reconstructionIds = reconstructionIdsFromUrl();
  const reconstructionKey = reconstructionIds.join(",");
  const localizationId = localizationIdFromUrl();
  const imageIndex = localizationId ? imageIndexFromUrl() : null;
  const containerRef = useRef<HTMLDivElement>(null);
  const sceneRef = useRef<PointCloudScene | null>(null);

  const [title, setTitle] = useState(reconstructionKey);
  const [titleDraft, setTitleDraft] = useState(reconstructionKey);
  const [editingTitle, setEditingTitle] = useState(false);
  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [hasCameraPoses, setHasCameraPoses] = useState(false);
  const [cameraMode, setCameraModeState] = useState<CameraMode>("frustum");
  const [projection, setProjectionState] = useState<Projection>("perspective");
  const [pointSize, setPointSizeState] = useState<PointSize>(DEFAULT_POINT_SIZE);
  const [hasLocalizedPoses, setHasLocalizedPoses] = useState(false);
  const [locCameraMode, setLocCameraModeState] = useState<LocCameraMode>("frustum");
  const [layers, setLayers] = useState<Layer[]>([]);
  const [querySummary, setQuerySummary] = useState<QuerySummary | null>(null);
  const [measure, setMeasure] = useState<MeasureOverlay>({ metresPerPixel: null, segment: null });

  useEffect(() => {
    if (!containerRef.current || reconstructionIds.length === 0) return;
    const scene = new PointCloudScene({ container: containerRef.current, onOverlayChange: setMeasure });
    sceneRef.current = scene;

    // The listing only names the layers; the geometry does not wait for it, and a failed listing
    // leaves the legend on short ids.
    const names = listReconstructions(false).catch((): Reconstruction[] => []);
    Promise.all(reconstructionIds.map((id) => fetchPoints(id)))
      .then(async (clouds) => {
        scene.setClouds(
          clouds.map((c, i) => ({
            id: reconstructionIds[i],
            positions: c.positions,
            colors: c.colors,
            count: c.count,
            posePositions: c.posePositions,
            poseOrientations: c.poseOrientations,
            poseCount: c.poseCount,
            rigIndices: c.rigIndices,
          })),
        );
        setHasCameraPoses(scene.hasCameraPoses());
        setStatus("ready");
        const reconstructions = await names;
        setLayers(
          clouds.map((c, i) => ({
            id: reconstructionIds[i],
            name: layerName(reconstructionIds[i], reconstructions),
            points: c.count,
            poses: c.poseCount,
            showPoints: true,
            showCameras: true,
            cameraColor: `#${overlayCameraColor(i).toString(16).padStart(6, "0")}`,
          })),
        );
        if (reconstructionIds.length === 1) {
          const name = layerName(reconstructionIds[0], reconstructions);
          setTitle((t) => (t === reconstructionKey ? name : t));
          setTitleDraft((t) => (t === reconstructionKey ? name : t));
        }
        if (!localizationId) return;
        const result = await getLocalization(localizationId);
        // Viewing one query, its own run pose is the highlighted one below; drawing it in the run's
        // colour as well would put two frustums on the same spot.
        const ok = result.images.filter(
          (img) => img.status === "ok" && img.position && img.quaternion_xyzw && img.index !== imageIndex,
        );
        const positionsArray = new Float32Array(ok.length * 3);
        const orientationsArray = new Float32Array(ok.length * 4);
        // Label pose i with the image's *original* results.json index, not its position in this
        // filtered array — those diverge as soon as any image in the run failed to localize.
        const labels = ok.map((img) => String(img.index));
        ok.forEach((img, i) => {
          const p = img.position as { x: number; y: number; z: number };
          const q = img.quaternion_xyzw as [number, number, number, number];
          positionsArray[i * 3] = p.x;
          positionsArray[i * 3 + 1] = p.y;
          positionsArray[i * 3 + 2] = p.z;
          orientationsArray[i * 4] = q[0];
          orientationsArray[i * 4 + 1] = q[1];
          orientationsArray[i * 4 + 2] = q[2];
          orientationsArray[i * 4 + 3] = q[3];
        });
        scene.setLocalizedPoses(positionsArray, orientationsArray, ok.length, labels);
        setHasLocalizedPoses(scene.hasLocalizedPoses());

        if (imageIndex === null) return;
        const detail = await getLocalizationDetail(localizationId, imageIndex);
        const { pairs, final } = queryPoses(detail, imageIndex);
        scene.setQueryPoses(pairs, final);
        const focus = final ?? pairs[0];
        if (focus) scene.focusOn(focus.position);
        setQuerySummary({
          index: imageIndex,
          posed: pairs.length,
          retrieved: detail.pairs.length,
          final: final ? (detail.gate?.passed ? "accepted" : "rejected") : null,
        });
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : String(err));
        setStatus("error");
      });

    return () => scene.dispose();
    // The ids come from the URL; their joined string is the dependency that matters.
  }, [reconstructionKey, localizationId, imageIndex]);

  function handleCameraModeChange(mode: CameraMode): void {
    setCameraModeState(mode);
    sceneRef.current?.setCameraMode(mode);
  }

  function handleLocCameraModeChange(mode: LocCameraMode): void {
    setLocCameraModeState(mode);
    sceneRef.current?.setLocCameraMode(mode);
  }

  function handlePointSizeChange(size: PointSize): void {
    setPointSizeState(size);
    sceneRef.current?.setPointSize(size);
  }

  function toggleLayer(id: string, what: "points" | "cameras"): void {
    setLayers((all) =>
      all.map((layer) => {
        if (layer.id !== id) return layer;
        const next = what === "points" ? { ...layer, showPoints: !layer.showPoints } : { ...layer, showCameras: !layer.showCameras };
        sceneRef.current?.setLayerVisibility(id, { points: next.showPoints, cameras: next.showCameras });
        return next;
      }),
    );
  }

  function flashMessage(text: string): void {
    setMessage(text);
    window.setTimeout(() => setMessage(null), 4000);
  }

  function handleCapture(): void {
    const scene = sceneRef.current;
    if (!scene) return;
    const dataUrl = scene.capturePng();
    const base64 = dataUrl.split(",")[1] ?? "";
    saveScreenshot(title, base64, localizationId)
      .then((result) => flashMessage(`Saved ${result.path}`))
      .catch((err: unknown) => flashMessage(err instanceof Error ? err.message : String(err)));
  }

  function openTitleDialog(): void {
    setTitleDraft(title);
    setEditingTitle(true);
  }

  function saveTitle(): void {
    setTitle(titleDraft.trim() || reconstructionKey);
    setEditingTitle(false);
  }

  if (reconstructionIds.length === 0) {
    return (
      <div className="viewer-banner viewer-banner-error">
        No reconstruction id in URL (expected ?reconstruction=&lt;id&gt; or ?reconstruction=&lt;id&gt;,&lt;id&gt;)
      </div>
    );
  }

  return (
    <div className="viewer">
      <header className="viewer-toolbar">
        <button className="viewer-title" onClick={openTitleDialog} title="Click to edit plot title">
          {title}
        </button>
        <div className="viewer-actions">
          <select
            value={pointSize}
            onChange={(e) => handlePointSizeChange(e.target.value === "off" ? "off" : Number(e.target.value))}
          >
            <option value="off">Points: Off</option>
            {POINT_SIZE_LEVELS.map((level) => (
              <option key={level} value={level}>
                Points: {level}
              </option>
            ))}
          </select>
          {hasCameraPoses && (
            <select value={cameraMode} onChange={(e) => handleCameraModeChange(e.target.value as CameraMode)}>
              <option value="frustum">Map cam: Frustum</option>
              <option value="arrows">Map cam: Arrows</option>
              <option value="point">Map cam: Point</option>
              <option value="off">Map cam: Off</option>
            </select>
          )}
          {hasLocalizedPoses && (
            <select value={locCameraMode} onChange={(e) => handleLocCameraModeChange(e.target.value as LocCameraMode)}>
              <option value="frustum">Loc cam: Frustum</option>
              <option value="axes">Loc cam: Axes</option>
              <option value="off">Loc cam: Off</option>
            </select>
          )}
          <button onClick={() => sceneRef.current?.recenter()}>Recenter</button>
          <button onClick={() => sceneRef.current?.setPlaneView("x", "y")}>XY</button>
          <button onClick={() => sceneRef.current?.setPlaneView("x", "z")}>XZ</button>
          <button onClick={() => sceneRef.current?.setPlaneView("y", "z")}>YZ</button>
          {/* Orthographic is what an axis-on view is usually for: with no perspective divide a
              plane parallel to the view direction projects to a line, so a wall reads as an edge
              you can judge. Left as a toggle rather than tied to the XY/XZ/YZ buttons, so the two
              projections can be compared on the same viewpoint. */}
          <select
            value={projection}
            onChange={(e) => {
              const next = e.target.value as Projection;
              setProjectionState(next);
              sceneRef.current?.setProjection(next);
            }}
            title="Orthographic squashes planes parallel to the view direction into lines"
          >
            <option value="perspective">Perspective</option>
            <option value="orthographic">Orthographic</option>
          </select>
          <button onClick={handleCapture} disabled={status !== "ready"}>
            Capture
          </button>
        </div>
      </header>

      {status === "loading" && <div className="viewer-banner">Loading point cloud{reconstructionIds.length > 1 ? "s" : ""}…</div>}
      {status === "error" && <div className="viewer-banner viewer-banner-error">{error}</div>}
      {message && <div className="viewer-banner viewer-banner-success">{message}</div>}

      <div className="viewer-stage">
        <div ref={containerRef} className="viewer-canvas" />
        {measure.segment && <SegmentOverlay segment={measure.segment} />}
      </div>

      <div className="viewer-bottom-left">
        {/* Measuring is only offered where one scale holds across the screen: an XY / XZ / YZ view
            under orthographic projection. */}
        {measure.metresPerPixel !== null && (
          <div className="viewer-measure">
            <div className="viewer-measure-hint">Shift + drag to measure a distance</div>
            <ScaleBar metresPerPixel={measure.metresPerPixel} />
          </div>
        )}

        {/* The legend: one row per overlaid map, with its own switches for the cloud and the
            camera trail. Shown for a single map too, since the counts are useful there as well. */}
        {layers.length > 0 && (
          <div className="viewer-legend">
            {layers.map((layer, i) => (
              <div className="viewer-legend-row" key={layer.id}>
                <span
                  className="viewer-legend-swatch"
                  style={{ background: i === 0 && layer.poses > 0 ? "#ff9500" : layer.cameraColor }}
                  title="Camera trail colour"
                />
                <span className="viewer-legend-name" title={layer.id}>
                  {layer.name}
                </span>
                <label>
                  <input type="checkbox" checked={layer.showPoints} onChange={() => toggleLayer(layer.id, "points")} />
                  points ({layer.points.toLocaleString()})
                </label>
                <label className={layer.poses === 0 ? "viewer-legend-muted" : undefined}>
                  <input
                    type="checkbox"
                    checked={layer.showCameras}
                    disabled={layer.poses === 0}
                    onChange={() => toggleLayer(layer.id, "cameras")}
                  />
                  cameras ({layer.poses.toLocaleString()})
                </label>
              </div>
            ))}
            {querySummary && (
              <>
                <div className="viewer-legend-row">
                  <span className="viewer-legend-swatch" style={{ background: hex(QUERY_POSE_COLOR) }} />
                  <span>
                    {querySummary.final === null
                      ? `query ${querySummary.index}: no pooled pose`
                      : `query ${querySummary.index}: pooled pose (${querySummary.final} by the confidence gate)`}
                  </span>
                </div>
                <div className="viewer-legend-row">
                  <span className="viewer-legend-swatch" style={{ background: hex(PAIR_POSE_COLOR) }} />
                  <span>
                    pose from each map image on its own: {querySummary.posed} of {querySummary.retrieved} retrieved
                    (labels are the Details table's #)
                  </span>
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {editingTitle && (
        <div className="dialog-overlay" onClick={() => setEditingTitle(false)}>
          <div className="dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Plot title</h3>
            <label>
              Used as the Capture folder/file name prefix
              <input value={titleDraft} onChange={(e) => setTitleDraft(e.target.value)} autoFocus />
            </label>
            <div className="dialog-actions">
              <button onClick={() => setEditingTitle(false)}>Cancel</button>
              <button className="primary" onClick={saveTitle}>
                Save
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
