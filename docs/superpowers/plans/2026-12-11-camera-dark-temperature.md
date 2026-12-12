# Camera Dark at the Right Temperature Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Scans wait for a stable sensor temperature before their dark (A); review and ENVI export pick a matching camera dark per frame automatically (C).

**Architecture:** `analysis/references.py` gains candidate collection and per-frame matching, replacing `session_dark`. `CameraRun` holds one dark (or `None`) per point; `analyze`, `pixel_spectrum`, the review dialog and `export_envi` use the per-point dark. `ScanCoordinator` gains a temperature-settle wait using the existing `COOLER` read-back.

**Tech Stack:** Python 3.14, numpy, PySide6/pyqtgraph; tests are plain scripts (unittest / asserts).

**Spec:** `docs/superpowers/specs/2026-12-11-camera-dark-temperature-design.md`

## Global Constraints

- Never apply a dark whose camera identity, settings key, exposure, shape or temperature (± tolerance) does not match the frame (AGENTS.md).
- Raw data and manifests are never modified; the chosen dark is recorded only in exports/CSV rows.
- No new asi_camd command; temperature is read by re-sending `COOLER <on> <target>` with the camera's current values.
- Settle: poll 5 s, stable when all readings in the last 60 s lie within 0.3 °C, timeout 20 min (1200 s). Cooler off or simulated camera: no wait.
- Candidate darks: the run's own `camera_dark` first, then every verified `kind: camera_dark` run in the run's parent folder, then an explicit `dark_root` if given. Nearest temperature wins; on a tie the earlier candidate (own) wins.
- Tests: the commands in AGENTS.md; every suite must still pass.

## Review Focus

- A camera-dark run in the folder from **another camera** or other gain/offset/exposure must never be chosen (Task 1 test `test_candidates_skip_foreign_darks`).
- An **unreadable / tampered** dark run in the folder must be skipped, not crash the review; a tampered *own* dark still refuses the run as today (Task 1 test `test_candidates_skip_broken_runs`).
- A frame **with no matching dark** must not appear dark-subtracted anywhere: ROI rows, pixel spectrum, the image readout (Task 2 test `test_unmatched_frames_flagged`).
- A run with **no dark at all** keeps today's raw-count behaviour in review and ENVI (Task 2 `test_run_without_dark_and_separate_dark_run` still passes; Task 4 `test_envi_no_dark_raw`).
- **Abort while waiting** for temperature ends the scan as aborted, no dark taken (Task 5 `test_settle_abort`).

---

### Task 1: Dark candidates and per-frame matching

**Files:**
- Modify: `analysis/references.py`
- Test: `tests/test_camera_review.py`

**Interfaces:**
- Produces:
  - `dark_candidates(root: Path, manifest: dict, dark_root: Path | None = None) -> list[DarkCandidate]`
  - `@dataclass DarkCandidate: dark: np.ndarray; ref: dict; source: dict` — `source` as today (`{"kind": "own", "reference": ref}` or `{"kind": "separate run", "session": str, ...}`), plus `"temperature_c"`.
  - `match_dark(rec: dict, manifest: dict, shape, candidates: list[DarkCandidate], tolerance: float) -> DarkCandidate | None` — `rec` is one camera frame record.
- Own dark: verified + settings check exactly as `session_dark` does now (tampered own dark still raises). Folder darks: built with `separate_dark`; any exception → skipped. Arrays (`mean_dark`) load lazily, only on the first match, and once per candidate (cache on the dataclass).
- Remove the rule "a run with its own dark never uses another one".

- [ ] **Step 1: Write failing tests** in `DarkMatchTests`:
  - `test_own_dark_preferred_on_tie`: run with own dark at 20 °C and a folder dark at 20 °C → `match_dark(...).source["kind"] == "own"`.
  - `test_nearest_temperature_wins`: own dark 10 °C, folder darks 0 °C and 5 °C, frame at 0.4 °C, tolerance 2 → chosen `source["temperature_c"] == 0`.
  - `test_no_match_returns_none`: frame 6 °C, darks 0 °C and 10.3 °C, tolerance 2 → `None`.
  - `test_candidates_skip_foreign_darks`: folder dark with other serial, other gain, other exposure → none of them in `dark_candidates`.
  - `test_candidates_skip_broken_runs`: folder with `{"` manifest and a dark run whose `.npy` was overwritten → `dark_candidates` returns only the good ones; tampered own dark → `ValueError("...dark failed verification...")` from `load_camera_run` (existing assertion stays).
