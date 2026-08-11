"""
평가/속도체크 통합 웹앱 (로컬 개발용, 호스팅은 추후)

페이지 구성 (프론트엔드 SPA, static/index.html):
  평가 설정 | 데이터셋 관리 | Judge 프롬프트 관리 | Judge 모델 관리 | 평가결과

실행:
    pip install fastapi uvicorn
    uvicorn webapp.app:app --reload --port 8000
    브라우저에서 http://localhost:8000 접속
"""

import base64
import os
import secrets
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from webapp import runner

app = FastAPI(title="ZF Evaluation")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# 외부(ngrok 등)로 공유할 때 아무나 운영 에이전트를 호출하지 못하도록 하는 최소한의 보호.
# .env에 WEBAPP_USER/WEBAPP_PASSWORD가 설정된 경우에만 활성화된다.
WEBAPP_USER = os.environ.get("WEBAPP_USER", "")
WEBAPP_PASSWORD = os.environ.get("WEBAPP_PASSWORD", "")


class BasicAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if not WEBAPP_PASSWORD:
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        scheme, _, encoded = auth.partition(" ")
        if scheme.lower() == "basic":
            try:
                user, _, pwd = base64.b64decode(encoded).decode("utf-8").partition(":")
            except Exception:
                user, pwd = "", ""
            if secrets.compare_digest(user, WEBAPP_USER) and secrets.compare_digest(pwd, WEBAPP_PASSWORD):
                return await call_next(request)
        return Response(status_code=401, headers={"WWW-Authenticate": "Basic realm=\"ZF Evaluation\""})


app.add_middleware(BasicAuthMiddleware)


class RunRequest(BaseModel):
    agents: List[str]
    question_set: str
    limit: Optional[int] = None
    evaluations: List[str]
    repeat: int = 3
    judge_set: Optional[str] = None
    judge_agent: Optional[str] = None
    created_by: Optional[str] = ""
    environment: Optional[str] = "prod"
    baseline_run_id: Optional[str] = None
    purpose: Optional[str] = ""
    judge_model: Optional[str] = None
    query_column: Optional[str] = None
    expected_answer_column: Optional[str] = None
    previous_answer_column: Optional[str] = None
    group_by_columns: Optional[List[str]] = None


class DatasetMetaUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    active: Optional[bool] = None
    updated_by: Optional[str] = ""


class DatasetRowUpdate(BaseModel):
    values: Dict[str, Any]
    updated_by: Optional[str] = ""


class JudgePromptCreate(BaseModel):
    topic: str
    version: str
    individual: List[Dict[str, Any]]
    compare: List[Dict[str, Any]] = []
    created_by: Optional[str] = ""


class JudgePromptUpdate(BaseModel):
    individual: Optional[List[Dict[str, Any]]] = None
    compare: Optional[List[Dict[str, Any]]] = None
    active: Optional[bool] = None
    updated_by: Optional[str] = ""


class EvalPromptUpdate(BaseModel):
    system: str
    updated_by: Optional[str] = ""


class JudgeCriterion(BaseModel):
    key: str
    weight: float
    label: Optional[str] = ""
    rubric: str


class JudgePromptStructuredUpdate(BaseModel):
    key: str = "통합평가"
    intro: str
    criteria: List[JudgeCriterion]
    footer_instructions: str
    compare_system: Optional[str] = None
    compare_key: Optional[str] = None
    active: Optional[bool] = None
    updated_by: Optional[str] = ""


class JudgePromptStructuredCreate(BaseModel):
    topic: str
    version: str
    key: str = "통합평가"
    intro: str
    criteria: List[JudgeCriterion]
    footer_instructions: str
    compare_system: Optional[str] = ""
    compare_key: Optional[str] = "종합_비교"
    created_by: Optional[str] = ""


class JudgeModelCreate(BaseModel):
    provider: str
    model: str
    api_key: Optional[str] = ""
    display_name: Optional[str] = None
    created_by: Optional[str] = ""


class ActorAction(BaseModel):
    updated_by: Optional[str] = ""


class AgentConnectorCreate(BaseModel):
    display_name: str
    url: str
    response_mode: str
    token: Optional[str] = ""
    auth_header: Optional[str] = "Authorization"
    auth_value_template: Optional[str] = "Bearer {token}"
    request_body_template: Optional[str] = None
    field_mapping: Optional[Dict[str, Any]] = None
    created_by: Optional[str] = ""


