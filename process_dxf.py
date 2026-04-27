import ezdxf
from ezdxf import path as ezdxf_path
from ezdxf.edgesmith import edges_from_entities_2d
from shapely.geometry import Polygon, Point, LineString
from shapely.ops import polygonize, unary_union
from shapely.validation import make_valid
import matplotlib.pyplot as plt
import math
import os

# ------------------------------
# GEOMETRY HELPERS
# ------------------------------

def _edge_to_points(e, tol=0.1):
    """Flatten a single Edge to a list of (x, y) tuples.

    e.start/e.end already reflect the correct traversal direction.
    For curves, the payload stores the original entity direction, so we
    must reverse the flattened points when is_reverse is True.
    """
    payload = e.payload
    if payload is not None and payload.dxftype() in ('ARC', 'SPLINE', 'ELLIPSE'):
        p = ezdxf_path.make_path(payload)
        seg = [(v.x, v.y) for v in p.flattening(tol)]
        if e.is_reverse:
            seg = seg[::-1]
    else:
        seg = [(e.start.x, e.start.y), (e.end.x, e.end.y)]
    return seg


def loop_to_polygon(loop, tol=0.1):
    """Convert an ezdxf loop (list of edges) into a Shapely Polygon."""
    pts = []
    for e in loop:
        seg = _edge_to_points(e, tol)
        if pts and seg and (pts[-1][0], pts[-1][1]) == (seg[0][0], seg[0][1]):
            pts.extend(seg[1:])
        else:
            pts.extend(seg)
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    return Polygon(pts)


def polygon_to_lwpolyline(msp, polygon, closed=True):
    """Add a Shapely Polygon exterior as LWPOLYLINE to DXF modelspace."""
    x, y = polygon.exterior.xy
    points = list(zip(x, y))
    if closed and points[0] != points[-1]:
        points.append(points[0])
    msp.add_lwpolyline(points, format="xy", close=closed)

    # Add holes as separate polylines
    for interior in polygon.interiors:
        xh, yh = interior.xy
        hpoints = list(zip(xh, yh))
        if closed and hpoints[0] != hpoints[-1]:
            hpoints.append(hpoints[0])
        msp.add_lwpolyline(hpoints, format="xy", close=closed)


def ensure_orientation(poly, outer=True):
    """
    Ensure polygon orientation:
    - outer=True  -> CCW
    - outer=False -> CW
    If a MultiPolygon is passed, use its largest component.
    """
    if poly.geom_type == 'MultiPolygon':
        poly = max(poly.geoms, key=lambda p: p.area)
    if outer:
        return poly if poly.exterior.is_ccw else Polygon(poly.exterior.coords[::-1], poly.interiors)
    else:
        if poly.exterior.is_ccw:
            return Polygon(poly.exterior.coords[::-1], poly.interiors)
        return poly


# ------------------------------
# YELLOW ENTITY HELPERS
# ------------------------------

def is_yellow(entity, doc) -> bool:
    """Return True if entity is yellow (ACI color 2), directly or via layer."""
    color = entity.dxf.get('color', 256)
    if color == 2:
        return True
    if color == 256:
        layer_name = entity.dxf.get('layer', '0')
        layer = doc.layers.get(layer_name)
        if layer is not None and layer.dxf.get('color', 7) == 2:
            return True
    return False


def collect_yellow_entities(doc) -> list:
    """Return all yellow entities from modelspace."""
    return [e for e in doc.modelspace() if is_yellow(e, doc)]


def entity_representative_point(entity):
    """Return a single (x, y) tuple for spatial containment testing, or None."""
    t = entity.dxftype()
    try:
        if t == 'LINE':
            s, e = entity.dxf.start, entity.dxf.end
            return ((s.x + e.x) / 2, (s.y + e.y) / 2)
        if t in ('ARC', 'CIRCLE', 'ELLIPSE'):
            c = entity.dxf.center
            return (c.x, c.y)
        if t in ('TEXT', 'MTEXT'):
            i = entity.dxf.insert
            return (i.x, i.y)
        if t == 'LWPOLYLINE':
            pt = next(iter(entity.get_points()))
            return (pt[0], pt[1])
        if t == 'POLYLINE':
            v = list(entity.vertices)
            if v:
                loc = v[0].dxf.location
                return (loc.x, loc.y)
        if t == 'POINT':
            loc = entity.dxf.location
            return (loc.x, loc.y)
    except Exception:
        pass
    return None


