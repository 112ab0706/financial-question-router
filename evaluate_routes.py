"""評估 A 組的資料來源分流，支援離線對照與正式路由。"""

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import get_args

from dotenv import load_dotenv
from pydantic import Field, TypeAdapter

from database_catalog import DatabaseCatalog, load_catalog
from group_a import route_group_a
from models import GroupAInput, GroupARoute, JevSourceRoutingStep, PipelineConfig, StrictModel

ROOT = Path(__file__).resolve().parent
DEFAULT_DATASET = ROOT / "examples/source_routing_questions.json"
ROUTES = get_args(GroupARoute)


class RouteQuestion(StrictModel):
    question_id: str = Field(pattern=r"^\S+$")
    request: GroupAInput
    gold_route: GroupARoute
    rationale: str = Field(min_length=1)


def load_questions(path: Path) -> list[RouteQuestion]:
    questions = TypeAdapter(list[RouteQuestion]).validate_json(path.read_text(encoding="utf-8-sig"))
    if not questions or len({item.question_id for item in questions}) != len(questions):
        raise ValueError("資料集不得為空或有重複題目 ID")
    return questions


def evaluate(questions: list[RouteQuestion], predictions: dict[str, GroupARoute | None]) -> dict:
    unknown_ids = predictions.keys() - {item.question_id for item in questions}
    if unknown_ids:
        raise ValueError("預測含有資料集未定義的題目 ID：" + "、".join(sorted(unknown_ids)))

    labels = (*ROUTES, "error", "not_run")
    matrix = {route: Counter(dict.fromkeys(labels, 0)) for route in ROUTES}
    cases = []
    for item in questions:
        prediction = predictions.get(item.question_id, "not_run") or "error"
        matrix[item.gold_route][prediction] += 1
        cases.append({
            "question_id": item.question_id,
            "expected": item.gold_route,
            "predicted": prediction,
            "correct": item.gold_route == prediction,
        })

    metrics = {}
    for route, row in matrix.items():
        true_positive = row[route]
        expected = row.total()
        predicted = sum(other[route] for other in matrix.values())
        metrics[route] = {
            "support": expected,
            "precision": true_positive / predicted if predicted else None,
            "recall": true_positive / expected if expected else None,
            "f1": 2 * true_positive / (expected + predicted) if expected + predicted else None,
        }

    correct = sum(row[route] for route, row in matrix.items())
    errors = sum(row["error"] for row in matrix.values())
    missing = sum(row["not_run"] for row in matrix.values())
    total = len(questions)
    completed = total - errors - missing
    supported_f1 = [metric["f1"] for metric in metrics.values() if metric["support"]]
    return {
        "total": total,
        "completed": completed,
        "errors": errors,
        "not_run": missing,
        "coverage": completed / total,
        "accuracy": correct / total,
        "accuracy_on_completed": correct / completed if completed else None,
        "macro_f1": sum(supported_f1) / len(supported_f1),
        "per_route": metrics,
        "confusion_matrix": {route: dict(row) for route, row in matrix.items()},
        "cases": cases,
    }


def run_router(questions: list[RouteQuestion], catalog: DatabaseCatalog,
               config: PipelineConfig) -> dict[str, GroupARoute | None]:
    predictions = {}
    for item in questions:
        try:
            result = route_group_a(item.request, catalog, config)
            predictions[item.question_id] = result.route if result.status == "completed" else None
        except Exception:
            # 記錄未完成題數，避免服務錯誤被當成有效分流或停掉其餘題目。
            predictions[item.question_id] = None
    return predictions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="評估 A 組資料來源分流，只評路由，不呼叫資料 agent")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--catalog", type=Path, default=ROOT / "database/2025q4_accounting_items.md")
    parser.add_argument("--config", type=Path, default=ROOT / "group_a_config.json")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="執行正式分流，會呼叫付費模型 API")
    mode.add_argument("--predictions", type=Path, help="離線 JSON 物件，鍵為題目 ID，值為路由或 null")
    args = parser.parse_args(argv)
    try:
        questions = load_questions(args.dataset)
        if args.live:
            config = PipelineConfig.model_validate_json(args.config.read_text(encoding="utf-8-sig"))
            if config.source_routing is None:
                raise ValueError("請在分流設定中啟用 source_routing")
            load_dotenv(ROOT / ".env", override=False)
            required_keys = ["OPENAI_API_KEY"]
            if isinstance(config.source_routing, JevSourceRoutingStep):
                required_keys.append("TYPESAFE_API_KEY")
            missing_keys = [key for key in required_keys if not os.environ.get(key, "").strip()]
            if missing_keys:
                raise ValueError("請設定 " + " 與 ".join(missing_keys))
            predictions = run_router(questions, load_catalog(args.catalog), config)
        else:
            predictions = TypeAdapter(dict[str, GroupARoute | None]).validate_json(
                args.predictions.read_text(encoding="utf-8-sig"),
            )
        summary = evaluate(questions, predictions)
    except (OSError, ValueError) as error:
        print(f"無法評估分流：{error}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if summary["errors"] or summary["not_run"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
