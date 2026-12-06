"""Render a plate preview PNG so Claude (and you) can see the layout."""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from mpl_toolkits.mplot3d.art3d import Poly3DCollection  # noqa: E402

from .threemf import BED_SIZE, Project  # noqa: E402

COLORS = ["#4C9BE8", "#F0A030", "#5BBE6B", "#D9534F", "#9B6BD6", "#3FBFBF", "#D67BB0", "#8C8C3A"]
MAX_TRIS = 40000


def render_plate(project: Project, out: Path, highlight: str | None = None) -> Path:
    objs = project.objects()
    fig = plt.figure(figsize=(13, 6.2), dpi=90)
    ax3 = fig.add_subplot(1, 2, 1, projection="3d")
    ax2 = fig.add_subplot(1, 2, 2)
    bx, by = BED_SIZE
    zmax = 10.0
    ax2.add_patch(plt.Rectangle((0, 0), bx, by, fill=True, fc="#EEEEEE", ec="#555555"))
    bed = np.array([[0, 0, 0], [bx, 0, 0], [bx, by, 0], [0, by, 0]])
    ax3.add_collection3d(Poly3DCollection([bed], facecolor="#DDDDDD", edgecolor="#777777", alpha=0.6))
    light = np.array([0.4, -0.5, 0.8])
    light /= np.linalg.norm(light)
    for i, o in enumerate(objs):
        base = np.array(matplotlib.colors.to_rgb(COLORS[i % len(COLORS)]))
        if highlight and highlight.lower() not in o.name.lower() and highlight != o.id:
            base = base * 0.35 + 0.65 * np.array([0.8, 0.8, 0.8])
        for mesh, m, subtype in project.meshes_of(o, include_modifiers=True):
            v = (np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T)[:, :3]
            tri = v[mesh.triangles]
            if len(tri) > MAX_TRIS:
                tri = tri[:: int(np.ceil(len(tri) / MAX_TRIS))]
            n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
            shade = 0.45 + 0.55 * np.clip(n @ light, 0, 1)
            if subtype == "normal_part":
                fc = np.clip(base[None, :] * shade[:, None], 0, 1)
                ax3.add_collection3d(Poly3DCollection(tri, facecolors=fc, edgecolor="none"))
            else:
                col = {"support_blocker": "#E03030", "support_enforcer": "#20A040"}.get(subtype, "#A0A0A0")
                ax3.add_collection3d(Poly3DCollection(tri, facecolors=col, edgecolor="none", alpha=0.25))
            zmax = max(zmax, float(v[:, 2].max()))
        # top-down silhouette
        wv = project.world_vertices(o)
        if len(wv):
            lo, hi = wv.min(0), wv.max(0)
            pts = wv[:, :2]
            if len(pts) > 20000:
                pts = pts[:: len(pts) // 20000]
            ax2.scatter(pts[:, 0], pts[:, 1], s=0.3, color=COLORS[i % len(COLORS)])
            out_of_bed = lo[0] < 0 or lo[1] < 0 or hi[0] > bx or hi[1] > by
            ax2.add_patch(plt.Rectangle((lo[0], lo[1]), hi[0] - lo[0], hi[1] - lo[1], fill=False,
                                        ec="red" if out_of_bed else "#333333", lw=1, ls="--"))
            ax2.text((lo[0] + hi[0]) / 2, hi[1] + 2, f"[{o.id}] {o.name[:28]}", ha="center", fontsize=7)
    # zoom the 3D view onto the objects so small parts are visible
    allv = [project.world_vertices(o) for o in objs]
    allv = np.vstack([v for v in allv if len(v)]) if any(len(v) for v in allv) else np.array([[0, 0, 0], [bx, by, 10]])
    lo3, hi3 = allv.min(0), allv.max(0)
    span = max(hi3[0] - lo3[0], hi3[1] - lo3[1], 60) / 2 + 10
    cx, cy = (lo3[0] + hi3[0]) / 2, (lo3[1] + hi3[1]) / 2
    ax3.set_xlim(cx - span, cx + span)
    ax3.set_ylim(cy - span, cy + span)
    zt = max(zmax, span * 0.5)
    ax3.set_zlim(0, zt)
    ax3.set_box_aspect((1, 1, zt / (2 * span)))
    ax3.view_init(elev=28, azim=-60)
    ax3.set_xlabel("X")
    ax3.set_ylabel("Y")
    ax3.set_title("3D view (green = support enforcer, red = blocker)", fontsize=9)
    ax2.set_xlim(-10, bx + 10)
    ax2.set_ylim(-10, by + 10)
    ax2.set_aspect("equal")
    ax2.set_title("Top view, mm (dashed = footprint, red = off the bed)", fontsize=9)
    ax2.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(out)
    plt.close(fig)
    return out
