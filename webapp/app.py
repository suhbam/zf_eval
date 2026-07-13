"""
평가/속도체크 통합 웹앱 (로컬 개발용, 호스팅은 추후)

실행:
    pip install fastapi uvicorn
    uvicorn webapp.app:app --reload --port 8000
    브라우저에서 http://localhost:8000 접속
"""

import os
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from webapp import runner

app = FastAPI(title="ZF Evaluation")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class RunRequest(BaseModel):
    agents: List[str]
    question_set: str
    limit: Optional[int] = None
    evaluations: List[str]
    repeat: int = 3
    judge_set: str = "종소세_v2"
    judge_agent: Optional[str] = None


@app.get("/api/agents")
def api_agents():
    return runner.list_agents()


@app.get("/api/judge-sets")
def api_judge_sets():
    return runner.list_judge_sets()


@app.get("/api/question-sets")
def api_question_sets():
    return runner.list_question_sets()


@app.get("/api/runs")
def api_list_runs():
    return runner.list_runs()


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
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"run_id": run_id}


@app.get("/api/runs/{run_id}")
def api_get_run(run_id: str):
    result = runner.get_run_result(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="run을 찾을 수 없습니다.")
    return result


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
