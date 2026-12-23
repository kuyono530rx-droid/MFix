"""Hardware-free, real-time benchmark for the existing laser aiming pipeline.

Run from the repository root: python -m fixpoint.benchmark --help
"""
import argparse
import csv
import math
import random
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

STATUSES = ("valid", "predicted", "lost", "failed", "unreachable", "cancelled", "calibration_failed")
DETAIL_FIELDS = (
    "seed", "firmware", "target_size_px", "target_index", "x1", "y1", "x2", "y2",
    "status", "elapsed_s", "error_px", "corrections", "blinks",
    "calibration_s", "calibration_rms_px", "measured_latency_s", "noise", "latency_s", "message",
)
SUMMARY_FIELDS = (
    "seed", "firmware", "target_size_px", "targets", *STATUSES, "valid_rate",
    "valid_median_s", "valid_p95_s", "observed_error_count", "observed_mean_error_px",
    "mean_corrections",
)


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return number


def nonnegative_float(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be finite and nonnegative")
    return number


def target_size(value):
    number = nonnegative_float(value)
    if not 0 < number <= 200:
        raise argparse.ArgumentTypeError("target size must be in (0, 200] pixels")
    return number


def sample_targets(world, count, size, seed):
    """Seeded visible-surface squares; bounded search avoids hanging on bad scenes."""
    if count <= 0 or not math.isfinite(size) or not 0 < size <= 200:
        raise ValueError("count must be positive and size must be in (0, 200]")
    width, height = world.size
    half = size / 2
    left, right = max(0.12 * width, half), min(0.88 * width, width - half)
    top, bottom = max(0.12 * height, half), min(0.88 * height, height - half)
    if left >= right or top >= bottom:
        raise ValueError("target does not fit in the scene")
    rng = random.Random(seed)
    boxes = []
    for _ in range(max(1000, count * 1000)):
        x, y = rng.uniform(left, right), rng.uniform(top, bottom)
        x1, y1, x2, y2 = x - half, y - half, x + half, y + half
        patch = (slice(math.floor(y1), math.ceil(y2)), slice(math.floor(x1), math.ceil(x2)))
        if world.reflectance[patch].min() > 0.15 and world.background[patch].max() < 200:
            boxes.append((x1, y1, x2, y2))
            if len(boxes) == count:
                return boxes
    raise ValueError("could not sample enough visible targets; reduce target size")


def summarize(rows):
    """Missing detections remain missing; only camera-confirmed VALID counts as success."""
    if not rows:
        raise ValueError("cannot summarize an empty run")
    counts = Counter(row["status"] for row in rows)
    times = sorted(row["elapsed_s"] for row in rows if row["status"] == "valid")
    errors = [row["error_px"] for row in rows if row["error_px"] is not None]
    corrections = [row["corrections"] for row in rows if row["corrections"] is not None]
    return {
        **{key: rows[0][key] for key in ("seed", "firmware", "target_size_px")},
        "targets": len(rows),
        **{status: counts[status] for status in STATUSES},
        "valid_rate": counts["valid"] / len(rows),
        "valid_median_s": statistics.median(times) if times else None,
        "valid_p95_s": times[math.ceil(0.95 * len(times)) - 1] if times else None,
        "observed_error_count": len(errors),
        "observed_mean_error_px": statistics.mean(errors) if errors else None,
        "mean_corrections": statistics.mean(corrections) if corrections else None,
    }


def run_case(seed, firmware, size, count, noise, latency):
    # Keep --help and report utilities usable before installing camera dependencies.
    from .aim import Aimer, Rect
    from .calibration import CalibrationError, calibrate
    from .detector import LaserDetector
    from .rig import Rig
    from .sim import SimCamera, SimGimbal, SimWorld

    world = SimWorld(seed=seed, fine=firmware == "fine", noise=noise, latency=latency)
    boxes = sample_targets(world, count, size, seed)
    camera = SimCamera(world)
    gimbal = SimGimbal(world)
    rows = []
    try:
        camera.start()
        rig = Rig(camera, gimbal, LaserDetector())
        gimbal.move_to(90, 144, use_limits=False)
        time.sleep(1.5)
        gimbal.set_laser(True)
        measured_latency = rig.measure_latency()
        started = time.perf_counter()
        model = None
        calibration_error = None
        try:
            model = calibrate(rig, world.size)
        except CalibrationError as exc:
            calibration_error = str(exc)
        calibration_time = time.perf_counter() - started
        if model is not None:
            gimbal.limits = model.angle_bounds(margin=3.0)
            aimer = Aimer(rig, model)
        for index, box in enumerate(boxes, start=1):
            row = dict.fromkeys(DETAIL_FIELDS)
            row.update(
                seed=seed, firmware=firmware, target_size_px=size, target_index=index,
                x1=box[0], y1=box[1], x2=box[2], y2=box[3],
                calibration_s=calibration_time, calibration_rms_px=model.rms if model else None,
                measured_latency_s=measured_latency, noise=noise, latency_s=latency,
            )
            if model is None:
                row.update(status="calibration_failed", message=calibration_error)
            else:
                result = aimer.aim(Rect(*box))
                row.update(status=result.status.value, elapsed_s=result.elapsed,
                           error_px=result.error_px, corrections=result.corrections,
                           blinks=result.blinks, message=result.message)
            rows.append(row)
        return rows
    finally:
        try:
            gimbal.close()
        finally:
            camera.stop()


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--seeds", nargs="+", type=nonnegative_int, default=[1])
    result.add_argument("--sizes", nargs="+", type=target_size, default=[24.0])
    result.add_argument("--targets", type=positive_int, default=12, help="targets per case (default: 12)")
    result.add_argument("--firmware", choices=("fine", "legacy", "both"), default="fine")
    result.add_argument("--noise", type=nonnegative_float, default=2.0)
    result.add_argument("--latency", type=nonnegative_float, default=0.09, help="simulated camera latency in seconds")
    result.add_argument("--output", type=Path, default=Path("benchmark-results"),
                        help="new output directory; existing directories are never overwritten")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    # Stable de-duplication prevents repeated cases from silently skewing reports.
    seeds, sizes = list(dict.fromkeys(args.seeds)), list(dict.fromkeys(args.sizes))
    modes = ("fine", "legacy") if args.firmware == "both" else (args.firmware,)
    try:
        args.output.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(f"Cannot create output directory: {exc}", file=sys.stderr)
        return 2

    summaries = []
    try:
        with (args.output / "targets.csv").open("x", newline="", encoding="utf-8") as detail, \
             (args.output / "summary.csv").open("x", newline="", encoding="utf-8") as summary:
            detail_writer = csv.DictWriter(detail, fieldnames=DETAIL_FIELDS)
            summary_writer = csv.DictWriter(summary, fieldnames=SUMMARY_FIELDS)
            detail_writer.writeheader()
            summary_writer.writeheader()
            for seed in seeds:
                for size in sizes:
                    for mode in modes:
                        print(f"Running seed={seed}, size={size:g}px, firmware={mode}...", flush=True)
                        rows = run_case(seed, mode, size, args.targets, args.noise, args.latency)
                        report = summarize(rows)
                        detail_writer.writerows(rows)
                        summary_writer.writerow(report)
                        detail.flush()
                        summary.flush()
                        summaries.append(report)
                        print(f"  VALID {report['valid']}/{report['targets']} "
                              f"({report['valid_rate']:.1%}), predicted {report['predicted']}, "
                              f"calibration failures {report['calibration_failed']}", flush=True)
    except KeyboardInterrupt:
        print("Interrupted; completed cases are saved.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Benchmark stopped: {exc}. Completed cases are saved.", file=sys.stderr)
        return 1
    print(f"Saved {args.output / 'targets.csv'} and {args.output / 'summary.csv'}")
    return 1 if any(row["calibration_failed"] for row in summaries) else 0


if __name__ == "__main__":
    raise SystemExit(main())
