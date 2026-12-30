import * as THREE from "three";

export type Axis = "x" | "y" | "z";

const AXIS_VECTORS: Record<Axis, THREE.Vector3> = {
  x: new THREE.Vector3(1, 0, 0),
  y: new THREE.Vector3(0, 1, 0),
  z: new THREE.Vector3(0, 0, 1),
};

// Standard RGB-per-axis convention: X=red, Y=green, Z=blue.
const AXIS_COLORS: Record<Axis, number> = {
  x: 0xdd3333,
  y: 0x33aa33,
  z: 0x3366dd,
};

const ROTATE_SPEED = 0.006;
const PAN_SPEED_FACTOR = 0.0015;
const ZOOM_SPEED = 0.0015;
const WORLD_UP = new THREE.Vector3(0, 1, 0);
const SCENE_BACKGROUND_COLOR = 0xf3f3f3;

// Every Nth pose gets a frame-number label and full-brightness marker color; the rest are dimmed
// (blended toward the background, not darkened — darkening a bright color reads as *higher*
// contrast against this light background, the opposite of "dim") so the labeled poses stand out.
const LABEL_EVERY_N = 10;
const DIM_BLEND_TOWARD_BACKGROUND = 0.72;

function dimColor(color: THREE.Color): THREE.Color {
  return color.clone().lerp(new THREE.Color(SCENE_BACKGROUND_COLOR), DIM_BLEND_TOWARD_BACKGROUND);
}

export type CameraMode = "frustum" | "arrows" | "point" | "off";
export type LocCameraMode = "frustum" | "axes" | "off";
export type PointSize = number | "off"; // 1-10, or "off"

// Perspective is the default because a point cloud reads as 3D largely through foreshortening.
// Orthographic is what makes an axis-on view say something a perspective one cannot: with no
// perspective divide, a plane parallel to the viewing direction projects to a line, so a wall or a
// shelf face collapses to an edge you can judge straightness against.
export type Projection = "perspective" | "orthographic";

const PERSPECTIVE_FOV_DEG = 50;

// Point size at level N is cloudRadius * POINT_SIZE_UNIT * N; level 2 matches the viewer's old
// fixed default (cloudRadius * 0.004).
const POINT_SIZE_UNIT = 0.002;
export const DEFAULT_POINT_SIZE: PointSize = 2;

// Raw reconstruction data is OPENCV-world convention: +Y is physically *down* (confirmed against
// the ZED capture pipeline's COORDINATE_SYSTEM.IMAGE init and the reconstructor's gravity
// alignment to world [0,1,0]). Data stays untouched — only the camera's starting orientation is
// chosen so the initial/recenter view reads correctly, with world -Y (true physical up) rendered
// toward the top of the screen, and a pleasant oblique tilt rather than a flat top-down view.
function buildDefaultOrientation(): THREE.Quaternion {
  const trueUp = new THREE.Vector3(0, -1, 0);
  const back = new THREE.Vector3(0.55, -0.35, 0.75).normalize(); // camera sits above-and-to-the-side
  const right = new THREE.Vector3().crossVectors(trueUp, back).normalize();
  const up = new THREE.Vector3().crossVectors(back, right).normalize();
  const m = new THREE.Matrix4().makeBasis(right, up, back);
  return new THREE.Quaternion().setFromRotationMatrix(m);
}

const DEFAULT_ORIENTATION = buildDefaultOrientation();

// Camera orientation Q such that world `rightAxis` maps to the camera's local +X (screen right)
// and world `upAxis` maps to the camera's local +Y (screen up) — i.e. looking straight down the
// remaining axis. Reused directly as `cameraOrientation`, so plane views are exact and never hit
// a gimbal singularity (there's no azimuth/elevation state to go through).
function planeViewQuaternion(rightAxis: Axis, upAxis: Axis): THREE.Quaternion {
  const right = AXIS_VECTORS[rightAxis].clone();
  const up = AXIS_VECTORS[upAxis].clone();
  const back = new THREE.Vector3().crossVectors(right, up).normalize(); // camera's local +Z (points away from target)
  // Columns (right, up, back) are each unit and mutually orthogonal, so this basis matrix is
  // orthonormal — it *is* the camera orientation directly (world-axis images = camera's local
  // basis vectors), no inversion needed.
  const m = new THREE.Matrix4().makeBasis(right, up, back);
  return new THREE.Quaternion().setFromRotationMatrix(m);
}

function median(values: Float32Array): number {
  const sorted = values.slice().sort((a, b) => a - b);
  return sorted.length ? sorted[Math.floor(sorted.length / 2)] : 0;
}

function percentile(values: number[], p: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const index = Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length));
  return sorted[index];
}

function buildAxes(length: number): THREE.Group {
  const group = new THREE.Group();
  (Object.keys(AXIS_VECTORS) as Axis[]).forEach((axis) => {
    const arrow = new THREE.ArrowHelper(
      AXIS_VECTORS[axis],
      new THREE.Vector3(0, 0, 0),
      length,
      AXIS_COLORS[axis],
      length * 0.15,
      length * 0.08,
    );
    group.add(arrow);
  });
  return group;
}

function buildCircle(radius: number, plane: "xy" | "xz" | "yz", color: number): THREE.Line {
  const segments = 96;
  const points: THREE.Vector3[] = [];
  for (let i = 0; i <= segments; i++) {
    const t = (i / segments) * Math.PI * 2;
    const a = Math.cos(t) * radius;
    const b = Math.sin(t) * radius;
    if (plane === "xy") points.push(new THREE.Vector3(a, b, 0));
    else if (plane === "xz") points.push(new THREE.Vector3(a, 0, b));
    else points.push(new THREE.Vector3(0, a, b));
  }
  const geometry = new THREE.BufferGeometry().setFromPoints(points);
  const material = new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.6 });
  return new THREE.Line(geometry, material);
}

// The rotation gizmo shown while left-dragging: a wireframe sphere plus three great circles, each
// circle colored by the axis it represents rotation *around* — e.g. the circle lying in the YZ
// plane (perpendicular to X) is colored red, matching the X-axis arrow.
function buildGizmo(radius: number): THREE.Group {
  const group = new THREE.Group();
  group.add(buildCircle(radius, "yz", AXIS_COLORS.x));
  group.add(buildCircle(radius, "xz", AXIS_COLORS.y));
  group.add(buildCircle(radius, "xy", AXIS_COLORS.z));
  const sphere = new THREE.Mesh(
    new THREE.SphereGeometry(radius, 24, 16),
    new THREE.MeshBasicMaterial({ color: 0x888888, wireframe: true, transparent: true, opacity: 0.15 }),
  );
  group.add(sphere);
  return group;
}

