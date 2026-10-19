r"""
OpenStudio 2.9 parametric / LHS runner
-------------------------------------
Python does NOT import openstudio.
It:
  1) generates Latin Hypercube samples,
  2) chooses valid discrete heating/cooling setpoints,
  3) calls the OpenStudio 2.9 CLI to execute a Ruby model editor,
  4) runs the generated OSM through OpenStudio/EnergyPlus,
  5) stores case metadata and run status in CSV.

Required:
    C:\openstudio-2.9.0\bin\openstudio.exe

The Ruby editor file (edit_openstudio29_case.rb) must be in the same folder
as this Python file unless RUBY_EDITOR is changed.
"""

from pathlib import Path
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
import argparse
import json
import math
import os
import random
import sqlite3
import subprocess
import sys

# ============================================================================
# 1. USER PATHS
# ============================================================================

OPENSTUDIO_ROOT = Path(r"C:\openstudio-2.9.0")
OPENSTUDIO_CLI = OPENSTUDIO_ROOT / "bin" / "openstudio.exe"

BASE_OSM = Path(
    r"C:\Users\moham\Downloads\ML Project\building_OS2.9.0 (1).osm"
)

WEATHER_FILE = Path(
    r"C:\Users\moham\Downloads\mech 682 Project\future weather files"
    r"\BEIRUT_LE-Presentweatherconditions.epw"
)

RUNS_ROOT = Path(
    r"C:\Users\moham\Downloads\Ml Project"
)

RESULTS_CSV = RUNS_ROOT / "lhs_results.csv"

RUBY_EDITOR = Path(__file__).with_name("edit_openstudio29_case.rb")

CPU_COUNT = os.cpu_count() or 2
WORKERS = max(1, min(CPU_COUNT - 1, 6))

# ============================================================================
# 2. FINAL PROJECT DESIGN SPACE
# ============================================================================

# Continuous variables
WALL_INS_M_RANGE = (0.00, 0.10)
ROOF_INS_M_RANGE = (0.00, 0.10)
WWR_RANGE = (0.10, 0.80)
GLAZING_U_RANGE = (1.20, 5.80)       # W/m2-K
SHGC_RANGE = (0.20, 0.80)
INFILTRATION_ACH_RANGE = (0.20, 1.00)

# Discrete thermostat setpoints
HEATING_SETPOINTS_C = [19, 20, 21, 22, 23, 24]
COOLING_SETPOINTS_C = [20, 21, 22, 23, 24, 25, 26]

# Minimum requested project size
DEFAULT_N_CASES = 1000

# ============================================================================
# 3. PURE-PYTHON LATIN HYPERCUBE SAMPLING
# ============================================================================

def latin_hypercube(n, d, seed=42):
    """
    Return n x d LHS values in [0, 1), without scipy.

    For each dimension, one random point is sampled in each of n strata and
    the strata are independently permuted.
    """
    rng = random.Random(seed)
    cols = []

    for _ in range(d):
        values = [(i + rng.random()) / n for i in range(n)]
        rng.shuffle(values)
        cols.append(values)

    return [[cols[j][i] for j in range(d)] for i in range(n)]


def scale01(u, lo, hi):
    return lo + u * (hi - lo)


def valid_setpoint_pairs():
    """
    All allowed integer heating/cooling pairs with cooling > heating.
    """
    return [
        (h, c)
        for h in HEATING_SETPOINTS_C
        for c in COOLING_SETPOINTS_C
        if c > h
    ]


def make_cases(n=DEFAULT_N_CASES, seed=42):
    """
    Generate all eight project inputs.

    Six continuous inputs come from a 6-D LHS.
    Heating/cooling setpoints are discrete and sampled from the complete list
    of physically valid pairs.
    """
    lhs = latin_hypercube(n, 6, seed=seed)
    rng = random.Random(seed + 1000)
    sp_pairs = valid_setpoint_pairs()

    cases = []

    for i, row in enumerate(lhs, start=1):
        wall_u, roof_u, wwr_u, gu_u, shgc_u, infil_u = row
        htg, clg = rng.choice(sp_pairs)

        cases.append({
            "case_id": i,
            "wall_ins_m": scale01(wall_u, *WALL_INS_M_RANGE),
            "roof_ins_m": scale01(roof_u, *ROOF_INS_M_RANGE),
            "wwr": scale01(wwr_u, *WWR_RANGE),
            "heating_setpoint_c": htg,
            "cooling_setpoint_c": clg,
            "glazing_u_w_m2k": scale01(gu_u, *GLAZING_U_RANGE),
            "shgc": scale01(shgc_u, *SHGC_RANGE),
            "infiltration_ach": scale01(infil_u, *INFILTRATION_ACH_RANGE),
        })

    return cases

