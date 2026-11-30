"""來源分流按需求及原文限定條件交接的離線測試。"""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import Mock

import httpx
import httpx2
from openai import OpenAI
from pydantic import ValidationError
from typesafe_sdk import RetryPolicy, TypeSafeClient

from database_catalog import load_catalog
from database_routing import plan_jev_sources
from group_a import AgentDispatcher, GroupARouter, GroupASystem
from models import PipelineConfig, SourceQuestionExcerpts, SourceRequirements
from telemetry import CallRecorder
from test_pipeline import ROOT, openai_response
from test_source_routing import choice_answer


RATIO_QUESTION = (
    "請用資料庫裡台積電 2025 年度合併資產負債表的應收帳款淨額當分母，"
    "計算同年度財報附註揭露的最大客戶應收帳款占比。"
)
DENOMINATOR = {
    "question": "應收帳款淨額", "role": "denominator",
    "context_fragments": ["資料庫裡", "台積電 2025 年度合併資產負債表"],
}
NUMERATOR = {
    "question": "最大客戶應收帳款", "role": "numerator",
    "context_fragments": ["台積電", "同年度財報附註"],
}
INVENTORY = "合併存貨淨額是多少？"


def requirement_spans(original, requirements):
    def span(fragment):
        start = original.index(fragment)
        return {"start": start, "end": start + len(fragment) - 1}

    return [{
        "question": span(item["question"]), "role": item["role"],
        "context_fragments": [span(fragment) for fragment in item["context_fragments"]],
    } for item in requirements]


class RoutingRequirementsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = load_catalog(ROOT / "database/2025q4_accounting_items.md")
        cls.config = PipelineConfig.model_validate_json(
            (ROOT / "group_a_config.json").read_text(encoding="utf-8"),
        )

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.openai_requests = []
        self.jev_requests = []

    def jev_client(self, sources):
        def respond(request):
            self.jev_requests.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "model": "jev-1.13.0",
                "answers": {f"subquestion_{i}": choice_answer(source) for i, source in enumerate(sources, start=1)},
                "usage": {"input_tokens": 100, "output_tokens": 20},
            })

        return self.stack.enter_context(TypeSafeClient(
            api_key="offline-test", retry=RetryPolicy(max_retries=0), transport=httpx2.MockTransport(respond),
        ))

    def router(self, subquestions, sources, *, corrected_spans=None, repair_refusal=False):
        def respond(request):
            body = json.loads(request.content)
            self.openai_requests.append(body)
            name = body["text"]["format"]["name"]
            payloads = {
                "ContextRequirements": {
                    "year_scope": "missing", "company_scope": "missing",
                    "year_evidence": None, "company_evidence": None, "reason": "原題需要公司及年度。",
                },
                "QuestionTemplate": {"Time": None, "Concept": None, "Filter": None, "Logic": None},
                "StatusResult": {"status": "no_rewrite", "Context_Gap": "原題清楚。"},
                "SourceRequirements": {"subquestions": subquestions},
                "SourceRequirementSpans": {"subquestions": corrected_spans},
            }
            return httpx.Response(200, json=openai_response(
                payloads[name], model=body["model"], refusal=repair_refusal and name == "SourceRequirementSpans",
            ))

        openai = self.stack.enter_context(OpenAI(
            api_key="offline-test", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        ))
        return GroupARouter(self.config, self.catalog, openai, self.jev_client(sources))

    def extraction_requests(self):
        return [
            request for request in self.openai_requests
            if request["text"]["format"]["name"] in ("SourceRequirements", "SourceRequirementSpans")
        ]

    def test_mixed_ratio_jev_targets_and_agents_get_their_own_roles_and_source_context(self):
        requirements = [DENOMINATOR, NUMERATOR]
        database = Mock(return_value={"status": "completed", "answer": {"net_receivables": 500}})
        full_report = Mock(return_value={"status": "completed", "answer": {"customer_receivables": 100}})
        system = GroupASystem(
            self.router(requirements, ["database", "full_report"]),
            AgentDispatcher(database_agent=database, full_report_agent=full_report),
        )
        execution = system.run(RATIO_QUESTION)
        result = execution.routing

        self.assertEqual(execution.status, "completed")
        self.assertEqual(result.route, "both")
        self.assertEqual(result.pipeline_version, "group_a_jev_source_routing_v3_1")
        self.assertEqual([(part.question, part.source) for part in result.source_plan.subquestions], [
            (DENOMINATOR["question"], "database"), (NUMERATOR["question"], "full_report"),
        ])
        self.assertEqual(len(self.jev_requests), 1)
        payload = self.jev_requests[0]
        self.assertEqual(payload["state"]["original_question"], RATIO_QUESTION)
        self.assertEqual(payload["state"]["source_requirements"], {
            "subquestion_1": DENOMINATOR, "subquestion_2": NUMERATOR,
        })
        choices = payload["questions"]
        self.assertEqual(set(choices), {"subquestion_1", "subquestion_2"})
        for name, choice in choices.items():
            instructions = choice["instructions"]
            self.assertEqual(instructions["target_requirement"], name)
            self.assertEqual(set(instructions), {"task", "target_requirement"})
        for handler, requirement in ((database, DENOMINATOR), (full_report, NUMERATOR)):
            handler.assert_called_once()
            request = handler.call_args.args[0]
            self.assertEqual([item.model_dump() for item in request.requirements], [requirement])
            self.assertEqual([part.question for part in request.subquestions], [requirement["question"]])

    def test_shared_note_and_independent_account_keep_separate_targets(self):
        original = "依附註地區別營收表，計算北美洲營收占表列合計的比例。另列出全公司的營業利益。"
        shared = ["附註地區別營收表"]
        requirements = [
            {"question": "北美洲營收", "role": "numerator", "context_fragments": shared},
            {"question": "表列合計", "role": "denominator", "context_fragments": shared},
            {"question": "全公司的營業利益", "role": "value", "context_fragments": []},
        ]
        sources = ["full_report", "full_report", "database"]
        result = self.router(requirements, sources).route(original)

        self.assertEqual(result.route, "both")
        self.assertEqual([part.source for part in result.source_plan.subquestions], sources)
        self.assertEqual(len(self.jev_requests), 1)
        payload = self.jev_requests[0]
        for index, requirement in enumerate(requirements, start=1):
            choice = payload["questions"][f"subquestion_{index}"]
            key = choice["instructions"]["target_requirement"]
            self.assertEqual(payload["state"]["source_requirements"][key], requirement)

    def test_adjacent_periods_for_same_metric_reach_jev_and_agent_as_full_question(self):
        original = "請比較台積電 2023 年與 2024 年的合併營業收入。"
        requirements = [
            {"question": year, "role": "value", "context_fragments": ["台積電", "合併營業收入"]}
            for year in ("2023 年", "2024 年")
        ]
        database = Mock(return_value={"status": "completed", "answer": "已比較兩個年度的營收。"})
        full_report = Mock()
        system = GroupASystem(
            self.router(requirements, ["database"]),
            AgentDispatcher(database_agent=database, full_report_agent=full_report),
        )
        result = system.run(original)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.routing.route, "database")
        self.assertEqual(len(self.extraction_requests()), 1)
        self.assertEqual(len(self.jev_requests), 1)
        expected = {"question": original, "role": "value", "context_fragments": []}
        payload = self.jev_requests[0]
        self.assertEqual(payload["state"]["source_requirements"], {"subquestion_1": expected})
        self.assertEqual(set(payload["questions"]), {"subquestion_1"})
        self.assertEqual(result.routing.source_requirements.model_dump(), {"subquestions": [expected]})
        database.assert_called_once()
        request = database.call_args.args[0]
        self.assertEqual([part.question for part in request.subquestions], [original])
        self.assertEqual([item.model_dump() for item in request.requirements], [expected])
        full_report.assert_not_called()

    def test_periods_with_separately_specified_sources_stay_separate(self):
        requirements = [
            {"question": year, "role": "value", "context_fragments": ["營業收入"]}
            for year in ("2023 年", "2024 年")
        ]
        questions = (
            "請比較資料庫中的 2023 年營業收入和財報附註中的 2024 年營業收入。",
            "比較 2023 年與 2024 年營業收入，前者使用資料庫，後者依財報附註。",
        )
        for original in questions:
            with self.subTest(question=original):
                database = Mock(return_value={"status": "completed", "answer": 120})
                full_report = Mock(return_value={"status": "completed", "answer": 150})
                system = GroupASystem(
                    self.router(requirements, ["database", "full_report"]),
                    AgentDispatcher(database_agent=database, full_report_agent=full_report),
                )
                before = len(self.jev_requests)
                result = system.run(original)

                self.assertEqual(result.status, "completed")
                self.assertEqual(result.routing.route, "both")
                self.assertEqual(len(self.jev_requests), before + 1)
                payload = self.jev_requests[-1]
                self.assertEqual(payload["state"]["source_requirements"], {
                    "subquestion_1": requirements[0], "subquestion_2": requirements[1],
                })
                self.assertEqual(set(payload["questions"]), {"subquestion_1", "subquestion_2"})
                for handler, expected in zip((database, full_report), requirements, strict=True):
                    handler.assert_called_once()
                    request = handler.call_args.args[0]
                    self.assertEqual([item.model_dump() for item in request.requirements], [expected])

    def test_period_coalescing_preserves_other_roles_and_contexts(self):
        first = {"question": "2023", "role": "value", "context_fragments": ["營業收入"]}
        second = {**first, "question": "2024"}
        english_parts = [{**item, "context_fragments": ["operating revenue"]} for item in (first, second)]
        cases = {
            "distinct_scopes": (
                "比較 2023 年與 2024 年營業收入，前者採合併資料，後者採個體資料。",
                [{**first, "context_fragments": ["營業收入", "合併資料"]},
                 {**second, "context_fragments": ["營業收入", "個體資料"]}],
            ),
            "ratio_operands": (
                "求 2023 年與 2024 年的營業收入比率，前者為分子，後者為分母。",
                [{**first, "role": "numerator"}, {**second, "role": "denominator"}],
            ),
            "quantities_instead_of_periods": (
                "比較營業收入為 2023 與 2024 仟元的交易筆數。",
                [first, second],
            ),
            "additional_independent_requirement": (
                "比較台積電 2023 年與 2024 年的營業收入，另提供營業毛利率。",
                [{**item, "context_fragments": ["台積電"]}
                 for item in (first, second, {**first, "question": "營業毛利率"})],
            ),
            "relative_period_references": (
                "比較 2023 年與 2024 年營業收入，前一年採公布數，後一年採重編數。",
                [first, second],
            ),
            "distributed_conditions": (
                "比較 2023 年與 2024 年營業收入，分別按公布數與重編數計。",
                [first, second],
            ),
            "respectively": (
                "Compare operating revenue for FY 2023 and FY 2024 on original and restated bases, respectively.",
                english_parts,
            ),
            "former_and_latter": (
                "Compare operating revenue for FY 2023 and FY 2024. Use original values for the former and "
                "restated values for the latter.",
                english_parts,
            ),
        }
        for name, (original, parts) in cases.items():
            with self.subTest(name=name):
                requirements = SourceRequirements.model_validate({"subquestions": parts})
                self.assertEqual(requirements.ungrounded_fragments(original), [])
                self.assertEqual(requirements.coalesce_period_values(original).model_dump(), {"subquestions": parts})

    def test_period_coalescing_cannot_hide_ungrounded_fragments(self):
        original = "比較 2023 年與 2024 年的合併營業收入。"
        parts = [
            {"question": year, "role": "value", "context_fragments": ["個體營業收入"]}
            for year in ("2023 年", "2024 年")
        ]
        requirements = SourceRequirements.model_validate({"subquestions": parts})
        self.assertEqual(requirements.coalesce_period_values(original).model_dump(), {"subquestions": parts})

        database = Mock()
        system = GroupASystem(
            self.router(parts, ["database"], repair_refusal=True),
            AgentDispatcher(database_agent=database),
        )
        result = system.run(original)

        self.assertEqual(result.status, "routing_error")
        self.assertEqual(result.routing.error_stage, "source_routing")
        requests = self.extraction_requests()
        self.assertEqual([request["text"]["format"]["name"] for request in requests], [
            "SourceRequirements", "SourceRequirementSpans",
        ])
        correction = json.loads(requests[-1]["input"][-1]["content"].rsplit("\n", 1)[-1])
        self.assertIn("個體營業收入", correction["invalid_fragments"])
        self.assertEqual(self.jev_requests, [])
        database.assert_not_called()

    def test_ungrounded_question_or_context_is_corrected_once_before_jev(self):
        ungrounded = {
            **NUMERATOR, "question": "最大客戶的應收款項", "context_fragments": ["2026 年度財報附註"],
        }
        corrected = requirement_spans(RATIO_QUESTION, [DENOMINATOR, NUMERATOR])
        result = self.router(
            [DENOMINATOR, ungrounded], ["database", "full_report"], corrected_spans=corrected,
        ).route(RATIO_QUESTION)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.route, "both")
        self.assertEqual(result.source_requirements.model_dump(), {"subquestions": [DENOMINATOR, NUMERATOR]})
        requests = self.extraction_requests()
        self.assertEqual([request["text"]["format"]["name"] for request in requests], [
            "SourceRequirements", "SourceRequirementSpans",
        ])
        correction_input = json.loads(requests[-1]["input"][-1]["content"].rsplit("\n", 1)[-1])
        self.assertEqual(correction_input["original_question"], RATIO_QUESTION)
        self.assertEqual(correction_input["invalid_fragments"], [
            ungrounded["question"], *ungrounded["context_fragments"],
        ])
        self.assertEqual(correction_input["indexed_characters"], [
            [index, character] for index, character in enumerate(RATIO_QUESTION)
        ])
        self.assertEqual(len(self.jev_requests), 1)
        numerator = self.jev_requests[0]["state"]["source_requirements"]["subquestion_2"]
        self.assertEqual(numerator, NUMERATOR)

    def test_duplicate_extraction_targets_can_be_repaired_with_spans(self):
        corrected = requirement_spans(RATIO_QUESTION, [DENOMINATOR, NUMERATOR])
        result = self.router(
            [DENOMINATOR, DENOMINATOR], ["database", "full_report"], corrected_spans=corrected,
        ).route(RATIO_QUESTION)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.route, "both")
        self.assertEqual(result.source_requirements.model_dump(), {"subquestions": [DENOMINATOR, NUMERATOR]})
        self.assertEqual([request["text"]["format"]["name"] for request in self.extraction_requests()], [
            "SourceRequirements", "SourceRequirementSpans",
        ])
        self.assertEqual(len(self.jev_requests), 1)

    def test_refused_or_invalid_span_repair_stops_before_jev(self):
        ungrounded = {**NUMERATOR, "context_fragments": ["2026 年度財報附註"]}
        denominator, numerator = requirement_spans(RATIO_QUESTION, [DENOMINATOR, NUMERATOR])
        cases = {
            "refused": ([denominator, numerator], True),
            "out_of_bounds": ([denominator, {**numerator, "question": {
                "start": 0, "end": len(RATIO_QUESTION),
            }}], False),
            "reversed": ([denominator, {**numerator, "context_fragments": [{"start": 2, "end": 1}]}], False),
        }
        for case, (repair, refused) in cases.items():
            with self.subTest(case=case):
                before = len(self.extraction_requests())
                database = Mock()
                full_report = Mock()
                system = GroupASystem(
                    self.router(
                        [DENOMINATOR, ungrounded], ["database", "full_report"],
                        corrected_spans=repair, repair_refusal=refused,
                    ),
                    AgentDispatcher(database_agent=database, full_report_agent=full_report),
                )
                execution = system.run(RATIO_QUESTION)

                self.assertEqual(execution.status, "routing_error")
                self.assertEqual(execution.routing.error_stage, "source_routing")
                self.assertIsNone(execution.routing.route)
                requests = self.extraction_requests()[before:]
                self.assertEqual([request["text"]["format"]["name"] for request in requests], [
                    "SourceRequirements", "SourceRequirementSpans",
                ])
                database.assert_not_called()
                full_report.assert_not_called()
        self.assertEqual(self.jev_requests, [])

    def test_requirement_schema_rejects_blank_or_duplicate_scope_fragments(self):
        for fragments in ([" "], ["台積電", "台積電"]):
            with self.subTest(fragments=fragments), self.assertRaises(ValidationError):
                SourceRequirements.model_validate({
                    "subquestions": [{**NUMERATOR, "context_fragments": fragments}],
                })

    def test_legacy_excerpt_can_still_be_classified_directly(self):
        state = {key: INVENTORY for key in ("original_question", "contextual_question", "question_used")}
        plan = plan_jev_sources(
            self.jev_client(["database"]), "jev-latest", state, self.catalog,
            SourceQuestionExcerpts(subquestions=[INVENTORY]), CallRecorder(),
        )

        self.assertEqual(plan.route, "database")
        self.assertEqual(plan.subquestions[0].question, INVENTORY)
        self.assertEqual(self.jev_requests[0]["state"]["source_requirements"]["subquestion_1"], {
            "question": INVENTORY, "role": "value", "context_fragments": [],
        })

    def test_missing_lookup_company_preserves_source_route_and_waits_before_agent(self):
        database = Mock()
        full_report = Mock()
        system = GroupASystem(
            self.router([{"question": INVENTORY, "role": "value", "context_fragments": []}], ["database"]),
            AgentDispatcher(database_agent=database, full_report_agent=full_report),
        )
        result = system.run({"original_question": INVENTORY, "latest_year": 2025})

        self.assertEqual(result.routing.route, "database")
        self.assertEqual(result.routing.context_resolution.error_type, "MissingContextParameters")
        self.assertEqual(result.status, "clarification")
        self.assertIn("公司", result.reason)
        self.assertEqual(len(self.jev_requests), 1)
        database.assert_not_called()
        full_report.assert_not_called()

    def test_database_clarification_does_not_trigger_report_fallback(self):
        database = Mock(return_value={"status": "clarification", "reason": "請提供公司。"})
        full_report = Mock()
        system = GroupASystem(
            self.router([{"question": INVENTORY, "role": "value", "context_fragments": []}], ["database"]),
            AgentDispatcher(database_agent=database, full_report_agent=full_report),
        )
        result = system.run(INVENTORY)

        self.assertEqual(result.routing.route, "database")
        self.assertEqual(result.status, "clarification")
        self.assertIn("公司", result.reason)
        self.assertEqual([(attempt.route, attempt.response.status) for attempt in result.attempts], [
            ("database", "clarification"),
        ])
        database.assert_called_once()
        full_report.assert_not_called()

    def test_database_clarification_keeps_independent_report_subtask(self):
        database = Mock(return_value={"status": "clarification", "reason": "請確認資料庫的合併口徑。"})
        full_report = Mock(return_value={"status": "completed", "answer": {"receivable": 123}})
        system = GroupASystem(
            self.router([DENOMINATOR, NUMERATOR], ["database", "full_report"]),
            AgentDispatcher(database_agent=database, full_report_agent=full_report),
        )
        result = system.run(RATIO_QUESTION)

        self.assertEqual(result.routing.route, "both")
        self.assertEqual(result.status, "clarification")
        self.assertIn("合併口徑", result.reason)
        full_report.assert_called_once()
        request = full_report.call_args.args[0]
        self.assertEqual([part.question for part in request.subquestions], [NUMERATOR["question"]])
        self.assertEqual(request.previous_attempts, [])
        self.assertEqual(result.attempts[-1].response.answer, {"receivable": 123})