const CAMERA_POSE_COLOR = 0xff9500;
// One colour per capture when a reconstruction holds several, so a merged map reads as the walks
// it was built from rather than one tangle. The first is the single-capture colour, so a map with
// one capture looks exactly as it did before.
const CAPTURE_COLORS = [0xff9500, 0x4fc3f7, 0xaed581, 0xba68c8, 0xffd54f, 0xf06292];

function captureColor(rigIndices: Float64Array | null, poseIndex: number): number {
  if (!rigIndices) return CAMERA_POSE_COLOR;
  return CAPTURE_COLORS[rigIndices[poseIndex] % CAPTURE_COLORS.length];
}
// Distinct from the reconstruction's own orange poses and from the RGB axis colors, so a handful
// of overlaid localized query poses read immediately as "a different dataset."
const LOCALIZED_POSE_COLOR = 0x9c27b0;
// One query's candidate poses (the Details dialog's Visualize): what each retrieved map image
// supports on its own, and the pooled estimate drawn over them. Away from the purple of the run's
// poses and from each other, so "the candidates agree" and "the answer sits among them" both read
// at a glance.
export const PAIR_POSE_COLOR = 0x00acc1;
export const QUERY_POSE_COLOR = 0xe53935;
// Camera colours for the second and later clouds when several reconstructions are overlaid. The
// first cloud keeps the per-capture palette above; these are chosen away from it (and from the
// RGB axes) so each map's trail reads as its own at a glance.
const OVERLAY_CAMERA_COLORS = [0x2962ff, 0x00c853, 0xd50000, 0xaa00ff, 0x00838f, 0x6d4c41];

export function overlayCameraColor(layerIndex: number): number {
  return layerIndex === 0 ? CAMERA_POSE_COLOR : OVERLAY_CAMERA_COLORS[(layerIndex - 1) % OVERLAY_CAMERA_COLORS.length];
}

// One wireframe frustum per pose, merged into a single LineSegments geometry (a few hundred poses
// is trivial either way, but one draw call is simpler than managing per-pose objects). Local
// frustum shape is in OpenCV camera space (X right, Y down, Z forward) — apex at the camera
// center, base facing the direction the camera looks — then rotated/translated by each pose's
// world_from_rig quaternion/position (offset by the same recentering as the point cloud).
function buildCameraFrustums(
  posePositions: Float32Array,
  poseOrientations: Float32Array,
  poseCount: number,
  center: THREE.Vector3,
  size: number,
  color: number = CAMERA_POSE_COLOR,
  highlightEvery: number = LABEL_EVERY_N,
  rigIndices: Float64Array | null = null,
): THREE.LineSegments {
  const halfWidth = size * 0.5;
  const halfHeight = size * 0.35;
  const localCorners = [
    new THREE.Vector3(-halfWidth, -halfHeight, size),
    new THREE.Vector3(halfWidth, -halfHeight, size),
    new THREE.Vector3(halfWidth, halfHeight, size),
    new THREE.Vector3(-halfWidth, halfHeight, size),
  ];

  const vertices = new Float32Array(poseCount * 8 /* edges per frustum */ * 2 /* points per edge */ * 3);
  const colors = new Float32Array(vertices.length);
  // One colour per capture, so the frustums of a merged map say which walk each pose came from.
  // Cached per rig index because a pose's colour is looked up on every one of its eight edges.
  const fullColor = new THREE.Color(color);
  const dimmedColor = dimColor(fullColor);
  const paletteCache = new Map<number, { full: THREE.Color; dimmed: THREE.Color }>();
  const colorsFor = (poseIndex: number) => {
    if (!rigIndices) return { full: fullColor, dimmed: dimmedColor };
    const key = rigIndices[poseIndex];
    let entry = paletteCache.get(key);
    if (!entry) {
      const full = new THREE.Color(captureColor(rigIndices, poseIndex));
      entry = { full, dimmed: dimColor(full) };
      paletteCache.set(key, entry);
    }
    return entry;
  };
  const q = new THREE.Quaternion();
  const p = new THREE.Vector3();
  const apex = new THREE.Vector3();
  const corners = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
  let vOffset = 0;
  let cOffset = 0;

  const pushEdge = (a: THREE.Vector3, b: THREE.Vector3, c: THREE.Color) => {
    vertices[vOffset++] = a.x;
    vertices[vOffset++] = a.y;
    vertices[vOffset++] = a.z;
    vertices[vOffset++] = b.x;
    vertices[vOffset++] = b.y;
    vertices[vOffset++] = b.z;
    for (let end = 0; end < 2; end++) {
      colors[cOffset++] = c.r;
      colors[cOffset++] = c.g;
      colors[cOffset++] = c.b;
    }
  };

  for (let i = 0; i < poseCount; i++) {
    q.set(poseOrientations[i * 4], poseOrientations[i * 4 + 1], poseOrientations[i * 4 + 2], poseOrientations[i * 4 + 3]);
    p.set(posePositions[i * 3] - center.x, posePositions[i * 3 + 1] - center.y, posePositions[i * 3 + 2] - center.z);
    apex.copy(p);
    for (let c = 0; c < 4; c++) {
      corners[c]
        .copy(localCorners[c])
        .applyQuaternion(q)
        .add(p);
    }
    const palette = colorsFor(i);
    const poseColor = i % highlightEvery === 0 ? palette.full : palette.dimmed;
    for (let c = 0; c < 4; c++) pushEdge(apex, corners[c], poseColor);
    for (let c = 0; c < 4; c++) pushEdge(corners[c], corners[(c + 1) % 4], poseColor);
  }

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(vertices, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  const material = new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.85 });
  return new THREE.LineSegments(geometry, material);
}