# ============================================================================
# 4. VALIDATION
# ============================================================================

def validate_case(case):
    def within(name, value, bounds):
        lo, hi = bounds
        if not (lo <= float(value) <= hi):
            raise ValueError(f"{name}={value} outside [{lo}, {hi}]")

    within("wall_ins_m", case["wall_ins_m"], WALL_INS_M_RANGE)
    within("roof_ins_m", case["roof_ins_m"], ROOF_INS_M_RANGE)
    within("wwr", case["wwr"], WWR_RANGE)
    within("glazing_u_w_m2k", case["glazing_u_w_m2k"], GLAZING_U_RANGE)
    within("shgc", case["shgc"], SHGC_RANGE)
    within("infiltration_ach", case["infiltration_ach"], INFILTRATION_ACH_RANGE)

    h = int(case["heating_setpoint_c"])
    c = int(case["cooling_setpoint_c"])

    if h not in HEATING_SETPOINTS_C:
        raise ValueError(f"Invalid heating setpoint: {h}")

    if c not in COOLING_SETPOINTS_C:
        raise ValueError(f"Invalid cooling setpoint: {c}")

    if c <= h:
        raise ValueError(
            f"Cooling setpoint ({c}) must be greater than heating setpoint ({h})."
        )

# ============================================================================
# 5. PRE-FLIGHT CHECKS
# ============================================================================

def preflight():
    required = {
        "OpenStudio CLI": OPENSTUDIO_CLI,
        "Base OSM": BASE_OSM,
        "Beirut EPW": WEATHER_FILE,
        "Ruby editor": RUBY_EDITOR,
    }

    missing = [f"{name}: {path}" for name, path in required.items() if not path.exists()]

    if missing:
        raise FileNotFoundError(
            "Missing required file(s):\n  " + "\n  ".join(missing)
        )

    RUNS_ROOT.mkdir(parents=True, exist_ok=True)

# ============================================================================
# 6. CALL OPENSTUDIO 2.9 RUBY EDITOR
# ============================================================================

def create_modified_osm(case, case_dir):
    validate_case(case)

    case_dir.mkdir(parents=True, exist_ok=True)
    modified_osm = case_dir / "modified.osm"

    args = [
        str(OPENSTUDIO_CLI),
        str(RUBY_EDITOR),
        str(BASE_OSM),
        str(modified_osm),
        f"{case['wall_ins_m']:.8f}",
        f"{case['roof_ins_m']:.8f}",
        f"{case['wwr']:.8f}",
        str(int(case["heating_setpoint_c"])),
        str(int(case["cooling_setpoint_c"])),
        f"{case['glazing_u_w_m2k']:.8f}",
        f"{case['shgc']:.8f}",
        f"{case['infiltration_ach']:.8f}",
    ]

    completed = subprocess.run(
        args,
        cwd=str(case_dir),
        capture_output=True,
        text=True,
    )

    (case_dir / "ruby_stdout.txt").write_text(
        completed.stdout or "", encoding="utf-8", errors="ignore"
    )
    (case_dir / "ruby_stderr.txt").write_text(
        completed.stderr or "", encoding="utf-8", errors="ignore"
    )

    if completed.returncode != 0:
        raise RuntimeError(
            "OpenStudio Ruby model editing failed.\n"
            f"Return code: {completed.returncode}\n"
            f"STDERR:\n{completed.stderr[-5000:]}"
        )

    if not modified_osm.exists():
        raise RuntimeError(f"Ruby editor did not create: {modified_osm}")

    return modified_osm

# ============================================================================
# 7. RUN OPENSTUDIO / ENERGYPLUS
# ============================================================================

def run_openstudio(case_dir, case_osm):
    osw = {
        "seed_file": str(case_osm.resolve()),
        "weather_file": str(WEATHER_FILE.resolve()),
        "steps": [],
    }

    osw_path = case_dir / "workflow.osw"
    osw_path.write_text(json.dumps(osw, indent=2), encoding="utf-8")

    completed = subprocess.run(
        [str(OPENSTUDIO_CLI), "run", "-w", str(osw_path)],
        cwd=str(case_dir),
        capture_output=True,
        text=True,
    )

    (case_dir / "openstudio_stdout.txt").write_text(
        completed.stdout or "", encoding="utf-8", errors="ignore"
    )
    (case_dir / "openstudio_stderr.txt").write_text(
        completed.stderr or "", encoding="utf-8", errors="ignore"
    )

    if completed.returncode != 0:
        err_path = case_dir / "run" / "eplusout.err"
        err_tail = ""
        if err_path.exists():
            err_tail = err_path.read_text(errors="ignore")[-6000:]

        raise RuntimeError(
            "OpenStudio/EnergyPlus simulation failed.\n"
            f"Return code: {completed.returncode}\n\n"
            f"EnergyPlus error tail:\n{err_tail}"
        )

    sql_path = case_dir / "run" / "eplusout.sql"
    if not sql_path.exists():
        raise RuntimeError(f"Simulation completed but SQL not found: {sql_path}")

    return sql_path


