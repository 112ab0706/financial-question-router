"""專題 A 組入口：保護問題原意、規劃資料來源、調用外部 agent。"""

import os
from collections.abc import Callable
from contextlib import ExitStack

from openai import OpenAI
from pydantic import ValidationError
from typesafe_sdk import RetryPolicy, TypeSafeClient

import prompts
from database_catalog import DatabaseCatalog
from database_routing import JevDatabaseQuestionRouter, plan_jev_sources
from models import (
    AgentAttempt, AgentRequest, AgentResponse, AgentRoute, GroupAExecutionResult, GroupAInput, GroupARoutingResult,
    JevSourceRoutingStep, OpenAIStep, PipelineConfig, PreparedQuestion, SourceRequirements, SourceRequirementSpans,
    SourceRoutingPlan, SourceSubquestion,
)
from pipeline import PipelineError, QuestionPipeline, ask_openai
from question_context import parse_group_a_input, resolve_context
from telemetry import CallRecorder

AgentHandler = Callable[[AgentRequest], AgentResponse | dict]


class GroupARouter:
    """注入既有 client，供專題服務重用連線；每題各自記錄呼叫。"""

    def __init__(self, config: PipelineConfig, catalog: DatabaseCatalog,
                 openai_client: OpenAI, jev_client: TypeSafeClient | None = None) -> None:
        self.config = config
        self.catalog = catalog
        self.openai = openai_client
        self.jev = jev_client

    def route(self, question: str | GroupAInput | dict, recorder: CallRecorder | None = None) -> GroupARoutingResult:
        request = parse_group_a_input(question)
        question = request.original_question
        recorder = recorder if recorder is not None else CallRecorder()
        pipeline = QuestionPipeline(self.config, self.openai, self.jev, recorder)
        context = resolve_context(request, pipeline)
        source_step = self.config.source_routing
        if isinstance(source_step, JevSourceRoutingStep):
            version = "group_a_jev_source_routing_v3_1"
        else:
            version = "group_a_source_routing_v1" if source_step is not None else "group_a_context_v2"
        missing_lookup = context.error_type == "MissingContextParameters" and isinstance(source_step, JevSourceRoutingStep)
        if context.status == "error" and not missing_lookup:
            prepared = PreparedQuestion(original_question=question, contextual_question=question,
                                        question_used=question, outcome="original", reason="context_resolution_failed")
            if source_step is not None and context.error_type == "MissingContextParameters":
                missing = "年度" if request.latest_year is None else "公司"
                plan = SourceRoutingPlan(subquestions=[SourceSubquestion(
                    question=question, source="clarification", reason=f"請提供回答所需的{missing}。",
                )])
                return GroupARoutingResult(
                    pipeline_version=version, status="completed", original_question=question,
                    preprocessing=prepared, context_resolution=context, route=plan.route, source_plan=plan,
                    catalog_sha256=self.catalog.source_sha256,
                )
            return GroupARoutingResult(
                pipeline_version=version, status="error", original_question=question, context_resolution=context,
                preprocessing=prepared,
                error_type=context.error_type, error_stage="context_resolution",
            )
        raw_prepared = pipeline.prepare_question(context.contextual_question, verify_rewrite=True)
        if raw_prepared["outcome"] == "original" and context.contextual_question != question:
            raw_prepared["outcome"] = "contextual"
        prepared = PreparedQuestion.model_validate({
            **raw_prepared, "original_question": question, "contextual_question": context.contextual_question,
        })
        try:
            if source_step is not None:
                plan, requirements = self._source_plan(source_step, prepared, recorder)
                return GroupARoutingResult(
                    pipeline_version=version, status="completed", original_question=question,
                    preprocessing=prepared, context_resolution=context, route=plan.route, source_plan=plan,
                    needs_full_report=plan.needs_full_report, source_requirements=requirements,
                    catalog_sha256=self.catalog.source_sha256,
                )
            if self.jev is None:
                raise PipelineError("二元分流需要 Jev client")
            judgment = JevDatabaseQuestionRouter(self.config.step3, self.jev, recorder).judge(
                prepared.question_used, self.catalog, original_question=question,
                **({"contextual_question": context.contextual_question,
                    "applied_context": {name: value for name, value in
                                        (("year", context.applied_year), ("company", context.applied_company))
                                        if value is not None}}
                   if context.status == "completed" else {}),
            )
        except Exception as error:
            # 改寫錯誤仍保留已套用上下文；最終服務錯誤必須停止 agent 調用。
            return GroupARoutingResult(
                pipeline_version=version, status="error", original_question=question, preprocessing=prepared,
                context_resolution=context,
                error_type=type(error).__name__,
                error_stage="source_routing" if source_step is not None else "routing_judgment",
            )
        return GroupARoutingResult(
            status="completed", original_question=question, preprocessing=prepared,
            context_resolution=context,
            needs_full_report=judgment.needs_full_report,
            route="full_report" if judgment.needs_full_report else "database", judgment=judgment,
        )

    def _source_plan(self, step: JevSourceRoutingStep | OpenAIStep, prepared: PreparedQuestion,
                     recorder: CallRecorder) -> tuple[SourceRoutingPlan, SourceRequirements | None]:
        question_state = {
            "original_question": prepared.original_question,
            "contextual_question": prepared.contextual_question or prepared.original_question,
            "question_used": prepared.question_used,
        }
        if isinstance(step, JevSourceRoutingStep):
            if self.jev is None:
                raise PipelineError("來源分流需要 Jev client")
            requirements = self._extract_requirements(question_state, recorder)
            requirements = requirements.coalesce_period_values(prepared.original_question)
            return plan_jev_sources(self.jev, step.model, question_state, self.catalog, requirements, recorder), requirements
        return ask_openai(
            self.openai, recorder, step, prompts.SOURCE_ROUTING_SYSTEM_PROMPT, prompts.SOURCE_ROUTING_TASK,
            {**question_state, "database_catalog": self.catalog.to_jev_state()}, SourceRoutingPlan,
            compact_payload=True,
        ), None

    def _extract_requirements(self, question_state: dict[str, str], recorder: CallRecorder) -> SourceRequirements:
        original = question_state["original_question"]
        try:
            requirements = ask_openai(
                self.openai, recorder, self.config.status_check, prompts.SOURCE_REQUIREMENTS_PROMPT,
                prompts.SOURCE_REQUIREMENTS_TASK, question_state, SourceRequirements, compact_payload=True,
            )
        except ValidationError:
            invalid = []
        else:
            invalid = requirements.ungrounded_fragments(original)
            if not invalid:
                return requirements

        spans = ask_openai(
            self.openai, recorder, self.config.status_check, prompts.SOURCE_REQUIREMENTS_PROMPT,
            prompts.SOURCE_REQUIREMENT_SPANS_TASK,
            {**question_state, "invalid_fragments": invalid, "indexed_characters": list(enumerate(original))},
            SourceRequirementSpans, compact_payload=True,
        )
        return spans.extract(original)