// A lighter per-pose orientation indicator than a full frustum: a tiny RGB axis triad (matching
// the world axes' color convention) at each camera center, merged into one LineSegments geometry
// for a single draw call. Plain colored segments rather than ArrowHelper's cone-capped arrows —
// at this size (a few % of cloudRadius) a cone tip is imperceptible, and a few hundred ArrowHelper
// object hierarchies is meaningfully more draw-call overhead than one merged buffer.
function buildCameraArrows(
  posePositions: Float32Array,
  poseOrientations: Float32Array,
  poseCount: number,
  center: THREE.Vector3,
  size: number,
  highlightEvery: number = LABEL_EVERY_N,
): THREE.LineSegments {
  const axes: Axis[] = ["x", "y", "z"];
  const axisRgbFull = axes.map((axis) => new THREE.Color(AXIS_COLORS[axis]));
  const axisRgbDimmed = axisRgbFull.map(dimColor);

  const vertices = new Float32Array(poseCount * axes.length * 2 * 3);
  const colors = new Float32Array(vertices.length);
  const q = new THREE.Quaternion();
  const p = new THREE.Vector3();
  const tip = new THREE.Vector3();
  let vOffset = 0;
  let cOffset = 0;

  for (let i = 0; i < poseCount; i++) {
    q.set(poseOrientations[i * 4], poseOrientations[i * 4 + 1], poseOrientations[i * 4 + 2], poseOrientations[i * 4 + 3]);
    p.set(posePositions[i * 3] - center.x, posePositions[i * 3 + 1] - center.y, posePositions[i * 3 + 2] - center.z);
    const axisRgb = i % highlightEvery === 0 ? axisRgbFull : axisRgbDimmed;

    axes.forEach((axis, axisIndex) => {
      tip.copy(AXIS_VECTORS[axis]).multiplyScalar(size).applyQuaternion(q).add(p);
      vertices[vOffset++] = p.x;
      vertices[vOffset++] = p.y;
      vertices[vOffset++] = p.z;
      vertices[vOffset++] = tip.x;
      vertices[vOffset++] = tip.y;
      vertices[vOffset++] = tip.z;
      const rgb = axisRgb[axisIndex];
      for (let end = 0; end < 2; end++) {
        colors[cOffset++] = rgb.r;
        colors[cOffset++] = rgb.g;
        colors[cOffset++] = rgb.b;
      }
    });
  }

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(vertices, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  const material = new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.9 });
  return new THREE.LineSegments(geometry, material);
}

// Diameter of a camera dot on screen, in CSS pixels.
const CAMERA_POINT_PIXELS = 7;

