"""
Exam Mode Routes
GET /api/exams — List active timed practical exams
POST /api/exams/{id}/start — Start/resume timed exam session with AI DISABLED
POST /api/exams/{id}/autosave — Periodically save exam draft
POST /api/exams/{id}/submit — Submit final exam session
"""

import json
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import get_db, Exam, ExamSession, Problem, LabActivity

router = APIRouter(prefix="/api/exams", tags=["exams"])


class StartExamRequest(BaseModel):
    student_id: str = "STU2024001"


class AutosaveExamRequest(BaseModel):
    student_id: str = "STU2024001"
    code_map: dict # {problem_id: code_string}


class SubmitExamRequest(BaseModel):
    student_id: str = "STU2024001"
    code_map: dict # {problem_id: code_string}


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
def list_exams(student_id: str = "STU2024001", db: Session = Depends(get_db)):
    exams = db.query(Exam).filter(Exam.is_active == True).all()

    results = []
    for e in exams:
        q_ids = _safe_json_loads(e.question_ids, [])
        session = db.query(ExamSession).filter(
            ExamSession.exam_id == e.id,
            ExamSession.student_id == student_id
        ).first()

        status = session.status if session else "scheduled"
        score = session.score if session else 0.0

        results.append({
            "id": e.id,
            "title": e.title,
            "description": e.description,
            "topics": e.topics,
            "duration_minutes": e.duration_minutes,
            "questions_count": len(q_ids),
            "status": status,
            "score": score,
            "created_at": e.created_at.isoformat() if e.created_at else None
        })

    return {"success": True, "exams": results}


@router.post("/{exam_id}/start")
def start_exam(exam_id: int, request: StartExamRequest, db: Session = Depends(get_db)):
    e = db.query(Exam).filter(Exam.id == exam_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="Exam not found")

    q_ids = _safe_json_loads(e.question_ids, [])
    prob_map = {p.id: p for p in db.query(Problem).filter(Problem.id.in_(q_ids)).all()} if q_ids else {}
    problems = [prob_map[qid] for qid in q_ids if qid in prob_map]

    session = db.query(ExamSession).filter(
        ExamSession.exam_id == exam_id,
        ExamSession.student_id == request.student_id
    ).first()

    now = datetime.now(timezone.utc)
    if not session:
        session = ExamSession(
            exam_id=exam_id,
            student_id=request.student_id,
            start_time=now,
            duration_minutes=e.duration_minutes,
            saved_code="{}",
            status="active"
        )
        db.add(session)

        # Log activity
        activity = LabActivity(
            student_id=request.student_id,
            action="exam_start",
            details=f"Started Practical Exam #{exam_id}: {e.title}"
        )
        db.add(activity)

        db.commit()
        db.refresh(session)

    # Calculate remaining time in seconds
    elapsed_sec = (now - session.start_time.replace(tzinfo=timezone.utc)).total_seconds() if session.start_time.tzinfo is None else (now - session.start_time).total_seconds()
    total_sec = e.duration_minutes * 60
    remaining_sec = max(0, int(total_sec - elapsed_sec))

    if remaining_sec <= 0 and session.status == "active":
        session.status = "expired"
        db.commit()

    prob_details = []
    saved_map = _safe_json_loads(session.saved_code, {})

    for p in problems:
        prob_details.append({
            "id": p.id,
            "title": p.title,
            "description": p.description,
            "difficulty": p.difficulty,
            "starter_code": saved_map.get(str(p.id)) or saved_map.get(p.id) or p.starter_code,
            "expected_output": p.expected_output,
            "sample_input": p.sample_input,
            "sample_output": p.sample_output
        })

    return {
        "success": True,
        "session_id": session.id,
        "exam": {
            "id": e.id,
            "title": e.title,
            "description": e.description,
            "topics": e.topics,
            "ai_policy": "none", # EXAM MODE: Strictly NO AI TUTORING
            "duration_minutes": e.duration_minutes,
            "remaining_seconds": remaining_sec,
            "status": session.status,
            "score": session.score,
            "submitted_at": session.submitted_at.isoformat() if session.submitted_at else None,
            "problems": prob_details
        }
    }