def entity_to_linestring(entity, snap=2):
    """Convert an open (non-closed) DXF entity to a Shapely LineString for spatial testing.

    Returns None for entity types that are already handled as closed polygons
    (CIRCLE, ELLIPSE) or that are not cut geometry (TEXT, MTEXT, POINT).
    Closed LWPOLYLINE/POLYLINE are skipped to avoid duplicating contour boundary entities.
    """
    t = entity.dxftype()
    try:
        if t == 'LINE':
            s, e = entity.dxf.start, entity.dxf.end
            return LineString([(round(s.x, snap), round(s.y, snap)),
                               (round(e.x, snap), round(e.y, snap))])
        if t in ('ARC', 'SPLINE'):
            p = ezdxf_path.make_path(entity)
            pts = [(round(v.x, snap), round(v.y, snap)) for v in p.flattening(0.1)]
            if len(pts) >= 2:
                return LineString(pts)
        if t == 'LWPOLYLINE':
            if entity.is_closed:
                return None
            p = ezdxf_path.make_path(entity)
            pts = [(round(v.x, snap), round(v.y, snap)) for v in p.flattening(0.1)]
            if len(pts) >= 2:
                return LineString(pts)
        if t == 'POLYLINE':
            if not entity.is_2d_polyline:
                return None
            verts = list(entity.vertices)
            if len(verts) >= 2:
                first = verts[0].dxf.location
                last = verts[-1].dxf.location
                if (round(first.x, snap), round(first.y, snap)) == (round(last.x, snap), round(last.y, snap)):
                    return None  # closed loop — already forms a polygon
            p = ezdxf_path.make_path(entity)
            pts = [(round(v.x, snap), round(v.y, snap)) for v in p.flattening(0.1)]
            if len(pts) >= 2:
                return LineString(pts)
    except Exception:
        pass
    return None


def assign_cut_entities_to_groups(non_yellow_entities, polygons_sorted, top_level, snap=2) -> dict:
    """Map each top-level group index to non-yellow open entities inside or touching its polygon.

    Uses intersects() so entities that merely touch the contour boundary at a single
    point are also captured.

    Entities whose geometry lies entirely on a polygon boundary (i.e. they are segments
    that formed a closed contour ring) are excluded — those are already represented by
    the reconstructed LWPOLYLINE written in export_group_to_dxf().
    """
    # Build a buffered union of all polygon boundaries so we can cheaply test
    # whether a candidate entity is merely a contour-boundary segment.
    # Use 2× the snap unit (0.02 mm) as tolerance to absorb floating-point noise
    # from coordinate rounding that was applied during polygon construction.
    boundary_tol = 2 * (10 ** -snap)  # 0.02 mm for snap=2
    boundary_parts = []
    for poly in polygons_sorted:
        boundary_parts.append(poly.exterior)
        for interior in poly.interiors:
            boundary_parts.append(interior)
    all_boundaries = unary_union(boundary_parts).buffer(boundary_tol)

    groups = {idx: [] for idx in top_level}
    for entity in non_yellow_entities:
        geom = entity_to_linestring(entity, snap)
        if geom is None or geom.is_empty:
            continue
        # Skip entities whose entire geometry lies on an existing polygon boundary —
        # those are contour-forming segments, not additional cut geometry.
        if all_boundaries.covers(geom):
            continue
        for idx in top_level:
            if polygons_sorted[idx].intersects(geom):
                groups[idx].append(entity)
                break
    return groups


