"""原始題目 → 資料庫科目判斷 → 是否需要完整財報（不執行 agent）。"""

import json
import math
import os
from collections.abc import Callable

from openai import OpenAI
from typesafe_sdk import Choice, Noul, NoulCriteria, TypeSafeClient

import prompts
from database_catalog import DatabaseCatalog
from models import (
    AccountingItem, DatabaseRoutingResult, JevRoutingResult, JevStep, RoutingConfig,
    SourceQuestionExcerpts, SourceRequirement, SourceRequirements, SourceRoutingPlan, SourceSubquestion,
)
from pipeline import PipelineError, ask_openai
from telemetry import CallRecorder

# 接入 SQLite 後，以原題、必要科目的完整 QName 查核公司／期間／維度。
# True 表示所有必要資料已確認可取得；False 表示缺少或尚無法確認。
AvailabilityCheck = Callable[[str, list[AccountingItem]], bool]


def plan_jev_sources(client: TypeSafeClient, model: str, question_state: dict[str, str],
                     catalog: DatabaseCatalog, excerpts: SourceRequirements | SourceQuestionExcerpts,
                     recorder: CallRecorder) -> SourceRoutingPlan:
    if isinstance(excerpts, SourceQuestionExcerpts):
        excerpts = SourceRequirements(subquestions=[
            SourceRequirement(question=text, role="value", context_fragments=[]) for text in excerpts.subquestions
        ])
    if excerpts.ungrounded_fragments(question_state["original_question"]):
        raise PipelineError("子問題與適用條件都必須取自使用者原文")
    targets = {f"subquestion_{index}": item for index, item in enumerate(excerpts.subquestions, start=1)}
    state = {
        **question_state,
        "database_catalog": catalog.to_jev_state(),
        "source_requirements": {name: item.model_dump(mode="json") for name, item in targets.items()},
        "source_selection_policy": prompts.JEV_SOURCE_SELECTION_POLICY,
    }
    criteria = prompts.JEV_SOURCE_CHOICES
    questions = {
        name: Choice(instructions={"target_requirement": name, "task": prompts.JEV_SOURCE_CHOICE_TASK}, criteria=criteria)
        for name in targets
    }
    identity = json.dumps({
        "state": state, "questions": {name: question.model_dump(mode="json") for name, question in questions.items()},
        "model": model,
    }, ensure_ascii=False, sort_keys=True, allow_nan=False)
    reasons = {
        "database": "由資料庫查核所需科目與資料。",
        "full_report": "需要查閱完整財報或附註。",
        "clarification": "請說明要查的指標或資料範圍，以便確定查詢來源。",
        "unsupported": "此子問題需要數值資料庫及完整財報範圍以外的資料。",
    }
    with recorder.call("typesafe", model, "jev_source_routing", identity) as event:
        response = client.system_one(model=model, state=state, questions=questions)
        recorder.response(event, response)
        choices = response.choices
        if response.answers.keys() != targets.keys() or choices.keys() != targets.keys():
            raise PipelineError("Jev 選擇結果與子問題不一致")
        subquestions = []
        for name, item in targets.items():
            answer = choices[name]
            if answer.choice not in criteria or answer.probabilities.keys() != criteria.keys():
                raise PipelineError("Jev 回傳無效的來源選項")
            scores = (answer.confidence, *answer.probabilities.values())
            if any(not math.isfinite(score) or not 0 <= score <= 1 for score in scores):
                raise PipelineError("Jev 的信心分數與機率必須是 0 至 1 的有限數值")
            subquestions.append(SourceSubquestion(question=item.question, source=answer.choice,
                                                   reason=reasons[answer.choice]))
        plan = SourceRoutingPlan(subquestions=subquestions)
        event["choices"] = {name: answer.model_dump(mode="json") for name, answer in choices.items()}
        event["result"] = plan.model_dump(mode="json")
        return plan


