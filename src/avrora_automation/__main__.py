"""Офлайн-команды validate/plan; gui; run — явный живой запуск без окна помощника."""

import argparse
import json
import sys
from dataclasses import asdict

from .model import load_document
from .planner import build_plan


def main(argv=None) -> int:
    # Windows redirected stdout can default to cp1252 even for Russian input.
    # The CLI contract is JSON encoded as UTF-8, including diagnostics.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Аврора: офлайн-диагностика JSON и план переноса")
    parser.add_argument("command", choices=("validate", "plan", "gui", "run"))
    parser.add_argument("file", nargs="?")
    parser.add_argument("--task", default="", help="run: дополнительная сверка номера или заголовка открытой работы")
    parser.add_argument("--sections", help="run: method,algorithm,source,tests (по умолчанию всё, что есть в JSON)")
    parser.add_argument("--resume", action="store_true", help="run: продолжить частично заполненную работу")
    parser.add_argument("--fix", action="store_true",
                        help="run: исправить работу по JSON (перезапись полей, удаление лишних строк и карточек)")
    parser.add_argument("--navigation", action="store_true", help="run: только проверка переходов")
    parser.add_argument("--log", default="artifacts/last-run.log", help="run: файл журнала")
    args = parser.parse_args(argv)
    if args.command == "run":
        if not args.file:
            parser.error("для run нужен путь к JSON")
        from .headless import run as run_headless
        sections = tuple(s.strip() for s in args.sections.split(",")) if args.sections else None
        return run_headless(args.file, args.task, sections=sections, resume=args.resume, fix=args.fix,
                            navigation=args.navigation, log_path=args.log)
    if args.command == "gui":
        from .gui import run
        run()
        return 0
    if not args.file:
        parser.error("для validate/plan нужен путь к JSON")
    result = load_document(args.file)
    output = {
        "ok": result.ok,
        "counts": result.document.counts if result.document else {},
        "diagnostics": [asdict(d) for d in result.diagnostics],
    }
    if args.command == "plan":
        plan = build_plan(result)
        output["plan"] = plan.to_dict()
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if result.ok and (args.command != "plan" or plan.ready) else 2


if __name__ == "__main__":
    raise SystemExit(main())