class AgentConnectorUpdate(BaseModel):
    display_name: Optional[str] = None
    url: Optional[str] = None
    token: Optional[str] = None
    auth_header: Optional[str] = None
    auth_value_template: Optional[str] = None
    request_body_template: Optional[str] = None
    field_mapping: Optional[Dict[str, Any]] = None
    updated_by: Optional[str] = ""


class ParseSampleRequest(BaseModel):
    response_mode: str
    sample: str


class AgentConnectorTestCall(BaseModel):
    url: str
    response_mode: str
    auth_header: Optional[str] = "Authorization"
    auth_value_template: Optional[str] = "Bearer {token}"
    token: Optional[str] = ""
    request_body_template: Optional[str] = None
    field_mapping: Optional[Dict[str, Any]] = None
    query: Optional[str] = "테스트 질문입니다."


# ── 평가 설정 (에이전트/실행) ───────────────────────────────────────────────────
@app.get("/api/agents")
def api_agents():
    return runner.list_agents()


@app.get("/api/limits")
def api_limits():
    return {"max_agents": runner.MAX_AGENTS}


@app.get("/api/environments")
def api_environments():
    return runner.list_environments()


@app.get("/api/orchestrators")
def api_orchestrators(environment: str = "prod"):
    try:
        return runner.list_orchestrators(environment)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"foundation API 조회 실패: {e}")


@app.get("/api/agent-directory")
def api_agent_directory(environment: str = "prod"):
    try:
        return runner.agent_directory(environment)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"foundation API 조회 실패: {e}")


@app.get("/api/runs")
def api_list_runs():
    return runner.list_runs()


@app.delete("/api/runs/{run_id}")
def api_delete_run(run_id: str):
    try:
        runner.delete_run(run_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"deleted": run_id}


@app.post("/api/runs/{run_id}/stop")
def api_stop_run(run_id: str):
    try:
        runner.stop_run(run_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"stopped": run_id}


@app.post("/api/runs")
def api_create_run(req: RunRequest):
    try:
        run_id = runner.create_run(
            agents=req.agents,
            question_set=req.question_set,
            limit=req.limit,
            evaluations=req.evaluations,
            repeat=req.repeat,
            judge_set=req.judge_set,
            judge_agent=req.judge_agent,
            created_by=req.created_by,
            environment=req.environment or "prod",
            baseline_run_id=req.baseline_run_id or None,
            purpose=req.purpose or "",
            judge_model=req.judge_model or None,
            query_column=req.query_column or None,
            expected_answer_column=req.expected_answer_column or None,
            previous_answer_column=req.previous_answer_column or None,
            group_by_columns=req.group_by_columns or None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"run_id": run_id}


class ContinueRunRequest(BaseModel):
    limit: Optional[int] = None
    created_by: Optional[str] = ""


@app.post("/api/runs/{run_id}/continue")
def api_continue_run(run_id: str, req: ContinueRunRequest):
    try:
        new_run_id = runner.continue_run(run_id, limit=req.limit, created_by=req.created_by)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"run_id": new_run_id}


@app.get("/api/runs/{run_id}")
def api_get_run(run_id: str):
    result = runner.get_run_result(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="run을 찾을 수 없습니다.")
    return result


@app.get("/api/runs/{run_id}/groupable-columns")
def api_groupable_columns(run_id: str):
    return runner.list_groupable_columns(run_id)


@app.get("/api/runs/{run_id}/breakdown")
def api_run_breakdown(run_id: str, group_by: str):
    result = runner.summarize_judged_grouped(run_id, group_by)
    if result is None:
        raise HTTPException(status_code=400, detail=f"'{group_by}' 컬럼으로 그룹핑할 수 없습니다.")
    return result


class ReviewerCommentUpdate(BaseModel):
    text: str
    updated_by: Optional[str] = ""


@app.patch("/api/runs/{run_id}/reviewer-comment")
def api_save_reviewer_comment(run_id: str, req: ReviewerCommentUpdate):
    try:
        return runner.save_reviewer_comment(run_id, req.text, req.updated_by)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


class JudgeCostUsage(BaseModel):
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0


class JudgeCostUpdate(BaseModel):
    tokens: Optional[int] = None
    usage: Optional[JudgeCostUsage] = None
    model: Optional[str] = "haiku"
    duration_ms: Optional[int] = None
    agent_count: Optional[int] = None
    note: Optional[str] = ""
    updated_by: Optional[str] = ""