def assign_yellow_to_groups(yellow_entities, polygons_sorted, nesting, top_level) -> dict:
    """Map each top-level group index to the yellow entities inside its outer polygon."""
    groups = {idx: [] for idx in top_level}
    for entity in yellow_entities:
        xy = entity_representative_point(entity)
        if xy is None:
            continue
        pt = Point(xy)
        for idx in top_level:
            if polygons_sorted[idx].contains(pt):
                groups[idx].append(entity)
                break
    return groups


def ensure_layer_exists(layer_name, src_doc, dest_doc):
    """Create layer in dest_doc if missing, copying ACI color from src_doc."""
    if layer_name not in dest_doc.layers:
        color = 7
        src_layer = src_doc.layers.get(layer_name)
        if src_layer is not None:
            color = src_layer.dxf.get('color', 7)
        dest_doc.layers.new(layer_name, dxfattribs={'color': color})


# ------------------------------
# DXF → LOOPS → POLYGONS
# ------------------------------

GAP_TOL = 1e-3
MIN_AREA = 0.15  # mm² — filters degenerate slivers; smaller than a ⌀0.5 mm circle (~0.196 mm²)



def circles_to_polygons(doc, resolution=64):
    """Convert CIRCLE entities in modelspace to Shapely polygons."""
    polygons = []
    for entity in doc.modelspace():
        if entity.dxftype() == 'CIRCLE':
            if is_yellow(entity, doc):
                continue
            cx = entity.dxf.center.x
            cy = entity.dxf.center.y
            r = entity.dxf.radius
            poly = Point(cx, cy).buffer(r, resolution=resolution)
            if poly.is_valid and poly.area >= MIN_AREA:
                polygons.append(poly)
    return polygons


def ellipses_to_polygons(doc, tol=0.1):
    """Convert full closed ELLIPSE entities to Shapely polygons.

    A full ellipse (end_param - start_param ≈ 2π) has coincident start/end
    so edges_from_entities_2d cannot represent it as an edge — it silently
    skips it. Partial ellipse arcs are still handled by the edgeminer.
    """
    polygons = []
    for entity in doc.modelspace():
        if entity.dxftype() != 'ELLIPSE':
            continue
        if is_yellow(entity, doc):
            continue
        span = entity.dxf.end_param - entity.dxf.start_param
        if abs(span - math.tau) > 1e-3:
            continue  # partial arc — edgeminer handles it
        try:
            p = ezdxf_path.make_path(entity)
            pts = [(v.x, v.y) for v in p.flattening(tol)]
            if len(pts) < 3:
                continue
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = make_valid(poly)
            if poly.geom_type in ('GeometryCollection', 'MultiPolygon'):
                for geom in poly.geoms:
                    if geom.geom_type == 'Polygon' and geom.area >= MIN_AREA:
                        polygons.append(geom)
            elif poly.is_valid and poly.area >= MIN_AREA:
                polygons.append(poly)
        except Exception:
            pass
    return polygons


def load_loops_as_polygons(dxf_path):
    """Load DXF, extract loops, convert to polygons.

    Returns (polygons, doc, yellow_entities).
    Yellow entities are excluded from contour detection but returned for
    downstream spatial assignment and export preservation.
    """
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    yellow_entities = collect_yellow_entities(doc)

    # 0.01 mm tolerance — wider than snap=3 to close floating-point gaps on
    # small-span arcs and short connector segments without merging distinct features.
    snap = 2
    linestrings = []

    non_yellow = [e for e in msp if not is_yellow(e, doc)]
    edges = list(edges_from_entities_2d(non_yellow))
    for e in edges:
        pts = [(round(x, snap), round(y, snap)) for x, y in _edge_to_points(e)]
        if len(pts) >= 2:
            linestrings.append(LineString(pts))

    # edges_from_entities_2d silently ignores LWPOLYLINE and old-style POLYLINE
    # entities. Add their paths directly so polygonize can close the regions
    # they bound (the right-panel outer frame, bottom strip, small snippets, etc.).
    for entity in msp:
        if entity.dxftype() not in ('LWPOLYLINE', 'POLYLINE'):
            continue
        if is_yellow(entity, doc):
            continue
        if entity.dxftype() == 'POLYLINE' and not entity.is_2d_polyline:
            continue
        try:
            p = ezdxf_path.make_path(entity)
            pts = [(round(v.x, snap), round(v.y, snap)) for v in p.flattening(0.1)]
            if len(pts) >= 2:
                linestrings.append(LineString(pts))
        except Exception:
            pass

    polygons = []
    if linestrings:
        # unary_union splits crossing segments at their intersection points so
        # polygonize finds every enclosed face, not just endpoint-connected rings.
        merged = unary_union(linestrings)
        for poly in polygonize(merged):
            if not poly.is_valid:
                poly = make_valid(poly)
            if poly.geom_type in ('GeometryCollection', 'MultiPolygon'):
                for geom in poly.geoms:
                    if geom.geom_type == 'Polygon' and geom.area >= MIN_AREA:
                        polygons.append(geom)
            elif poly.is_valid and poly.area >= MIN_AREA:
                polygons.append(poly)

    polygons.extend(circles_to_polygons(doc))
    polygons.extend(ellipses_to_polygons(doc))

    return polygons, doc, yellow_entities