@router.post("/{exam_id}/autosave")
def autosave_exam(exam_id: int, request: AutosaveExamRequest, db: Session = Depends(get_db)):
    session = db.query(ExamSession).filter(
        ExamSession.exam_id == exam_id,
        ExamSession.student_id == request.student_id
    ).first()

    if not session:
        e_rec = db.query(Exam).filter(Exam.id == exam_id).first()
        session = ExamSession(
            exam_id=exam_id,
            student_id=request.student_id,
            start_time=datetime.now(timezone.utc),
            duration_minutes=e_rec.duration_minutes if e_rec else 45,
            saved_code=json.dumps(request.code_map),
            status="active"
        )
        db.add(session)
        db.commit()
        return {"success": True, "message": "Exam draft code auto-saved."}

    if session.status == "active":
        session.saved_code = json.dumps(request.code_map)
        db.commit()
        return {"success": True, "message": "Exam draft code auto-saved."}

    return {"success": True, "message": "Exam session submitted or expired; draft preserved."}



def _compare_outputs(actual: str, expected: str) -> bool:
    if not actual and not expected:
        return True
    if not actual or not expected:
        return False
    import re
    norm_act = re.sub(r'\s+', ' ', actual).strip().lower()
    norm_exp = re.sub(r'\s+', ' ', expected).strip().lower()
    return norm_act == norm_exp