@app.post("/api/runs/{run_id}/judge-cost")
def api_save_judge_cost(run_id: str, req: JudgeCostUpdate):
    if req.tokens is None and req.usage is None:
        raise HTTPException(status_code=400, detail="tokens 또는 usage 중 하나는 반드시 있어야 합니다.")
    try:
        return runner.save_judge_cost(
            run_id, tokens=req.tokens, usage=(req.usage.model_dump() if req.usage else None),
            model=req.model, duration_ms=req.duration_ms,
            agent_count=req.agent_count, updated_by=req.updated_by, note=req.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/runs/{run_id}/download/{filename:path}")
def api_download_run_file(run_id: str, filename: str):
    try:
        path = runner.resolve_download_path(run_id, filename)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return FileResponse(path, filename=os.path.basename(path))


# ── 데이터셋 관리 ──────────────────────────────────────────────────────────────
@app.get("/api/datasets")
def api_list_datasets(active_only: bool = False):
    return runner.list_question_sets(active_only=active_only)


@app.get("/api/datasets/{filename}")
def api_get_dataset(filename: str):
    try:
        return runner.get_dataset_detail(filename)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/datasets/{filename}/preview")
def api_preview_dataset(filename: str, n: int = 10):
    try:
        return runner.preview_question_set(f"questions/{filename}", n=n)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/datasets/{filename}/download")
def api_download_dataset(filename: str):
    try:
        path = runner.resolve_dataset_path(filename)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return FileResponse(path, filename=filename)


@app.post("/api/datasets/upload")
async def api_upload_dataset(
    file: UploadFile = File(...),
    created_by: str = Form(""),
    name: str = Form(""),
    description: str = Form(""),
):
    content = await file.read()
    try:
        rel_path = runner.save_uploaded_question_set(
            file.filename, content, created_by=created_by, name=name or None, description=description
        )
        filename = os.path.basename(rel_path)
        return runner.get_dataset_detail(filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/datasets/{filename}")
def api_update_dataset(filename: str, req: DatasetMetaUpdate):
    try:
        runner.update_dataset_meta(
            filename, req.updated_by, name=req.name, description=req.description, active=req.active
        )
        return runner.get_dataset_detail(filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/datasets/{filename}/rows/{row_index}")
def api_update_dataset_row(filename: str, row_index: int, req: DatasetRowUpdate):
    try:
        row = runner.update_dataset_row(filename, row_index, req.values, req.updated_by)
        return {"row": row}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/datasets/{filename}/rows/{row_index}")
def api_delete_dataset_row(filename: str, row_index: int, updated_by: str = ""):
    try:
        remaining = runner.delete_dataset_row(filename, row_index, updated_by)
        return {"deleted": row_index, "remaining": remaining}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/datasets/{filename}")
def api_delete_dataset(filename: str):
    try:
        runner.delete_dataset(filename)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": filename}


# 구버전 호환 (이전 프론트엔드가 쓰던 경로)
@app.get("/api/question-sets")
def api_question_sets():
    return runner.list_question_sets()


@app.get("/api/question-sets/preview")
def api_preview_question_set(file: str = Query(...)):
    try:
        return runner.preview_question_set(file)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── Judge 프롬프트 관리 ─────────────────────────────────────────────────────────
@app.get("/api/judge-prompts")
def api_list_judge_prompts(active_only: bool = False):
    return runner.list_judge_prompt_sets(include_inactive=not active_only)


@app.get("/api/judge-prompts/{set_id}")
def api_get_judge_prompt(set_id: str):
    try:
        return runner.get_judge_prompt_set(set_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/judge-prompts/{set_id}/editable")
def api_get_judge_prompt_editable(set_id: str):
    try:
        return runner.get_judge_prompt_editable(set_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.put("/api/judge-prompts/{set_id}/structured")
def api_update_judge_prompt_structured(set_id: str, req: JudgePromptStructuredUpdate):
    try:
        return runner.update_judge_prompt_structured(
            set_id, req.updated_by, req.key, req.intro,
            [c.model_dump() for c in req.criteria], req.footer_instructions,
            compare_system=req.compare_system, compare_key=req.compare_key, active=req.active,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/judge-prompts/structured")
def api_create_judge_prompt_structured(req: JudgePromptStructuredCreate):
    try:
        return runner.create_judge_prompt_structured(
            req.topic, req.version, req.key, req.intro,
            [c.model_dump() for c in req.criteria], req.footer_instructions,
            req.compare_system, req.compare_key, req.created_by,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/judge-prompts")
def api_create_judge_prompt(req: JudgePromptCreate):
    try:
        return runner.create_judge_prompt_set(
            req.topic, req.version, req.individual, req.compare, req.created_by
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/judge-prompts/{set_id}")
def api_update_judge_prompt(set_id: str, req: JudgePromptUpdate):
    try:
        return runner.update_judge_prompt_set(
            set_id, req.updated_by, individual=req.individual, compare=req.compare, active=req.active
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/judge-prompts/{set_id}")
def api_delete_judge_prompt(set_id: str):
    try:
        runner.delete_judge_prompt_set(set_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": set_id}


@app.get("/api/judge-sets")
def api_judge_sets():
    return runner.list_judge_sets()


# ── 평가방식 프롬프트 관리 (주제 무관 — expected_match/commentary/perf_commentary) ──────
@app.get("/api/eval-prompts")
def api_list_eval_prompts():
    return runner.list_eval_prompts()


@app.get("/api/eval-prompts/{key}")
def api_get_eval_prompt(key: str):
    record = runner.get_eval_prompt(key)
    if record is None:
        raise HTTPException(status_code=404, detail=f"평가방식 프롬프트를 찾을 수 없습니다: {key}")
    return record


@app.patch("/api/eval-prompts/{key}")
def api_update_eval_prompt(key: str, req: EvalPromptUpdate):
    try:
        return runner.update_eval_prompt(key, req.updated_by, req.system)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── Judge 모델 관리 ─────────────────────────────────────────────────────────────
@app.get("/api/judge-models")
def api_list_judge_models():
    return runner.list_judge_models()


@app.post("/api/judge-models")
def api_create_judge_model(req: JudgeModelCreate):
    try:
        return runner.create_judge_model(req.provider, req.model, req.api_key, req.display_name, req.created_by)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/judge-models/{model_id}/activate")
def api_activate_judge_model(model_id: str, req: ActorAction):
    try:
        return runner.activate_judge_model(model_id, req.updated_by)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/api/judge-models/{model_id}/deactivate")
def api_deactivate_judge_model(model_id: str, req: ActorAction):
    try:
        return runner.deactivate_judge_model(model_id, req.updated_by)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


class JudgeModelExpiration(BaseModel):
    expires_at: Optional[str] = None
    updated_by: Optional[str] = ""


@app.patch("/api/judge-models/{model_id}/expiration")
def api_set_judge_model_expiration(model_id: str, req: JudgeModelExpiration):
    try:
        return runner.set_judge_model_expiration(model_id, req.expires_at, req.updated_by)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/judge-models/{model_id}")
def api_delete_judge_model(model_id: str):
    try:
        runner.delete_judge_model(model_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": model_id}


# ── 에이전트 연동(커넥터) 관리 — foundation.zent.kr이 아닌 다른 API 규격의 에이전트 ──
@app.get("/api/agent-connectors")
def api_list_agent_connectors():
    return runner.list_agent_connectors()


@app.post("/api/agent-connectors")
def api_create_agent_connector(req: AgentConnectorCreate):
    try:
        return runner.create_agent_connector(
            req.display_name, req.url, req.response_mode, token=req.token or "",
            auth_header=req.auth_header or "Authorization",
            auth_value_template=req.auth_value_template or "Bearer {token}",
            request_body_template=req.request_body_template,
            field_mapping=req.field_mapping, created_by=req.created_by or "",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/agent-connectors/{connector_id}")
def api_update_agent_connector(connector_id: str, req: AgentConnectorUpdate):
    try:
        fields = req.model_dump(exclude={"updated_by"})
        if fields.get("field_mapping"):
            fields.update(fields.pop("field_mapping"))
        else:
            fields.pop("field_mapping", None)
        return runner.update_agent_connector(connector_id, updated_by=req.updated_by or "", **fields)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/agent-connectors/{connector_id}")
def api_delete_agent_connector(connector_id: str):
    try:
        runner.delete_agent_connector(connector_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": connector_id}


@app.post("/api/agent-connectors/parse-sample")
def api_parse_agent_connector_sample(req: ParseSampleRequest):
    try:
        return runner.discover_agent_connector_fields(req.response_mode, req.sample)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/agent-connectors/test-call")
def api_test_agent_connector(req: AgentConnectorTestCall):
    try:
        return runner.test_agent_connector(
            req.url, req.response_mode, token=req.token or "",
            auth_header=req.auth_header or "Authorization",
            auth_value_template=req.auth_value_template or "Bearer {token}",
            request_body_template=req.request_body_template,
            field_mapping=req.field_mapping, query=req.query or "테스트 질문입니다.",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"테스트 호출 실패: {e}")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
