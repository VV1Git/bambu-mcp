"""Read and edit Bambu Studio project files (.3mf).

A Bambu .3mf is a zip containing:
  3D/3dmodel.model               wrapper objects (components) + build items (placement on the bed)
  3D/Objects/object_N.model      the actual meshes
  Metadata/model_settings.config per-object names/settings, parts (modifiers), plate membership
  Metadata/project_settings.config  the full printer+process+filament settings (JSON)

Only files inside our own workspace are ever written. Originals are copied in first.
"""
from __future__ import annotations

import io
import json
import math
import re
import uuid
import hashlib
import zipfile
from collections import OrderedDict
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_BBS = "http://schemas.bambulab.com/package/2021"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("", NS_CORE)
ET.register_namespace("p", NS_P)
ET.register_namespace("BambuStudio", NS_BBS)

C = "{%s}" % NS_CORE
P = "{%s}" % NS_P

MODEL = "3D/3dmodel.model"
RELS = "3D/_rels/3dmodel.model.rels"
MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"

BED_SIZE = (256.0, 256.0)  # P1S


# ---------------------------------------------------------------- transforms
def parse_transform(s: str | None) -> np.ndarray:
    """3MF 'm00 m01 m02 m10 ... m32' (row-vector convention) -> 4x4 column-vector matrix."""
    if not s:
        return np.eye(4)
    v = [float(x) for x in s.split()]
    m = np.eye(4)
    # rows of 3MF matrix are basis vectors; transpose to column-vector form
    m[:3, 0] = v[0:3]
    m[:3, 1] = v[3:6]
    m[:3, 2] = v[6:9]
    m[:3, 3] = v[9:12]
    return m


def format_transform(m: np.ndarray) -> str:
    vals = list(m[:3, 0]) + list(m[:3, 1]) + list(m[:3, 2]) + list(m[:3, 3])
    return " ".join(_fmt(x) for x in vals)


def _fmt(x: float) -> str:
    if abs(x) < 1e-9:
        x = 0.0
    s = f"{x:.7f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def rot_matrix(axis: str, deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    m = np.eye(4)
    if axis == "x":
        m[1:3, 1:3] = [[c, -s], [s, c]]
    elif axis == "y":
        m[0, 0], m[0, 2], m[2, 0], m[2, 2] = c, s, -s, c
    elif axis == "z":
        m[0:2, 0:2] = [[c, -s], [s, c]]
    else:
        raise ValueError("axis must be x, y or z")
    return m


def translate(dx=0.0, dy=0.0, dz=0.0) -> np.ndarray:
    m = np.eye(4)
    m[:3, 3] = [dx, dy, dz]
    return m


# ---------------------------------------------------------------- mesh parse
_VERT_RE = re.compile(rb'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"')
_TRI_RE = re.compile(rb'<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"')


class Mesh:
    """A sub-model mesh. `triangles` is parsed on first access: the bbox/summary/bed-fit paths that
    every layout tool runs only ever read `vertices`, and extracting triangles is ~38% of a parse."""

    __slots__ = ("vertices", "_tris", "_src", "_span")

    def __init__(self, vertices: np.ndarray, triangles: np.ndarray | None = None,
                 _src: bytes | None = None, _span: tuple[int, int] | None = None):
        self.vertices = vertices
        self._tris = triangles
        self._src, self._span = _src, _span

    @property
    def triangles(self) -> np.ndarray:
        if self._tris is None:
            body = self._src[self._span[0]:self._span[1]] if self._src is not None else b""
            self._tris = np.array(_TRI_RE.findall(body), dtype=np.int64).reshape(-1, 3)
            self._src = None  # drop the reference once materialised
        return self._tris


def parse_meshes(data: bytes) -> dict[str, Mesh]:
    """Parse every <object> mesh in a sub-model file, keyed by object id (fast regex path).
    Triangles are left unparsed until something asks for them (see Mesh.triangles)."""
    out: dict[str, Mesh] = {}
    for m in re.finditer(rb'<object id="(\d+)"(.*?)</object>', data, re.S):
        v = np.array(_VERT_RE.findall(m.group(2)), dtype=float).reshape(-1, 3)
        out[m.group(1).decode()] = Mesh(v, _src=data, _span=m.span(2))
    return out