# ============================================================================
# 8. EXTRACT ANNUAL HVAC ENERGY + BUILDING AREA FROM ENERGYPLUS SQL
# ============================================================================

def _energy_to_kwh(value, units):
    """Convert common EnergyPlus tabular energy units to kWh."""
    value = float(value)
    units = (units or "").strip().lower()

    if units == "gj":
        return value * 277.7777777778
    if units == "mj":
        return value / 3.6
    if units == "kj":
        return value / 3600.0
    if units == "j":
        return value / 3_600_000.0
    if units == "kwh":
        return value
    if units == "mwh":
        return value * 1000.0

    raise ValueError(f"Unsupported energy units in SQL: {units!r}")


def read_hvac_metrics(sql_path):
    """
    Read annual Heating and Cooling end-use energy plus total building area
    from EnergyPlus' TabularDataWithStrings view.

    Target:
        HVAC EUI = (annual heating + annual cooling) / total building area
                   [kWh/m2-year]

    Heating/Cooling rows are summed across all ENERGY fuel columns.
    Water columns are excluded automatically because their units are not energy.
    """
    sql_path = Path(sql_path)

    if not sql_path.exists():
        raise FileNotFoundError(f"SQL file not found: {sql_path}")

    con = sqlite3.connect(str(sql_path))

    try:
        cur = con.cursor()

        # Verify the EnergyPlus tabular view exists.
        cur.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type IN ('table', 'view')
              AND name = 'TabularDataWithStrings'
            """
        )
        if cur.fetchone() is None:
            raise RuntimeError(
                "EnergyPlus SQL does not contain TabularDataWithStrings. "
                "The simulation succeeded, but the annual summary tables needed "
                "for HVAC extraction were not written."
            )

        # ------------------------------------------------------------
        # 1) Total building area [m2]
        # ------------------------------------------------------------
        cur.execute(
            """
            SELECT Value, Units
            FROM TabularDataWithStrings
            WHERE ReportName = 'AnnualBuildingUtilityPerformanceSummary'
              AND TableName = 'Building Area'
              AND RowName = 'Total Building Area'
              AND ColumnName = 'Area'
            LIMIT 1
            """
        )
        area_row = cur.fetchone()

        if area_row is None:
            # Slightly more flexible fallback for version/report-label variation.
            cur.execute(
                """
                SELECT Value, Units
                FROM TabularDataWithStrings
                WHERE lower(TableName) = 'building area'
                  AND lower(RowName) LIKE 'total building area%'
                  AND lower(ColumnName) = 'area'
                LIMIT 1
                """
            )
            area_row = cur.fetchone()

        if area_row is None:
            raise RuntimeError(
                "Could not find Total Building Area in EnergyPlus SQL."
            )

        floor_area_m2 = float(area_row[0])
        area_units = (area_row[1] or "").strip().lower()

        if area_units not in {"m2", "m^2", "m²"}:
            raise RuntimeError(
                f"Unexpected building-area units: {area_row[1]!r}"
            )

        if floor_area_m2 <= 0:
            raise RuntimeError(
                f"Invalid total building area: {floor_area_m2}"
            )

        # ------------------------------------------------------------
        # 2) Heating and Cooling end uses
        # ------------------------------------------------------------
        def read_end_use_kwh(row_name):
            cur.execute(
                """
                SELECT ColumnName, Units, Value
                FROM TabularDataWithStrings
                WHERE ReportName = 'AnnualBuildingUtilityPerformanceSummary'
                  AND TableName = 'End Uses'
                  AND lower(RowName) = lower(?)
                """,
                (row_name,),
            )
            rows = cur.fetchall()

            if not rows:
                # Fallback without requiring the exact report name.
                cur.execute(
                    """
                    SELECT ColumnName, Units, Value
                    FROM TabularDataWithStrings
                    WHERE lower(TableName) = 'end uses'
                      AND lower(RowName) = lower(?)
                    """,
                    (row_name,),
                )
                rows = cur.fetchall()

            if not rows:
                raise RuntimeError(
                    f"Could not find '{row_name}' row in Annual End Uses table."
                )

            total_kwh = 0.0
            energy_cells = 0

            for column_name, units, value in rows:
                units_norm = (units or "").strip().lower()

                # Skip non-energy columns such as Water [m3].
                if units_norm not in {"gj", "mj", "kj", "j", "kwh", "mwh"}:
                    continue

                if value is None or str(value).strip() == "":
                    continue

                try:
                    numeric_value = float(value)
                except ValueError:
                    continue

                total_kwh += _energy_to_kwh(numeric_value, units)
                energy_cells += 1

            if energy_cells == 0:
                raise RuntimeError(
                    f"Found '{row_name}' row, but no usable energy-valued cells."
                )

            return total_kwh

        heating_kwh = read_end_use_kwh("Heating")
        cooling_kwh = read_end_use_kwh("Cooling")

        hvac_kwh = heating_kwh + cooling_kwh
        hvac_eui_kwh_m2yr = hvac_kwh / floor_area_m2

        return {
            "annual_heating_kwh": heating_kwh,
            "annual_cooling_kwh": cooling_kwh,
            "annual_hvac_kwh": hvac_kwh,
            "floor_area_m2": floor_area_m2,
            "hvac_eui_kwh_m2yr": hvac_eui_kwh_m2yr,
        }

    finally:
        con.close()


# ============================================================================
# 9. SAVE CASE MANIFEST
# ============================================================================

def save_case_manifest(case, case_dir):
    # Ensure the per-case folder exists before writing the manifest.
    case_dir.mkdir(parents=True, exist_ok=True)
    path = case_dir / "case_inputs.json"
    path.write_text(json.dumps(case, indent=2), encoding="utf-8")

# ============================================================================
# 10. RUN ONE CASE
# ============================================================================

def run_case(case):
    case_id = int(case["case_id"])
    case_dir = RUNS_ROOT / f"case_{case_id:05d}"
    case_dir.mkdir(parents=True, exist_ok=True)

    row = dict(case)
    row.update({
        "annual_heating_kwh": "",
        "annual_cooling_kwh": "",
        "annual_hvac_kwh": "",
        "floor_area_m2": "",
        "hvac_eui_kwh_m2yr": "",
        "status": "FAILED",
        "message": "",
        "sql_path": "",
    })

    try:
        save_case_manifest(case, case_dir)
        modified_osm = create_modified_osm(case, case_dir)
        sql_path = run_openstudio(case_dir, modified_osm)

        metrics = read_hvac_metrics(sql_path)

        row.update(metrics)
        row["status"] = "SUCCESS"
        row["sql_path"] = str(sql_path)
        row["message"] = "Model edit, simulation, and HVAC target extraction completed."

    except Exception as exc:
        row["message"] = str(exc)

    return row

# ============================================================================
# 11. RESULTS CSV + CHECKPOINT / RESUME
# ============================================================================

FIELDNAMES = [
    "case_id",
    "wall_ins_m",
    "roof_ins_m",
    "wwr",
    "heating_setpoint_c",
    "cooling_setpoint_c",
    "glazing_u_w_m2k",
    "shgc",
    "infiltration_ach",
    "annual_heating_kwh",
    "annual_cooling_kwh",
    "annual_hvac_kwh",
    "floor_area_m2",
    "hvac_eui_kwh_m2yr",
    "status",
    "sql_path",
    "message",
]


def normalize_result_row(row):
    """Guarantee that every result row has exactly the CSV schema."""
    clean = {name: "" for name in FIELDNAMES}
    for key, value in row.items():
        if key in clean:
            clean[key] = value
    return clean


def load_existing_results():
    """Load prior results keyed by case_id, if the checkpoint CSV exists."""
    if not RESULTS_CSV.exists():
        return {}

    existing = {}
    with RESULTS_CSV.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                existing[int(row["case_id"])] = normalize_result_row(row)
            except (KeyError, TypeError, ValueError):
                continue
    return existing


def write_results(rows):
    """Atomically rewrite the consolidated checkpoint CSV."""
    RESULTS_CSV.parent.mkdir(parents=True, exist_ok=True)

    rows = [normalize_result_row(r) for r in rows]
    rows = sorted(rows, key=lambda r: int(r["case_id"]))

    tmp = RESULTS_CSV.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)

    tmp.replace(RESULTS_CSV)


def save_input_samples(cases):
    """Save the exact deterministic LHS design before any simulations run."""
    sample_csv = RUNS_ROOT / "lhs_input_samples.csv"
    with sample_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "case_id",
                "wall_ins_m",
                "roof_ins_m",
                "wwr",
                "heating_setpoint_c",
                "cooling_setpoint_c",
                "glazing_u_w_m2k",
                "shgc",
                "infiltration_ach",
            ],
        )
        writer.writeheader()
        writer.writerows(cases)
    return sample_csv


# ============================================================================
# 12. PARALLEL BATCH WITH RESUME + PER-CASE CHECKPOINTING
# ============================================================================

def run_cases_parallel(cases, workers=WORKERS, resume=True, retry_failed=True):
    workers = max(1, min(int(workers), len(cases)))
    existing = load_existing_results() if resume else {}

    completed = dict(existing)

    if resume:
        if retry_failed:
            pending = [
                c for c in cases
                if int(c["case_id"]) not in existing
                or existing[int(c["case_id"])].get("status") != "SUCCESS"
            ]
        else:
            pending = [
                c for c in cases
                if int(c["case_id"]) not in existing
            ]
    else:
        pending = list(cases)

    already_success = sum(
        1 for c in cases
        if int(c["case_id"]) in existing
        and existing[int(c["case_id"])].get("status") == "SUCCESS"
    )

    print("=" * 72)
    print("OPENSTUDIO 2.9 LHS PRODUCTION BATCH")
    print("=" * 72)
    print(f"Design cases       : {len(cases)}")
    print(f"Already successful : {already_success}")
    print(f"Pending this run   : {len(pending)}")
    print(f"Workers            : {workers}")
    print(f"CLI                : {OPENSTUDIO_CLI}")
    print(f"Results checkpoint : {RESULTS_CSV}")

    if not pending:
        final_rows = [completed[int(c["case_id"])] for c in cases]
        write_results(final_rows)
        return final_rows

    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(run_case, case): case for case in pending}

        for future in as_completed(futures):
            case = futures[future]
            case_id = int(case["case_id"])

            try:
                row = normalize_result_row(future.result())
            except Exception as exc:
                row = normalize_result_row({
                    **case,
                    "status": "FAILED",
                    "message": f"Worker failed: {exc}",
                    "sql_path": "",
                })

            completed[case_id] = row

            # Checkpoint after every finished simulation so interruption is recoverable.
            checkpoint_rows = [
                completed[cid]
                for cid in sorted(completed)
                if cid <= len(cases)
            ]
            write_results(checkpoint_rows)

            if row["status"] == "SUCCESS":
                print(
                    f"Case {row['case_id']}: SUCCESS | "
                    f"Heating={float(row['annual_heating_kwh']):.1f} kWh | "
                    f"Cooling={float(row['annual_cooling_kwh']):.1f} kWh | "
                    f"HVAC EUI={float(row['hvac_eui_kwh_m2yr']):.2f} kWh/m2-yr"
                )
            else:
                print(f"Case {row['case_id']}: FAILED | {row['message']}")

    # Return rows for the requested design only.
    final_rows = []
    for case in cases:
        cid = int(case["case_id"])
        if cid in completed:
            final_rows.append(completed[cid])
        else:
            final_rows.append(normalize_result_row({
                **case,
                "status": "FAILED",
                "message": "Case did not produce a result row.",
            }))

    write_results(final_rows)
    return final_rows

# ============================================================================
# 13. MAIN
# ============================================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="OpenStudio 2.9 Latin Hypercube production runner."
    )
    parser.add_argument(
        "--cases",
        type=int,
        default=1500,
        help="Number of LHS cases to generate (default: 1000).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for reproducible LHS design (default: 42).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=WORKERS,
        help=f"Parallel workers (default: {WORKERS}).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore an existing lhs_results.csv checkpoint and rerun the design.",
    )
    parser.add_argument(
        "--no-retry-failed",
        action="store_true",
        help="When resuming, skip previously failed case IDs instead of retrying them.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    if args.cases < 1:
        raise ValueError("--cases must be at least 1")

    preflight()

    cases = make_cases(n=args.cases, seed=args.seed)
    sample_csv = save_input_samples(cases)

    results = run_cases_parallel(
        cases,
        workers=args.workers,
        resume=not args.fresh,
        retry_failed=not args.no_retry_failed,
    )

    successes = sum(r["status"] == "SUCCESS" for r in results)
    failures = len(results) - successes

    print()
    print("=" * 72)
    print("BATCH FINISHED")
    print("=" * 72)
    print(f"Successful: {successes}")
    print(f"Failed    : {failures}")
    print(f"Samples   : {sample_csv}")
    print(f"Results   : {RESULTS_CSV}")