class JevDatabaseQuestionRouter:
    """A/C 共用：三項 Noul 同批呼叫，由程式 OR 合併。"""
    def __init__(self, config: JevStep, client: TypeSafeClient,
                 recorder: CallRecorder | None = None) -> None:
        self.config = config
        self.client = client
        self.recorder = recorder if recorder is not None else CallRecorder()

    @staticmethod
    def build_state(question: str, catalog: DatabaseCatalog, *, original_question: str | None = None,
                    contextual_question: str | None = None, applied_context: dict | None = None) -> dict:
        # 完整科目涵義仍保留；來源年月、尚未查核資料列等稽核資訊留在 manifest，
        # 避免在能力判斷中被誤當成科目缺漏。查核實際資料是另一個程式步驟。
        view = catalog.to_jev_state()
        state = {
            "original_question": original_question if original_question is not None else question,
            "scope_policy": prompts.JEV_ROUTING_SCOPE,
            "database_catalog": {
                "item_columns": view["item_columns"], "statements": view["statements"],
            },
        }
        if original_question is not None:
            state.update(question_used=question, question_policy=(
                "original_question is authoritative. question_used is a verified wording aid; "
                "keep every condition and information requirement from the original."
            ))
        if contextual_question is not None:
            state.update(contextual_question=contextual_question, question_used=question,
                         applied_context=applied_context or {}, question_policy=(
                "Judge contextual_question, which preserves the raw original_question and appends only "
                "authorized missing lookup conditions from the frontend. Explicit original conditions "
                "and search ranges take priority. applied_context contains only applied defaults; "
                "question_used is a verified wording aid. Never invent other defaults."
            ))
        return state

    def judge(self, question: str, catalog: DatabaseCatalog, *,
              original_question: str | None = None, contextual_question: str | None = None,
              applied_context: dict | None = None) -> JevRoutingResult:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("判斷問題不得為空")
        if original_question is not None and (not isinstance(original_question, str) or not original_question.strip()):
            raise ValueError("USER 原始問題不得為空")
        state = self.build_state(question, catalog, original_question=original_question,
                                 contextual_question=contextual_question, applied_context=applied_context)
        version = (prompts.JEV_CONTEXT_ROUTING_VERSION if contextual_question is not None else
                   prompts.JEV_GROUP_A_ROUTING_VERSION if original_question is not None
                   else prompts.JEV_ROUTING_VERSION)
        checks = prompts.JEV_ROUTING_CHECKS
        if contextual_question is not None:
            checks = {name: {**check, "instructions": check["instructions"].replace(
                "`original_question`", "`contextual_question`") + " Follow question_policy and authorized applied_context."}
                      for name, check in checks.items()}
        questions = {name: Noul(
            instructions=check["instructions"],
            criteria=NoulCriteria(true=check["true"], false=check["false"]),
        ) for name, check in checks.items()}
        identity = json.dumps({
            "state": state, "checks": checks, "version": version,
            "settings": self.config.model_dump(), "threshold_rule": ">=", "combine": "any",
        }, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.recorder.call("typesafe", self.config.model, "needs_full_report", identity) as event:
            event["catalog_representation"] = "all_items_labels_without_ids_scope_only_v2"
            event["routing_judgment_version"] = version
            response = self.client.system_one(
                model=self.config.model, state=state,
                questions=questions,
            )
            self.recorder.response(event, response)
            probabilities = {}
            for name in checks:
                answer = response.nouls.get(name)
                if answer is None:
                    raise PipelineError(f"Jev 未回傳 {name} 的 Noul 結果")
                probability = answer.noul
                if (isinstance(probability, bool) or not isinstance(probability, (int, float))
                        or not math.isfinite(probability) or not 0 <= probability <= 1):
                    raise PipelineError("Jev 的 Noul 機率必須是 0 至 1 的有限數值")
                probabilities[name] = probability
            flags = {name: p >= self.config.yes_threshold for name, p in probabilities.items()}
            result = any(flags.values())
            labels = {
                "missing_item": "缺少必要科目", "missing_detail": "缺少必要明細",
                "outside_catalog_information": "需要科目以外資訊",
            }
            reason = ("、".join(labels[name] for name, flag in flags.items() if flag) + "，交給完整財報 agent。"
                      if result else "科目與粒度判斷足夠，交給資料庫 agent 查核及回答。")
            detail = JevRoutingResult(
                needs_full_report=result, probabilities=probabilities, flags=flags,
                yes_threshold=self.config.yes_threshold, reason=reason,
                catalog_sha256=catalog.source_sha256, judgment_version=version,
            )
            # 只合併三項布林值；不把 max(p) 冒充整體需要完整財報的機率。
            event.update(probabilities=probabilities, flags=flags, combine="any", result=result, routing={
                "needs_full_report": result, "data_availability": "unchecked",
                "catalog_sha256": catalog.source_sha256,
            })
            return detail

    def run(self, question: str, catalog: DatabaseCatalog) -> bool:
        """實驗 bool 介面；正式 A 入口使用 judge 的完整結果。"""
        return self.judge(question, catalog).needs_full_report


class DatabaseQuestionRouter:
    def __init__(self, config: RoutingConfig, client: OpenAI,
                 recorder: CallRecorder | None = None) -> None:
        self.config = config
        self.client = client
        self.recorder = recorder if recorder is not None else CallRecorder()

    def judge(self, question: str, catalog: DatabaseCatalog,
              availability_check: AvailabilityCheck | None = None) -> DatabaseRoutingResult:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("USER 原始問題不得為空")
        result = ask_openai(
            self.client, self.recorder, self.config.judge,
            prompts.DATABASE_ROUTING_SYSTEM_PROMPT, prompts.DATABASE_ROUTING_TASK,
            {"original_question": question, "database_catalog": catalog.to_judgment_state()},
            DatabaseRoutingResult, compact_payload=True,
        )
        by_id = catalog.by_id
        if any(item_id not in by_id for item_id in result.required_item_ids):
            raise PipelineError("分流模型引用不存在的資料庫科目 ID")
        availability = "unchecked"
        if not result.needs_full_report and availability_check is not None:
            available = availability_check(question, [by_id[i] for i in result.required_item_ids])
            if type(available) is not bool:
                raise ValueError("資料庫查核必須回傳 bool；無法確認時回傳 False")
            availability = "available" if available else "unavailable_or_unverified"
            if not available:
                result = result.model_copy(update={
                    "needs_full_report": True,
                    "reason": result.reason + " 資料庫查核未確認所有必要資料可取得，改交完整財報。",
                })
        self.recorder.calls[-1]["routing"] = {
            **result.model_dump(mode="json"), "data_availability": availability,
            "catalog_sha256": catalog.source_sha256,
        }
        return result

    def run(self, question: str, catalog: DatabaseCatalog,
            availability_check: AvailabilityCheck | None = None) -> bool:
        return self.judge(question, catalog, availability_check).needs_full_report


def needs_full_report(question: str, catalog: DatabaseCatalog, config: RoutingConfig,
                      recorder: CallRecorder | None = None,
                      availability_check: AvailabilityCheck | None = None) -> bool:
    """只需要 OpenAI 金鑰；API 錯誤會拋出，不能當成資料庫足夠。"""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("USER 原始問題不得為空")
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("請設定 OPENAI_API_KEY")
    with OpenAI(api_key=key, timeout=config.timeout_seconds, max_retries=0) as client:
        return DatabaseQuestionRouter(config, client, recorder).run(question, catalog, availability_check)