# Parsed meshes shared across Project instances, keyed on the member's CONTENT hash. Hashing the bytes
# (37 ms for a 52 MB member, vs 0.65 s to parse it) rather than the archive's mtime/size makes a stale
# hit structurally impossible -- in-memory mutators like graft() rewrite members without the file on
# disk changing -- and keeps the cache warm across the save-then-reload cycle every mutating tool does.
_GLOBAL_MESHES: "OrderedDict[bytes, dict[str, Mesh]]" = OrderedDict()
_GLOBAL_MESHES_MAX = 4


# ---------------------------------------------------------------- project
@dataclass
class ObjectInfo:
    id: str
    name: str
    item_transform: np.ndarray
    components: list[tuple[str, str, np.ndarray]]  # (path, sub-object id, transform)
    plate: int | None
    settings: dict[str, str] = field(default_factory=dict)
    parts: list[dict] = field(default_factory=list)


class Project:
    def __init__(self, path: Path):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            self.files: dict[str, bytes] = {n: z.read(n) for n in z.namelist()}
        self.model = ET.fromstring(self.files[MODEL])
        self.msettings = ET.fromstring(self.files[MODEL_SETTINGS]) if MODEL_SETTINGS in self.files else ET.Element("config")
        self.settings: dict = json.loads(self.files[PROJECT_SETTINGS]) if PROJECT_SETTINGS in self.files else {}
        self._mesh_cache: dict[str, dict[str, Mesh]] = {}

    # ------------------------------------------------------------ save
    def save(self, path: Path | None = None) -> Path:
        path = Path(path or self.path)
        self.files[MODEL] = _xml_bytes(self.model)
        self.files[MODEL_SETTINGS] = _xml_bytes(self.msettings)
        self.files[PROJECT_SETTINGS] = json.dumps(self.settings, indent=4).encode()
        tmp = path.with_suffix(path.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            # [Content_Types].xml first, as 3MF readers expect
            order = sorted(self.files, key=lambda n: (n != "[Content_Types].xml", n))
            for n in order:
                # Large members are the mesh files: deflating them at the default level 6 costs ~0.8 s
                # on every mutation. Level 4 measured 2.4x faster (0.79s -> 0.33s) for 6% more bytes --
                # level 1 is only 0.14 s better again but costs 25%, which the full-copy undo history
                # would multiply. Small config members stay at 6, where they cost nothing.
                z.writestr(n, self.files[n], compresslevel=4 if len(self.files[n]) > 1_000_000 else 6)
        tmp.replace(path)
        self.path = path
        return path

    # ------------------------------------------------------------ objects
    def _resources(self) -> ET.Element:
        return self.model.find(C + "resources")

    def _build(self) -> ET.Element:
        return self.model.find(C + "build")

    def _items(self) -> list[ET.Element]:
        return self._build().findall(C + "item")

    def _item(self, obj_id: str) -> ET.Element:
        for it in self._items():
            if it.get("objectid") == obj_id:
                return it
        raise KeyError(f"No object with id {obj_id}")

    def _ms_object(self, obj_id: str) -> ET.Element | None:
        for o in self.msettings.findall("object"):
            if o.get("id") == obj_id:
                return o
        return None

    def objects(self) -> list[ObjectInfo]:
        plates = self._plate_membership()
        res = {o.get("id"): o for o in self._resources().findall(C + "object")}
        out = []
        for it in self._items():
            oid = it.get("objectid")
            ro = res.get(oid)
            comps = []
            if ro is not None:
                for c in ro.iter(C + "component"):
                    comps.append((c.get(P + "path") or MODEL, c.get("objectid"), parse_transform(c.get("transform"))))
            ms = self._ms_object(oid)
            name, settings, parts = f"object {oid}", {}, []
            if ms is not None:
                for md in ms.findall("metadata"):
                    k = md.get("key")
                    if k == "name":
                        name = md.get("value")
                    elif k:
                        settings[k] = md.get("value")
                for pt in ms.findall("part"):
                    pn = next((m.get("value") for m in pt.findall("metadata") if m.get("key") == "name"), "")
                    parts.append({"id": pt.get("id"), "subtype": pt.get("subtype"), "name": pn})
            out.append(ObjectInfo(oid, name, parse_transform(it.get("transform")), comps, plates.get(oid), settings, parts))
        return out

    def find(self, ref: str) -> ObjectInfo:
        """Find an object by id, exact name, or unique case-insensitive name fragment."""
        objs = self.objects()
        for o in objs:
            if o.id == str(ref) or o.name == ref:
                return o
        hits = [o for o in objs if str(ref).lower() in o.name.lower()]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise KeyError(f"No object matching {ref!r}. Objects: {[o.name for o in objs]}")
        raise KeyError(f"{ref!r} matches several objects: {[o.name for o in hits]}; use the id")

    def _plate_membership(self) -> dict[str, int]:
        out = {}
        for pl in self.msettings.findall("plate"):
            pid = next((int(m.get("value")) for m in pl.findall("metadata") if m.get("key") == "plater_id"), 1)
            for mi in pl.findall("model_instance"):
                oid = next((m.get("value") for m in mi.findall("metadata") if m.get("key") == "object_id"), None)
                if oid:
                    out[oid] = pid
        return out

    def plate_count(self) -> int:
        return max(1, len(self.msettings.findall("plate")))

    # ------------------------------------------------------------ geometry
    def meshes_of(self, obj: ObjectInfo, include_modifiers: bool = False) -> list[tuple[Mesh, np.ndarray, str]]:
        """Meshes of an object with their full world transform. Returns (mesh, 4x4, subtype)."""
        subtypes = {p["id"]: p["subtype"] for p in obj.parts}
        out = []
        for path, sub_id, ct in obj.components:
            key = path.lstrip("/")
            if key not in self._mesh_cache:
                data = self.files[key]
                h = hashlib.blake2b(data, digest_size=16).digest()
                meshes = _GLOBAL_MESHES.get(h)
                if meshes is None:
                    meshes = parse_meshes(data)
                    _GLOBAL_MESHES[h] = meshes
                    while len(_GLOBAL_MESHES) > _GLOBAL_MESHES_MAX:
                        _GLOBAL_MESHES.popitem(last=False)
                else:
                    _GLOBAL_MESHES.move_to_end(h)
                self._mesh_cache[key] = meshes
            mesh = self._mesh_cache[key].get(sub_id)
            if mesh is None:
                continue
            st = subtypes.get(sub_id, "normal_part")
            if st != "normal_part" and not include_modifiers:
                continue
            out.append((mesh, obj.item_transform @ ct, st))
        return out

    def world_vertices(self, obj: ObjectInfo) -> np.ndarray:
        pts = []
        for mesh, m, _ in self.meshes_of(obj):
            v = np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T
            pts.append(v[:, :3])
        return np.vstack(pts) if pts else np.zeros((0, 3))

    def bbox(self, obj: ObjectInfo) -> tuple[np.ndarray, np.ndarray]:
        v = self.world_vertices(obj)
        if len(v) == 0:
            t = obj.item_transform[:3, 3]
            return t, t
        return v.min(0), v.max(0)

    def set_item_transform(self, obj_id: str, m: np.ndarray) -> None:
        self._item(obj_id).set("transform", format_transform(m))

    def apply_world(self, obj_id: str, m: np.ndarray, drop_to_bed: bool = True) -> None:
        """Left-multiply the object's placement by m (a world-space transform)."""
        obj = self.find(obj_id)
        new = m @ obj.item_transform
        self.set_item_transform(obj.id, new)
        if drop_to_bed:
            obj = self.find(obj.id)
            lo, _ = self.bbox(obj)
            if abs(lo[2]) > 1e-4:
                self.set_item_transform(obj.id, translate(dz=-lo[2]) @ new)

    # ------------------------------------------------------------ settings
    def get_setting(self, key: str):
        return self.settings.get(key)

    def set_setting(self, key: str, value) -> tuple:
        if key not in self.settings:
            raise KeyError(f"Unknown setting {key!r}")
        old = self.settings[key]
        if isinstance(old, list):
            if isinstance(value, list):
                new = [str(x) for x in value]
            else:
                new = [str(value)] * len(old)  # same value for every filament/extruder slot
        else:
            new = str(value)
        self.settings[key] = new
        self._mark_modified(key)
        return old, new

    def _mark_modified(self, key: str) -> None:
        # Bambu Studio lists user-changed keys here (index 0 = process preset).
        d = self.settings.get("different_settings_to_system")
        if isinstance(d, list) and d:
            keys = [k for k in d[0].split(";") if k]
            if key not in keys:
                keys.append(key)
                d[0] = ";".join(keys)

    def set_object_setting(self, obj_id: str, key: str, value) -> None:
        ms = self._ms_object(obj_id)
        if ms is None:
            raise KeyError(f"No settings block for object {obj_id}")
        for md in ms.findall("metadata"):
            if md.get("key") == key:
                md.set("value", str(value))
                return
        # insert after existing metadata, before parts
        el = ET.Element("metadata", {"key": key, "value": str(value)})
        idx = len(ms.findall("metadata"))
        ms.insert(idx, el)

    def clear_object_setting(self, obj_id: str, key: str) -> bool:
        ms = self._ms_object(obj_id)
        for md in (ms.findall("metadata") if ms is not None else []):
            if md.get("key") == key:
                ms.remove(md)
                return True
        return False

    def rename(self, obj_id: str, name: str) -> None:
        self.set_object_setting(obj_id, "name", name)

    # ------------------------------------------------------------ add / remove
    def _next_ids(self) -> int:
        ids = [int(o.get("id")) for o in self.model.iter(C + "object")]
        for k, v in self.files.items():
            if k.startswith("3D/Objects/"):
                ids += [int(x) for x in re.findall(rb'<object id="(\d+)"', v)]
        return max(ids, default=0) + 1

    def _next_model_file(self) -> str:
        n = 1
        while f"3D/Objects/object_{n}.model" in self.files:
            n += 1
        return f"3D/Objects/object_{n}.model"

    def graft(self, other: "Project", obj_id: str, plate: int = 1) -> str:
        """Copy one object (with its meshes, settings and parts) from another project. Returns new id."""
        src = other.find(obj_id)
        res = {o.get("id"): o for o in other._resources().findall(C + "object")}
        src_res = res[src.id]
        id_map: dict[str, str] = {}
        nxt = self._next_ids()
        new_files: dict[str, str] = {}
        new_comps = []
        for c in src_res.iter(C + "component"):
            path = (c.get(P + "path") or "").lstrip("/")
            if path not in new_files:
                new_files[path] = self._next_model_file()
                self.files[new_files[path]] = b""  # reserve name
            sid = c.get("objectid")
            id_map[sid] = str(nxt)
            nxt += 1
            new_comps.append((path, sid, c.get("transform")))
        wrapper_id = str(nxt)
        # copy sub-model files with renumbered object ids
        for old_path, new_path in new_files.items():
            data = other.files[old_path]
            def repl(m, _map=id_map):
                oid = m.group(1).decode()
                return b'<object id="%s"' % _map.get(oid, oid).encode()
            data = re.sub(rb'<object id="(\d+)"', repl, data)
            data = re.sub(rb'p:UUID="[^"]+"', lambda m: b'p:UUID="%s"' % str(uuid.uuid4()).encode(), data)
            self.files[new_path] = data
            self._add_rel(new_path)
        # wrapper resource
        ro = ET.SubElement(self._resources(), C + "object", {"id": wrapper_id, P + "UUID": str(uuid.uuid4()), "type": "model"})
        comps = ET.SubElement(ro, C + "components")
        for path, sid, tr in new_comps:
            ET.SubElement(comps, C + "component", {P + "path": "/" + new_files[path], "objectid": id_map[sid],
                                                   P + "UUID": str(uuid.uuid4()), "transform": tr or "1 0 0 0 1 0 0 0 1 0 0 0"})
        it = other._item(src.id)
        ET.SubElement(self._build(), C + "item", {"objectid": wrapper_id, P + "UUID": str(uuid.uuid4()),
                                                  "transform": it.get("transform"), "printable": it.get("printable", "1")})
        # model_settings object block
        sms = other._ms_object(src.id)
        if sms is not None:
            new = ET.fromstring(ET.tostring(sms))
            new.set("id", wrapper_id)
            for pt in new.findall("part"):
                pt.set("id", id_map.get(pt.get("id"), pt.get("id")))
                if pt.get("uuid"):
                    pt.set("uuid", str(uuid.uuid4()))
            plate_el = self.msettings.find("plate")
            idx = list(self.msettings).index(plate_el) if plate_el is not None else len(self.msettings)
            self.msettings.insert(idx, new)
        self._add_to_plate(wrapper_id, plate)
        self._mesh_cache.clear()
        return wrapper_id

    def _add_rel(self, path: str) -> None:
        root = ET.fromstring(self.files[RELS]) if RELS in self.files else ET.Element("{%s}Relationships" % NS_REL)
        rels = root.findall("{%s}Relationship" % NS_REL)
        ids = [int(r.get("Id", "rel-0").split("-")[-1]) for r in rels if r.get("Id", "").startswith("rel-")]
        ET.SubElement(root, "{%s}Relationship" % NS_REL, {
            "Target": "/" + path, "Id": f"rel-{max(ids, default=0) + 1}",
            "Type": "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"})
        ET.register_namespace("", NS_REL)
        self.files[RELS] = _xml_bytes(root)
        ET.register_namespace("", NS_CORE)

    def _add_to_plate(self, obj_id: str, plate: int) -> None:
        plates = self.msettings.findall("plate")
        target = None
        for pl in plates:
            pid = next((int(m.get("value")) for m in pl.findall("metadata") if m.get("key") == "plater_id"), 1)
            if pid == plate:
                target = pl
        if target is None:
            target = plates[0] if plates else ET.SubElement(self.msettings, "plate")
        used = {int(m.get("value")) for m in self.msettings.iter("metadata") if m.get("key") == "identify_id"}
        ident = max(used, default=100) + 7
        mi = ET.SubElement(target, "model_instance")
        for k, v in (("object_id", obj_id), ("instance_id", "0"), ("identify_id", str(ident))):
            ET.SubElement(mi, "metadata", {"key": k, "value": v})

    def remove(self, obj_id: str) -> None:
        obj = self.find(obj_id)
        self._build().remove(self._item(obj.id))
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                self._resources().remove(ro)
        ms = self._ms_object(obj.id)
        if ms is not None:
            self.msettings.remove(ms)
        for pl in self.msettings.findall("plate"):
            for mi in pl.findall("model_instance"):
                if any(m.get("key") == "object_id" and m.get("value") == obj.id for m in mi.findall("metadata")):
                    pl.remove(mi)
        # sub-model files are left in place if shared; drop the ones only this object used
        still = {(c.get(P + "path") or "").lstrip("/") for c in self.model.iter(C + "component")}
        for path, _, _ in obj.components:
            k = path.lstrip("/")
            if k not in still and k in self.files:
                del self.files[k]
                self._drop_rel(k)
        self._mesh_cache.clear()

    def _drop_rel(self, path: str) -> None:
        if RELS not in self.files:
            return
        root = ET.fromstring(self.files[RELS])
        for r in root.findall("{%s}Relationship" % NS_REL):
            if r.get("Target", "").lstrip("/") == path:
                root.remove(r)
        ET.register_namespace("", NS_REL)
        self.files[RELS] = _xml_bytes(root)
        ET.register_namespace("", NS_CORE)

    # ------------------------------------------------------------ modifiers
    def add_part_mesh(self, obj_id: str, mesh: Mesh, world: np.ndarray, subtype: str, name: str) -> str:
        """Add a mesh part (e.g. support_enforcer / support_blocker / modifier_part) to an object.

        `world` places the mesh in bed coordinates; it is converted into the object's frame.
        """
        obj = self.find(obj_id)
        path = obj.components[0][0].lstrip("/")
        local = np.linalg.inv(obj.item_transform) @ world
        new_id = str(self._next_ids())
        verts = "".join(f'<vertex x="{_fmt(x)}" y="{_fmt(y)}" z="{_fmt(z)}"/>' for x, y, z in mesh.vertices)
        tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.triangles)
        block = (f'<object id="{new_id}" p:UUID="{uuid.uuid4()}" type="model"><mesh><vertices>{verts}</vertices>'
                 f'<triangles>{tris}</triangles></mesh></object>').encode()
        data = self.files[path]
        self.files[path] = data.replace(b"</resources>", block + b"\n </resources>", 1)
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                ET.SubElement(ro.find(C + "components"), C + "component", {
                    P + "path": "/" + path, "objectid": new_id, P + "UUID": str(uuid.uuid4()),
                    "transform": format_transform(local)})
        ms = self._ms_object(obj.id)
        part = ET.SubElement(ms, "part", {"id": new_id, "subtype": subtype, "uuid": str(uuid.uuid4())})
        ET.SubElement(part, "metadata", {"key": "name", "value": name})
        ET.SubElement(part, "metadata", {"key": "matrix", "value": _matrix16(local)})
        self._mesh_cache.clear()
        return new_id

    def remove_part(self, obj_id: str, part_id: str) -> None:
        obj = self.find(obj_id)
        ms = self._ms_object(obj.id)
        for pt in ms.findall("part"):
            if pt.get("id") == part_id:
                if pt.get("subtype") == "normal_part":
                    raise ValueError("Refusing to remove the model's own geometry; only modifiers can be removed")
                ms.remove(pt)
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                comps = ro.find(C + "components")
                for c in comps.findall(C + "component"):
                    if c.get("objectid") == part_id:
                        comps.remove(c)
        self._mesh_cache.clear()

    # ------------------------------------------------------------ painting
    def paint_supports(self, obj_id: str, select_fn, mode: str) -> int:
        """Paint whole triangles of an object's model parts as support enforcer/blocker.

        select_fn(world_tri_vertices (m,3,3), world_normals (m,3)) -> bool mask.
        mode: 'enforce', 'block' or 'clear' (clear removes painting on selected triangles).
        Encoding matches Bambu's TriangleSelector: unsplit triangle state<<2 -> "4" enforcer, "8" blocker.
        """
        code = {"enforce": b"4", "block": b"8", "clear": None}[mode]
        obj = self.find(obj_id)
        total = 0
        for path, sub_id, ct in obj.components:
            key = path.lstrip("/")
            subtypes = {p["id"]: p["subtype"] for p in obj.parts}
            if subtypes.get(sub_id, "normal_part") != "normal_part":
                continue
            mesh = parse_meshes(self.files[key])[sub_id]
            m = obj.item_transform @ ct
            wv = (np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T)[:, :3]
            tri = wv[mesh.triangles]
            n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
            mask = np.asarray(select_fn(tri, n), dtype=bool)
            total += int(mask.sum())
            self.files[key] = _rewrite_triangles(self.files[key], sub_id, mask, code)
        self._mesh_cache.clear()
        return total

    def painted_counts(self, obj: ObjectInfo) -> dict[str, int]:
        out = {"enforced": 0, "blocked": 0, "partial": 0}
        for path, sub_id, _ in obj.components:
            data = self.files[path.lstrip("/")]
            # Exact by construction: no paint attribute anywhere in the member means every count is 0.
            # The substring test is ~19x cheaper than the <object> block scan it skips.
            if b"paint_supports" not in data:
                continue
            m = re.search(rb'<object id="%s".*?</object>' % sub_id.encode(), data, re.S)
            if not m:
                continue
            for val in re.findall(rb'paint_supports="([^"]*)"', m.group(0)):
                if val == b"4":
                    out["enforced"] += 1
                elif val == b"8":
                    out["blocked"] += 1
                elif val:
                    out["partial"] += 1
        return out


