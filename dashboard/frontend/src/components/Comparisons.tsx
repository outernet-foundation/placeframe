import { useEffect, useMemo, useState } from "react";
import { createComparison, getComparison } from "../api";
import { errorText } from "../storage";
import type { Comparison, ComparisonStats, ComparisonSummary, LocalizationSummary } from "../types";
import { Actions, Modal, useSubmit } from "./ActionDialogs";

// Two localization runs of the same images, one taken as the reference: per-image position and
// rotation errors of the other, once its poses are carried into the reference map's frame (same
// map; else a stored alignment of the two maps; else a Sim(3) fitted to the paired poses).

export function runImageSet(run: LocalizationSummary): string {
  return run.image_dir ?? "";
}

export function CompareDialog({ runs, labelOf, onClose, onDone }: {
  runs: [LocalizationSummary, LocalizationSummary];
  labelOf: (run: LocalizationSummary) => string;
  onClose: () => void;
  onDone: (comparison: ComparisonSummary) => void;
}) {
  const [referenceIndex, setReferenceIndex] = useState(0);
  const [fit, setFit] = useState(false);
  const reference = runs[referenceIndex];
  const measured = runs[1 - referenceIndex];
  const sameFolder = runImageSet(runs[0]) === runImageSet(runs[1]);
  const { busy, error, submit } = useSubmit(() => createComparison(reference.run_id, measured.run_id, fit), onDone);
  return (
    <Modal title="Compare localization runs" busy={busy} onClose={onClose} width={620}>
      <div className="node-meta" style={{ marginBottom: 8 }}>
        Errors of one run's poses against the other's, image by image (images are paired by filename).
      </div>
      {!sameFolder && (
        <div className="banner banner-info">
          These runs localized different folders; only images with the same filename are compared.
        </div>
      )}
      {runs.map((run, i) => (
        <label key={run.run_id} style={{ flexDirection: "row", alignItems: "flex-start", gap: 8 }}>
          <input type="radio" checked={referenceIndex === i} onChange={() => setReferenceIndex(i)} />
          <span>
            <strong>{referenceIndex === i ? "Reference" : "Measured"}</strong>: {labelOf(run)}
            <br />
            <span className="mono node-meta">
              {run.image_dir} · {run.valid_count}/{run.image_count} posed · {run.run_id.slice(0, 8)}
            </span>
          </span>
        </label>
      ))}
      <label style={{ flexDirection: "row", alignItems: "center", gap: 8 }}>
        <input type="checkbox" checked={fit} onChange={(e) => setFit(e.target.checked)} />
        Fit a Sim(3) to the paired poses even if the maps are aligned already
      </label>
      <div className="node-meta">
        Without this, a stored alignment of the two maps is used when one exists, so a map's own scale and
        placement errors show in the result; a fit absorbs them and measures consistency only.
      </div>
      {error && <div className="banner banner-error">{error}</div>}
      <Actions busy={busy} label="Compare" busyLabel="Comparing…" onCancel={onClose} onSubmit={() => void submit()} />
    </Modal>
  );
}

function fmt(value: number | undefined, digits: number, scale = 1): string {
  return value == null ? "—" : (value * scale).toFixed(digits);
}

export function alignmentText(c: ComparisonSummary): string {
  const a = c.alignment;
  if (a.kind === "same map") return "same map";
  if (a.kind === "stored") return `stored alignment${a.name ? ` “${a.name}”` : ""} (scale ${a.scale.toFixed(4)})`;
  if (a.kind === "chained")
    return `two stored alignments chained through map ${a.via_map?.slice(0, 8) ?? "?"} (scale ${a.scale.toFixed(4)})`;
  return `Sim(3) fitted to the paired poses: scale ${a.scale.toFixed(4)}, ${a.fit_inliers}/${a.fit_pairs} pairs, rms ${fmt(a.fit_rms_m, 3)} m`;
}

export function statsLine(s: ComparisonStats): string {
  if (!s.count) return "no images posed by both";
  return (
    `position ${fmt(s.t_median_m, 3)} m median, ${fmt(s.t_p90_m, 3)} p90 · rotation ${fmt(s.r_median_deg, 2)}° median, ` +
    `${fmt(s.r_p90_deg, 2)}° p90 · ${fmt(s.within_30cm_5deg, 0, 100)}% within 30 cm & 5°`
  );
}

function stats(t: number[], r: number[]): ComparisonStats {
  if (t.length === 0) return { count: 0 };
  const q = (values: number[], p: number) => {
    const sorted = [...values].sort((a, b) => a - b);
    const k = (sorted.length - 1) * p;
    const lo = Math.floor(k);
    return sorted[lo] + (sorted[Math.min(lo + 1, sorted.length - 1)] - sorted[lo]) * (k - lo);
  };
  return {
    count: t.length,
    t_median_m: q(t, 0.5),
    t_p90_m: q(t, 0.9),
    t_max_m: Math.max(...t),
    r_median_deg: q(r, 0.5),
    r_p90_deg: q(r, 0.9),
    r_max_deg: Math.max(...r),
    within_5cm_1deg: t.filter((v, i) => v < 0.05 && r[i] < 1).length / t.length,
    within_30cm_5deg: t.filter((v, i) => v < 0.3 && r[i] < 5).length / t.length,
  };
}