// The barest camera marker: a round dot at each camera center, for reading the path without the
// orientation. A constant size on screen, so dots stay visible zoomed out, don't cover the map
// zoomed in, and look the same under both projections. Coloured like the frustums, but none
// dimmed: a dot is too small to need it.
function buildCameraPoints(
  posePositions: Float32Array,
  poseCount: number,
  center: THREE.Vector3,
  color: number,
  rigIndices: Float64Array | null,
): THREE.Points {
  const vertices = new Float32Array(poseCount * 3);
  const colors = new Float32Array(poseCount * 3);
  const rgb = new THREE.Color();
  for (let i = 0; i < poseCount; i++) {
    vertices[i * 3] = posePositions[i * 3] - center.x;
    vertices[i * 3 + 1] = posePositions[i * 3 + 1] - center.y;
    vertices[i * 3 + 2] = posePositions[i * 3 + 2] - center.z;
    rgb.set(rigIndices ? captureColor(rigIndices, i) : color).toArray(colors, i * 3);
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(vertices, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  const material = new THREE.PointsMaterial({ vertexColors: true, size: CAMERA_POINT_PIXELS, sizeAttenuation: false });
  // Points are drawn as squares; cut each one to a disc.
  material.onBeforeCompile = (shader) => {
    shader.fragmentShader = shader.fragmentShader.replace(
      "#include <clipping_planes_fragment>",
      "if (length(gl_PointCoord - 0.5) > 0.5) discard;\n#include <clipping_planes_fragment>",
    );
  };
  return new THREE.Points(geometry, material);
}

// A polyline through pose positions in array order, which the reconstructor writes sorted by rig
// and then by frame id — the order the frames were captured.
//
// It used to be COLMAP's own frame order, on the assumption that incremental SfM over a continuous
// walk registers roughly in time. It does not, and the result was not subtly wrong: a clean 234 m
// loop was drawn as 2.3 km of 89 m chords leaping across the scene, which reads as a reconstruction
// full of teleports rather than a trajectory drawn in the wrong order.
//
// Drawn as LineSegments rather than a Line so a gap can be left between captures: successive
// captures in one reconstruction are separate walks, and joining the end of one to the start of
// the next would invent a leg that nobody walked. The break comes from the rig index, not from the
// frame ids -- captures recorded in one session number straight through, so no id ever goes
// backwards and an id-based test finds no seam at all. Without either (older reconstructions)
// every pose is taken as one run, which is what a single-capture reconstruction is.
function buildTrajectory(
  posePositions: Float32Array,
  poseCount: number,
  center: THREE.Vector3,
  rigIndices: Float64Array | null,
  // A fixed colour instead of the per-capture palette (an overlaid second map); the rig indices
  // still mark where one capture's walk ends and the next begins.
  color: number | null = null,
): THREE.LineSegments {
  const at = (i: number) =>
    new THREE.Vector3(
      posePositions[i * 3] - center.x,
      posePositions[i * 3 + 1] - center.y,
      posePositions[i * 3 + 2] - center.z,
    );
  // A change of rig index means the previous pose ended one capture and this one starts the next;
  // that seam is a jump in space, not a step along a path.
  const segments: number[] = [];
  const colors: number[] = [];
  const rgb = new THREE.Color();
  for (let i = 1; i < poseCount; i++) {
    if (rigIndices && rigIndices[i] !== rigIndices[i - 1]) continue;
    const a = at(i - 1);
    const b = at(i);
    segments.push(a.x, a.y, a.z, b.x, b.y, b.z);
    rgb.setHex(color ?? captureColor(rigIndices, i));
    colors.push(rgb.r, rgb.g, rgb.b, rgb.r, rgb.g, rgb.b);
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(new Float32Array(segments), 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(new Float32Array(colors), 3));
  const material = new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.45 });
  return new THREE.LineSegments(geometry, material);
}

// Wide canvas (not square) so multi-digit frame numbers aren't cramped; resolution only — the
// on-screen size is set via sprite.scale below.
const LABEL_CANVAS_WIDTH = 96;
const LABEL_CANVAS_HEIGHT = 48;
// Constant on-screen size regardless of zoom: sizeAttenuation:false makes a sprite's `scale` a
// screen-space (not world-space/perspective) size, so it doesn't shrink or grow with distance.
// Kept small and deliberately un-boxed (a halo outline, not a filled badge) so a cluster of labels
// near a looping trajectory doesn't turn into a wall of overlapping circles.
const LABEL_SCREEN_HEIGHT = 0.022;
const LABEL_SCREEN_WIDTH = LABEL_SCREEN_HEIGHT * (LABEL_CANVAS_WIDTH / LABEL_CANVAS_HEIGHT);

function buildLabelTexture(text: string): THREE.CanvasTexture {
  const canvas = document.createElement("canvas");
  canvas.width = LABEL_CANVAS_WIDTH;
  canvas.height = LABEL_CANVAS_HEIGHT;
  const ctx = canvas.getContext("2d");
  if (ctx) {
    const cx = LABEL_CANVAS_WIDTH / 2;
    const cy = LABEL_CANVAS_HEIGHT / 2;
    ctx.font = "bold 30px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    // White halo (thick stroke) behind dark fill keeps the number legible over both the point
    // cloud and the light background, without a filled badge shape adding visual weight.
    ctx.lineWidth = 7;
    ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
    ctx.strokeText(text, cx, cy + 1);
    ctx.fillStyle = "#222222";
    ctx.fillText(text, cx, cy + 1);
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.needsUpdate = true;
  return texture;
}

// A frame-number label (a screen-space-sized sprite, so it reads the same at any zoom) at every
// Nth pose, offset toward true physical up (world -Y — see buildDefaultOrientation) so it sits
// just above rather than on top of that pose's frustum/arrow marker — close enough that it's
// unambiguous which marker a given label belongs to even when several poses are near each other.
// depthTest is off so labels stay legible even when a marker is behind the point cloud.
function buildPoseLabels(
  posePositions: Float32Array,
  poseCount: number,
  center: THREE.Vector3,
  size: number,
  labelEvery: number = LABEL_EVERY_N,
  labelText: (index: number) => string = (index) => String(index),
): THREE.Group {
  const group = new THREE.Group();
  const upOffset = size * 0.85;
  for (let i = 0; i < poseCount; i += labelEvery) {
    const texture = buildLabelTexture(labelText(i));
    const material = new THREE.SpriteMaterial({ map: texture, sizeAttenuation: false, depthTest: false });
    const sprite = new THREE.Sprite(material);
    sprite.renderOrder = 10;
    sprite.scale.set(LABEL_SCREEN_WIDTH, LABEL_SCREEN_HEIGHT, 1);
    sprite.position.set(
      posePositions[i * 3] - center.x,
      posePositions[i * 3 + 1] - center.y - upOffset,
      posePositions[i * 3 + 2] - center.z,
    );
    group.add(sprite);
  }
  return group;
}

export interface PointCloudSceneOptions {
  container: HTMLElement;
  // Called whenever the measurement overlay (scale bar, measured segment) needs redrawing.
  onOverlayChange?: (overlay: MeasureOverlay) => void;
}

/** A point in canvas pixels, origin at the top-left. */
export interface ScreenPoint {
  x: number;
  y: number;
}

/**
 * What the page draws over the canvas for measuring. Only an axis-on view (XY / XZ / YZ) under
 * orthographic projection has one scale across the whole screen, so `metresPerPixel` is null in
 * every other view and no measuring is possible there.
 */
export interface MeasureOverlay {
  metresPerPixel: number | null;
  segment: { a: ScreenPoint; b: ScreenPoint; lengthMetres: number } | null;
}

/** A camera pose in the map's frame (world_from_camera, quaternion xyzw) with the text drawn at it. */
export interface LabelledPose {
  position: [number, number, number];
  orientation: [number, number, number, number];
  label: string;
}

/**
 * The camera's pose in the map from a localizer `camera_from_map_transform` (world-to-camera):
 * the same inversion howard-test applies before writing a run's results.json, so a candidate
 * lands in the frame the run's own poses are drawn in.
 */
export function poseFromCameraFromMap(
  translation: { x: number; y: number; z: number },
  rotation: { x: number; y: number; z: number; w: number },
  label: string,
): LabelledPose {
  const worldFromCamera = new THREE.Quaternion(rotation.x, rotation.y, rotation.z, rotation.w).invert();
  const position = new THREE.Vector3(translation.x, translation.y, translation.z).applyQuaternion(worldFromCamera).negate();
  return {
    position: [position.x, position.y, position.z],
    orientation: [worldFromCamera.x, worldFromCamera.y, worldFromCamera.z, worldFromCamera.w],
    label,
  };
}

/** One reconstruction's geometry, as fetchPoints returns it, plus an id to address it by. */
export interface CloudInput {
  id: string;
  positions: Float32Array;
  colors: Uint8Array;
  count: number;
  posePositions?: Float32Array;
  poseOrientations?: Float32Array;
  poseCount?: number;
  rigIndices?: Float64Array | null;
}

export interface LayerVisibility {
  points?: boolean;
  cameras?: boolean;
}

// What the scene holds for one overlaid reconstruction. Everything of a layer is removed and
// rebuilt together by setClouds; visibility toggles only flip the objects' visible flags.
interface CloudLayer {
  id: string;
  points: THREE.Points;
  frustums: THREE.LineSegments | null;
  arrows: THREE.LineSegments | null;
  cameraPoints: THREE.Points | null;
  trajectory: THREE.LineSegments | null;
  labels: THREE.Group | null;
  showPoints: boolean;
  showCameras: boolean;
}

/**
 * A CloudCompare-style point cloud viewer. The point cloud, world axes, and rotation gizmo are
 * all fixed in world space (world axes "always shown" and meaningful as an orientation reference);
 * dragging orbits/pans/dollies the *camera* around them. This is the standard trackball-orbit
 * model — implementing it the other way (rotating the object in front of a fixed camera) would
 * leave whichever world axis happens to point along the fixed view direction permanently
 * foreshortened to an unreadable dot, no matter how the user "rotates" the cloud.
 */
export class PointCloudScene {
  private readonly container: HTMLElement;
  private readonly renderer: THREE.WebGLRenderer;
  private readonly scene: THREE.Scene;
  // Both cameras are kept positioned and oriented together, so switching between them is only a
  // change of projection: the viewpoint, the zoom and everything downstream stay where they were.
  private readonly perspectiveCamera: THREE.PerspectiveCamera;
  private readonly orthographicCamera: THREE.OrthographicCamera;
  private projection: Projection = "perspective";
  private readonly resizeObserver: ResizeObserver;

  private get camera(): THREE.PerspectiveCamera | THREE.OrthographicCamera {
    return this.projection === "perspective" ? this.perspectiveCamera : this.orthographicCamera;
  }

  private axesGroup: THREE.Group | null = null;
  private gizmoGroup: THREE.Group | null = null;
  // One layer per reconstruction shown. A single-map viewer is the one-layer case.
  private layers: CloudLayer[] = [];
  private localizedFrustums: THREE.LineSegments | null = null;
  private localizedAxes: THREE.LineSegments | null = null;
  private localizedLabels: THREE.Group | null = null;
  private queryPoseObjects: THREE.Object3D[] = [];

  // The recentering offset setPoints computed (the point cloud's median center) — reused by
  // setLocalizedPoses so overlaid poses line up with the already-recentered scene.
  private recenterOffset = new THREE.Vector3(0, 0, 0);
  private cloudRadius = 1;
  private cameraMode: CameraMode = "frustum";
  private locCameraMode: LocCameraMode = "frustum";
  private pointSize: PointSize = DEFAULT_POINT_SIZE;

  private cameraOrientation = DEFAULT_ORIENTATION.clone();
  private target = new THREE.Vector3(0, 0, 0);
  private distance = 5;
  private initialDistance = 5;
  private minDistance = 0.05;
  private maxDistance = 100;

  private dragButton: number | null = null;
  private lastX = 0;
  private lastY = 0;
  private disposed = false;
  private animationHandle = 0;

  // True while the camera looks straight down a world axis, as setPlaneView left it. Panning and
  // zooming keep it; orbiting or recentering ends it.
  private onAxisView = false;
  // The measured segment's endpoints in (recentered) world space, so it stays on the same spot of
  // the map while the view pans and zooms. `measuring` is true while shift-dragging one out.
  private segment: { a: THREE.Vector3; b: THREE.Vector3 } | null = null;
  private measuring = false;
  private readonly onOverlayChange: ((overlay: MeasureOverlay) => void) | undefined;

  constructor({ container, onOverlayChange }: PointCloudSceneOptions) {
    this.container = container;
    this.onOverlayChange = onOverlayChange;

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(SCENE_BACKGROUND_COLOR);

    this.perspectiveCamera = new THREE.PerspectiveCamera(PERSPECTIVE_FOV_DEG, 1, 0.001, 100000);
    // A negative near plane so the frustum reaches behind the camera too. An orthographic view has
    // no perspective divide keeping the cloud in front of it, and zooming in past the near face
    // would otherwise start slicing the map away rather than magnifying it.
    this.orthographicCamera = new THREE.OrthographicCamera(-1, 1, 1, -1, -100000, 100000);

    this.renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    container.appendChild(this.renderer.domElement);

    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(container);
    this.resize();
    this.updateCamera();

    this.attachPointerHandlers();
    this.animate();
  }

  setPoints(
    rawPositions: Float32Array,
    rawColors: Uint8Array,
    count: number,
    posePositions: Float32Array = new Float32Array(0),
    poseOrientations: Float32Array = new Float32Array(0),
    poseCount = 0,
    // Which capture each pose came from; null when the reconstruction predates the field, in which
    // case every pose is treated as one capture.
    rigIndices: Float64Array | null = null,
  ): void {
    this.setClouds([{ id: "", positions: rawPositions, colors: rawColors, count, posePositions, poseOrientations, poseCount, rigIndices }]);
  }

  /**
   * Shows these reconstructions together, each as its own layer. They must already share a world
   * frame (an aligned copy, or maps merged from the same alignment); the viewer does not move
   * them. Recentering and framing use all clouds at once, so overlaid maps keep their relative
   * placement and the orbit target sits at the combined centre.
   */
  setClouds(clouds: CloudInput[]): void {
    const total = clouds.reduce((n, c) => n + c.count, 0);
    const xs = new Float32Array(total);
    const ys = new Float32Array(total);
    const zs = new Float32Array(total);
    let k = 0;
    for (const c of clouds) {
      for (let i = 0; i < c.count; i++) {
        xs[k] = c.positions[i * 3];
        ys[k] = c.positions[i * 3 + 1];
        zs[k] = c.positions[i * 3 + 2];
        k++;
      }
    }
    const centerX = total ? median(xs) : 0;
    const centerY = total ? median(ys) : 0;
    const centerZ = total ? median(zs) : 0;
    this.recenterOffset.set(centerX, centerY, centerZ);
    const center = new THREE.Vector3(centerX, centerY, centerZ);

    // Recenter at load so the clouds' visual center of mass sits at the world origin — the same
    // point the world axes, gizmo, and orbit target are all anchored to. Median + 90th percentile,
    // not max: a handful of stray SfM points far from the map body would otherwise blow out the
    // framing (same rationale as the static PNG renderer).
    const distances: number[] = new Array(total);
    for (let i = 0; i < total; i++) {
      const x = xs[i] - centerX;
      const y = ys[i] - centerY;
      const z = zs[i] - centerZ;
      distances[i] = Math.sqrt(x * x + y * y + z * z);
    }
    this.cloudRadius = percentile(distances, 90) || 1;
    const cloudRadius = this.cloudRadius;

    for (const layer of this.layers) this.removeLayer(layer);
    this.layers = [];
    if (this.localizedFrustums) this.scene.remove(this.localizedFrustums);
    if (this.localizedAxes) this.scene.remove(this.localizedAxes);
    if (this.localizedLabels) this.scene.remove(this.localizedLabels);
    this.localizedFrustums = null;
    this.localizedAxes = null;
    this.localizedLabels = null;
    this.setQueryPoses([], null);

    clouds.forEach((c, layerIndex) => {
      const positions = new Float32Array(c.count * 3);
      for (let i = 0; i < c.count; i++) {
        positions[i * 3] = c.positions[i * 3] - centerX;
        positions[i * 3 + 1] = c.positions[i * 3 + 1] - centerY;
        positions[i * 3 + 2] = c.positions[i * 3 + 2] - centerZ;
      }
      const colors = new Float32Array(c.count * 3);
      for (let i = 0; i < c.count * 3; i++) colors[i] = c.colors[i] / 255;
      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
      geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
      const material = new THREE.PointsMaterial({ vertexColors: true, sizeAttenuation: this.projection === "perspective" });
      const points = new THREE.Points(geometry, material);
      this.scene.add(points);

      const layer: CloudLayer = { id: c.id, points, frustums: null, arrows: null, cameraPoints: null, trajectory: null, labels: null, showPoints: true, showCameras: true };
      const poseCount = c.poseCount ?? 0;
      if (poseCount > 0 && c.posePositions && c.poseOrientations) {
        const markerSize = Math.max(cloudRadius * 0.05, 0.005);
        const rigIndices = c.rigIndices ?? null;
        // The first cloud keeps the per-capture palette; every later one gets a single colour of
        // its own, so the overlaid trails can be told apart.
        const solid = layerIndex === 0 ? null : overlayCameraColor(layerIndex);
        layer.frustums = buildCameraFrustums(
          c.posePositions,
          c.poseOrientations,
          poseCount,
          center,
          markerSize,
          solid ?? CAMERA_POSE_COLOR,
          LABEL_EVERY_N,
          solid === null ? rigIndices : null,
        );
        layer.arrows = buildCameraArrows(c.posePositions, c.poseOrientations, poseCount, center, markerSize);
        layer.cameraPoints = buildCameraPoints(
          c.posePositions,
          poseCount,
          center,
          solid ?? CAMERA_POSE_COLOR,
          solid === null ? rigIndices : null,
        );
        layer.trajectory = buildTrajectory(c.posePositions, poseCount, center, rigIndices, solid);
        layer.labels = buildPoseLabels(c.posePositions, poseCount, center, markerSize);
        this.scene.add(layer.frustums, layer.arrows, layer.cameraPoints, layer.trajectory, layer.labels);
      }
      this.layers.push(layer);
    });
    this.setPointSize(this.pointSize);
    this.setCameraMode(this.cameraMode);

    if (this.axesGroup) this.scene.remove(this.axesGroup);
    this.axesGroup = buildAxes(cloudRadius * 1.3);
    this.scene.add(this.axesGroup);

    if (this.gizmoGroup) this.scene.remove(this.gizmoGroup);
    this.gizmoGroup = buildGizmo(cloudRadius * 1.15);
    this.gizmoGroup.visible = false;
    this.scene.add(this.gizmoGroup);

    this.distance = cloudRadius * 3;
    this.initialDistance = this.distance;
    this.minDistance = cloudRadius * 0.02;
    this.maxDistance = cloudRadius * 50;
    this.segment = null;
    this.updateCamera();
  }

  /** Shows or hides one layer's points and/or camera poses; the global modes still apply on top. */
  setLayerVisibility(id: string, visibility: LayerVisibility): void {
    const layer = this.layers.find((l) => l.id === id);
    if (!layer) return;
    if (visibility.points !== undefined) layer.showPoints = visibility.points;
    if (visibility.cameras !== undefined) layer.showCameras = visibility.cameras;
    this.applyPointSize();
    this.setCameraMode(this.cameraMode);
  }

  private removeLayer(layer: CloudLayer): void {
    this.scene.remove(layer.points);
    layer.points.geometry.dispose();
    (layer.points.material as THREE.Material).dispose();
    for (const object of [layer.frustums, layer.arrows, layer.cameraPoints, layer.trajectory, layer.labels]) {
      if (object) this.scene.remove(object);
    }
  }

  recenter(): void {
    this.cameraOrientation.copy(DEFAULT_ORIENTATION);
    this.target.set(0, 0, 0);
    this.distance = this.initialDistance;
    this.onAxisView = false;
    this.segment = null;
    this.updateCamera();
  }

  setPlaneView(rightAxis: Axis, upAxis: Axis): void {
    this.cameraOrientation.copy(planeViewQuaternion(rightAxis, upAxis));
    this.target.set(0, 0, 0);
    this.onAxisView = true;
    this.segment = null;
    this.updateCamera();
  }

  hasCameraPoses(): boolean {
    return this.layers.some((l) => l.frustums !== null);
  }

  setCameraMode(mode: CameraMode): void {
    this.cameraMode = mode;
    for (const layer of this.layers) {
      const on = layer.showCameras;
      if (layer.frustums) layer.frustums.visible = on && mode === "frustum";
      if (layer.arrows) layer.arrows.visible = on && mode === "arrows";
      if (layer.cameraPoints) layer.cameraPoints.visible = on && mode === "point";
      if (layer.trajectory) layer.trajectory.visible = on && mode !== "off";
      if (layer.labels) layer.labels.visible = on && mode !== "off";
    }
  }

  setPointSize(size: PointSize): void {
    this.pointSize = size;
    this.applyPointSize();
  }

  /** Sets the material size for the current projection, from the level setPointSize was given. */
  private applyPointSize(): void {
    for (const layer of this.layers) {
      layer.points.visible = layer.showPoints && this.pointSize !== "off";
    }
    if (this.pointSize === "off") return;
    const world = Math.max(this.cloudRadius * POINT_SIZE_UNIT * this.pointSize, 0.0005);
    const materials = this.layers.map((l) => l.points.material as THREE.PointsMaterial);
    if (this.projection === "perspective") {
      for (const material of materials) material.size = world;
      return;
    }
    // sizeAttenuation is a perspective divide, so it is off under orthographic -- which makes
    // `size` a pixel count rather than a world length, and leaves the conversion to us.
    //
    // The conversion reproduces three's own attenuation rather than the geometrically true size:
    // its shader is gl_PointSize = size * (scale / -mvPosition.z) with scale = viewportHeight / 2,
    // which carries no field-of-view term, so a point three draws is tan(fov/2) of the size the
    // projection says it should be. Converting honestly instead made orthographic points 1/tan(25
    // degrees) = 2.1x fatter than the same setting drew in perspective. The depth is the orbit
    // distance, so a point at the centre of interest is the size it was before the toggle.
    const height = this.container.clientHeight || 1;
    for (const material of materials) material.size = Math.max((world * height) / (2 * this.distance), 1);
  }

  setProjection(projection: Projection): void {
    if (projection === this.projection) return;
    this.projection = projection;
    this.segment = null;
    for (const layer of this.layers) {
      const material = layer.points.material as THREE.PointsMaterial;
      material.sizeAttenuation = projection === "perspective";
      material.needsUpdate = true;
    }
    this.updateCamera();
    this.applyPointSize();
  }

  getProjection(): Projection {
    return this.projection;
  }

  // Overlays localized query poses (from the Localize tab's "Visualize poses" button, or the
  // Visualize tab's Localizations table) as a distinctly-colored frustum/axes set with a label on
  // every pose — unlike the reconstruction's own camera trail, localized-query counts are
  // typically a handful of images, so no dimming/interval is needed. Positions/orientations must
  // already be in the same world frame as the reconstruction (world_from_camera, xyzw) — see
  // LocalizationImage.position/quaternion_xyzw in the dashboard API. `labels[i]` (typically the
  // image's original results.json index, which can differ from `i` once failed localizations are
  // filtered out) is shown on pose `i`; falls back to `i` itself if omitted.
  setLocalizedPoses(positions: Float32Array, orientations: Float32Array, count: number, labels: string[] = []): void {
    if (this.localizedFrustums) this.scene.remove(this.localizedFrustums);
    if (this.localizedAxes) this.scene.remove(this.localizedAxes);
    if (this.localizedLabels) this.scene.remove(this.localizedLabels);
    this.localizedFrustums = null;
    this.localizedAxes = null;
    this.localizedLabels = null;
    if (count === 0) return;

    // Larger than the reconstruction's own pose markers so a handful of overlaid poses stand out
    // rather than blending into a dense trajectory.
    const markerSize = Math.max(this.cloudRadius * 0.09, 0.01);
    this.localizedFrustums = buildCameraFrustums(
      positions,
      orientations,
      count,
      this.recenterOffset,
      markerSize,
      LOCALIZED_POSE_COLOR,
      1,
    );
    this.localizedAxes = buildCameraArrows(positions, orientations, count, this.recenterOffset, markerSize, 1);
    this.localizedLabels = buildPoseLabels(positions, count, this.recenterOffset, markerSize, 1, (i) => labels[i] ?? String(i));
    this.scene.add(this.localizedFrustums, this.localizedAxes, this.localizedLabels);
    this.setLocCameraMode(this.locCameraMode);
  }

  hasLocalizedPoses(): boolean {
    return this.localizedFrustums !== null;
  }

  // One query's candidates: a frustum per map image that yielded a pose of its own, and the pooled
  // estimate larger and in its own colour on top. Labelled every one, since there are a dozen at
  // most and the label is what ties a frustum back to its row in the Details table.
  setQueryPoses(pairs: LabelledPose[], final: LabelledPose | null): void {
    for (const object of this.queryPoseObjects) this.scene.remove(object);
    this.queryPoseObjects = [];

    const add = (poses: LabelledPose[], size: number, color: number) => {
      if (poses.length === 0) return;
      const positions = new Float32Array(poses.flatMap((p) => p.position));
      const orientations = new Float32Array(poses.flatMap((p) => p.orientation));
      const frustums = buildCameraFrustums(positions, orientations, poses.length, this.recenterOffset, size, color, 1);
      const labels = buildPoseLabels(positions, poses.length, this.recenterOffset, size, 1, (i) => poses[i].label);
      this.queryPoseObjects.push(frustums, labels);
      this.scene.add(frustums, labels);
    };
    add(pairs, Math.max(this.cloudRadius * 0.06, 0.01), PAIR_POSE_COLOR);
    add(final ? [final] : [], Math.max(this.cloudRadius * 0.12, 0.02), QUERY_POSE_COLOR);
  }

  // Orbit around a point of the map rather than the cloud's centre, close enough that a query's
  // candidates fill the view instead of sitting as a speck in a map hundreds of metres across.
  focusOn(position: [number, number, number]): void {
    this.target.set(position[0] - this.recenterOffset.x, position[1] - this.recenterOffset.y, position[2] - this.recenterOffset.z);
    this.distance = Math.max(this.cloudRadius * 0.5, this.minDistance);
    this.updateCamera();
  }

  setLocCameraMode(mode: LocCameraMode): void {
    this.locCameraMode = mode;
    if (this.localizedFrustums) this.localizedFrustums.visible = mode === "frustum";
    if (this.localizedAxes) this.localizedAxes.visible = mode === "axes";
    if (this.localizedLabels) this.localizedLabels.visible = mode !== "off";
  }

  capturePng(): string {
    this.renderer.render(this.scene, this.camera);
    return this.renderer.domElement.toDataURL("image/png");
  }

  dispose(): void {
    this.disposed = true;
    cancelAnimationFrame(this.animationHandle);
    this.resizeObserver.disconnect();
    this.detachPointerHandlers();
    this.renderer.dispose();
    if (this.renderer.domElement.parentElement === this.container) {
      this.container.removeChild(this.renderer.domElement);
    }
  }

  // Camera position/orientation are both fully determined by (cameraOrientation, target,
  // distance): position = target + (camera-local +Z, i.e. "back") * distance, since a camera
  // looks down its local -Z. Directly assigning camera.quaternion (rather than camera.lookAt)
  // means there is no internal Euler/az-el conversion anywhere, so no gimbal lock is possible.
  private updateCamera(): void {
    const back = new THREE.Vector3(0, 0, 1).applyQuaternion(this.cameraOrientation);
    const position = this.target.clone().addScaledVector(back, this.distance);
    for (const camera of [this.perspectiveCamera, this.orthographicCamera]) {
      camera.position.copy(position);
      camera.quaternion.copy(this.cameraOrientation);
    }
    this.updateOrthographicFrustum();
    this.emitOverlay();
  }

  private canMeasure(): boolean {
    return this.onAxisView && this.projection === "orthographic";
  }

  // Reports the scale and the segment's on-screen endpoints to the page. Recomputed on every
  // camera change, since panning or zooming moves the segment across the screen.
  private emitOverlay(): void {
    if (!this.onOverlayChange) return;
    if (!this.canMeasure()) {
      this.onOverlayChange({ metresPerPixel: null, segment: null });
      return;
    }
    const camera = this.orthographicCamera;
    camera.updateMatrixWorld();
    const height = this.container.clientHeight || 1;
    const segment = this.segment
      ? { a: this.toScreen(this.segment.a), b: this.toScreen(this.segment.b), lengthMetres: this.segment.a.distanceTo(this.segment.b) }
      : null;
    this.onOverlayChange({ metresPerPixel: (camera.top - camera.bottom) / height, segment });
  }

  private toScreen(point: THREE.Vector3): ScreenPoint {
    const ndc = point.clone().project(this.orthographicCamera);
    return {
      x: ((ndc.x + 1) / 2) * this.container.clientWidth,
      y: ((1 - ndc.y) / 2) * this.container.clientHeight,
    };
  }

  // The world point under the pointer, on the plane through the orbit target facing the camera.
  // Only meaningful under orthographic projection, where every pixel is the same size in metres.
  private worldAt(event: PointerEvent): THREE.Vector3 {
    const box = this.renderer.domElement.getBoundingClientRect();
    const ndcX = ((event.clientX - box.left) / box.width) * 2 - 1;
    const ndcY = 1 - ((event.clientY - box.top) / box.height) * 2;
    const camera = this.orthographicCamera;
    const right = new THREE.Vector3(1, 0, 0).applyQuaternion(this.cameraOrientation);
    const up = new THREE.Vector3(0, 1, 0).applyQuaternion(this.cameraOrientation);
    return this.target
      .clone()
      .addScaledVector(right, ndcX * camera.right)
      .addScaledVector(up, ndcY * camera.top);
  }

  // The orthographic frustum is sized to frame exactly what the perspective camera frames from the
  // same distance -- half-height d * tan(fov/2) -- so toggling projection changes how the cloud is
  // projected without changing how much of it is on screen.
  private updateOrthographicFrustum(): void {
    const halfHeight = this.distance * Math.tan(THREE.MathUtils.degToRad(PERSPECTIVE_FOV_DEG) / 2);
    const halfWidth = halfHeight * this.perspectiveCamera.aspect;
    const camera = this.orthographicCamera;
    camera.left = -halfWidth;
    camera.right = halfWidth;
    camera.top = halfHeight;
    camera.bottom = -halfHeight;
    camera.updateProjectionMatrix();
    // Point size is in pixels under orthographic, and the pixels-per-metre just changed.
    if (this.projection === "orthographic") this.applyPointSize();
  }

  private resize(): void {
    const width = this.container.clientWidth || 1;
    const height = this.container.clientHeight || 1;
    this.renderer.setSize(width, height);
    this.perspectiveCamera.aspect = width / height;
    this.perspectiveCamera.updateProjectionMatrix();
    this.updateOrthographicFrustum();
    this.emitOverlay();
  }

  private animate = (): void => {
    if (this.disposed) return;
    this.renderer.render(this.scene, this.camera);
    this.animationHandle = requestAnimationFrame(this.animate);
  };

  private handlePointerDown = (event: PointerEvent): void => {
    if (event.button !== 0 && event.button !== 2) return;
    // Shift + drag measures instead of orbiting: point A where the button goes down, point B
    // where it comes up. It replaces any segment already drawn.
    if (event.button === 0 && event.shiftKey && this.canMeasure()) {
      const start = this.worldAt(event);
      this.segment = { a: start, b: start.clone() };
      this.measuring = true;
      this.renderer.domElement.setPointerCapture(event.pointerId);
      this.emitOverlay();
      return;
    }
    this.dragButton = event.button;
    this.lastX = event.clientX;
    this.lastY = event.clientY;
    this.renderer.domElement.setPointerCapture(event.pointerId);
    if (event.button === 0 && this.gizmoGroup) this.gizmoGroup.visible = true;
  };

  private handlePointerMove = (event: PointerEvent): void => {
    if (this.measuring && this.segment) {
      this.segment.b = this.worldAt(event);
      this.emitOverlay();
      return;
    }
    if (this.dragButton === null) return;
    const dx = event.clientX - this.lastX;
    const dy = event.clientY - this.lastY;
    this.lastX = event.clientX;
    this.lastY = event.clientY;

    if (this.dragButton === 0 && (dx !== 0 || dy !== 0)) {
      // Orbiting leaves the axis-on view, and with it the scale the segment was measured in.
      this.onAxisView = false;
      this.segment = null;
      // Orbit: yaw about the fixed world-up axis, pitch about the camera's current local-right
      // axis. Composed as incremental quaternions (premultiply), never converted to Euler angles,
      // so there is no pole/gimbal singularity at any orientation.
      const cameraRight = new THREE.Vector3(1, 0, 0).applyQuaternion(this.cameraOrientation);
      const qYaw = new THREE.Quaternion().setFromAxisAngle(WORLD_UP, -dx * ROTATE_SPEED);
      const qPitch = new THREE.Quaternion().setFromAxisAngle(cameraRight, -dy * ROTATE_SPEED);
      this.cameraOrientation.premultiply(qPitch).premultiply(qYaw);
      this.updateCamera();
    } else if (this.dragButton === 2) {
      const right = new THREE.Vector3(1, 0, 0).applyQuaternion(this.cameraOrientation);
      const up = new THREE.Vector3(0, 1, 0).applyQuaternion(this.cameraOrientation);
      const panSpeed = this.distance * PAN_SPEED_FACTOR;
      this.target.addScaledVector(right, -dx * panSpeed).addScaledVector(up, dy * panSpeed);
      this.updateCamera();
    }
  };

  private handlePointerUp = (event: PointerEvent): void => {
    if (this.measuring) {
      this.measuring = false;
      // A shift-click without a drag draws nothing.
      if (this.segment && this.segment.a.distanceTo(this.segment.b) === 0) this.segment = null;
      this.emitOverlay();
    }
    if (this.dragButton === 0 && this.gizmoGroup) this.gizmoGroup.visible = false;
    this.dragButton = null;
    if (this.renderer.domElement.hasPointerCapture(event.pointerId)) {
      this.renderer.domElement.releasePointerCapture(event.pointerId);
    }
  };

  private handleWheel = (event: WheelEvent): void => {
    event.preventDefault();
    const factor = Math.exp(event.deltaY * ZOOM_SPEED);
    this.distance = Math.min(this.maxDistance, Math.max(this.minDistance, this.distance * factor));
    this.updateCamera();
  };

  private handleContextMenu = (event: Event): void => {
    event.preventDefault();
  };

  private attachPointerHandlers(): void {
    const el = this.renderer.domElement;
    el.addEventListener("pointerdown", this.handlePointerDown);
    el.addEventListener("pointermove", this.handlePointerMove);
    el.addEventListener("pointerup", this.handlePointerUp);
    el.addEventListener("pointerleave", this.handlePointerUp);
    el.addEventListener("wheel", this.handleWheel, { passive: false });
    el.addEventListener("contextmenu", this.handleContextMenu);
  }

  private detachPointerHandlers(): void {
    const el = this.renderer.domElement;
    el.removeEventListener("pointerdown", this.handlePointerDown);
    el.removeEventListener("pointermove", this.handlePointerMove);
    el.removeEventListener("pointerup", this.handlePointerUp);
    el.removeEventListener("pointerleave", this.handlePointerUp);
    el.removeEventListener("wheel", this.handleWheel);
    el.removeEventListener("contextmenu", this.handleContextMenu);
  }
}