@router.post("/{exam_id}/submit")
def submit_exam(exam_id: int, request: SubmitExamRequest, db: Session = Depends(get_db)):
    """
    Directly evaluates and grades the practical exam submission:
    - Compiles and runs student's code for each exam question using GCC MinGW.
    - Evaluates test cases (visible and hidden) to calculate authentic marks.
    - Saves submission history and updates ExamSession with actual score awarded.
    """
    e = db.query(Exam).filter(Exam.id == exam_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="Exam not found")

    session = db.query(ExamSession).filter(
        ExamSession.exam_id == exam_id,
        ExamSession.student_id == request.student_id
    ).first()

    if not session:
        session = ExamSession(
            exam_id=exam_id,
            student_id=request.student_id,
            start_time=datetime.now(timezone.utc),
            duration_minutes=e.duration_minutes,
            saved_code=json.dumps(request.code_map),
            status="active"
        )
        db.add(session)
        db.commit()
        db.refresh(session)

    if session.status in ("submitted", "expired"):
        raise HTTPException(status_code=409, detail=f"Exam session is already {session.status} and cannot be resubmitted.")

    q_ids = _safe_json_loads(e.question_ids, []) if e else []
    prob_map = {p.id: p for p in db.query(Problem).filter(Problem.id.in_(q_ids)).all()} if q_ids else {}
    problems = [prob_map[qid] for qid in q_ids if qid in prob_map]

    total_problems = len(problems) if problems else 1
    max_score = 10.0
    score_per_problem = max_score / total_problems

    total_score = 0.0
    breakdown = []

    from services.gcc_service import compile_and_run_multiple
    from services.anti_hardcoding_service import analyze_c_code_structure
    from database import TestCase, Submission, SubmissionAnalysis, LabActivity, User

    for p in problems:
        code = request.code_map.get(str(p.id)) or request.code_map.get(p.id) or ""
        test_cases = db.query(TestCase).filter(TestCase.problem_id == p.id).all()
        if not test_cases:
            test_cases = [TestCase(input_data=p.sample_input or "", expected_output=p.expected_output or p.sample_output or "", is_hidden=False)]

        total_tc = len(test_cases)
        passed_tc = 0
        hidden_failed = 0
        prob_status = "NOT_ATTEMPTED"
        comp_error = ""
        avg_exec_ms = 0.0
        is_hardcoded = False
        static_res = None

        if code.strip():
            batch = compile_and_run_multiple(code, [tc.input_data for tc in test_cases])
            if not batch.get("compiled"):
                prob_status = "COMPILATION_ERROR"
                comp_error = batch.get("compiler_error", "Compilation failed.")
                prob_score = 0.0
                avg_exec_ms = batch.get("execution_time_ms", 0.0)
            else:
                compiled_ok = True
                total_exec_ms = 0.0
                for tc, run_res in zip(test_cases, batch["results"]):
                    total_exec_ms += run_res.get("execution_time_ms", 0.0)
                    if not run_res["success"]:
                        compiled_ok = False
                        comp_error = run_res.get("compiler_error", "Runtime error.")
                        break
                    actual = (run_res.get("output") or "").strip()
                    expected = (tc.expected_output or "").strip()
                    if _compare_outputs(actual, expected):
                        passed_tc += 1
                    elif tc.is_hidden:
                        hidden_failed += 1

                avg_exec_ms = round(total_exec_ms / max(1, total_tc), 2)
                static_res = analyze_c_code_structure(code, {
                    "requires_input": getattr(p, "requires_input", True),
                    "allows_fixed_output": getattr(p, "allows_fixed_output", False),
                    "expected_output": p.expected_output,
                    "sample_output": p.sample_output,
                })
                if not compiled_ok:
                    prob_status = "RUNTIME_ERROR"
                    prob_score = 0.0
                elif static_res["is_suspicious"] and (hidden_failed > 0 or passed_tc < total_tc):
                    is_hardcoded = True
                    prob_status = "POTENTIALLY_HARDCODED"
                    prob_score = 0.0
                else:
                    prob_score = round((passed_tc / total_tc) * score_per_problem, 2)
                    prob_status = "PASSED" if passed_tc == total_tc else ("PARTIAL" if passed_tc > 0 else "FAILED")
        else:
            prob_score = 0.0

        total_score += prob_score

        # Save individual problem submission
        sub = Submission(
            student_id=request.student_id,
            problem_id=p.id,
            code=code or "// Empty Submission",
            status="passed" if prob_status == "PASSED" else "failed",
            score=prob_score,
            passed_test_cases=passed_tc,
            total_test_cases=total_tc,
            xp_earned=int(prob_score * 10),
            mode="exam",
            execution_time_ms=avg_exec_ms
        )
        db.add(sub)
        db.flush()

        if static_res is not None:
            db.add(SubmissionAnalysis(
                submission_id=sub.id,
                student_id=request.student_id,
                problem_id=p.id,
                status="POTENTIALLY_HARDCODED" if is_hardcoded else ("VALID_SOLUTION" if prob_status == "PASSED" else "WRONG_ANSWER"),
                hardcoding_risk_score=static_res["hardcoding_risk_score"],
                has_input_ops=static_res["has_input_ops"],
                has_static_output=static_res["has_constant_print"],
                hidden_passed_ratio=1.0 if prob_status == "PASSED" else 0.0,
                static_analysis_summary=json.dumps(static_res["evidence"]),
                evidence_notes="; ".join(static_res["evidence"]),
                review_status="flagged" if is_hardcoded else "approved",
            ))

        breakdown.append({
            "problem_id": p.id,
            "title": p.title,
            "score": prob_score,
            "max_score": round(score_per_problem, 2),
            "passed_cases": passed_tc,
            "total_cases": total_tc,
            "status": prob_status,
            "compiler_error": comp_error if prob_status in ("COMPILATION_ERROR", "RUNTIME_ERROR") else None
        })

    total_score = min(10.0, max(0.0, round(total_score, 1)))

    session.saved_code = json.dumps(request.code_map)
    session.status = "submitted"
    session.submitted_at = datetime.now(timezone.utc)
    session.score = total_score

    # Award XP to student profile
    user = db.query(User).filter(User.user_id == request.student_id).first()
    if user:
        user.current_xp += int(total_score * 10)
        user.level = max(1, (user.current_xp // 350) + 1)

    # Log completion activity
    activity = LabActivity(
        student_id=request.student_id,
        action="exam_submit",
        details=f"Completed Practical Exam #{exam_id}: {e.title} with Score: {total_score}/10"
    )
    db.add(activity)

    db.commit()

    # Record real-time pairwise similarity for submitted exam solutions
    try:
        from services.code_integrity_service import analyze_and_store_submission_integrity
        for p in problems:
            c = request.code_map.get(str(p.id)) or request.code_map.get(p.id) or ""
            if c.strip():
                analyze_and_store_submission_integrity(
                    student_id=request.student_id,
                    problem_id=p.id,
                    submitted_code=c,
                    exam_id=exam_id,
                    db=db,
                )
    except Exception:
        pass

    return {
        "success": True,
        "status": "submitted",
        "score": total_score,
        "max_score": 10.0,
        "percentage": round((total_score / 10.0) * 100, 1),
        "breakdown": breakdown,
        "message": f"Practical Exam evaluated successfully. Marks Awarded: {total_score} / 10.0"
    }

