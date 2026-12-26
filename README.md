# SN2 Visual Earth Region & Scenario Editor

A lightweight, **100% open-source** visual Earth map & scenario editor for **Solar Nations 2** (UE5.7 `.sav` / GVAS files).  
Built with **pure Python standard library** + HTML5 Canvas — **no `.exe`, no `pip install`, no external network calls**. Everything runs locally on `http://127.0.0.1:8765/`.

---

## Features
- **Real Earth Map & 4 Map Modes:** Pixel-accurate Earth coastlines & islands (`1600×840` Miller projection) with **Political**, **Regions**, **Population Heatmap**, and **Terrain** views.
- **Scenario Switcher & Safety Guards:** Auto-discovers `.sav` files in your mod folder, `Saved\Scenarios\` (`Modern Day.sav`, `scenario_default.sav`), and `Saved\SaveGames\`, or loads any custom `.sav` path. Refuses to overwrite vanilla/source `scenario.sav` files — always exports to a secondary `.sav` (e.g. `scenario_edited.sav`) with byte-exact GVAS roundtrip verification.
- **Region Editing Tools:**
  - **Split** selected provinces into a new `EconomicRegion` with lossless population/manpower/economy distribution and contiguity checks.
  - **Auto-Split into N pieces** (2–12 contiguous regions via farthest-point BFS).
  - **Merge** 2+ regions of the same country losslessly (preserving `CapitalRegion`).
  - **Paint Mode & Box Select** to quickly redraw regional/national borders.
  - **Region Inspector:** Edit `Name`, `Population` multiplier, `Dev`/`Edu`, `Overlord`, `Regional Majority Culture`, `Make Core`, or `Set as Capital`.
- **Country Editing Tools:**
  - **Create New Country** with custom name, map color, flag autocomplete, `PrimaryCulture`, and template country.
  - **Country Inspector:** Edit `Name`, `Color`, `PrimaryCulture`, **Annex / Transfer All Regions**, **Delete (0-region)**, and **Purge Empty** countries.
- **Quality of Life:** Undo/Redo (`Ctrl+Z` / `Ctrl+Y`), Region Filters (`All | >=3p | Disconnected | Capitals`), Live Validation, JSON edit log export, and unsaved-changes guard.

---

## Quick Start (Windows)
1. Make sure **Python 3.10+** is installed ([python.org](https://www.python.org/downloads/) — check *"Add Python to PATH"* during installation).
2. Download or clone this repository into a folder (for example inside a `tools\` folder).
3. **Double-click `Launch_Region_Editor.bat`** (or run `python region_editor.py` in a terminal).
4. Your browser opens automatically at `http://127.0.0.1:8765/`.
5. Pick your base scenario in the topbar (e.g. `Modern Day.sav`), make your edits, and click **Save .sav**.
6. To test your exported scenario as a mod in *Solar Nations 2*, copy the exported `.sav` into your mod folder and rename it to **`scenario.sav`**. *(Do not include these `.py`/`.bat` tool files in your final Steam Workshop upload!)*

---

## Files Included (Security & Transparency)
All Python code is plain-text and readable right here on GitHub:
- `region_editor.py` — Local Python `http.server` backend + single-page HTML5 Canvas frontend (stdlib only).
- `gvas2.py` — Byte-exact UE5.7 GVAS `.sav` reader/writer.
- `earth_geom.json` — Earth province coordinates (`lat`/`lon`) and adjacency graph (`1,227` provinces).
- `earth_prov_grid.bin` — **Pure data file** (`45.9 KB`): a zlib-compressed `1600×840` `uint16` lookup grid mapping pixels to Earth province IDs (contains zero executable code).
- `Launch_Region_Editor.bat` — Plain-text Windows batch launcher that runs `region_editor.py` with your local Python 3 installation.

---

## Notes
- Focuses on **Earth** (`EconomicRegions` and `Empires`).
- Tested on Solar Nations 2 **Open Beta `b1.0`**.