def detect_nesting(polygons):
    """
    Build nesting info:
    - polygons_sorted: list of polygons sorted by area (desc)
    - nesting: dict[parent_index] = [child_indices]
    """
    polygons_sorted = sorted(polygons, key=lambda p: p.area, reverse=True)
    nesting = {i: [] for i in range(len(polygons_sorted))}

    for i, outer in enumerate(polygons_sorted):
        # Use the filled exterior (ignore holes) for containment.
        # polygonize() produces inner shapes both as interior rings of the
        # enclosing polygon AND as standalone polygons.  Shapely's contains()
        # returns False for anything inside a hole, so those standalone copies
        # would never be detected as children without the filled-exterior trick.
        outer_filled = Polygon(outer.exterior.coords)
        for j, inner in enumerate(polygons_sorted):
            if i == j:
                continue
            if outer_filled.contains(inner):
                nesting[i].append(j)

    return polygons_sorted, nesting


def separate_top_level(nesting):
    """Return indices of polygons that are not inside any other polygon."""
    all_children = set()
    for children in nesting.values():
        all_children.update(children)
    all_indices = set(nesting.keys())
    top_level = list(all_indices - all_children)
    return top_level


# ------------------------------
# EXPORT GROUPS TO SEPARATE DXF
# ------------------------------

def export_group_to_dxf(base_name, group_index, polygons_sorted, nesting,
                        out_dir="export", yellow_entities=None, cut_entities=None, src_doc=None):
    """
    Export one big contour (outer) + its nested holes as a separate DXF.
    Outer: CCW, Holes: CW.
    Yellow entities pre-filtered to this group are copied into the output file.
    """
    os.makedirs(out_dir, exist_ok=True)
    filename = os.path.join(out_dir, f"{base_name}_group_{group_index}.dxf")

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    outer_poly = polygons_sorted[group_index]
    outer_poly = ensure_orientation(outer_poly, outer=True)

    # Collect holes (direct children)
    hole_polys = []
    for child_idx in nesting[group_index]:
        hole = polygons_sorted[child_idx]
        hole = ensure_orientation(hole, outer=False)
        hole_polys.append(hole)

    # Build a polygon with holes for export
    if hole_polys:
        holes_coords = [h.exterior.coords[:] for h in hole_polys]
        export_poly = Polygon(outer_poly.exterior.coords[:], holes_coords)
    else:
        export_poly = outer_poly

    polygon_to_lwpolyline(msp, export_poly, closed=True)

    # Copy yellow annotation entities that belong inside this contour
    for entity in (yellow_entities or []):
        if src_doc is not None:
            ensure_layer_exists(entity.dxf.layer, src_doc, doc)
        try:
            msp.add_entity(entity.copy())
        except Exception:
            pass

    # Copy open cut entities (non-yellow, non-polygon-forming) inside or touching this contour
    for entity in (cut_entities or []):
        if src_doc is not None:
            ensure_layer_exists(entity.dxf.layer, src_doc, doc)
        try:
            msp.add_entity(entity.copy())
        except Exception:
            pass

    doc.saveas(filename)
    return filename


