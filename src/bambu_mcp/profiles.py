"""Read Bambu Studio's printer/process/filament presets (read-only) and flatten them.

Bambu Studio presets inherit from each other ("inherits": "fdm_process_common", ...).
The command-line slicer does not resolve that chain for files passed with
--load-settings, so we resolve it here and write fully-flattened copies into our
own cache folder. Bambu Studio's own folders are never written to.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

STUDIO_DATA = Path.home() / "Library/Application Support/BambuStudio"
SYSTEM_DIR = STUDIO_DATA / "system/BBL"
USER_DIR = STUDIO_DATA / "user"
KINDS = ("machine", "process", "filament")


@dataclass
class Preset:
    name: str
    kind: str
    path: Path
    source: str  # "system" or "user"
    data: dict


def _load_json(p: Path) -> dict:
    with open(p, encoding="utf-8") as f:
        return json.load(f)


class PresetLibrary:
    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._presets: dict[str, dict[str, Preset]] = {k: {} for k in KINDS}
        self.reload()

    def reload(self) -> None:
        self._presets = {k: {} for k in KINDS}
        for kind in KINDS:
            for p in sorted((SYSTEM_DIR / kind).glob("*.json")):
                try:
                    d = _load_json(p)
                except Exception:
                    continue
                name = d.get("name", p.stem)
                self._presets[kind][name] = Preset(name, kind, p, "system", d)
        # User presets: every account folder plus "default". Later wins on clashes.
        if USER_DIR.exists():
            for acct in sorted(USER_DIR.iterdir()):
                for kind in KINDS:
                    for p in sorted((acct / kind).glob("*.json")):
                        try:
                            d = _load_json(p)
                        except Exception:
                            continue
                        name = d.get("name", p.stem)
                        self._presets[kind][name] = Preset(name, kind, p, "user", d)

    # ---- lookup -------------------------------------------------------------
    def get(self, kind: str, name: str) -> Preset:
        try:
            return self._presets[kind][name]
        except KeyError:
            raise KeyError(f"No {kind} preset named {name!r}") from None

    def resolve(self, kind: str, name: str) -> dict:
        """Return the fully-merged settings dict for a preset."""
        chain: list[dict] = []
        cur: str | None = name
        seen = set()
        while cur:
            if cur in seen:
                raise ValueError(f"Inheritance loop at {cur}")
            seen.add(cur)
            pr = self.get(kind, cur)
            chain.append(pr.data)
            cur = pr.data.get("inherits") or None
        merged: dict = {}
        for d in reversed(chain):
            merged.update(d)
        top = self.get(kind, name)
        merged["name"] = name
        merged["inherits"] = ""
        merged["from"] = "system" if top.source == "system" else "User"
        merged["instantiation"] = "true"
        merged.setdefault("type", kind)
        return merged

    def flattened_path(self, kind: str, name: str, overrides: dict | None = None) -> Path:
        data = self.resolve(kind, name)
        if overrides:
            data.update({k: v for k, v in overrides.items()})
        safe = "".join(c if c.isalnum() or c in " ._-@" else "_" for c in name)
        out = self.cache_dir / kind / f"{safe}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        return out

    # ---- listing ------------------------------------------------------------
    def visible(self, kind: str, printer: str | None = None) -> list[Preset]:
        """Presets a person would see in the dropdown (instantiable, compatible)."""
        out = []
        for pr in self._presets[kind].values():
            if pr.source == "system" and pr.data.get("instantiation") != "true":
                continue
            if printer and kind != "machine":
                compat = self._compatible_printers(kind, pr.name)
                if compat and printer not in compat:
                    continue
            out.append(pr)
        return sorted(out, key=lambda p: (p.source != "user", p.name))

    def _compatible_printers(self, kind: str, name: str) -> list[str]:
        cur: str | None = name
        while cur:
            pr = self._presets[kind].get(cur)
            if pr is None:
                return []
            cp = pr.data.get("compatible_printers")
            if cp:
                return cp
            cur = pr.data.get("inherits") or None
        return []


def describe_value(v) -> str:
    if isinstance(v, list):
        return v[0] if len(v) == 1 else json.dumps(v)
    return str(v)


if __name__ == "__main__":  # quick manual check
    lib = PresetLibrary(Path(os.environ.get("TMPDIR", "/tmp")) / "bambu_mcp_cache")
    printer = "Bambu Lab P1S 0.4 nozzle"
    print([p.name for p in lib.visible("process", printer)][:10])
    print([p.name for p in lib.visible("filament", printer) if "PLA" in p.name][:10])