- [ ] **Step 2:** `QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_camera_review.py` → new tests FAIL (ImportError).
- [ ] **Step 3:** Implement the three names above in `analysis/references.py`. Temperature check reuses `check_temperature` (catch `TemperatureMismatch` → not a match); exposure/shape via `check_dark`.
- [ ] **Step 4:** Same command → all PASS.
- [ ] **Step 5:** Commit `feat(analysis): collect camera dark candidates and match per frame`.

### Task 2: Per-point darks in CameraRun and ROI analysis

**Files:**
- Modify: `analysis/roi_analysis.py`
- Test: `tests/test_camera_review.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `CameraRun.darks: list[np.ndarray | None]` and `CameraRun.dark_sources: list[dict | None]` (one per point, replaces `dark`/`dark_source`); `CameraRun.shape` from `frames[0]`; `has_dark` = any dark matched. `load_camera_run(root, temperature_tolerance_c=2.0, dark_root=None)` — `use_dark` removed. When the run has no candidates at all, every entry is `None` (raw view, as today).
- `analyze` / `pixel_spectrum`: a point whose dark is `None` while `has_dark` gives NaN means/ratios and flag `no_matching_dark`; white frames the same with `white_no_matching_dark`. Each row gains `"dark": <source label>` ("own", dark run name, or "none").
- `export_pixel`: `sources` includes every separate dark session used; `info["dark"]` per row.
- `check_white`: unchanged rule (both runs need `has_dark`).

- [ ] **Step 1: Failing tests:**
  - `test_unmatched_frames_flagged`: run frames at 0 °C ×3 and 8 °C ×2, own dark 0 °C → rows 0–2 have finite `a_mean`, rows 3–4 `math.isnan(a_mean)` and `"no_matching_dark" in flags`; `pixel_spectrum` same.
  - `test_folder_dark_rescues_run`: own dark 10.3 °C, frames 0 °C, folder dark 0 °C → `load_camera_run` succeeds, every `row["dark"] == <folder dark name>`.
  - Replace the `use_dark=False` assertions added earlier in `test_dark_validation` with: `hot` run (frames 25 °C, dark 20 °C) loads, `has_dark` True, every row flagged `no_matching_dark`.
- [ ] **Step 2:** Run review tests → FAIL.
- [ ] **Step 3:** Implement; delete `use_dark` and the `dark_skipped` source.
- [ ] **Step 4:** Review tests PASS.
- [ ] **Step 5:** Commit `feat(analysis): per-frame camera dark in ROI analysis`.

### Task 3: Review dialog uses per-frame darks

**Files:**
- Modify: `gui/camera_review.py`, `gui/characterization_panel.py` (`review_camera`)
- Test: `tests/test_camera_review.py` (`ReviewDialogTests`)

**Interfaces:**
- Consumes: Task 2 (`run.darks`, `run.dark_sources`).
- `CameraReview(root, parent=None, temperature_tolerance_c=2.0, white_root=None)` — `dark_root` and `use_dark` removed. Display dark per frame (float32, converted on `show_frame`, not all at once). Frame label appends `dark: own` / `dark: <run name>` / `NO MATCHING DARK (raw counts)`. Pixel readout uses the current frame's dark (0 when none). Common display scale computed from matched frames only (raw frames would blow the scale); unmatched frames use their own 99.5 % level.
- `review_camera`: no `_separate_dark` prompt, no `TemperatureMismatch` question; background `load_camera_run` then open the dialog (try/except kept). Info line summarises: "Dark per frame: 86 own/<name>, 15 without a matching dark (flagged)".

- [ ] **Step 1: Failing test** `test_dialog_flags_unmatched_frame`: dialog on the Task 2 mixed run → `show_frame(3)` label contains `"NO MATCHING DARK"`; `read_pixel` on frame 3 reports `dark 0`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `test_camera_review.py` and `test_ui_workflow.py` PASS (update any test that drove the removed prompt).
- [ ] **Step 5:** Commit `feat(gui): review picks a matching camera dark per frame`.

### Task 4: ENVI export per-band dark

**Files:**
- Modify: `analysis/cube_export.py`, `gui/characterization_panel.py` (ENVI export button flow, around line 837), `analysis/references.py` (delete `session_dark`)
- Test: `tests/test_camera_review.py` or the file holding current `export_envi` tests (`tests/test_archive.py` uses it — keep it passing)

**Interfaces:**
- Consumes: Task 1.
- `export_envi(session_dir, out_dir, direction="forward", white_session=None, temperature_tolerance_c=2.0, dark_session=None)` — signature unchanged; `dark_session` becomes one more candidate.
- No candidates at all → raw export as today. Candidates exist but a band has no match → `ValueError` listing `"<nm> nm (<T> °C)"` for every unmatched band, nothing written. White run: same per band.
- Header: `dark source = {own, own, camera_dark_…, …}` per band; `cube.json` `bands[i]["dark"]` = source dict.
- GUI: drop the `_separate_dark` prompt from the ENVI flow; delete `_separate_dark` if no caller remains.

- [ ] **Step 1: Failing tests:** `test_envi_per_band_dark` (folder dark rescues all bands, header lists sources), `test_envi_refuses_unmatched_bands` (message contains both missing wavelengths, `out_dir` has no `cube.raw`), `test_envi_no_dark_raw` (run without any dark → `dark subtracted = false`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; remove `session_dark` and its imports.
- [ ] **Step 4:** All suites from AGENTS.md PASS.
- [ ] **Step 5:** Commit `feat(export): ENVI uses a matching camera dark per band`.

### Task 5: Scan waits for a stable sensor temperature

**Files:**
- Modify: `acquisition/coordinator.py`
- Test: `tests/test_scan.py`

**Interfaces:**
- `ScanCoordinator._settle_temperature(poll_s=5.0, window_s=60.0, band_c=0.3, timeout_s=1200.0, sleep=time.sleep, clock=time.monotonic) -> dict | None`
- Called in `_run` right after `configure`, before `_measure_dark` / first point. Returns `None` (no wait) when camera is `None`, simulated, or `settings["controls"]["cooler_on"]["value"] != 1`. Otherwise polls `camera.set_cooler(1, target)` (target from `controls.target_temp_c.value`), reading `reply["temperature_c"]`; `_check_abort()` every poll; `_set(State.PREPARING, f"waiting for sensor temperature: {t:.1f} °C (target {target} °C)")`. Stable → returns `{"start_c", "end_c", "target_c", "duration_s"}` stored as `manifest["temperature_settle"]` and checkpointed. Timeout → `RuntimeError("Sensor temperature not stable within 20 min (last x °C, target y °C)")`.

- [ ] **Step 1: Failing tests** with a stub camera (`simulated=False`, `settings` with cooler on, `set_cooler` returning scripted temperatures) and fake `sleep`/`clock`:
  - `test_settle_waits_until_stable`: readings 8, 6, 4, 2, 0.5, then 0.1 repeated → returns with `end_c` ≈ 0.1 and `duration_s >= 60`.
  - `test_settle_timeout`: readings keep falling 0.5 °C per poll → `RuntimeError` mentioning `20 min`.
  - `test_settle_abort`: abort flag set after 3 polls → `ScanAborted`.
  - `test_settle_skipped_cooler_off`: cooler off → `None`, `set_cooler` never called.
- [ ] **Step 2:** `.venv/bin/python tests/test_scan.py` → FAIL.
- [ ] **Step 3:** Implement and call from `_run`.
- [ ] **Step 4:** `test_scan.py`, `test_simulation.py`, `test_scan_preflight.py` PASS.
- [ ] **Step 5:** Commit `feat(scan): wait for a stable sensor temperature before dark and scan`.

### Task 6: Docs

**Files:** `README.md` (manifest: `temperature_settle`), `docs/USAGE.md` (dark matching per frame; take a dark later at scan temperature/exposure to rescue a run), `AGENTS.md` "Not done yet" (lab validation of the settle wait).

- [ ] **Step 1:** Edit the three files.
- [ ] **Step 2:** Commit `docs: per-frame camera dark matching and temperature settle`.