# ------------------------------
# VISUALIZATION WITH MATPLOTLIB
# ------------------------------

def plot_groups(polygons_sorted, nesting, top_level):
    """
    Visualize contours:
    - Top-level (outer) in bold
    - Holes in thinner lines
    """
    fig, ax = plt.subplots()
    colors = ["tab:blue", "tab:orange", "tab:green", "tab:red", "tab:purple"]

    for idx in top_level:
        outer = polygons_sorted[idx]
        if outer.geom_type == 'MultiPolygon':
            outer = max(outer.geoms, key=lambda p: p.area)
        x, y = outer.exterior.xy
        ax.plot(x, y, color=colors[idx % len(colors)], linewidth=2.0, label=f"Outer {idx}")

        for child in nesting[idx]:
            hole = polygons_sorted[child]
            if hole.geom_type == 'MultiPolygon':
                hole = max(hole.geoms, key=lambda p: p.area)
            xh, yh = hole.exterior.xy
            ax.plot(xh, yh, color=colors[idx % len(colors)], linewidth=1.0, linestyle="--")

    ax.set_aspect("equal", "box")
    ax.legend()
    ax.set_title("Detected Contours and Holes")
    plt.show()


# ------------------------------
# LASER CUTTING PREP
# ------------------------------

def build_cut_order(polygons_sorted, nesting, top_level):
    """
    Simple cut order:
    - For each top-level contour:
        1) Cut outer contour
        2) Then its holes
    Returns list of (group_index, 'outer'/'hole', polygon_index).
    """
    order = []
    for idx in top_level:
        # Outer first
        order.append((idx, "outer", idx))
        # Then holes
        for child in nesting[idx]:
            order.append((idx, "hole", child))
    return order


# ------------------------------
# MAIN
# ------------------------------

if __name__ == "__main__":
    dxf_file = "input.dxf"
    base_name = os.path.splitext(os.path.basename(dxf_file))[0]

    print("Loading and extracting loops...")
    polygons, src_doc, yellow_entities = load_loops_as_polygons(dxf_file)
    non_yellow_entities = [e for e in src_doc.modelspace() if not is_yellow(e, src_doc)]
    print(f"Found {len(polygons)} closed contours.")
    print(f"Found {len(yellow_entities)} yellow annotation entities (excluded from contour detection).")

    print("Detecting nesting...")
    polygons_sorted, nesting = detect_nesting(polygons)

    print("Separating top-level contours...")
    top_level = separate_top_level(nesting)
    print(f"Top-level contours: {top_level}")

    print("Assigning yellow entities to contour groups...")
    yellow_by_group = assign_yellow_to_groups(yellow_entities, polygons_sorted, nesting, top_level)

    print("Assigning open cut entities to contour groups...")
    cut_by_group = assign_cut_entities_to_groups(non_yellow_entities, polygons_sorted, top_level)

    print("\nExporting each big contour + holes as separate DXF...")
    for idx in top_level:
        fname = export_group_to_dxf(
            base_name, idx, polygons_sorted, nesting,
            yellow_entities=yellow_by_group.get(idx, []),
            cut_entities=cut_by_group.get(idx, []),
            src_doc=src_doc,
        )
        n_yellow = len(yellow_by_group.get(idx, []))
        n_cut = len(cut_by_group.get(idx, []))
        print(f"  Exported group {idx} -> {fname}  ({n_yellow} yellow, {n_cut} open cut entities included)")

    print("\nBuilding simple laser cut order (outer then holes)...")
    cut_order = build_cut_order(polygons_sorted, nesting, top_level)
    for group_idx, kind, poly_idx in cut_order:
        print(f"Group {group_idx}: {kind} polygon {poly_idx}, area={polygons_sorted[poly_idx].area:.2f}")

    print("\nVisualizing contours...")
    plot_groups(polygons_sorted, nesting, top_level)
