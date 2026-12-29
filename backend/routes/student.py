"""
Student Progress & Analytics Routes
GET /api/student/progress — Fetch student profile, XP, streak, concepts breakdown & submission history
GET /api/student/submissions — List student submission history
"""

import json
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db, User, Submission, Problem, WriteUpSession, ExamSession, LabActivity

router = APIRouter(prefix="/api/student", tags=["student"])


def _safe_json_list(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except Exception:
        return []


@router.get("/progress")
def get_student_progress(student_id: str = "STU2024001", db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == student_id).first()
    if not user:
        user = User(user_id=student_id, full_name="Student " + student_id, role="student", current_xp=0, level=1, rank="Novice Coder", streak_days=1, section="A")

    submissions = db.query(Submission).filter(Submission.student_id == student_id).order_by(Submission.timestamp.asc()).all()
    all_problems = db.query(Problem).filter(Problem.is_active == True).order_by(Problem.id.asc()).all()
    total_problems = len(all_problems)

    completed_ids = set()
    passed_subs_count = 0
    total_attempts = len(submissions)
    total_score_sum = 0.0
    creative_count = 0
    perfect_count = 0
    compile_error_count = db.query(LabActivity).filter(
        LabActivity.student_id == student_id,
        LabActivity.action == "compile_error"
    ).count()
    writeups_completed = db.query(WriteUpSession).filter(
        WriteUpSession.student_id == student_id,
        WriteUpSession.status == "submitted"
    ).count()
    exams_completed = db.query(ExamSession).filter(
        ExamSession.student_id == student_id,
        ExamSession.status == "submitted"
    ).count()

    # Track debugging resolution: problems that had a failure/compile error before passing
    problem_outcomes = {}
    for s in submissions:
        is_ok = s.status in ["completed", "passed"]
        if is_ok:
            completed_ids.add(s.problem_id)
            passed_subs_count += 1
        if s.score >= 10.0:
            perfect_count += 1
        total_score_sum += s.score
        if s.is_creative:
            creative_count += 1
        problem_outcomes.setdefault(s.problem_id, []).append(is_ok)

    errors_total = compile_error_count + sum(1 for s in submissions if s.status not in ["completed", "passed"])
    errors_resolved = sum(1 for outs in problem_outcomes.values() if (False in outs and True in outs))
    # Also count solved problems after compile error activities
    if errors_resolved == 0 and compile_error_count > 0 and completed_ids:
        errors_resolved = min(compile_error_count, len(completed_ids))

    avg_score = round(total_score_sum / total_attempts, 1) if total_attempts > 0 else 0.0
    success_rate = round((passed_subs_count / total_attempts) * 100) if total_attempts > 0 else 0
    problems_completed = len(completed_ids)
    problems_remaining = max(0, total_problems - problems_completed)

    # First-run success rate across problems
    first_run_successes = sum(1 for outs in problem_outcomes.values() if outs and outs[0])
    first_run_rate = round((first_run_successes / len(problem_outcomes)) * 100) if problem_outcomes else 0

    # Dynamic Concept Mastery Calculation
    CORE_CONCEPTS = [
        "Variables & I/O",
        "Conditionals",
        "Iteration & Loops",
        "Arrays & Strings",
        "Modular Functions",
        "Pointers & Memory"
    ]

    concept_scores = {c: [] for c in CORE_CONCEPTS}
    concept_problems_count = {c: 0 for c in CORE_CONCEPTS}
    concept_completed_count = {c: 0 for c in CORE_CONCEPTS}
    prob_concept_map = {}

    for p in all_problems:
        concepts = _safe_json_list(p.concepts)
        matched = set()
        for c in concepts:
            c_lower = str(c).lower()
            if any(k in c_lower for k in ["io", "printf", "scanf", "variable", "basic", "arithmetic", "stdio"]):
                matched.add("Variables & I/O")
            if any(k in c_lower for k in ["conditional", "if", "switch", "branch", "modulus", "comparison"]):
                matched.add("Conditionals")
            if any(k in c_lower for k in ["loop", "iterat", "while", "for", "sequence", "prime", "factorial"]):
                matched.add("Iteration & Loops")
            if any(k in c_lower for k in ["array", "string", "matrix", "search", "sort"]):
                matched.add("Arrays & Strings")
            if any(k in c_lower for k in ["function", "modular", "recursion"]):
                matched.add("Modular Functions")
            if any(k in c_lower for k in ["pointer", "memory", "struct", "union", "malloc"]):
                matched.add("Pointers & Memory")
        if not matched:
            matched.add("Variables & I/O")
        prob_concept_map[p.id] = list(matched)
        for mc in matched:
            concept_problems_count[mc] += 1
            if p.id in completed_ids:
                concept_completed_count[mc] += 1

    for s in submissions:
        for mc in prob_concept_map.get(s.problem_id, []):
            if mc in concept_scores:
                concept_scores[mc].append(s.score)

    concepts_breakdown = []
    journey_nodes = []
    for idx, c in enumerate(CORE_CONCEPTS):
        scores = concept_scores[c]
        if scores:
            mastery = min(100, int((sum(scores) / (len(scores) * 10.0)) * 100))
        else:
            mastery = 0

        if mastery >= 80:
            status = "Mastered"
            node_status = "completed"
        elif mastery >= 60:
            status = "Proficient"
            node_status = "in-progress"
        elif mastery >= 30:
            status = "Practicing"
            node_status = "in-progress"
        else:
            status = "Needs Focus" if scores else "Not Started"
            node_status = "in-progress" if scores else ("available" if idx == 0 else "locked")

        concepts_breakdown.append({
            "concept": c,
            "mastery": mastery,
            "status": status,
            "attempts": len(scores),
            "problems_total": concept_problems_count[c],
            "problems_completed": concept_completed_count[c]
        })
        journey_nodes.append({
            "id": idx + 1,
            "name": c,
            "status": node_status,
            "mastery": mastery,
            "problems": concept_problems_count[c],
            "completed": concept_completed_count[c]
        })

    # Weekly Progress grouped by ISO week from real submissions
    weekly_map = {}
    for s in submissions:
        if not s.timestamp:
            continue
        iso = s.timestamp.isocalendar()
        key = (iso[0], iso[1])
        label = f"W{iso[1]}"
        entry = weekly_map.setdefault(key, {"week": label, "scores": [], "passed": 0, "total": 0})
        entry["scores"].append(s.score)
        entry["total"] += 1
        if s.status in ["completed", "passed"]:
            entry["passed"] += 1

    weekly_progress = []
    for key in sorted(weekly_map.keys())[-8:]:
        e = weekly_map[key]
        weekly_progress.append({
            "week": e["week"],
            "avgScore": round(sum(e["scores"]) / len(e["scores"]), 1),
            "successRate": round((e["passed"] / e["total"]) * 100),
            "problems": e["total"]
        })

    # Recommended next problem (first pending active problem)
    recommended_problem = None
    for p in all_problems:
        if p.id not in completed_ids:
            recommended_problem = {
                "id": p.id,
                "title": p.title,
                "difficulty": p.difficulty,
                "concepts": _safe_json_list(p.concepts),
                "xp_reward": p.xp_reward
            }
            break

    # Dynamic Achievements derived from real DB milestones
    achievements = [
        {"id": "first_step", "icon": "🚀", "title": "First Compilation", "description": "Submit your first C programming solution to the evaluator.", "xp": 50, "earned": total_attempts >= 1},
        {"id": "problem_solver_3", "icon": "🧩", "title": "Logic Builder", "description": "Successfully complete 3 distinct laboratory problems.", "xp": 150, "earned": problems_completed >= 3},
        {"id": "problem_solver_5", "icon": "⚡", "title": "Code Sprinter", "description": "Successfully complete 5 distinct laboratory problems.", "xp": 250, "earned": problems_completed >= 5},
        {"id": "problem_solver_10", "icon": "🏆", "title": "Lab Champion", "description": "Successfully complete 10 distinct laboratory problems.", "xp": 500, "earned": problems_completed >= 10},
        {"id": "perfect_score", "icon": "🎯", "title": "Precision Engineer", "description": "Achieve a perfect 10.0 / 10.0 score passing all hidden test cases.", "xp": 150, "earned": perfect_count >= 1},
        {"id": "creative_mind", "icon": "✨", "title": "Creative Architect", "description": "Solve a problem using an alternative optimal approach (pointers, bitwise, ternary, or helper functions).", "xp": 200, "earned": creative_count >= 1},
        {"id": "writeup_done", "icon": "📝", "title": "Technical Writer", "description": "Submit a graded Weekly Laboratory Write-Up session.", "xp": 200, "earned": writeups_completed >= 1},
        {"id": "exam_done", "icon": "🛡️", "title": "Exam Veteran", "description": "Complete an official proctored Practical Examination.", "xp": 300, "earned": exams_completed >= 1},
    ]

    # Recent Submissions List
    recent_submissions = []
    sub_list = db.query(Submission).filter(Submission.student_id == student_id).order_by(Submission.timestamp.desc()).limit(20).all()
    for sub in sub_list:
        prob = db.query(Problem).filter(Problem.id == sub.problem_id).first()
        recent_submissions.append({
            "id": sub.id,
            "problem_id": sub.problem_id,
            "problem_title": prob.title if prob else f"Problem #{sub.problem_id}",
            "status": sub.status,
            "score": sub.score,
            "passed_test_cases": sub.passed_test_cases,
            "total_test_cases": sub.total_test_cases,
            "xp_earned": sub.xp_earned,
            "mode": sub.mode,
            "is_creative": sub.is_creative,
            "timestamp": sub.timestamp.isoformat() if sub.timestamp else None
        })

    return {
        "success": True,
        "profile": {
            "user_id": user.user_id,
            "full_name": user.full_name,
            "email": user.email or f"{user.user_id.lower()}@college.edu",
            "section": user.section,
            "current_xp": user.current_xp,
            "level": user.level,
            "rank": user.rank,
            "streak_days": user.streak_days,
            "problems_completed": problems_completed,
            "problems_remaining": problems_remaining,
            "total_problems": total_problems,
            "average_score": avg_score,
            "success_rate": success_rate,
            "first_run_rate": first_run_rate,
            "total_attempts": total_attempts,
            "creative_solutions": creative_count,
            "errors_resolved": errors_resolved,
            "errors_total": errors_total,
            "writeups_completed": writeups_completed,
            "exams_completed": exams_completed
        },
        "recommended_problem": recommended_problem,
        "concepts_breakdown": concepts_breakdown,
        "journey_nodes": journey_nodes,
        "weekly_progress": weekly_progress,
        "achievements": achievements,
        "recent_submissions": recent_submissions
    }


@router.get("/submissions")
def list_student_submissions(student_id: str = "STU2024001", db: Session = Depends(get_db)):
    submissions = db.query(Submission).filter(Submission.student_id == student_id).order_by(Submission.timestamp.desc()).all()
    results = []
    for s in submissions:
        p = db.query(Problem).filter(Problem.id == s.problem_id).first()
        results.append({
            "id": s.id,
            "problem_id": s.problem_id,
            "problem_title": p.title if p else f"Problem #{s.problem_id}",
            "code": s.code,
            "status": s.status,
            "score": s.score,
            "passed_test_cases": s.passed_test_cases,
            "total_test_cases": s.total_test_cases,
            "xp_earned": s.xp_earned,
            "mode": s.mode,
            "is_creative": s.is_creative,
            "execution_time_ms": s.execution_time_ms,
            "timestamp": s.timestamp.isoformat() if s.timestamp else None
        })

    return {"success": True, "submissions": results}