def _rewrite_triangles(data: bytes, sub_id: str, mask: np.ndarray, code: bytes | None) -> bytes:
    m = re.search(rb'(<object id="%s".*?<triangles>)(.*?)(</triangles>)' % sub_id.encode(), data, re.S)
    if not m:
        return data
    tris = re.findall(rb"<triangle [^>]*/>", m.group(2))
    out = []
    for i, t in enumerate(tris):
        if i < len(mask) and mask[i]:
            t = re.sub(rb' paint_supports="[^"]*"', b"", t)
            if code is not None:
                t = t[:-2] + b' paint_supports="' + code + b'"/>'
        out.append(t)
    body = b"\n     " + b"\n     ".join(out) + b"\n    "
    return data[: m.start(2)] + body + data[m.end(2):]


def _matrix16(m: np.ndarray) -> str:
    return " ".join(_fmt(x) for x in m.reshape(-1))


def _xml_bytes(root: ET.Element) -> bytes:
    buf = io.BytesIO()
    ET.ElementTree(root).write(buf, encoding="UTF-8", xml_declaration=True)
    return buf.getvalue()


def box_mesh(size: tuple[float, float, float]) -> Mesh:
    sx, sy, sz = (s / 2 for s in size)
    v = np.array([[-sx, -sy, -sz], [sx, -sy, -sz], [sx, sy, -sz], [-sx, sy, -sz],
                  [-sx, -sy, sz], [sx, -sy, sz], [sx, sy, sz], [-sx, sy, sz]])
    t = np.array([[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
                  [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]])
    return Mesh(v, t)


def cylinder_mesh(radius: float, height: float, segments: int = 32) -> Mesh:
    ang = np.linspace(0, 2 * np.pi, segments, endpoint=False)
    ring = np.c_[radius * np.cos(ang), radius * np.sin(ang)]
    v = np.vstack([np.c_[ring, np.full(segments, -height / 2)], np.c_[ring, np.full(segments, height / 2)],
                   [[0, 0, -height / 2], [0, 0, height / 2]]])
    b, t_ = 2 * segments, 2 * segments + 1
    tris = []
    for i in range(segments):
        j = (i + 1) % segments
        tris += [[i, j, segments + j], [i, segments + j, segments + i], [b, j, i], [t_, segments + i, segments + j]]
    return Mesh(v, np.array(tris))
