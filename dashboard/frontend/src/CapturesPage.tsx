import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  cancelReconstruction,
  deleteCapture,
  deleteComparison,
  deleteFusionRun,
  deleteLocalization,
  deleteReconstruction,
  getJob,
  listCaptures,
  listComparisons,
  listFusionRuns,
  listLocalizations,
  listPoselessSets,
  listReconstructions,
  publishMap,
  renameCapture,
  renameReconstruction,
  renamePoselessSet,
  startReconstruct,
  unpublishMap,
  dismissJob,
  listAlignJobs,
} from "./api";
import {
  ConfirmDeleteDialog,
  ConfirmDialog,
  ExportDialog,
  ExportViewsDialog,
  FusionDialog,
  ImportDialog,
  ImuScaleDialog,
  LocalizeDialog,
  optionsSummary,
  PoselessReconstructDialog,
  ReconstructDialog,
  SaveRunDialog,
  type ExportKind,
} from "./components/ActionDialogs";
import { alignmentText, CompareDialog, ComparisonResults, statsLine } from "./components/Comparisons";
import { FusionPlayer } from "./components/FusionPlayer";
import { Menu } from "./components/Menu";
import { ReconstructionFrames } from "./components/ReconstructionFrames";
import { RunResults } from "./components/RunResults";
import { errorText, readStored, store, STORAGE_KEYS } from "./storage";
import type {
  CaptureSession,
  ComparisonSummary,
  FusionRunSummary,
  Job,
  JobProgress,
  LocalizationSummary,
  PoselessImageSet,
  Reconstruction,
} from "./types";
import { TERMINAL_STATUSES, isBlk, isFromInsv, isImuScaled, isViewerOnly } from "./types";

// One page, one tree: capture → its reconstructions (one per set of options) → each
// reconstruction's localization runs. Captures and reconstructions come from the API; runs are the
// local data/localizations/* results, which record their reconstruction. The tree polls while any
// reconstruction or run is in progress.

type Dialog =
  | { kind: "reconstruct"; capture: CaptureSession }
  | { kind: "blkReconstruct"; capture: CaptureSession }
  | { kind: "compare"; runs: [LocalizationSummary, LocalizationSummary] }
  | { kind: "poseless"; set: PoselessImageSet }
  | { kind: "localize"; reconstruction: Reconstruction; label: string }
  | { kind: "fusion"; reconstruction: Reconstruction; label: string }
  | { kind: "imuScale"; reconstruction: Reconstruction }
  | { kind: "import" }
  | { kind: "export"; exportKind: ExportKind; reconstruction: Reconstruction }
  | { kind: "exportViews"; capture: CaptureSession }
  | { kind: "save"; saveKind: "table" | "images"; runId: string }
  | { kind: "deleteReconstruction"; reconstruction: Reconstruction }
  | { kind: "cancelReconstruction"; reconstruction: Reconstruction }
  | { kind: "deleteSelection" };

// Selection keys are type-tagged so one set can hold all three kinds of row.
type SelectionKey = `capture:${string}` | `reconstruction:${string}` | `run:${string}`;

interface Notice {
  id: number;
  tone: "success" | "error";
  text: string;
}

type FrameStats = Pick<Reconstruction, "is_stereo" | "total_frame_count">;

// Failed/cancelled only: a succeeded reconstruction has (or soon gets) a localization map, and the
// API refuses to delete a reconstruction while one exists.
const DELETABLE_STATUSES = new Set(["failed", "cancelled"]);
const POLL_MS = 3000;