// A 360 frame's views are named <frame>_<view>.jpg; grouping by the part after the last "_" gives
// a row per view direction. Names without one give a single group, which is then not shown.
function viewOf(filename: string): string {
  const stem = filename.replace(/\.[^.]+$/, "");
  const at = stem.lastIndexOf("_");
  return at < 0 ? "" : stem.slice(at + 1);
}

type SortKey = "filename" | "err_t_m" | "err_r_deg";

export function ComparisonResults({ comparisonId }: { comparisonId: string }) {
  const [comparison, setComparison] = useState<Comparison | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sort, setSort] = useState<SortKey>("filename");

  useEffect(() => {
    getComparison(comparisonId)
      .then(setComparison)
      .catch((err: unknown) => setError(errorText(err)));
  }, [comparisonId]);

  const byView = useMemo(() => {
    if (!comparison) return [];
    const groups = new Map<string, { t: number[]; r: number[]; total: number }>();
    for (const row of comparison.rows) {
      if (!row.reference_ok) continue;
      const view = viewOf(row.filename);
      const g = groups.get(view) ?? { t: [], r: [], total: 0 };
      g.total += 1;
      if (row.err_t_m != null && row.err_r_deg != null) {
        g.t.push(row.err_t_m);
        g.r.push(row.err_r_deg);
      }
      groups.set(view, g);
    }
    if (groups.size < 2) return [];
    return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([view, g]) => ({ view, total: g.total, ...stats(g.t, g.r) }));
  }, [comparison]);

  const rows = useMemo(() => {
    if (!comparison) return [];
    const copy = [...comparison.rows];
    if (sort === "filename") return copy;
    return copy.sort((a, b) => (b[sort] ?? -1) - (a[sort] ?? -1));
  }, [comparison, sort]);

  if (error) return <div className="banner banner-error">{error}</div>;
  if (!comparison) return <div className="node-meta">Loading comparison…</div>;
  const s = comparison.summary;
  const offset = s.mean_offset_m;
  return (
    <>
      <table className="data-table">
        <tbody>
          <tr>
            <th>Images</th>
            <td>
              {s.shared_images} shared · reference posed {s.reference_posed} · measured posed {s.run_posed_where_reference_posed} of
              those
            </td>
          </tr>
          <tr>
            <th>Alignment</th>
            <td>{alignmentText(comparison)}</td>
          </tr>
          <tr>
            <th>Position error</th>
            <td>
              median {fmt(s.t_median_m, 3)} m · p90 {fmt(s.t_p90_m, 3)} m · max {fmt(s.t_max_m, 3)} m
              {offset && <> · mean offset ({offset.map((v) => v.toFixed(3)).join(", ")}) m</>}
            </td>
          </tr>
          <tr>
            <th>Rotation error</th>
            <td>
              median {fmt(s.r_median_deg, 2)}° · p90 {fmt(s.r_p90_deg, 2)}° · max {fmt(s.r_max_deg, 2)}°
            </td>
          </tr>
          <tr>
            <th>Within</th>
            <td>
              5 cm & 1°: {fmt(s.within_5cm_1deg, 0, 100)}% · 30 cm & 5°: {fmt(s.within_30cm_5deg, 0, 100)}%
            </td>
          </tr>
        </tbody>
      </table>
      {byView.length > 0 && (
        <table className="data-table">
          <thead>
            <tr>
              <th>View</th>
              <th>Posed</th>
              <th>Pos. median (m)</th>
              <th>Pos. p90 (m)</th>
              <th>Rot. median (°)</th>
              <th>Rot. p90 (°)</th>
              <th>≤30 cm & 5°</th>
            </tr>
          </thead>
          <tbody>
            {byView.map((v) => (
              <tr key={v.view}>
                <td className="mono">{v.view}</td>
                <td>
                  {v.count}/{v.total}
                </td>
                <td>{fmt(v.t_median_m, 3)}</td>
                <td>{fmt(v.t_p90_m, 3)}</td>
                <td>{fmt(v.r_median_deg, 2)}</td>
                <td>{fmt(v.r_p90_deg, 2)}</td>
                <td>{fmt(v.within_30cm_5deg, 0, 100)}%</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="node-meta">
        Sort by{" "}
        {(["filename", "err_t_m", "err_r_deg"] as SortKey[]).map((key) => (
          <button key={key} className={sort === key ? "link active" : "link"} onClick={() => setSort(key)}>
            {key === "filename" ? "name" : key === "err_t_m" ? "position error" : "rotation error"}
          </button>
        ))}
      </div>
      <table className="data-table run-results">
        <thead>
          <tr>
            <th>Filename</th>
            <th>Reference</th>
            <th>Measured</th>
            <th>Position (m)</th>
            <th>dx</th>
            <th>dy</th>
            <th>dz</th>
            <th>Rotation (°)</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.filename}>
              <td className="mono">{row.filename}</td>
              <td>{row.reference_ok ? "ok" : "—"}</td>
              <td>{row.run_ok ? "ok" : "—"}</td>
              <td>{fmt(row.err_t_m, 3)}</td>
              <td>{fmt(row.err_xyz_m?.[0], 3)}</td>
              <td>{fmt(row.err_xyz_m?.[1], 3)}</td>
              <td>{fmt(row.err_xyz_m?.[2], 3)}</td>
              <td>{fmt(row.err_r_deg, 2)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}
