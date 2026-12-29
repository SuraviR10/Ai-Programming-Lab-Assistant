"""
Problems Route
GET /api/problems — list all available C programming problems
GET /api/problems/{id} — detail view of problem with starter code & hints
"""

import json
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db, Problem, Submission, TestCase

router = APIRouter(prefix="/api/problems", tags=["problems"])


def _safe_json_loads(raw, default):
    if not raw:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


@router.get("")
def list_problems(student_id: str = "STU2024001", db: Session = Depends(get_db)):
    problems = db.query(Problem).filter(Problem.is_active == True).order_by(Problem.id.asc()).all()
    
    # Query student submissions to determine completed/attempted status
    student_subs = db.query(Submission).filter(Submission.student_id == student_id).all()
    status_map = {}
    best_score_map = {}
    
    for sub in student_subs:
        p_id = sub.problem_id
        normalized = "completed" if sub.status in ("completed", "passed") else "attempted"
        if p_id not in status_map or normalized == "completed":
            status_map[p_id] = normalized
        if p_id not in best_score_map or sub.score > best_score_map[p_id]:
            best_score_map[p_id] = sub.score

    results = []
    for p in problems:
        concepts = _safe_json_loads(p.concepts, [])
        hints = _safe_json_loads(p.hints, [])
        prog_hints = _safe_json_loads(p.progressive_hints, [])

        results.append({
            "id": p.id,
            "title": p.title,
            "description": p.description,
            "difficulty": p.difficulty,
            "concepts": concepts,
            "input_format": p.input_format,
            "output_format": p.output_format,
            "constraints": p.constraints,
            "starter_code": p.starter_code,
            "expected_output": p.expected_output,
            "sample_input": p.sample_input,
            "sample_output": p.sample_output,
            "xp_reward": p.xp_reward,
            "hints": hints,
            "progressive_hints": prog_hints,
            "status": status_map.get(p.id, "pending"),
            "best_score": best_score_map.get(p.id, 0.0),
        })

    return {"success": True, "problems": results}


@router.get("/{problem_id}")
def get_problem(problem_id: int, student_id: str = "STU2024001", db: Session = Depends(get_db)):
    p = db.query(Problem).filter(Problem.id == problem_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Problem not found")

    concepts = _safe_json_loads(p.concepts, [])
    hints = _safe_json_loads(p.hints, [])
    prog_hints = _safe_json_loads(p.progressive_hints, [])
    tc_count = db.query(TestCase).filter(TestCase.problem_id == problem_id).count()

    # Get student status
    subs = db.query(Submission).filter(
        Submission.student_id == student_id,
        Submission.problem_id == problem_id
    ).all()

    status = "pending"
    best_score = 0.0
    for s in subs:
        if s.status in ("completed", "passed"):
            status = "completed"
        elif status != "completed":
            status = "attempted"
        if s.score > best_score:
            best_score = s.score

    return {
        "success": True,
        "problem": {
            "id": p.id,
            "title": p.title,
            "description": p.description,
            "difficulty": p.difficulty,
            "concepts": concepts,
            "input_format": p.input_format,
            "output_format": p.output_format,
            "constraints": p.constraints,
            "starter_code": p.starter_code,
            "expected_output": p.expected_output,
            "sample_input": p.sample_input,
            "sample_output": p.sample_output,
            "xp_reward": p.xp_reward,
            "hints": hints,
            "progressive_hints": prog_hints,
            "test_cases_count": tc_count,
            "status": status,
            "best_score": best_score,
        }
    }
