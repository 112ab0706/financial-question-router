import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import evaluate_routes
from models import GroupAInput


class SourceRouteEvaluationTests(unittest.TestCase):
    def test_sample_dataset_has_each_route_and_examples_of_source_overlap(self):
        questions = evaluate_routes.load_questions(evaluate_routes.DEFAULT_DATASET)
        labels = {item.question_id: item.gold_route for item in questions}
        self.assertEqual(set(labels.values()), set(evaluate_routes.ROUTES))
        self.assertEqual(labels["document_numeric_footnote"], "full_report")
        self.assertEqual(labels["db_historical_availability_unknown"], "database")
        self.assertEqual(labels["both_cross_source_ratio"], "both")

    def test_metrics_separate_wrong_routes_service_errors_and_unrun_questions(self):
        ids = {"db_revenue", "db_margin", "document_numeric_footnote", "both_cross_source_ratio"}
        questions = [item for item in evaluate_routes.load_questions(evaluate_routes.DEFAULT_DATASET)
                     if item.question_id in ids]
        report = evaluate_routes.evaluate(questions, {
            "db_revenue": "database", "db_margin": "both", "document_numeric_footnote": None,
        })
        self.assertEqual(report["confusion_matrix"]["database"]["both"], 1)
        self.assertEqual(report["confusion_matrix"]["full_report"]["error"], 1)
        self.assertEqual(report["confusion_matrix"]["both"]["not_run"], 1)
        self.assertEqual(report["coverage"], 0.5)
        self.assertEqual(report["accuracy"], 0.25)
        self.assertEqual(report["accuracy_on_completed"], 0.5)
        self.assertAlmostEqual(report["macro_f1"], 2 / 9)

    def test_offline_cli_scores_predictions_without_routing_calls(self):
        questions = evaluate_routes.load_questions(evaluate_routes.DEFAULT_DATASET)
        predictions = {item.question_id: item.gold_route for item in questions}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "predictions.json"
            path.write_text(json.dumps(predictions), encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("evaluate_routes.route_group_a") as router, redirect_stdout(stdout), redirect_stderr(stderr):
                code = evaluate_routes.main(["--predictions", str(path)])
        self.assertEqual(code, 0, stderr.getvalue())
        router.assert_not_called()
        self.assertEqual(json.loads(stdout.getvalue())["accuracy"], 1)

    def test_live_evaluation_passes_only_request_and_recovers_from_errors(self):
        questions = evaluate_routes.load_questions(evaluate_routes.DEFAULT_DATASET)[:3]
        with patch("evaluate_routes.route_group_a", side_effect=[
            RuntimeError("mock service error"),
            SimpleNamespace(status="error", route=None),
            SimpleNamespace(status="completed", route="database"),
        ]) as router:
            predictions = evaluate_routes.run_router(questions, object(), object())
        self.assertEqual(predictions, {
            "db_revenue": None, "db_margin": None, "db_historical_availability_unknown": "database",
        })
        for question, call in zip(questions, router.call_args_list):
            request = call.args[0]
            self.assertIsInstance(request, GroupAInput)
            self.assertEqual(request, question.request)

    def test_live_cli_requires_three_route_config(self):
        path = evaluate_routes.ROOT / "config.json"
        stderr = io.StringIO()
        with patch("evaluate_routes.route_group_a") as router, redirect_stderr(stderr):
            code = evaluate_routes.main(["--live", "--config", str(path)])
        self.assertEqual(code, 1)
        router.assert_not_called()
        self.assertIn("source_routing", stderr.getvalue())

    def test_live_cli_requires_typesafe_key_for_default_jev(self):
        stderr = io.StringIO()
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test", "TYPESAFE_API_KEY": ""}),
              patch("evaluate_routes.load_dotenv"), patch("evaluate_routes.route_group_a") as router,
              redirect_stderr(stderr)):
            code = evaluate_routes.main(["--live"])
        self.assertEqual(code, 1)
        router.assert_not_called()
        self.assertIn("TYPESAFE_API_KEY", stderr.getvalue())

    def test_live_cli_supports_openai_plan_with_only_openai_key(self):
        questions = evaluate_routes.load_questions(evaluate_routes.DEFAULT_DATASET)
        responses = [SimpleNamespace(status="completed", route=item.gold_route) for item in questions]
        config = json.loads((evaluate_routes.ROOT / "config.json").read_text(encoding="utf-8"))
        config["source_routing"] = {"model": "gpt-6-luna", "reasoning_effort": "low"}
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test", "TYPESAFE_API_KEY": ""}),
                  patch("evaluate_routes.load_dotenv"),
                  patch("evaluate_routes.route_group_a", side_effect=responses) as router,
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                code = evaluate_routes.main(["--live", "--config", str(path)])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(router.call_count, len(questions))
        self.assertEqual(json.loads(stdout.getvalue())["accuracy"], 1)


if __name__ == "__main__":
    unittest.main()
