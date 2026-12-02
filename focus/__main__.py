import argparse
import os
import sys
from pathlib import Path

from threadpoolctl import threadpool_limits

from .store import DEFAULT_DB, database


def main():
    parser = argparse.ArgumentParser(description="Local attention analytics")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect")
    collect.add_argument("--seconds", type=float)
    collect.add_argument("--experiment", action="store_true")
    demo = commands.add_parser("demo")
    scale = demo.add_mutually_exclusive_group()
    scale.add_argument("--large", action="store_true", help="Generate a ten-thousand-minute synthetic training corpus")
    scale.add_argument("--year", action="store_true", help="Train boosting on a 365-day synthetic baseline")
    trainer = commands.add_parser("train")
    trainer.add_argument("--model", choices=("hmm", "boosting"), default="hmm")
    trainer.add_argument("--without-context", action="store_true")
    benchmark = commands.add_parser("benchmark-context")
    benchmark.add_argument("--replay", action="store_true", help="Generate a synthetic paired window-event replay")
    benchmark.add_argument("--activity", action="store_true", help="Compare with page and scroll evidence")
    for name in ("analyze", "dashboard", "personalize"):
        commands.add_parser(name)
    report = commands.add_parser("report")
    report.add_argument("--split", choices=["train", "validation", "test", "all"], default="test")
    report.add_argument("--csv", type=Path)
    notify = commands.add_parser("notify")
    notify.add_argument("id", type=int)
    args = parser.parse_args()
    path = args.db.resolve()
    try:
        with threadpool_limits(limits=1):
            execute(path, args)
    except (ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


def execute(path, args):
    if args.command == "collect":
        if sys.platform != "win32":
            raise ValueError("Live collection is implemented for Windows.")
        if args.seconds is not None and args.seconds <= 0:
            raise ValueError("--seconds must be positive.")
        from .collector import collect
        collect(path, args.seconds, args.experiment)
    elif args.command == "dashboard":
        from streamlit.web import cli
        os.environ["FOCUS_DB"] = str(path)
        app = Path(__file__).resolve().parent / "dashboard.py"
        sys.argv = ["streamlit", "run", str(app), "--server.address=127.0.0.1",
                    "--server.headless=true", "--browser.gatherUsageStats=false"]
        cli.main()
    elif args.command == "demo":
        from .demo import demo
        version, count = demo(path, large=args.large, annual=args.year)
        print(f"{version}: {count} minutes")
    elif args.command in {"train", "analyze", "personalize"}:
        from .experiment import update_outcomes
        from .model import analyze
        options = {}
        if args.command == "train":
            if args.without_context and args.model != "boosting":
                raise ValueError("--without-context applies to --model boosting.")
            options = {"algorithm": args.model, "use_context": not args.without_context}
        version, count = analyze(path, train=args.command == "train", personalize=args.command == "personalize", **options)
        with database(path) as conn:
            update_outcomes(conn, version)
        print(f"{version}: {count} minutes")
    elif args.command == "report":
        from .report import report
        report(path, args.split, args.csv)
    elif args.command == "benchmark-context":
        from .context_benchmark import benchmark_context
        benchmark_context(path, replay=args.replay, activity=args.activity)
    elif args.command == "notify":
        from .experiment import show_notification
        show_notification(path, args.id)


if __name__ == "__main__":
    main()
