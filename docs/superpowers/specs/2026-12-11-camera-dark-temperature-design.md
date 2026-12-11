# Camera dark at the right temperature (design, short)

## Why
Run `data/leaf` (ex `run_20261211_151016_105164`): the scan took its dark at 10.3 °C while the
cooler was still pulling the sensor to 0 °C; frames ran 8.9 → 0 °C (86 of 101 at ~0 °C). The dark
check (±2 °C) refuses the run, and the dark-less view keeps the ~2000-count pedestal. The operator
wants (1) future scans whose own dark always matches, and (2) a dark recorded later to be applied to
existing runs automatically, without hand-picking.

## Goals
- A: a scan with the cooler on waits until the sensor temperature is stable before its dark and
  first point.
- C: review and ENVI export pick, per frame, a matching dark automatically: the run's own dark, else
  a camera-dark run in the same data folder.

## Non-goals / anti-goals
- No end-of-scan second dark (option B), no dark-current temperature model or scaling.
- Never apply a dark whose settings, exposure, shape, camera or temperature do not match (AGENTS.md).
  A frame without a matching dark is flagged, never silently corrected with a wrong one.
- Raw data and manifests are not modified; the chosen dark is recorded only in exports.

## Approaches considered
- A + C (picked): fixes the cause for new scans and rescues `leaf` once a 0 °C / 1 s dark exists.
- B (second dark at scan end, nearest per frame): more time per scan and more analysis code; A makes it
  unnecessary.
- Manual separate-dark picker only: works but the operator must find the right run each time.

## Design
**A, temperature settle (acquisition/coordinator.py).** Before `_measure_dark` (or the first point
when no dark is taken), if the camera reports `cooler_on` = 1: poll the sensor temperature every 5 s
by re-sending `COOLER <on> <target>` with the camera's current values (read-back only, no state
change; no new camd command). Stable = all readings in the last 60 s within 0.3 °C. State text:
"waiting for sensor temperature: 6.2 °C (target 0 °C)". Abort works while waiting. Timeout 20 min →
scan fails with a clear message. The wait (start/end temperature, seconds) is recorded in the
manifest under `temperature_settle`. Cooler off or simulation: no wait.

**C, automatic dark per frame (analysis/references.py, used by roi_analysis and cube_export).**
Candidates: the run's own `camera_dark`, then every verified run with `kind: camera_dark` in the
run's parent folder (Camera tab → Take Dark). A candidate matches a frame when camera identity,
settings key, exposure, shape match and temperature is within the tolerance; the nearest
temperature wins, own dark on a tie. Candidates are hashed/verified as today and loaded once.
- Review: opens without a question. Each frame uses its matched dark; the frame label names it
  ("dark: own" / "dark: camera_dark_2026…"). Frames with no match show raw counts, are marked
  "no matching dark", and are left out of the dark-subtracted ROI/pixel curves (NaN + flag).
  The temporary "open without dark" question and `use_dark=False` are removed.
- ENVI export: same matching; if any band has no matching dark, the export is refused and lists those
  wavelengths and temperatures. The header records which dark each band used.
- White runs use the same matching for their own frames.

## Left to the builder
Exact names, the manifest field layout of `temperature_settle`, test fixtures (fake temperatures in
the simulated camera), and how the dark source is shown in exported CSV rows.
