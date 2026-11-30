"""正式 A 組來源分流與子題交接的離線整合測試。"""

import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import httpx
import httpx2
from openai import OpenAI
from typesafe_sdk import RetryPolicy, TypeSafeClient

import route_question
from database_catalog import load_catalog
from router import AgentDispatcher, GroupARouter, GroupASystem, route_group_a
from models import PipelineConfig
from telemetry import CallRecorder
from test_pipeline import ROOT, openai_response


NUMERIC = "營收是多少？"
REPORT = "年報揭露哪些主要營運風險？"
NOTE_NUMERIC = "附註揭露兩大客戶各占營收多少？"
MARKET_PRICE = "今日收盤價是多少？"
AMBIGUOUS = "這個指標是多少？"
QUESTION = f"{NUMERIC}{REPORT}"
FRONTEND_REQUEST = {"original_question": QUESTION, "latest_year": 2025, "current_company": "台積電"}
CONTEXTUAL_QUESTION = f"{QUESTION}\n（系統補入查詢條件：年度：2025年；公司：台積電）"
SOURCES = {"database", "full_report", "clarification", "unsupported"}


def subquestion(question, source):
    return {"question": question, "source": source, "reason": "此來源涵蓋該子題所需資料。"}


def choice_answer(source):
    return {
        "type": "choice", "choice": source, "confidence": 0.8,
        "probabilities": {label: 0.85 if label == source else 0.05 for label in SOURCES},
    }


class SourceRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = load_catalog(ROOT / "database/2025q4_accounting_items.md")
        cls.config = PipelineConfig.model_validate_json(
            (ROOT / "router_config.json").read_text(encoding="utf-8"),
        )

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.openai_requests = []
        self.jev_requests = []

    def openai_client(self, subquestions, *, planner_refusal=False):
        def handle_request(request):
            body = json.loads(request.content)
            self.openai_requests.append(body)
            name = body["text"]["format"]["name"]
            payloads = {
                "ContextRequirements": {
                    "year_scope": "missing", "company_scope": "missing",
                    "year_evidence": None, "company_evidence": None, "reason": "題目未指定年度與公司。",
                },
                "QuestionTemplate": {"Time": None, "Concept": None, "Filter": None, "Logic": None},
                "StatusResult": {"status": "no_rewrite", "Context_Gap": "原題可直接分流。"},
                "SourceRequirements": {"subquestions": [
                    {"question": part["question"], "role": "value", "context_fragments": []}
                    for part in subquestions
                ]},
                "SourceRequirementSpans": {"subquestions": []},
                "SourceRoutingPlan": {"subquestions": subquestions},
            }
            return httpx.Response(200, json=openai_response(
                payloads[name], model=body["model"], refusal=planner_refusal and name == "SourceRequirements",
            ))

        return self.stack.enter_context(OpenAI(
            api_key="offline-test", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handle_request)),
        ))

    def jev_client(self, subquestions, *, answers=None):
        def handle_request(request):
            self.jev_requests.append(json.loads(request.content))
            default_answers = {
                f"subquestion_{index}": choice_answer(part["source"])
                for index, part in enumerate(subquestions, start=1)
            }
            return httpx2.Response(200, json={
                "model": "jev-1.13.0", "answers": default_answers if answers is None else answers,
                "usage": {"input_tokens": 100, "output_tokens": 20},
            })

        return self.stack.enter_context(TypeSafeClient(
            api_key="offline-test", retry=RetryPolicy(max_retries=0), transport=httpx2.MockTransport(handle_request),
        ))

    def system(self, subquestions, *, database_agent=None, full_report_agent=None,
               planner_refusal=False, answers=None):
        client = self.openai_client(subquestions, planner_refusal=planner_refusal)
        jev = self.jev_client(subquestions, answers=answers)
        return GroupASystem(
            GroupARouter(self.config, self.catalog, client, jev),
            AgentDispatcher(database_agent=database_agent, full_report_agent=full_report_agent),
        )

    def assert_source_plan(self, result, planned):
        self.assertEqual(
            [(part.question, part.source) for part in result.routing.source_plan.subquestions],
            [(part["question"], part["source"]) for part in planned],
        )
        self.assertTrue(all(part.reason.strip() for part in result.routing.source_plan.subquestions))

    def test_default_cli_outputs_mixed_jev_plan(self):
        planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
        openai = self.openai_client(planned)
        jev = self.jev_client(planned)
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline-openai", "TYPESAFE_API_KEY": "offline-jev"}),
              patch("router.OpenAI", return_value=openai), patch("router.TypeSafeClient", return_value=jev),
              redirect_stdout(StringIO()) as stdout):
            code = route_question.main([QUESTION])

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["pipeline_version"], "group_a_jev_source_routing_v3_1")
        self.assertEqual(payload["route"], "both")
        self.assertEqual(
            [(part["question"], part["source"]) for part in payload["source_plan"]["subquestions"]],
            [(NUMERIC, "database"), (REPORT, "full_report")],
        )
        self.assertEqual(len(self.jev_requests), 1)

    def test_default_cli_requires_jev_credentials(self):
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline-openai", "TYPESAFE_API_KEY": ""}),
              patch("router.OpenAI") as openai, patch("router.TypeSafeClient") as jev,
              redirect_stderr(StringIO()) as stderr):
            code = route_question.main([QUESTION])

        self.assertEqual(code, 1)
        self.assertTrue(stderr.getvalue().strip())
        openai.assert_not_called()
        jev.assert_not_called()

    def test_openai_source_config_still_runs_without_jev_credentials(self):
        config = PipelineConfig.model_validate({
            **self.config.model_dump(), "source_routing": {"model": "gpt-6-luna", "reasoning_effort": "low"},
        })
        planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
        client = self.openai_client(planned)
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline-openai", "TYPESAFE_API_KEY": ""}),
              patch("router.OpenAI", return_value=client), patch("router.TypeSafeClient") as jev):
            result = route_group_a(QUESTION, self.catalog, config)

        self.assertEqual(result.route, "both")
        self.assertEqual(result.source_plan.model_dump(), {"subquestions": planned})
        jev.assert_not_called()

    def test_single_source_calls_only_the_planned_agent_and_returns_its_answer(self):
        cases = [
            (NUMERIC, "database", 0),
            (NOTE_NUMERIC, "full_report", "兩大客戶各占 10% 與 5%"),
        ]
        for question, source, answer in cases:
            with self.subTest(source=source):
                database = Mock(return_value={"status": "completed", "answer": answer})
                full_report = Mock(return_value={"status": "completed", "answer": answer})
                handlers = {"database": database, "full_report": full_report}
                planned = subquestion(question, source)
                result = self.system(
                    [planned], database_agent=database, full_report_agent=full_report,
                ).run(question)

                self.assertEqual(result.routing.route, source)
                self.assert_source_plan(result, [planned])
                self.assertEqual(result.final_route, source)
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.answer, answer)
                for agent_source, handler in handlers.items():
                    if agent_source == source:
                        handler.assert_called_once()
                        request = handler.call_args.args[0]
                        self.assertEqual([part.question for part in request.subquestions], [question])
                    else:
                        handler.assert_not_called()
        self.assertEqual(len(self.jev_requests), len(cases))

    def test_single_database_plan_preserves_answer_after_report_fallback(self):
        database = Mock(return_value={"status": "insufficient_data", "reason": "資料尚未匯入。"})
        full_report = Mock(return_value={"status": "completed", "answer": 0})
        result = self.system(
            [subquestion(NUMERIC, "database")], database_agent=database, full_report_agent=full_report,
        ).run(NUMERIC)

        database.assert_called_once()
        full_report.assert_called_once()
        self.assertEqual(result.routing.route, "database")
        self.assertEqual(result.final_route, "full_report")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.answer, 0)
        self.assertEqual([part.question for part in full_report.call_args.args[0].subquestions], [NUMERIC])

    def test_mixed_plan_preserves_context_and_keeps_answers_separate(self):
        database = Mock(return_value={"status": "completed", "answer": {"revenue": 900}})
        full_report = Mock(return_value={"status": "completed", "answer": {"risk": "供應鏈中斷"}})
        planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
        recorder = CallRecorder()
        result = self.system(planned, database_agent=database, full_report_agent=full_report).run(
            FRONTEND_REQUEST, recorder,
        )

        self.assertEqual(result.routing.route, "both")
        self.assert_source_plan(result, planned)
        self.assertEqual(result.final_route, "both")
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.answer)
        self.assertEqual({attempt.route: attempt.response.answer for attempt in result.attempts}, {
            "database": {"revenue": 900}, "full_report": {"risk": "供應鏈中斷"},
        })
        for handler, question in ((database, NUMERIC), (full_report, REPORT)):
            handler.assert_called_once()
            request = handler.call_args.args[0]
            self.assertEqual([part.question for part in request.subquestions], [question])
            self.assertEqual(request.original_question, QUESTION)
            self.assertEqual(request.contextual_question, CONTEXTUAL_QUESTION)
            self.assertEqual(request.question_used, CONTEXTUAL_QUESTION)
            self.assertEqual(request.applied_year, 2025)
            self.assertEqual(request.applied_company, "台積電")
        openai_stages = [request["text"]["format"]["name"] for request in self.openai_requests]
        self.assertEqual(openai_stages.count("SourceRequirements"), 1)
        self.assertNotIn("SourceRoutingPlan", openai_stages)
        extract_request = self.openai_requests[openai_stages.index("SourceRequirements")]
        payload = json.loads(extract_request["input"][-1]["content"].rsplit("\n", 1)[-1])
        self.assertEqual(payload["original_question"], QUESTION)
        jev_calls = [call for call in recorder.calls if call["step"] == "jev_source_routing"]
        self.assertEqual(len(jev_calls), 1)
        self.assertEqual(jev_calls[0]["choices"], {
            "subquestion_1": choice_answer("database"), "subquestion_2": choice_answer("full_report"),
        })
        self.assertEqual(len(self.jev_requests), 1)
        jev_payload = self.jev_requests[0]
        self.assertEqual(jev_payload["model"], "jev-latest")
        self.assertEqual(jev_payload["state"]["original_question"], QUESTION)
        self.assertEqual(jev_payload["state"]["contextual_question"], CONTEXTUAL_QUESTION)
        self.assertEqual(jev_payload["state"]["question_used"], CONTEXTUAL_QUESTION)
        self.assertIn("statements", jev_payload["state"]["database_catalog"])
        self.assertTrue(jev_payload["state"]["source_selection_policy"].strip())
        self.assertEqual(set(jev_payload["questions"]), {"subquestion_1", "subquestion_2"})
        for index, question in enumerate((NUMERIC, REPORT), start=1):
            name = f"subquestion_{index}"
            choice = jev_payload["questions"][name]
            self.assertEqual(choice["type"], "choice")
            self.assertEqual(choice["instructions"]["target_requirement"], name)
            self.assertEqual(jev_payload["state"]["source_requirements"][name], {
                "question": question, "role": "value", "context_fragments": [],
            })
            self.assertTrue(choice["instructions"]["task"].strip())
            self.assertEqual(set(choice["criteria"]), SOURCES)

    def test_mixed_database_insufficiency_transfers_its_subquestion_in_the_only_report_call(self):
        for database_status in ("needs_full_report", "insufficient_data"):
            with self.subTest(database_status=database_status):
                database = Mock(return_value={"status": database_status, "reason": "缺少該年度資料。"})
                full_report = Mock(return_value={"status": "completed", "answer": "財報補足兩項資料。"})
                planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
                result = self.system(
                    planned, database_agent=database, full_report_agent=full_report,
                ).run(QUESTION)

                database.assert_called_once()
                full_report.assert_called_once()
                request = full_report.call_args.args[0]
                self.assertCountEqual([part.question for part in request.subquestions], [NUMERIC, REPORT])
                self.assertEqual(len(request.previous_attempts), 1)
                self.assertEqual(request.previous_attempts[0].route, "database")
                self.assertEqual(request.previous_attempts[0].response.status, database_status)
                self.assertEqual(request.previous_attempts[0].subquestions, [NUMERIC])
                self.assertEqual(result.routing.route, "both")
                self.assertEqual(result.status, "completed")
                self.assertEqual([attempt.route for attempt in result.attempts], ["database", "full_report"])
                self.assertEqual([attempt.subquestions for attempt in result.attempts], [[NUMERIC], [NUMERIC, REPORT]])

    def test_mixed_database_error_preserves_report_answer_without_transferring_database_work(self):
        database = Mock(side_effect=TimeoutError("private service message"))
        full_report = Mock(return_value={"status": "completed", "answer": "營運風險。"})
        planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
        result = self.system(planned, database_agent=database, full_report_agent=full_report).run(QUESTION)

        full_report.assert_called_once()
        self.assertEqual([part.question for part in full_report.call_args.args[0].subquestions], [REPORT])
        responses = {attempt.route: attempt.response for attempt in result.attempts}
        self.assertEqual(responses["database"].status, "error")
        self.assertEqual(responses["full_report"].answer, "營運風險。")
        self.assertEqual(result.status, "agent_error")
        self.assertNotIn("private service message", result.model_dump_json())

    def test_mixed_unavailable_agent_keeps_the_other_agent_result(self):
        planned = [subquestion(NUMERIC, "database"), subquestion(REPORT, "full_report")]
        for source in ("database", "full_report"):
            with self.subTest(available_source=source):
                available = Mock(return_value={"status": "completed", "answer": "已查到該子題。"})
                result = self.system(planned, **{f"{source}_agent": available}).run(QUESTION)

                available.assert_called_once()
                self.assertEqual(result.routing.route, "both")
                self.assertEqual(result.status, "awaiting_agent")
                self.assertEqual([(attempt.route, attempt.response.answer) for attempt in result.attempts], [
                    (source, "已查到該子題。"),
                ])

    def test_blocked_subquestion_stops_dispatch_and_prioritizes_clarification(self):
        cases = [
            ([subquestion(MARKET_PRICE, "unsupported")], "unsupported"),
            ([subquestion(MARKET_PRICE, "unsupported"), subquestion(AMBIGUOUS, "clarification")], "clarification"),
        ]
        for blocked, expected in cases:
            with self.subTest(expected_route=expected):
                database = Mock()
                full_report = Mock()
                planned = [subquestion(NUMERIC, "database"), *blocked]
                question = "".join(part["question"] for part in planned)
                result = self.system(
                    planned, database_agent=database, full_report_agent=full_report,
                ).run(question)

                self.assertEqual(result.routing.route, expected)
                self.assertEqual(result.status, expected)
                self.assert_source_plan(result, planned)
                self.assertEqual(result.attempts, [])
                database.assert_not_called()
                full_report.assert_not_called()

    def test_required_frontend_parameter_missing_returns_clarification(self):
        database = Mock()
        full_report = Mock()
        result = self.system([subquestion(NUMERIC, "database")], database_agent=database, full_report_agent=full_report).run({
            "original_question": NUMERIC, "latest_year": 2025,
        })

        self.assertEqual(result.status, "clarification")
        self.assertEqual(result.routing.route, "database")
        self.assertEqual(result.routing.context_resolution.error_type, "MissingContextParameters")
        self.assertIn("公司", result.reason)
        self.assertEqual(len(self.jev_requests), 1)
        database.assert_not_called()
        full_report.assert_not_called()

    def test_extraction_refusal_or_invalid_subquestion_stops_before_jev(self):
        cases = [
            ([], False),
            ([subquestion(NUMERIC, "database"), subquestion(NUMERIC, "full_report")], False),
            ([subquestion("2024年的營收是多少？", "database")], False),
            ([subquestion(NUMERIC, "database")], True),
        ]
        for planned, refused in cases:
            with self.subTest(planned=planned, refused=refused):
                before = len(self.openai_requests)
                database = Mock()
                full_report = Mock()
                result = self.system(
                    planned, database_agent=database, full_report_agent=full_report, planner_refusal=refused,
                ).run(NUMERIC)

                self.assertEqual(result.status, "routing_error")
                self.assertEqual(result.routing.error_stage, "source_routing")
                self.assertIsNone(result.routing.route)
                self.assertEqual(result.attempts, [])
                names = [request["text"]["format"]["name"] for request in self.openai_requests[before:]]
                self.assertEqual(names.count("SourceRequirementSpans"), 0 if refused else 1)
                database.assert_not_called()
                full_report.assert_not_called()
        self.assertEqual(self.jev_requests, [])

    def test_invalid_jev_choices_stop_dispatch(self):
        database = Mock()
        full_report = Mock()
        planned = [subquestion(NUMERIC, "database")]
        valid_choice = choice_answer("database")
        cases = {
            "missing": {},
            "unexpected_id": {"subquestion_1": valid_choice, "subquestion_2": valid_choice},
            "unknown_choice": {"subquestion_1": {**valid_choice, "choice": "other"}},
            "wrong_type": {"subquestion_1": {"type": "noul", "noul": 0.9}},
            "incomplete_probabilities": {"subquestion_1": {**valid_choice, "probabilities": {"database": 1.0}}},
            "invalid_confidence": {"subquestion_1": {**valid_choice, "confidence": 1.1}},
            "invalid_probability": {"subquestion_1": {
                **valid_choice, "probabilities": {**valid_choice["probabilities"], "database": -0.1},
            }},
        }
        for reason, answers in cases.items():
            with self.subTest(reason=reason):
                result = self.system(
                    planned, database_agent=database, full_report_agent=full_report, answers=answers,
                ).run(NUMERIC)

                self.assertEqual(result.status, "routing_error")
                self.assertEqual(result.routing.error_stage, "source_routing")
                self.assertIsNone(result.routing.route)
                self.assertEqual(result.attempts, [])
        self.assertEqual(len(self.jev_requests), len(cases))
        database.assert_not_called()
        full_report.assert_not_called()