function formatSize(bytes: number): string {
  const units = ["B", "KB", "MB", "GB"];
  let size = bytes;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(1)} ${units[unit]}`;
}

function formatDate(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

/** A job's current step, as a line to show while it runs. */
// A BLK map's loop closures: one is shown as is; many (a dozen stations close ~200) as the count and the worst.
function loopSummary(loops: { rotation_deg: number; translation_mm: number }[]): string | null {
  if (loops.length === 0) return null;
  const worstDeg = Math.max(...loops.map((l) => l.rotation_deg));
  const worstMm = Math.max(...loops.map((l) => l.translation_mm));
  return loops.length === 1
    ? `loop ${worstDeg.toFixed(3)}° / ${worstMm.toFixed(0)} mm`
    : `${loops.length} loops, worst ${worstDeg.toFixed(3)}° / ${worstMm.toFixed(0)} mm`;
}

// Which gates a BLK localization run posed frames through. undefined: the backend does not report
// grades, so say nothing; null: a run from before grades, posed through the strict gates alone.
function gradeBadge(grade: LocalizationSummary["grade"]): ReactNode {
  if (grade === undefined) return null;
  if (grade === "localization") {
    return (
      <span
        className="badge"
        title="Poses every frame passing the localization gates (>= 30 inliers, uncertainty <= 20 cm / 1 deg); each pose says whether it also reached reference grade (>= 60 inliers, <= 3 cm / 0.5 deg)"
      >
        localization grade
      </span>
    );
  }
  return (
    <span className="badge" title="Poses only frames passing the reference (ground-truth) gates: >= 60 inliers, uncertainty <= 3 cm / 0.5 deg">
      reference grade
    </span>
  );
}

// Variation of the IMU's scale along a walk, beyond its own noise, worth warning about. Sound 70 m
// aisles read about 1% or less.
const SCALE_VARIATION_WARNING = 0.03;

function describeProgress(progress: JobProgress | null): string | null {
  if (!progress) return null;
  const label: Record<string, string> = {
    extracting: "Extracting frames",
    uploading: "Uploading capture",
    queueing: "Queueing reconstruction",
    downloading: "Downloading",
    fitting: "Fitting by ICP",
    fitting_imu: "Fitting the IMU to the map",
    transforming: "Transforming the map",
    colouring: "Colouring scans from the photos",
    levelling: "Levelling scans",
    registering: "Registering scans",
    stations: "Writing stations",
    merging: "Merging",
    crops: "Rendering crops",
  };
  const name = label[progress.phase] ?? progress.phase;
  if (progress.total) return `${name}: ${progress.current ?? 0} of ${progress.total}`;
  return progress.detail ? `${name} (${progress.detail})` : name;
}

// Merging starts with placing the maps relative to each other: separate reconstructions arrive in
// unrelated frames, so nothing can pair their frames by proximity until someone says roughly where
// they sit. The aligner is that step, and it carries on to the merge itself.
function openAligner(reconstructionIds: string[]): void {
  window.open(`/align?maps=${reconstructionIds.join(",")}`, "_blank");
}

function openViewer(reconstructionId: string, runId?: string): void {
  const query = runId ? `reconstruction=${reconstructionId}&localization=${runId}` : `reconstruction=${reconstructionId}`;
  window.open(`/viewer?${query}`, "_blank", "width=1280,height=900");
}

// Several maps in one viewer, overlaid in the frame they share (an aligned copy next to what it
// was aligned to, or submaps of one merge). The viewer draws them as it finds them; it does not
// align anything.
function openViewerFor(reconstructionIds: string[]): void {
  window.open(`/viewer?reconstruction=${reconstructionIds.join(",")}`, "_blank", "width=1280,height=900");
}

function readExpanded(): Record<string, boolean> {
  try {
    return JSON.parse(readStored(STORAGE_KEYS.expanded, "{}")) as Record<string, boolean>;
  } catch {
    return {};
  }
}

function readHidden(): Set<SelectionKey> {
  try {
    const keys = JSON.parse(readStored(STORAGE_KEYS.hidden, "[]")) as unknown;
    return new Set(Array.isArray(keys) ? (keys as SelectionKey[]) : []);
  } catch {
    return new Set();
  }
}

function Toggle({ open, onClick }: { open: boolean; onClick: () => void }) {
  return (
    <button className="toggle" onClick={onClick} aria-expanded={open}>
      {open ? "▾" : "▸"}
    </button>
  );
}

type Renaming = { kind: "capture" | "set" | "reconstruction"; id: string; value: string } | null;

// Click-to-edit name, opened by the pencil: Enter or blur saves, Escape abandons. Module-level so
// editing doesn't remount the input (and drop focus) on each keystroke.
function NameField({ kind, id, name, renaming, setRenaming, commit }: {
  kind: "capture" | "set" | "reconstruction";
  id: string;
  name: string;
  renaming: Renaming;
  setRenaming: (value: Renaming) => void;
  commit: () => void;
}) {
  if (renaming?.id === id) {
    return (
      <input
        autoFocus
        // Preselected so typing replaces the name, rather than inserting at the click position.
        onFocus={(e) => e.target.select()}
        value={renaming.value}
        onChange={(e) => setRenaming({ kind, id, value: e.target.value })}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") commit();
          if (e.key === "Escape") setRenaming(null);
        }}
      />
    );
  }
  return (
    <>
      <span className="node-name">{name}</span>
      <button className="pencil" onClick={() => setRenaming({ kind, id, value: name })} title="Rename" aria-label="Rename">
        ✎
      </button>
    </>
  );
}

const sleep = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms));

export function CapturesPage() {
  const [captures, setCaptures] = useState<CaptureSession[]>([]);
  const [reconstructions, setReconstructions] = useState<Reconstruction[]>([]);
  const [runs, setRuns] = useState<LocalizationSummary[]>([]);
  // Offline fusion runs (data/fusion/runs/*), shown under their reconstruction beside its localization runs.
  const [fusionRuns, setFusionRuns] = useState<FusionRunSummary[]>([]);
  // Run-vs-run comparisons (data/comparisons/*), shown under the run that was measured.
  const [comparisons, setComparisons] = useState<ComparisonSummary[]>([]);
  const [playingFusion, setPlayingFusion] = useState<string | null>(null);
  const [sets, setSets] = useState<PoselessImageSet[]>([]);
  const [frameStats, setFrameStats] = useState<Record<string, FrameStats>>({});
  const [loaded, setLoaded] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [publishing, setPublishing] = useState<string | null>(null);
  const [pendingJobs, setPendingJobs] = useState(0);
  const [jobProgress, setJobProgress] = useState<string | null>(null);
  // ICP matches and merges started from the align page, which may already be closed.
  const [alignJobs, setAlignJobs] = useState<Job[]>([]);

  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [notices, setNotices] = useState<Notice[]>([]);
  const [expanded, setExpanded] = useState<Record<string, boolean>>(readExpanded);
  const [resultsOpen, setResultsOpen] = useState<Set<string>>(new Set());
  // Inline rename, for a capture (the API's own name), or a reconstruction or an unlinked image
  // folder (both kept by the dashboard).
  const [renaming, setRenaming] = useState<Renaming>(null);
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<SelectionKey>>(new Set());
  // Rows the operator hid to cut clutter: a display preference of this browser, like expansion.
  // Hiding a capture or map hides what sits under it too, since its row is gone.
  const [hidden, setHidden] = useState<Set<SelectionKey>>(readHidden);
  // Shows hidden rows greyed out, so some can be selected and unhidden on their own.
  const [showHidden, setShowHidden] = useState(false);
  const nextNoticeId = useRef(0);

  function notify(tone: Notice["tone"], text: string): void {
    const id = nextNoticeId.current++;
    setNotices((n) => [...n, { id, tone, text }]);
  }

  // ── Loading ───────────────────────────────────────────────────────────────

  const refreshFast = useCallback(async (): Promise<void> => {
    const [c, r, l, s, f, cmp] = await Promise.all([
      listCaptures(),
      listReconstructions(false),
      listLocalizations(),
      listPoselessSets(),
      listFusionRuns(),
      listComparisons().catch((): ComparisonSummary[] => []),
    ]);
    setComparisons(cmp);
    setCaptures(c);
    setReconstructions(r);
    setRuns(l);
    setFusionRuns(f);
    setSets(s);
    setLoaded(true);
    setLoadError(null);
  }, []);

  // Localization, fusion and comparison listings are local files: cheap. Captures and reconstructions
  // each cost an API round trip of several seconds, and localization requests go through the same API,
  // so while only runs are in progress the poll leaves those alone rather than slowing the runs it watches.
  const refreshRuns = useCallback(async (): Promise<void> => {
    const [l, f, cmp] = await Promise.all([
      listLocalizations(),
      listFusionRuns(),
      listComparisons().catch((): ComparisonSummary[] => []),
    ]);
    setRuns(l);
    setFusionRuns(f);
    setComparisons(cmp);
  }, []);

  // Mono/stereo and frame counts need a slow per-capture lookup, so they arrive after the tree.
  const refreshStats = useCallback(async (): Promise<void> => {
    try {
      const full = await listReconstructions(true);
      setFrameStats(Object.fromEntries(full.map((r) => [r.id, { is_stereo: r.is_stereo, total_frame_count: r.total_frame_count }])));
    } catch {
      // Columns stay "—"; the tree itself is unaffected.
    }
  }, []);

  // Publishing and withdrawing are one row at a time, keyed on reconstruction id: publishing twice
  // would hit the table's UNIQUE(reconstruction_id) as a 500, and the button has no other way to
  // say it is mid-flight.
  async function togglePublished(r: Reconstruction): Promise<void> {
    setPublishing(r.id);
    setLoadError(null);
    try {
      if (r.localization_map_id) await unpublishMap(r.localization_map_id);
      else await publishMap(r.id, r.capture_name ?? undefined);
      // Re-read rather than patch in place: `localization_map_id` comes from the listing, and the
      // map id a publish returns is the only handle for withdrawing it again.
      await refreshFast();
    } catch (err) {
      setLoadError(errorText(err));
    } finally {
      setPublishing(null);
    }
  }

  const refreshAll = useCallback(async (): Promise<void> => {
    setRefreshing(true);
    try {
      await refreshFast();
    } catch (err) {
      setLoadError(errorText(err));
    } finally {
      setRefreshing(false);
    }
    void refreshStats();
  }, [refreshFast, refreshStats]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  const active =
    pendingJobs > 0 ||
    alignJobs.some((j) => j.status === "running") || reconstructions.some((r) => !TERMINAL_STATUSES.has(r.status)) ||
    runs.some((r) => r.status === "running") ||
    fusionRuns.some((r) => r.status === "running");

  const buildsActive = pendingJobs > 0 || reconstructions.some((r) => !TERMINAL_STATUSES.has(r.status));
  // A run that just finished is re-listed in full once, so its reconstruction row catches up too.
  const runsWereActive = useRef(false);
  useEffect(() => {
    const runsActive = runs.some((r) => r.status === "running") || fusionRuns.some((r) => r.status === "running");
    if (!active) {
      if (runsWereActive.current) void refreshFast().catch(() => undefined);
      runsWereActive.current = false;
      return;
    }
    runsWereActive.current = runsActive;
    const refresh = buildsActive ? refreshFast : refreshRuns;
    const timer = window.setTimeout(() => void refresh().catch(() => undefined), POLL_MS);
    return () => window.clearTimeout(timer);
  }, [active, buildsActive, reconstructions, runs, fusionRuns, refreshFast, refreshRuns]);

  // The align page's jobs are polled all the time, not only while something here is active: they
  // are started in another tab, so nothing on this page knows when one begins. The listing is the
  // backend's in-memory job table, so it is cheap.
  const jobStatuses = useRef<Record<string, string>>({});
  const noticed = useRef<Set<string>>(new Set());
  useEffect(() => {
    let stopped = false;
    const poll = async (): Promise<void> => {
      try {
        const jobs = await listAlignJobs();
        if (stopped) return;
        setAlignJobs(jobs);
        // A job that just finished, or just made its reconstruction, changes the tree.
        const changed = jobs.some((j) => {
          const before = jobStatuses.current[j.id];
          return before !== undefined && before !== `${j.status}:${j.reconstruction_id ?? ""}:${j.capture_session_id ?? ""}`;
        });
        jobStatuses.current = Object.fromEntries(
          jobs.map((j) => [j.id, `${j.status}:${j.reconstruction_id ?? ""}:${j.capture_session_id ?? ""}`]),
        );
        for (const j of jobs) {
          if (j.notice && !noticed.current.has(j.id)) {
            noticed.current.add(j.id);
            notify("success", j.notice);
          }
        }
        if (changed) void refreshFast().catch(() => undefined);
      } catch {
        // The rows stay as they were; the next poll tries again.
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [refreshFast]);

  async function dismiss(jobId: string): Promise<void> {
    try {
      await dismissJob(jobId);
      setAlignJobs((jobs) => jobs.filter((j) => j.id !== jobId));
    } catch (err) {
      notify("error", errorText(err));
    }
  }

  // A reconstruction that just succeeded has a new frame count to fetch.
  const lastStatuses = useRef<Record<string, string>>({});
  useEffect(() => {
    const finished = reconstructions.some((r) => r.status === "succeeded" && lastStatuses.current[r.id] && lastStatuses.current[r.id] !== "succeeded");
    lastStatuses.current = Object.fromEntries(reconstructions.map((r) => [r.id, r.status]));
    if (finished) void refreshStats();
  }, [reconstructions, refreshStats]);

  // A reconstruct job first creates the reconstruction (a poseless one uploads its capture first);
  // follow it until the reconstruction exists — the tree takes over from there — or it fails.
  async function followJob(jobId: string): Promise<void> {
    setPendingJobs((n) => n + 1);
    try {
      for (let i = 0; i < 1800; i++) {
        const job = await getJob(jobId);
        setJobProgress(describeProgress(job.progress));
        if (job.status === "failed") {
          notify("error", `Reconstruction could not start: ${job.error ?? "unknown error"}`);
          break;
        }
        if (job.reconstruction_id) break;
        await sleep(1000);
      }
      await refreshFast();
    } catch (err) {
      notify("error", errorText(err));
    } finally {
      setJobProgress(null);
      setPendingJobs((n) => n - 1);
    }
  }

  // ── Tree structure ────────────────────────────────────────────────────────

  const tree = useMemo(() => {
    const captureIds = new Set(captures.map((c) => c.id));
    const setByCapture = new Map<string, PoselessImageSet>();
    const pendingSets: PoselessImageSet[] = [];
    for (const s of sets) {
      if (s.capture_session_id && captureIds.has(s.capture_session_id)) setByCapture.set(s.capture_session_id, s);
      else pendingSets.push(s);
    }
    const byCapture = new Map<string, Reconstruction[]>();
    const orphanReconstructions: Reconstruction[] = [];
    for (const r of [...reconstructions].sort((a, b) => b.created_at.localeCompare(a.created_at))) {
      if (r.capture_session_id && captureIds.has(r.capture_session_id)) {
        byCapture.set(r.capture_session_id, [...(byCapture.get(r.capture_session_id) ?? []), r]);
      } else orphanReconstructions.push(r);
    }
    const reconstructionIds = new Set(reconstructions.map((r) => r.id));
    const byReconstruction = new Map<string, LocalizationSummary[]>();
    const orphanRuns: LocalizationSummary[] = [];
    for (const run of runs) {
      if (run.reconstruction_id && reconstructionIds.has(run.reconstruction_id)) {
        byReconstruction.set(run.reconstruction_id, [...(byReconstruction.get(run.reconstruction_id) ?? []), run]);
      } else orphanRuns.push(run);
    }
    const sortedCaptures = [...captures].sort((a, b) => b.recorded_at.localeCompare(a.recorded_at));
    // An align job is a row until the reconstruction it makes is in the tree, which then takes
    // over. It sits under its capture once there is one (an ICP copy's is the candidate's; a merge's
    // exists once uploaded), and at the top before that.
    const jobsByCapture = new Map<string, Job[]>();
    const topJobs: Job[] = [];
    for (const job of alignJobs) {
      if (job.reconstruction_id && reconstructionIds.has(job.reconstruction_id)) continue;
      if (job.capture_session_id && captureIds.has(job.capture_session_id)) {
        jobsByCapture.set(job.capture_session_id, [...(jobsByCapture.get(job.capture_session_id) ?? []), job]);
      } else topJobs.push(job);
    }
    return { sortedCaptures, setByCapture, pendingSets, byCapture, orphanReconstructions, byReconstruction, orphanRuns, jobsByCapture, topJobs };
  }, [captures, reconstructions, runs, sets, alignJobs]);

  function isOpen(id: string, byDefault: boolean): boolean {
    return expanded[id] ?? byDefault;
  }

  function setOpen(id: string, open: boolean): void {
    setExpanded((current) => {
      const next = { ...current, [id]: open };
      store(STORAGE_KEYS.expanded, JSON.stringify(next));
      return next;
    });
  }

  // Keyed by run id or reconstruction id: both open an images table under their row.
  function toggleResults(id: string): void {
    setResultsOpen((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  const captureName = (id: string | null) => captures.find((c) => c.id === id)?.name ?? "unknown capture";
  const captureOf = (r: Reconstruction) => captures.find((c) => c.id === r.capture_session_id) ?? null;
  const reconstructionLabel = (r: Reconstruction) => `${captureName(r.capture_session_id)} · ${r.id.slice(0, 8)}`;

  async function commitRename(): Promise<void> {
    if (!renaming) return;
    const { kind, id, value } = renaming;
    setRenaming(null);
    if (!value.trim()) return;
    try {
      const name = value.trim();
      await (kind === "capture"
        ? renameCapture(id, name)
        : kind === "reconstruction"
          ? renameReconstruction(id, name)
          : renamePoselessSet(id, name));
      await refreshFast();
    } catch (err) {
      notify("error", errorText(err));
    }
  }

  // ── Selection ─────────────────────────────────────────────────────────────

  function toggleSelected(key: SelectionKey): void {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function saveHidden(next: Set<SelectionKey>): void {
    setHidden(next);
    store(STORAGE_KEYS.hidden, JSON.stringify([...next]));
  }

  function hideSelection(): void {
    const count = selected.size;
    saveHidden(new Set([...hidden, ...selected]));
    endSelecting();
    notify("success", `Hid ${count} row${count === 1 ? "" : "s"}. Unhide brings them back.`);
  }

  // Filters a row out of the tree; with "Show hidden" on, hidden rows stay and are greyed instead.
  const isHidden = (key: SelectionKey): boolean => !showHidden && hidden.has(key);
  const hiddenClass = (key: SelectionKey): string => (hidden.has(key) ? " node-hidden" : "");

  const selectedHidden = useMemo(() => [...selected].filter((k) => hidden.has(k)), [selected, hidden]);

  function unhideSelection(): void {
    const count = selectedHidden.length;
    const next = new Set(hidden);
    for (const k of selectedHidden) next.delete(k);
    saveHidden(next);
    // Nothing left hidden: the toggle disappears, so turn it off rather than leave it stuck on.
    if (count >= hiddenCount) setShowHidden(false);
    endSelecting();
    notify("success", `Unhid ${count} row${count === 1 ? "" : "s"}.`);
  }

  // Hidden rows that still exist; keys of deleted items linger in storage but are not counted.
  const hiddenCount = useMemo(
    () =>
      captures.filter((c) => hidden.has(`capture:${c.id}`)).length +
      reconstructions.filter((r) => hidden.has(`reconstruction:${r.id}`)).length +
      runs.filter((r) => hidden.has(`run:${r.run_id}`)).length,
    [hidden, captures, reconstructions, runs],
  );

  function endSelecting(): void {
    setSelecting(false);
    setSelected(new Set());
  }

  // What a delete of the current selection would remove. A selected capture takes its
  // reconstructions (and their runs) with it, and a selected reconstruction takes its runs, so
  // those are dropped from the explicit lists and counted as cascaded instead.
  const plan = useMemo(() => {
    const captureIds = [...selected].filter((k) => k.startsWith("capture:")).map((k) => k.slice(8));
    const coveredReconstructions = new Set(captureIds.flatMap((id) => (tree.byCapture.get(id) ?? []).map((r) => r.id)));
    const reconstructionIds = [...selected]
      .filter((k) => k.startsWith("reconstruction:"))
      .map((k) => k.slice(15))
      .filter((id) => !coveredReconstructions.has(id));
    const allReconstructions = [...coveredReconstructions, ...reconstructionIds];
    const coveredRuns = new Set(allReconstructions.flatMap((id) => (tree.byReconstruction.get(id) ?? []).map((r) => r.run_id)));
    const runIds = [...selected]
      .filter((k) => k.startsWith("run:"))
      .map((k) => k.slice(4))
      .filter((id) => !coveredRuns.has(id));
    // Every reconstruction the selection implies, whether picked directly or through its capture.
    // Only the succeeded ones can be merged: placing a map means drawing its points, and a
    // reconstruction that never finished has none.
    const statusById = new Map(
      [...tree.byCapture.values()].flat().map((r) => [r.id, r.status] as const),
    );
    const mergeableIds = allReconstructions.filter((id) => statusById.get(id) === "succeeded");
    return {
      captureIds,
      reconstructionIds,
      runIds,
      mergeableIds,
      cascadedReconstructions: coveredReconstructions.size,
      cascadedRuns: coveredRuns.size,
      total: captureIds.length + reconstructionIds.length + runIds.length,
    };
  }, [selected, tree]);

  // Compare takes the runs picked directly (not ones implied by a selected map), finished ones only.
  const selectedRuns = useMemo(
    () =>
      [...selected]
        .filter((k) => k.startsWith("run:"))
        .map((k) => runs.find((r) => r.run_id === k.slice(4)))
        .filter((r): r is LocalizationSummary => r !== undefined && r.status === "done"),
    [selected, runs],
  );

  // Runs first, then reconstructions, then captures: each level is a dependency of the next, and
  // deleting a child twice (once explicitly, once by cascade) would 404 the second time.
  async function deleteSelection(): Promise<void> {
    const failures: string[] = [];
    for (const runId of plan.runIds) {
      await deleteLocalization(runId).catch((err: unknown) => failures.push(`run ${runId.slice(0, 8)}: ${errorText(err)}`));
    }
    for (const id of plan.reconstructionIds) {
      await deleteReconstruction(id, true).catch((err: unknown) =>
        failures.push(`reconstruction ${id.slice(0, 8)}: ${errorText(err)}`),
      );
    }
    for (const id of plan.captureIds) {
      await deleteCapture(id, true).catch((err: unknown) => failures.push(`capture ${id.slice(0, 8)}: ${errorText(err)}`));
    }
    await refreshFast();
    endSelecting();
    if (failures.length) notify("error", `Could not delete ${failures.length} item(s) — ${failures.join("; ")}`);
    else notify("success", `Deleted ${plan.total} item${plan.total === 1 ? "" : "s"}.`);
  }

  function Check({ selectionKey }: { selectionKey: SelectionKey }) {
    if (!selecting) return null;
    return (
      <input
        type="checkbox"
        className="node-check"
        checked={selected.has(selectionKey)}
        onChange={() => toggleSelected(selectionKey)}
        aria-label="Select for deletion"
      />
    );
  }

  // ── Rows ──────────────────────────────────────────────────────────────────

  function captureNode(c: CaptureSession): ReactNode {
    const set = tree.setByCapture.get(c.id);
    const children = tree.byCapture.get(c.id) ?? [];
    const jobs = tree.jobsByCapture.get(c.id) ?? [];
    const imported = c.size_bytes === 0 && !set;
    // A running job opens its capture even if the operator closed it: the row is the whole point.
    const open = jobs.length > 0 || isOpen(c.id, children.length > 0);
    // Outlined green when a device can localize against one of its maps; the map itself is
    // filled green once the capture is open.
    const published = children.some((r) => r.localization_map_id);
    return (
      <div className={(published ? "node node-capture node-published" : "node node-capture") + hiddenClass(`capture:${c.id}`)} key={c.id}>
        <div className="node-row">
          <Check selectionKey={`capture:${c.id}`} />
          <Toggle open={open} onClick={() => setOpen(c.id, !open)} />
          <div className="node-main">
            <div className="node-title">
              <NameField
                kind="capture"
                id={c.id}
                name={c.name}
                renaming={renaming}
                setRenaming={setRenaming}
                commit={() => void commitRename()}
              />
              <span className="badge">{imported ? "Imported" : set ? "Image folder" : c.device_type}</span>
              <span className="node-count">
                {children.length} reconstruction{children.length === 1 ? "" : "s"}
              </span>
            </div>
            <div className="node-meta" title={c.id}>
              {c.kind === "blk"
                ? `${c.setup_count ?? "?"} setups · ${formatSize(c.size_bytes)} · recorded ${formatDate(c.recorded_at)} · ${c.path}`
                : set
                ? `${set.image_count} images · f = ${set.focal_length ?? "?"} px · ${set.path}`
                : imported
                  ? "Reconstruction imported from a tar; no capture data"
                  : `${formatSize(c.size_bytes)} · recorded ${formatDate(c.recorded_at)}`}
              <span className="mono"> · {c.id.slice(0, 8)}</span>
            </div>
          </div>
          <div className="node-actions">
            {/* Rendering views is a property of the capture, so it sits here rather than on each
                reconstruction, which would all render the same images. */}
            {c.is_spherical && <button onClick={() => setDialog({ kind: "exportViews", capture: c })}>Export…</button>}
            {c.kind === "blk" ? (
              <button onClick={() => setDialog({ kind: "blkReconstruct", capture: c })}>Reconstruct…</button>
            ) : set ? (
              <button onClick={() => setDialog({ kind: "poseless", set })}>Reconstruct…</button>
            ) : (
              !imported && <button onClick={() => setDialog({ kind: "reconstruct", capture: c })}>Reconstruct…</button>
            )}
          </div>
        </div>
        {open && (
          <div className="node-children">
            {jobs.map(alignJobNode)}
            {children.filter((r) => !isHidden(`reconstruction:${r.id}`)).map(reconstructionNode)}
            {children.length === 0 && jobs.length === 0 && <div className="node-empty">Not reconstructed yet.</div>}
          </div>
        )}
      </div>
    );
  }

  function pendingSetNode(s: PoselessImageSet): ReactNode {
    return (
      <div className="node node-capture" key={s.id}>
        <div className="node-row">
          <span className="toggle-spacer" />
          <div className="node-main">
            <div className="node-title">
              <NameField
                kind="set"
                id={s.id}
                name={s.name}
                renaming={renaming}
                setRenaming={setRenaming}
                commit={() => void commitRename()}
              />
              <span className="badge">Image folder</span>
              <span className="node-count">no linked capture yet</span>
            </div>
            <div className="node-meta">
              {s.image_count} images · {s.path}
            </div>
          </div>
          <div className="node-actions">
            <button onClick={() => setDialog({ kind: "poseless", set: s })}>Reconstruct…</button>
          </div>
        </div>
      </div>
    );
  }

  function statusChip(status: string, queue?: { position: number | null; depth: number | null }): ReactNode {
    const tone = status === "succeeded" || status === "done" ? "ok" : TERMINAL_STATUSES.has(status) || status === "failed" || status === "incomplete" ? "bad" : "busy";
    const text = status === "queued" && queue?.position != null ? `queued ${queue.position}/${queue.depth}` : status.replaceAll("_", " ");
    return <span className={`status status-${tone}`}>{text}</span>;
  }

  function progressBar(current: number | null | undefined, total: number | null | undefined, unit: string): ReactNode {
    if (current == null || !total) return null;
    return (
      <div className="node-progress">
        <div className="progress-bar">
          <div className="progress-bar-fill" style={{ width: `${Math.round((current / total) * 100)}%` }} />
        </div>
        <span>
          {current}/{total} {unit}
        </span>
      </div>
    );
  }

  function alignJobNode(job: Job): ReactNode {
    const running = job.status === "running";
    const progress = job.progress;
    return (
      <div className="node node-reconstruction" key={job.id}>
        <div className="node-row">
          <span className="toggle-spacer" />
          <div className="node-main">
            <div className="node-title">
              <span className="node-name">{job.label ?? (job.kind === "icp" ? "ICP match" : "Merge")}</span>
              {statusChip(running ? "running" : job.status)}
              {job.created_at && <span className="node-count">{formatDate(job.created_at)}</span>}
            </div>
            <div className="node-meta">
              {running
                ? (describeProgress(progress) ?? "Starting")
                : job.status === "succeeded"
                  ? "Done; the reconstruction appears here on the next refresh"
                  : "Failed"}
              <span className="mono"> · job {job.id.slice(0, 8)}</span>
            </div>
            {running && progressBar(progress?.current, progress?.total, progress?.phase === "fitting" ? "ICP steps" : "")}
            {job.error && <div className="node-error">{job.error}</div>}
          </div>
          <div className="node-actions">
            {!running && <button onClick={() => void dismiss(job.id)}>Dismiss</button>}
          </div>
        </div>
      </div>
    );
  }

  function reconstructionNode(r: Reconstruction): ReactNode {
    const children = tree.byReconstruction.get(r.id) ?? [];
    const fusionChildren = fusionRuns.filter((f) => f.reconstruction_id === r.id);
    const childCount = children.length + fusionChildren.length;
    const open = isOpen(r.id, false);
    const stats = frameStats[r.id];
    const total = stats?.total_frame_count ?? r.total_frame_count;
    const isStereo = stats?.is_stereo ?? r.is_stereo;
    const succeeded = r.status === "succeeded";
    const showingFrames = resultsOpen.has(r.id);
    const blk = isBlk(r);
    const facts = blk
      ? [
          r.map_point_count != null ? `${r.map_point_count.toLocaleString()} pts (1 cm)` : null,
          r.registered_frame_count != null ? `${r.registered_frame_count} setups registered` : null,
          r.map_image_count != null ? `${r.map_image_count} crops` : null,
          loopSummary(r.blk?.loops ?? []),
        ].filter(Boolean)
      : [
      r.map_point_count != null ? `${r.map_point_count.toLocaleString()} pts` : null,
      r.registered_frame_count != null
        ? total != null
          ? `${r.registered_frame_count}/${total} frames used`
          : `${r.registered_frame_count} frames`
        : null,
      isStereo == null ? null : isStereo ? "stereo" : "mono",
    ].filter(Boolean);
    return (
      <div
        className={
          (r.localization_map_id ? "node node-reconstruction node-published" : "node node-reconstruction") +
          hiddenClass(`reconstruction:${r.id}`)
        }
        key={r.id}
      >
        <div className="node-row">
          <Check selectionKey={`reconstruction:${r.id}`} />
          {childCount > 0 ? <Toggle open={open} onClick={() => setOpen(r.id, !open)} /> : <span className="toggle-spacer" />}
          <div className="node-main">
            <div className="node-head">
              <div className="node-title">
                <NameField
                  kind="reconstruction"
                  id={r.id}
                  name={r.label ?? "Reconstruction"}
                  renaming={renaming}
                  setRenaming={setRenaming}
                  commit={() => void commitRename()}
                />
                {isViewerOnly(r) && (
                  <span className="badge" title="A transformed copy holding only the point cloud and camera poses; it cannot be published or localized against">
                    viewer only
                  </span>
                )}
                {statusChip(r.status, { position: r.queue_position, depth: r.queue_depth })}
                <span className="node-count">{formatDate(r.created_at)}</span>
                {children.length > 0 && (
                  <button className="link" onClick={() => setOpen(r.id, !open)}>
                    {children.length} localization run{children.length === 1 ? "" : "s"}
                  </button>
                )}
                {fusionChildren.length > 0 && (
                  <button className="link" onClick={() => setOpen(r.id, !open)}>
                    {fusionChildren.length} fusion run{fusionChildren.length === 1 ? "" : "s"}
                  </button>
                )}
              </div>
            <div className="node-actions">
              {succeeded && blk && (
                <>
                  <button onClick={() => openViewer(r.id)}>Visualize</button>
                  <button
                    title="Pose images against the BLK scan (ALIKED crop matching; a queries.json in the folder pools a 360 frame's views)"
                    onClick={() => setDialog({ kind: "localize", reconstruction: r, label: reconstructionLabel(r) })}
                  >
                    Localize…
                  </button>
                </>
              )}
              {blk && TERMINAL_STATUSES.has(r.status) && (
                <button onClick={() => setDialog({ kind: "deleteReconstruction", reconstruction: r })}>Delete</button>
              )}
              {succeeded && !blk && !isViewerOnly(r) && (
                <>
                  <button
                    disabled={publishing === r.id}
                    title={
                      r.localization_map_id
                        ? "Withdraw from devices; this reconstruction and its stored map data are untouched"
                        : "Make this map selectable on a device. Builds nothing — the artifacts a device localizes against already exist"
                    }
                    onClick={() => void togglePublished(r)}
                  >
                    {publishing === r.id ? "…" : r.localization_map_id ? "Unpublish" : "Publish"}
                  </button>
                  <button onClick={() => openViewer(r.id)}>Visualize</button>
                  <button onClick={() => toggleResults(r.id)}>{showingFrames ? "Hide images" : "Images"}</button>
                  <button onClick={() => setDialog({ kind: "localize", reconstruction: r, label: reconstructionLabel(r) })}>Localize…</button>
                  <button
                    title="Replay a recorded localization run's VPS and VIO/VPS fusion against this map, frame by frame"
                    onClick={() => setDialog({ kind: "fusion", reconstruction: r, label: reconstructionLabel(r) })}
                  >
                    Offline fusion…
                  </button>
                  {isFromInsv(captureOf(r)) && !isImuScaled(r) && !r.imu_scale?.applied && (
                    <button
                      title="Scale this map to metres from the .insv's IMU, as a new reconstruction"
                      onClick={() => setDialog({ kind: "imuScale", reconstruction: r })}
                    >
                      Scale from IMU…
                    </button>
                  )}
                  <Menu
                    label="Export"
                    items={[
                      { label: "Zip archive…", onSelect: () => setDialog({ kind: "export", exportKind: "zip", reconstruction: r }) },
                      { label: "Poses (JSON)…", onSelect: () => setDialog({ kind: "export", exportKind: "poses", reconstruction: r }) },
                    ]}
                  />
                </>
              )}
              {succeeded && isViewerOnly(r) && (
                <>
                  <button onClick={() => openViewer(r.id)}>Visualize</button>
                  <Menu
                    label="Export"
                    items={[{ label: "Poses (JSON)…", onSelect: () => setDialog({ kind: "export", exportKind: "poses", reconstruction: r }) }]}
                  />
                </>
              )}
              {!blk && !TERMINAL_STATUSES.has(r.status) && (
                <button onClick={() => setDialog({ kind: "cancelReconstruction", reconstruction: r })}>Cancel</button>
              )}
              {!blk && DELETABLE_STATUSES.has(r.status) && <button onClick={() => setDialog({ kind: "deleteReconstruction", reconstruction: r })}>Delete</button>}
            </div>
            </div>
            <div className="node-meta">
              {r.localization_map_id && (
                <>
                  <span className="badge" title="Published as a localization map; a device can select this one">
                    on device
                  </span>{" "}
                </>
              )}
              {r.imu_scale && (
                <>
                  <span
                    className="badge"
                    title={
                      r.imu_scale.applied
                        ? `Scaled to metres and levelled by the capture's IMU: ${r.imu_scale.m_per_unit?.toFixed(4)} ± ${r.imu_scale.sigma_m_per_unit?.toFixed(4)} m per SfM unit`
                        : `The capture's IMU was not applied, because ${r.imu_scale.rejected_because ?? "the fit failed"}`
                    }
                  >
                    {r.imu_scale.applied ? "metres (IMU)" : "IMU scale rejected"}
                  </span>{" "}
                </>
              )}
              {r.imu_scale_variation != null && r.imu_scale_variation > SCALE_VARIATION_WARNING && (
                <>
                  <span
                    className="badge badge-warn"
                    title="By the camera's IMU, parts of this map differ in size by about this much. The map uses one scale throughout; correct it against known distances if positions must be exact"
                  >
                    scale varies {(100 * r.imu_scale_variation).toFixed(1)}%
                  </span>{" "}
                </>
              )}
              {r.path_jump_frames && r.path_jump_frames.length > 0 && (
                <>
                  <span
                    className="badge badge-warn"
                    title={`The camera path jumps at ${r.path_jump_frames.map((ms) => `${(ms / 1000).toFixed(0)} s`).join(", ")}: part of this map is probably in the wrong place`}
                  >
                    {r.path_jump_frames.length} path jump{r.path_jump_frames.length > 1 ? "s" : ""}
                  </span>{" "}
                </>
              )}
              {blk && <span className="badge" title="Built on this machine from a BLK360 scan: stations and crops, no Placeframe map">BLK360 reference</span>}{" "}
              {facts.length > 0 && <>{facts.join(" · ")}{blk ? "" : " · "}</>}
              {!blk && (
                <span className="mono" title={JSON.stringify(r.options ?? {}, null, 1)}>
                  {optionsSummary(r)}
                </span>
              )}
              <span className="mono"> · {r.id.slice(0, 8)}</span>
            </div>
            {!TERMINAL_STATUSES.has(r.status) && progressBar(r.progress_current, r.progress_total, blk ? "setups" : "")}
            {r.error && <div className="node-error">{r.error}</div>}
          </div>
        </div>
        {showingFrames && succeeded && !isViewerOnly(r) && (
          <div className="node-children">
            <ReconstructionFrames reconstructionId={r.id} />
          </div>
        )}
        {open && childCount > 0 && (
          <div className="node-children">
            {fusionChildren.map(fusionRunNode)}
            {children.filter((run) => !isHidden(`run:${run.run_id}`)).map((run) => runNode(run, blk))}
          </div>
        )}
      </div>
    );
  }

  function fusionRunNode(run: FusionRunSummary): ReactNode {
    const done = run.status === "done";
    const vps = run.params?.vps ?? {};
    const fusion = run.params?.fusion ?? {};
    const changed = [
      ...Object.entries(vps).map(([k, v]) => `${k}=${String(v)}`),
      ...Object.entries(fusion).map(([k, v]) => `${k}=${String(v)}`),
    ];
    return (
      <div className="node node-run" key={run.run_id}>
        <div className="node-row">
          <span className="toggle-spacer" />
          <div className="node-main">
            <div className="node-title">
              <span className="node-name">Offline fusion</span>
              {statusChip(run.status)}
              <span className="node-count">{formatDate(run.created_at)}</span>
              {done && (
                <span className="node-count">
                  {run.frame_count} frames · {run.accepted_count}/{run.request_count} VPS accepted
                  {run.rejected_count > 0 && <>, {run.rejected_count} rejected</>}
                </span>
              )}
            </div>
            <div className="node-meta">
              recording <span className="mono">{run.recording?.slice(0, 8) ?? "—"}</span> ·{" "}
              <span className="mono">{changed.length > 0 ? changed.join(" ") : "device defaults"}</span>
              <span className="mono"> · {run.run_id.slice(0, 8)}</span>
            </div>
            {run.status === "running" && run.progress && (
              progressBar(run.progress.current, run.progress.total, run.progress.phase === "rendering" ? "frames rendered" : "stills localized")
            )}
            {run.error && <div className="node-error">{run.error}</div>}
          </div>
          <div className="node-actions">
            {done && <button onClick={() => setPlayingFusion(run.run_id)}>Play</button>}
            {run.status !== "running" && (
              <button
                onClick={() =>
                  void deleteFusionRun(run.run_id)
                    .then(refreshFast)
                    .catch((err: unknown) => notify("error", errorText(err)))
                }
              >
                Delete
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }

  function runLabel(run: LocalizationSummary): string {
    const r = reconstructions.find((x) => x.id === run.reconstruction_id);
    const map = r ? `${r.label ?? "Reconstruction"} · ${captureName(r.capture_session_id)}` : "unknown map";
    return `${run.image_dir?.split("/").pop() ?? "images"} against ${map}`;
  }

  function comparisonNode(c: ComparisonSummary): ReactNode {
    const showing = resultsOpen.has(c.id);
    const reference = runs.find((x) => x.run_id === c.reference_run_id);
    return (
      <div className="node node-run" key={c.id}>
        <div className="node-row">
          <Toggle open={showing} onClick={() => toggleResults(c.id)} />
          <div className="node-main">
            <div className="node-title">
              <span className="node-name">Comparison</span>
              <span className="node-count">vs {reference ? runLabel(reference) : `run ${c.reference_run_id.slice(0, 8)}`}</span>
              <span className="node-count">{formatDate(c.created_at)}</span>
            </div>
            <div className="node-meta">
              {statsLine(c.summary)} · {alignmentText(c)}
              <span className="mono"> · {c.id.slice(0, 8)}</span>
            </div>
          </div>
          <div className="node-actions">
            <button onClick={() => toggleResults(c.id)}>{showing ? "Hide" : "Results"}</button>
            <button
              onClick={() =>
                void deleteComparison(c.id)
                  .then(refreshFast)
                  .catch((err: unknown) => notify("error", errorText(err)))
              }
            >
              Delete
            </button>
          </div>
        </div>
        {showing && (
          <div className="node-children">
            <ComparisonResults comparisonId={c.id} />
          </div>
        )}
      </div>
    );
  }

  function runNode(run: LocalizationSummary, blk = false): ReactNode {
    const done = run.status === "done";
    const showing = resultsOpen.has(run.run_id);
    const runComparisons = comparisons.filter((c) => c.run_id === run.run_id);
    return (
      <div className={"node node-run" + hiddenClass(`run:${run.run_id}`)} key={run.run_id}>
        <div className="node-row">
          <Check selectionKey={`run:${run.run_id}`} />
          {done ? <Toggle open={showing} onClick={() => toggleResults(run.run_id)} /> : <span className="toggle-spacer" />}
          <div className="node-main">
            <div className="node-title">
              <span className="node-name">Localization run</span>
              {statusChip(run.status)}
              <span className="node-count">{formatDate(run.created_at)}</span>
              {done && (
                <span className="node-count">
                  {run.valid_count}/{run.image_count} valid poses
                  {run.grade === "localization" && run.reference_count != null &&
                    ` (${run.reference_count} reference, ${run.valid_count - run.reference_count} localization grade)`}
                </span>
              )}
              {blk && gradeBadge(run.grade)}
            </div>
            <div className="node-meta">
              <span className="mono">{run.image_dir ?? "—"}</span>
              {run.use_chunking != null && <> · {run.use_chunking ? "chunking" : "no chunking"}</>}
              <> · FoV {run.fov_deg != null ? `${+run.fov_deg.toFixed(1)}°` : "not recorded"}</>
              <span className="mono"> · {run.run_id.slice(0, 8)}</span>
            </div>
            {run.status === "running" && progressBar(run.progress?.completed, run.progress?.total, "images")}
            {run.error && <div className="node-error">{run.error}</div>}
          </div>
          <div className="node-actions">
            {done && run.reconstruction_id && (
              <>
                <button onClick={() => openViewer(run.reconstruction_id as string, run.run_id)}>Visualize</button>
                <button onClick={() => toggleResults(run.run_id)}>{showing ? "Hide images" : "Images"}</button>
                <button onClick={() => setDialog({ kind: "save", saveKind: "images", runId: run.run_id })}>Save images</button>
              </>
            )}
          </div>
        </div>
        {done && showing && (
          <div className="node-children">
            <RunResults runId={run.run_id} />
          </div>
        )}
        {runComparisons.length > 0 && <div className="node-children">{runComparisons.map(comparisonNode)}</div>}
      </div>
    );
  }

  // ── Page ──────────────────────────────────────────────────────────────────

  const empty = loaded && tree.sortedCaptures.length === 0 && tree.pendingSets.length === 0;

  return (
    <div className="panel">
      <div className="panel-header">
        <h2>Captures, Reconstructions, Localization Runs</h2>
        <div className="node-actions">
          {selecting ? (
            <>
              <span className="node-count">{plan.total} selected</span>
              <button
                disabled={plan.mergeableIds.length < 1}
                title={
                  plan.mergeableIds.length < 1
                    ? "Select one or more succeeded reconstructions to view together"
                    : "Open the selected maps overlaid in one viewer, each switchable on and off"
                }
                onClick={() => openViewerFor(plan.mergeableIds)}
              >
                Visualize{plan.mergeableIds.length >= 2 ? ` ${plan.mergeableIds.length}` : ""}
              </button>
              <button
                disabled={plan.mergeableIds.length < 2}
                title={
                  plan.mergeableIds.length < 2
                    ? "Select two or more succeeded reconstructions to align"
                    : "Place these maps relative to each other, then ICP-match one to the other or merge them"
                }
                onClick={() => openAligner(plan.mergeableIds)}
              >
                Align{plan.mergeableIds.length >= 2 ? ` ${plan.mergeableIds.length}…` : ""}
              </button>
              <button
                disabled={selectedRuns.length !== 2}
                title={
                  selectedRuns.length !== 2
                    ? "Select exactly two finished localization runs of the same images"
                    : "Measure one run's poses against the other's, image by image"
                }
                onClick={() => selectedRuns.length === 2 && setDialog({ kind: "compare", runs: [selectedRuns[0], selectedRuns[1]] })}
              >
                Compare…
              </button>
              <button
                disabled={selected.size === 0}
                title="Hide the selected rows (and anything under them) in this browser; Unhide brings them back"
                onClick={hideSelection}
              >
                Hide
              </button>
              {showHidden && (
                <button
                  disabled={selectedHidden.length === 0}
                  title="Show the selected hidden rows again"
                  onClick={unhideSelection}
                >
                  Unhide{selectedHidden.length > 0 ? ` ${selectedHidden.length}` : ""}
                </button>
              )}
              <button disabled={plan.total === 0} onClick={() => setDialog({ kind: "deleteSelection" })}>
                Delete…
              </button>
              <button onClick={endSelecting}>Cancel</button>
            </>
          ) : (
            <>
              <button onClick={() => setSelecting(true)}>Select</button>
              {hiddenCount > 0 && (
                <>
                  <label className="node-toggle" title="Show hidden rows greyed out; select some to unhide just those">
                    <input type="checkbox" checked={showHidden} onChange={(e) => setShowHidden(e.target.checked)} /> Show
                    hidden
                  </label>
                  <button
                    title="Show every hidden row again"
                    onClick={() => {
                      saveHidden(new Set());
                      setShowHidden(false);
                    }}
                  >
                    Unhide all {hiddenCount}
                  </button>
                </>
              )}
              <button onClick={() => setDialog({ kind: "import" })}>Import…</button>
              <button onClick={() => void refreshAll()} disabled={refreshing}>
                {refreshing ? "Refreshing…" : "Refresh"}
              </button>
            </>
          )}
        </div>
      </div>

      {loadError && <div className="banner banner-error">{loadError}</div>}
      {jobProgress && <div className="banner banner-info">{jobProgress}</div>}
      {notices.map((n) => (
        <div key={n.id} className={`banner banner-${n.tone} banner-dismissible`}>
          <span>{n.text}</span>
          <button className="link" onClick={() => setNotices((all) => all.filter((x) => x.id !== n.id))} aria-label="Dismiss">
            ✕
          </button>
        </div>
      ))}

      {!loaded && !loadError && <div className="node-empty">Loading…</div>}
      {empty && <div className="node-empty">No captures yet. Add an image folder, import a reconstruction, or upload a capture with howard-test.</div>}

      <div className="tree">
        {tree.topJobs.map(alignJobNode)}
        {tree.pendingSets.map(pendingSetNode)}
        {tree.sortedCaptures.filter((c) => !isHidden(`capture:${c.id}`)).map(captureNode)}
      </div>

      {tree.orphanReconstructions.length > 0 && (
        <>
          <div className="panel-header">
            <h2>Reconstructions without a listed capture</h2>
          </div>
          <div className="tree">
            {tree.orphanReconstructions.filter((r) => !isHidden(`reconstruction:${r.id}`)).map(reconstructionNode)}
          </div>
        </>
      )}
      {tree.orphanRuns.length > 0 && (
        <>
          <div className="panel-header">
            <h2>Localization runs without a reconstruction</h2>
          </div>
          <div className="tree">{tree.orphanRuns.filter((run) => !isHidden(`run:${run.run_id}`)).map((run) => runNode(run))}</div>
        </>
      )}

      {dialog?.kind === "reconstruct" && (
        <ReconstructDialog
          captureName={dialog.capture.name}
          captureId={dialog.capture.id}
          isSpherical={dialog.capture.is_spherical}
          siblings={tree.byCapture.get(dialog.capture.id) ?? []}
          onClose={() => setDialog(null)}
          onStarted={(jobId) => {
            setDialog(null);
            setOpen(dialog.capture.id, true);
            void followJob(jobId);
          }}
        />
      )}
      {dialog?.kind === "blkReconstruct" && (
        <ConfirmDialog
          title="Build a BLK360 reference map?"
          label="Reconstruct"
          busyLabel="Starting…"
          onClose={() => setDialog(null)}
          onConfirm={async () => {
            const { job_id } = await startReconstruct(dialog.capture.id, null);
            setOpen(dialog.capture.id, true);
            void followJob(job_id);
          }}
        >
          {dialog.capture.name}: colour each setup's scan from its photos, level it, register the setups to each other
          (top-down occupancy search, then ICP), merge them, and render the crops images are localized against. Runs on
          this machine, about 15–30 minutes for three setups.
        </ConfirmDialog>
      )}
      {dialog?.kind === "compare" && (
        <CompareDialog
          runs={dialog.runs}
          labelOf={runLabel}
          onClose={() => setDialog(null)}
          onDone={(c) => {
            setDialog(null);
            endSelecting();
            setResultsOpen((open) => new Set(open).add(c.id));
            notify("success", `Compared: ${statsLine(c.summary)}.`);
            void refreshFast().catch((err: unknown) => notify("error", errorText(err)));
          }}
        />
      )}
      {dialog?.kind === "poseless" && (
        <PoselessReconstructDialog
          set={dialog.set}
          onClose={() => setDialog(null)}
          onStarted={(jobId) => {
            setDialog(null);
            void followJob(jobId);
          }}
        />
      )}
      {dialog?.kind === "localize" && (
        <LocalizeDialog
          reconstructionLabel={dialog.label}
          reconstructionId={dialog.reconstruction.id}
          onClose={() => setDialog(null)}
          onStarted={() => {
            setDialog(null);
            setOpen(dialog.reconstruction.id, true);
            void refreshFast().catch((err: unknown) => notify("error", errorText(err)));
          }}
        />
      )}
      {dialog?.kind === "fusion" && (
        <FusionDialog
          reconstructionLabel={dialog.label}
          reconstructionId={dialog.reconstruction.id}
          onClose={() => setDialog(null)}
          onStarted={() => {
            setDialog(null);
            setOpen(dialog.reconstruction.id, true);
            void refreshFast().catch((err: unknown) => notify("error", errorText(err)));
          }}
        />
      )}
      {playingFusion && <FusionPlayer runId={playingFusion} onClose={() => setPlayingFusion(null)} />}
      {dialog?.kind === "imuScale" && (
        <ImuScaleDialog
          reconstruction={dialog.reconstruction}
          capture={captureOf(dialog.reconstruction)}
          onClose={() => setDialog(null)}
          // The job's row (under the capture, from the jobs listing) takes it from here, and its
          // notice reports the scale and whether to trust it once the copy is in.
          onStarted={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "import" && (
        <ImportDialog
          onClose={() => setDialog(null)}
          onImported={(result, path) => {
            setDialog(null);
            const name = path.split("/").pop();
            if (result.kind === "blk_job" && result.capture) {
              setOpen(result.capture.id, true);
              notify("success", `Added BLK360 scan ${result.capture.name}. Build its map with Reconstruct… on its row.`);
            } else if (result.kind === "image_folder") {
              notify("success", `Added image folder ${name}. Reconstruct it from its row.`);
            } else if (result.kind === "capture_tar" && result.capture) {
              setOpen(result.capture.id, true);
              notify("success", `Uploaded capture ${result.capture.name}. Reconstruct it from its row.`);
            } else if (result.kind === "reconstruction_tar" && result.reconstruction) {
              if (result.reconstruction.capture_session_id) setOpen(result.reconstruction.capture_session_id, true);
              notify("success", `Imported ${name} as reconstruction ${result.reconstruction.id}.`);
            } else if (result.job_id) {
              // A video: minutes of extraction and upload, and it stops at the capture — the views
              // it is cut into are chosen from its row, by Reconstruct… or by Export….
              notify("success", `Extracting ${name} and uploading it as a capture; this takes a few minutes.`);
              void followJob(result.job_id);
            }
            void refreshFast().catch((err: unknown) => notify("error", errorText(err)));
          }}
        />
      )}
      {dialog?.kind === "export" && (
        <ExportDialog
          kind={dialog.exportKind}
          reconstruction={dialog.reconstruction}
          onClose={() => setDialog(null)}
          onDone={(message) => {
            setDialog(null);
            notify("success", message);
          }}
        />
      )}
      {dialog?.kind === "exportViews" && (
        <ExportViewsDialog
          capture={dialog.capture}
          onClose={() => setDialog(null)}
          onDone={(message) => {
            setDialog(null);
            notify("success", message);
          }}
        />
      )}
      {dialog?.kind === "save" && (
        <SaveRunDialog
          kind={dialog.saveKind}
          runId={dialog.runId}
          onClose={() => setDialog(null)}
          onDone={(message, tone) => {
            setDialog(null);
            notify(tone, message);
          }}
        />
      )}
      {dialog?.kind === "deleteReconstruction" && (
        <ConfirmDeleteDialog
          title="Delete reconstruction?"
          onClose={() => setDialog(null)}
          onConfirm={async () => {
            await deleteReconstruction(dialog.reconstruction.id);
            await refreshFast();
          }}
        >
          This permanently deletes reconstruction <span className="mono">{dialog.reconstruction.id}</span> and its stored
          data. This cannot be undone.
        </ConfirmDeleteDialog>
      )}
      {dialog?.kind === "cancelReconstruction" && (
        <ConfirmDialog
          title="Cancel reconstruction?"
          label="Cancel reconstruction"
          busyLabel="Cancelling…"
          onClose={() => setDialog(null)}
          onConfirm={async () => {
            await cancelReconstruction(dialog.reconstruction.id);
            await refreshFast();
          }}
        >
          This stops reconstruction <span className="mono">{dialog.reconstruction.id}</span> and discards whatever it
          has computed. A running worker is restarted so the GPU is free at once. The reconstruction stays listed as
          cancelled and can be retried or deleted.
        </ConfirmDialog>
      )}
      {dialog?.kind === "deleteSelection" && (
        <ConfirmDeleteDialog
          title={`Delete ${plan.total} selected item${plan.total === 1 ? "" : "s"}?`}
          onClose={() => setDialog(null)}
          onConfirm={async () => {
            setDialog(null);
            await deleteSelection();
          }}
        >
          <>
            This permanently deletes:
            <ul style={{ margin: "6px 0", paddingLeft: 18 }}>
              {plan.captureIds.length > 0 && (
                <li>
                  {plan.captureIds.length} capture{plan.captureIds.length === 1 ? "" : "s"} — each with its uploaded
                  tar and every reconstruction built from it
                </li>
              )}
              {plan.reconstructionIds.length > 0 && (
                <li>
                  {plan.reconstructionIds.length} reconstruction{plan.reconstructionIds.length === 1 ? "" : "s"} — each
                  with its stored map data and localization map
                </li>
              )}
              {plan.runIds.length > 0 && (
                <li>
                  {plan.runIds.length} localization run{plan.runIds.length === 1 ? "" : "s"}
                </li>
              )}
              {(plan.cascadedReconstructions > 0 || plan.cascadedRuns > 0) && (
                <li>
                  included in the above: {plan.cascadedReconstructions} reconstruction
                  {plan.cascadedReconstructions === 1 ? "" : "s"} and {plan.cascadedRuns} localization run
                  {plan.cascadedRuns === 1 ? "" : "s"}
                </li>
              )}
            </ul>
            Stored data on the server (object storage and database rows) is removed as well. This cannot be undone.
            Query images and registered image folders are not touched.
          </>
        </ConfirmDeleteDialog>
      )}
    </div>
  );
}