def route_group_a(question: str | GroupAInput | dict, catalog: DatabaseCatalog, config: PipelineConfig,
                  recorder: CallRecorder | None = None) -> GroupARoutingResult:
    """單題便利入口；長期運行的服務可直接重用 GroupARouter。"""
    question = parse_group_a_input(question)
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    typesafe_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    uses_jev = config.source_routing is None or isinstance(config.source_routing, JevSourceRoutingStep)
    if uses_jev and (not openai_key or not typesafe_key):
        raise ValueError("請設定 OPENAI_API_KEY 與 TYPESAFE_API_KEY")
    if not openai_key:
        raise ValueError("請設定 OPENAI_API_KEY")
    with ExitStack() as stack:
        openai = stack.enter_context(OpenAI(
            api_key=openai_key, timeout=config.timeout_seconds, max_retries=0,
        ))
        jev = None
        if uses_jev:
            jev = stack.enter_context(TypeSafeClient(
                api_key=typesafe_key, timeout=config.timeout_seconds, retry=RetryPolicy(max_retries=0),
            ))
        return GroupARouter(config, catalog, openai, jev).route(question, recorder)


class AgentDispatcher:
    """按來源計畫交接子問題，資料庫缺資料時轉交完整財報。"""

    def __init__(self, *, database_agent: AgentHandler | None = None,
                 full_report_agent: AgentHandler | None = None) -> None:
        self.handlers = {"database": database_agent, "full_report": full_report_agent}

    def dispatch(self, routing: GroupARoutingResult) -> GroupAExecutionResult:
        if routing.status == "error":
            reason = ("缺少回答必要的前端年度或公司參數，未調用 agent。"
                      if routing.error_type == "MissingContextParameters" else
                      "年度／公司條件處理未完成，未調用 agent。"
                      if routing.error_stage == "context_resolution" else
                      "分流服務失敗，未調用 agent。")
            return GroupAExecutionResult(routing=routing, status="routing_error", reason=reason)
        route = routing.route
        subquestions = routing.source_plan.subquestions if routing.source_plan is not None else []
        if route in ("clarification", "unsupported"):
            return GroupAExecutionResult(
                routing=routing, status=route,
                reason="\n".join(item.reason for item in subquestions if item.source == route),
            )
        context = routing.context_resolution
        if context is not None and context.error_type == "MissingContextParameters":
            missing = "年度" if context.latest_year is None else "公司"
            return GroupAExecutionResult(routing=routing, status="clarification", reason=f"請提供查詢所需的{missing}。")
        if route == "both":
            return self._dispatch_both(routing, subquestions)
        if route is None:
            raise ValueError("缺少完成分流的 agent 路徑")

        attempts: list[AgentAttempt] = []
        for _ in range(2):
            response = self._invoke(route, routing, subquestions, attempts, include_previous=True)
            if response is None:
                return GroupAExecutionResult(
                    routing=routing, status="awaiting_agent", final_route=route, attempts=attempts,
                    reason=f"尚未接入 {route} agent。",
                )
            if response.status == "completed":
                return GroupAExecutionResult(
                    routing=routing, status="completed", final_route=route,
                    answer=response.answer, reason=response.reason, attempts=attempts,
                )
            if response.status == "error":
                return GroupAExecutionResult(routing=routing, status="agent_error", final_route=route,
                                             reason=response.reason, attempts=attempts)
            if response.status == "clarification":
                return GroupAExecutionResult(routing=routing, status="clarification", final_route=route,
                                             reason=response.reason, attempts=attempts)
            if route == "database":
                route = "full_report"
                continue
            return GroupAExecutionResult(routing=routing, status="insufficient_data", final_route=route,
                                         reason=response.reason, attempts=attempts)
        raise RuntimeError("agent 交接次數不正確")

    def _dispatch_both(self, routing: GroupARoutingResult,
                       subquestions: list[SourceSubquestion]) -> GroupAExecutionResult:
        attempts: list[AgentAttempt] = []
        database_tasks = [item for item in subquestions if item.source == "database"]
        database = self._invoke("database", routing, database_tasks, attempts)
        transfer = database is not None and database.status in ("needs_full_report", "insufficient_data")
        report_tasks = subquestions if transfer else [item for item in subquestions if item.source == "full_report"]
        report = self._invoke("full_report", routing, report_tasks, attempts, include_previous=transfer)

        errors = [attempt.response.reason for attempt in attempts if attempt.response.status == "error"]
        clarifications = [attempt.response.reason for attempt in attempts if attempt.response.status == "clarification"]
        if errors:
            status, reason = "agent_error", "\n".join(errors)
        elif clarifications:
            status, reason = "clarification", "\n".join(clarifications)
        elif database is None or report is None:
            missing = [route for route, result in (("database", database), ("full_report", report)) if result is None]
            status, reason = "awaiting_agent", f"尚未接入 {'、'.join(missing)} agent。"
        elif report.status == "completed":
            status, reason = "completed", ""
        else:
            status, reason = "insufficient_data", report.reason
        return GroupAExecutionResult(routing=routing, status=status, final_route="both", attempts=attempts,
                                     reason=reason)

    def _invoke(self, route: AgentRoute, routing: GroupARoutingResult,
                subquestions: list[SourceSubquestion], attempts: list[AgentAttempt],
                *, include_previous: bool = False) -> AgentResponse | None:
        handler = self.handlers[route]
        if handler is None:
            return None
        task = (
            "以 contextual_question 為查詢基準，question_used 輔助理解。原題明示條件優先；"
            "只用 applied_year／applied_company 補原題缺漏，不採用其他未套入的前端值。"
            "若查詢前仍需確認公司、年度或口徑，回傳 clarification 並指出缺少的條件。"
        )
        if subquestions:
            task += "僅處理 subquestions 指定的子問題，依 requirements 的角色與原文限定條件查核，並參照完整查詢基準。"
        if route == "database":
            task += ("查核實際資料列的公司、期間、明細層級與衡量方式。若科目同名但口徑不同，"
                     "或僅有公司合計而子題要求地區或產品明細，回報 needs_full_report 並說明缺少哪一項。"
                     "無法取得的數值不可當成零。")
        else:
            task += "查閱完整財報及附註回答；仍缺資料時回報 insufficient_data。"
            if include_previous and attempts:
                task += "previous_attempts 記載資料庫缺少的資料，請一併查核本次轉交的子問題。"
        if routing.route == "both":
            task += "若另一子題才會決定對象或年度，回傳本子題數值及對應的對象或年度，不自行猜測篩選結果。"
        context = routing.context_resolution
        assigned_questions = [part.question for part in subquestions]
        assigned = set(assigned_questions)
        requirements = routing.source_requirements
        request = AgentRequest(
            route=route, original_question=routing.original_question,
            question_used=routing.preprocessing.question_used, routing=routing, task=task,
            contextual_question=routing.preprocessing.contextual_question or routing.original_question,
            applied_year=context.applied_year if context is not None else None,
            applied_company=context.applied_company if context is not None else None,
            subquestions=list(subquestions),
            requirements=[item for item in requirements.subquestions if item.question in assigned] if requirements else [],
            previous_attempts=list(attempts) if include_previous else [],
        )
        try:
            response = AgentResponse.model_validate(handler(request))
        except Exception as error:
            response = AgentResponse(status="error", reason="agent 調用或回傳格式失敗。",
                                     error_type=type(error).__name__)
        attempts.append(AgentAttempt(route=route, subquestions=assigned_questions, response=response))
        return response


class GroupASystem:
    def __init__(self, router: GroupARouter, dispatcher: AgentDispatcher) -> None:
        self.router = router
        self.dispatcher = dispatcher

    def run(self, question: str | GroupAInput | dict, recorder: CallRecorder | None = None) -> GroupAExecutionResult:
        return self.dispatcher.dispatch(self.router.route(question, recorder))
