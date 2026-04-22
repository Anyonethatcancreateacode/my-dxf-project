import ezdxf
from ezdxf import path as ezdxf_path
from ezdxf.edgesmith import edges_from_entities_2d
from ezdxf.edgeminer import find_all_loops, Deposit
from shapely.geometry import Polygon, Point
from shapely.validation import make_valid
import matplotlib.pyplot as plt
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
    """
    if outer:
        return poly if poly.exterior.is_ccw else Polygon(poly.exterior.coords[::-1], poly.interiors)
    else:
        # For holes, we want CW, so if it's CCW, reverse
        if poly.exterior.is_ccw:
            return Polygon(poly.exterior.coords[::-1], poly.interiors)
        return poly


# ------------------------------
# DXF → LOOPS → POLYGONS
# ------------------------------

GAP_TOL = 1e-3


def circles_to_polygons(doc, resolution=64):
    """Convert CIRCLE entities in modelspace to Shapely polygons."""
    polygons = []
    for entity in doc.modelspace():
        if entity.dxftype() == 'CIRCLE':
            cx = entity.dxf.center.x
            cy = entity.dxf.center.y
            r = entity.dxf.radius
            poly = Point(cx, cy).buffer(r, resolution=resolution)
            if poly.is_valid and poly.area > 0:
                polygons.append(poly)
    return polygons


def load_loops_as_polygons(dxf_path):
    """Load DXF, extract loops, convert to polygons."""
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    edges = edges_from_entities_2d(list(msp))
    loops = list(find_all_loops(Deposit(list(edges), gap_tol=GAP_TOL)))

    polygons = []
    for loop in loops:
        poly = loop_to_polygon(loop)
        if not poly.is_valid:
            poly = make_valid(poly)
        if poly.geom_type == 'GeometryCollection':
            for geom in poly.geoms:
                if geom.geom_type == 'Polygon' and geom.area > 0:
                    polygons.append(geom)
        elif poly.is_valid and poly.area > 0:
            polygons.append(poly)

    polygons.extend(circles_to_polygons(doc))

    return polygons


def detect_nesting(polygons):
    """
    Build nesting info:
    - polygons_sorted: list of polygons sorted by area (desc)
    - nesting: dict[parent_index] = [child_indices]
    """
    polygons_sorted = sorted(polygons, key=lambda p: p.area, reverse=True)
    nesting = {i: [] for i in range(len(polygons_sorted))}

    for i, outer in enumerate(polygons_sorted):
        for j, inner in enumerate(polygons_sorted):
            if i == j:
                continue
            if outer.contains(inner):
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

def export_group_to_dxf(base_name, group_index, polygons_sorted, nesting, out_dir="export"):
    """
    Export one big contour (outer) + its nested holes as a separate DXF.
    Outer: CCW, Holes: CW.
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
        x, y = outer.exterior.xy
        ax.plot(x, y, color=colors[idx % len(colors)], linewidth=2.0, label=f"Outer {idx}")

        for child in nesting[idx]:
            hole = polygons_sorted[child]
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
    polygons = load_loops_as_polygons(dxf_file)
    print(f"Found {len(polygons)} closed contours.")

    print("Detecting nesting...")
    polygons_sorted, nesting = detect_nesting(polygons)

    print("Separating top-level contours...")
    top_level = separate_top_level(nesting)
    print(f"Top-level contours: {top_level}")

    print("\nExporting each big contour + holes as separate DXF...")
    for idx in top_level:
        fname = export_group_to_dxf(base_name, idx, polygons_sorted, nesting)
        print(f"  Exported group {idx} -> {fname}")

    print("\nBuilding simple laser cut order (outer then holes)...")
    cut_order = build_cut_order(polygons_sorted, nesting, top_level)
    for group_idx, kind, poly_idx in cut_order:
        print(f"Group {group_idx}: {kind} polygon {poly_idx}, area={polygons_sorted[poly_idx].area:.2f}")

    print("\nVisualizing contours...")
    plot_groups(polygons_sorted, nesting, top_level)
