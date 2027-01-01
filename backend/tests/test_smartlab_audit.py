"""
Isolated Automated Audit & E2E Verification Suite for SMART LAB.
Uses a dedicated temporary SQLite database so production backend/data/ailab.db is NEVER modified.
"""

import io
import os
import sys
import json
import tempfile
import shutil
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Point DB to a temporary directory BEFORE importing database/app
_TMP_DIR = tempfile.mkdtemp(prefix="smartlab_pytest_")
_TEST_DB_PATH = os.path.join(_TMP_DIR, "test_ailab.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"

import database  # noqa: E402

# Rebind engine with check_same_thread=False for FastAPI TestClient thread pool
_test_engine = create_engine(
    f"sqlite:///{_TEST_DB_PATH}",
    connect_args={"check_same_thread": False},
)
database.engine = _test_engine
database.DATABASE_URL = f"sqlite:///{_TEST_DB_PATH}"
database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_test_engine)
database.init_db_and_seed()

# Ensure services that imported SessionLocal directly also use the isolated test DB
import services.evaluation_service as evaluation_service  # noqa: E402
import services.practice_service as practice_service  # noqa: E402
import services.code_integrity_service as code_integrity_service  # noqa: E402

evaluation_service.SessionLocal = database.SessionLocal
practice_service.SessionLocal = database.SessionLocal
code_integrity_service.SessionLocal = database.SessionLocal

from fastapi.testclient import TestClient  # noqa: E402
import app as app_module  # noqa: E402
from services.gcc_service import compile_and_run, compile_and_run_multiple  # noqa: E402
from services.groq_service import analyze_compiler_error, analyze_test_failure  # noqa: E402
from services.code_integrity_service import compute_code_similarity_score  # noqa: E402
from services.anti_hardcoding_service import analyze_c_code_structure  # noqa: E402
from services.pdf_extraction_service import fallback_heuristic_extraction  # noqa: E402

client = TestClient(app_module.app)


def teardown_module(module):
    _test_engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


# ── 1. Health & Page Serving ──────────────────────────────────────────────

def test_health_endpoint():
    r = client.get("/api/health")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "ok"
    assert d["gcc_available"] is True
    assert d["gcc_path"] and os.path.isfile(d["gcc_path"])
    assert d["gcc_version"]
    assert d["database"] == "sqlite"
    assert d["active_problems"] >= 16


@pytest.mark.parametrize("path", [
    "/", "/login.html",
    "/student/dashboard.html", "/student/problems.html", "/student/lab.html",
    "/student/progress.html", "/student/achievements.html", "/student/exams.html",
    "/student/exam.html", "/student/writeup.html",
    "/faculty/dashboard.html", "/faculty/students.html", "/faculty/manual.html",
])
def test_all_frontend_pages_serve_200(path):
    r = client.get(path)
    assert r.status_code == 200
    assert len(r.text) > 100


# ── 2. Authentication, Authorization & Registration ───────────────────────

def test_auth_register_login_me_and_validations():
    # Missing / short password
    r = client.post("/api/auth/register", json={"user_id": "STU_NEW1", "full_name": "Test User", "password": "123"})
    assert r.status_code == 400

    # Faculty self-registration blocked
    r = client.post("/api/auth/register", json={"user_id": "FAC_FAKE", "full_name": "Fake Fac", "password": "password123", "role": "faculty"})
    assert r.status_code == 403

    # Valid registration
    r = client.post("/api/auth/register", json={"user_id": "STU_NEW1", "full_name": "Test Student", "password": "password123", "section": "B"})
    assert r.status_code == 201
    reg = r.json()
    assert reg["success"] is True
    assert reg["access_token"]
    assert reg["role"] == "student"

    # Duplicate registration blocked
    r = client.post("/api/auth/register", json={"user_id": "STU_NEW1", "full_name": "Dup", "password": "password123"})
    assert r.status_code == 409

    # Wrong password rejected
    r = client.post("/api/auth/login", json={"user_id": "STU_NEW1", "role": "student", "password": "wrongpassword"})
    assert r.status_code == 401

    # Role mismatch rejected
    r = client.post("/api/auth/login", json={"user_id": "STU_NEW1", "role": "faculty", "password": "password123"})
    assert r.status_code == 403

    # Unknown faculty rejected
    r = client.post("/api/auth/login", json={"user_id": "FAC_UNKNOWN_999", "role": "faculty", "password": "password123"})
    assert r.status_code == 401

    # Valid login returns token
    r = client.post("/api/auth/login", json={"user_id": "STU_NEW1", "role": "student", "password": "password123"})
    assert r.status_code == 200
    token = r.json()["access_token"]

    # /api/auth/me works with valid token and rejects bad/missing token
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer invalid.token"}).status_code == 401
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["user_id"] == "STU_NEW1"


# ── 3. GCC Compilation, Sandbox Isolation & Diagnostics ───────────────────

def test_gcc_sandbox_blocks_secret_and_file_leaks():
    os.environ["SMARTLAB_TEST_SECRET"] = "DO_NOT_LEAK_12345"
    code = r'''
#include <stdio.h>
#include <stdlib.h>
int main() {
    const char *s = getenv("SMARTLAB_TEST_SECRET");
    const char *g = getenv("GROQ_API_KEY");
    FILE *f1 = fopen(".env", "r");
    FILE *f2 = fopen("backend/data/ailab.db", "r");
    printf("secret=%s groq=%s f1=%s f2=%s\n",
           s ? "LEAK" : "NONE",
           g ? "LEAK" : "NONE",
           f1 ? "OPEN" : "NULL",
           f2 ? "OPEN" : "NULL");
    if (f1) fclose(f1);
    if (f2) fclose(f2);
    return 0;
}
'''
    res = compile_and_run(code)
    assert res["success"] is True
    assert res["output"] == "secret=NONE groq=NONE f1=NULL f2=NULL", f"Sandbox leak detected: {res['output']}"


def test_gcc_output_truncation():
    code = r'''
#include <stdio.h>
int main() {
    for (int i = 0; i < 80000; i++) putchar('A');
    return 0;
}
'''
    res = compile_and_run(code, timeout_sec=5)
    assert res["success"] is True
    assert "Output truncated at 64 KB" in res["output"]


def test_gcc_compile_and_run_multiple_and_runtime_errors():
    code = '#include <stdio.h>\nint main(){int a,b; if(scanf("%d %d",&a,&b)==2) printf("%d",a+b); return 0;}\n'
    batch = compile_and_run_multiple(code, ["2 3", "10 20", "-5 8"])
    assert batch["compiled"] is True
    assert [r["output"] for r in batch["results"]] == ["5", "30", "3"]

    div_zero = '#include <stdio.h>\nint main(){int a=10,b=0; printf("%d",a/b); return 0;}\n'
    r = compile_and_run(div_zero, timeout_sec=3)
    assert r["success"] is False
    assert r.get("error_type") == "runtime"

    inf_loop = '#include <stdio.h>\nint main(){while(1){} return 0;}\n'
    r = compile_and_run(inf_loop, timeout_sec=2)
    assert r["success"] is False
    assert r.get("error_type") == "timeout"


def test_gcc_syntax_and_warning_diagnostics():
    unclosed_if = '#include <stdio.h>\nint main() {\n    int x = 5;\n    if (x > 0) {\n        printf("pos");\n    return 0;\n}\n'
    r = client.post("/api/compiler/run", json={"code": unclosed_if, "mode": "practice"}).json()
    assert r["success"] is False
    assert r["ai_feedback"]["actual_error_line"] == 4

    assign_if = '#include <stdio.h>\nint main() {\n    int x = 0;\n    if (x = 5) printf("yes");\n    return 0;\n}\n'
    r = client.post("/api/compiler/run", json={"code": assign_if, "mode": "practice"}).json()
    assert r["success"] is True
    assert len(r["warnings"]) >= 1
    assert r.get("warning_feedback") is not None


# ── 4. Student Submission, Anti-Hardcoding & Double-XP Guard ──────────────

def test_submission_workflow_and_validations():
    # Empty submission rejected
    assert client.post("/api/submissions", json={"student_id": "STU2024001", "problem_id": 2, "code": "   "}).status_code == 400
    # Nonexistent problem 404
    assert client.post("/api/submissions", json={"student_id": "STU2024001", "problem_id": 99999, "code": "int main(){return 0;}"}).status_code == 404
    # Feedback validation
    assert client.post("/api/feedback", json={"student_id": "STU2024001", "problem_id": 2, "difficulty_rating": 9}).status_code == 400
    assert client.post("/api/feedback", json={"student_id": "STU2024001", "problem_id": 99999, "difficulty_rating": 3}).status_code == 404
    assert client.post("/api/feedback", json={"student_id": "STU2024001", "problem_id": 2, "difficulty_rating": 4, "comment": "Good"}).status_code == 200

    # Hardcoded answer flagged on Problem 2
    fake = '#include <stdio.h>\nint main(){ printf("Sum = 15\\n"); return 0; }'
    r_fake = client.post("/api/submissions", json={"student_id": "STU_FLOW", "problem_id": 2, "code": fake}).json()
    assert r_fake["is_hardcoded"] is True
    assert r_fake["status"] == "POTENTIALLY_HARDCODED"

    # Register fresh student to verify XP awarded once
    client.post("/api/auth/register", json={"user_id": "STU_XP1", "full_name": "XP Tester", "password": "password123"})
    valid = '#include <stdio.h>\nint main(){int a,b; if(scanf("%d %d",&a,&b)==2) printf("Sum = %d\\n", a+b); return 0;}'
    r1 = client.post("/api/submissions", json={"student_id": "STU_XP1", "problem_id": 2, "code": valid}).json()
    assert r1["success"] is True and r1["score"] == 10.0 and r1["xp_earned"] > 0

    r2 = client.post("/api/submissions", json={"student_id": "STU_XP1", "problem_id": 2, "code": valid}).json()
    assert r2["success"] is True and r2["score"] == 10.0 and r2["xp_earned"] == 0

    # Student progress reflects real submission
    prog = client.get("/api/student/progress?student_id=STU_XP1").json()
    assert prog["success"] is True
    assert prog["profile"]["problems_completed"] == 1
    assert prog["profile"]["total_attempts"] == 2


# ── 5. Write-Up & Exam Workflows (AI Disabled + No Resubmit) ──────────────

def test_writeup_and_exam_workflows():
    # Write-up workflow
    w_start = client.post("/api/writeups/1/start", json={"student_id": "STU_WU1"}).json()
    assert w_start["success"] is True
    q_ids = [p["id"] for p in w_start["writeup"]["problems"]]
    assert q_ids == [1, 2], f"Expected ordered question_ids [1, 2], got {q_ids}"

    client.post("/api/writeups/1/autosave", json={
        "student_id": "STU_WU1",
        "code_map": {"1": '#include <stdio.h>\nint main(){printf("Hello, World!\\n");return 0;}'},
        "analysis_map": {"1": {"algo": "Print greeting", "time": "O(1)", "space": "O(1)", "edge": "None"}},
    })
    w_sub = client.post("/api/writeups/1/submit", json={
        "student_id": "STU_WU1",
        "code_map": {
            "1": '#include <stdio.h>\nint main(){printf("Hello, World!\\n");return 0;}',
            "2": '#include <stdio.h>\nint main(){int a,b; if(scanf("%d %d",&a,&b)==2) printf("Sum = %d\\n",a+b); return 0;}',
        }
    })
    assert w_sub.status_code == 200 and w_sub.json()["score"] == 10.0
    # Duplicate write-up resubmit rejected
    assert client.post("/api/writeups/1/submit", json={"student_id": "STU_WU1", "code_map": {}}).status_code == 409

    # Exam workflow + strict AI disabled check
    e_start = client.post("/api/exams/1/start", json={"student_id": "STU_EX1"}).json()
    assert e_start["success"] is True and e_start["exam"]["ai_policy"] == "none"

    err_run = client.post("/api/compiler/run", json={"code": "int main(){return}", "mode": "exam"}).json()
    assert err_run["ai_feedback"]["ai_disabled"] is True
    assert analyze_compiler_error("int main(){}", "err", 1, mode="exam")["ai_disabled"] is True
    assert analyze_test_failure("int main(){}", "T", "D", [{"input": "1", "expected": "2", "actual": "3"}], mode="exam")["ai_disabled"] is True

    e_sub = client.post("/api/exams/1/submit", json={
        "student_id": "STU_EX1",
        "code_map": {
            "2": '#include <stdio.h>\nint main(){int a,b; if(scanf("%d %d",&a,&b)==2) printf("Sum = %d\\n",a+b); return 0;}',
            "4": '#include <stdio.h>\nint main(){int n; if(scanf("%d",&n)==1) printf(n%2==0?"Even\\n":"Odd\\n"); return 0;}',
            "6": '#include <stdio.h>\nint main(){int n; if(scanf("%d",&n)==1){int p=n>1; for(int i=2;i*i<=n;i++) if(n%i==0){p=0;break;} printf(p?"Prime\\n":"Not Prime\\n");} return 0;}',
        }
    })
    assert e_sub.status_code == 200 and e_sub.json()["score"] == 10.0
    assert client.post("/api/exams/1/submit", json={"student_id": "STU_EX1", "code_map": {}}).status_code == 409


# ── 6. Faculty CRUD, Cascade Cleanup, Similarity & PDF Validation ─────────

def test_faculty_crud_validations_and_cascade():
    # Problem validation
    assert client.post("/api/faculty/problems/create", json={"title": "", "description": "desc"}).status_code == 400
    assert client.post("/api/faculty/problems/create", json={"title": "T", "description": "D", "difficulty": "extreme"}).status_code == 400

    # Create problem -> create exam referencing it -> delete problem -> verify exam cleaned
    p_res = client.post("/api/faculty/problems/create", json={
        "title": "Audit Double Number",
        "description": "Read N and print 2*N",
        "topic": "Arithmetic",
        "difficulty": "easy",
        "sample_input": "5",
        "sample_output": "10",
        "expected_output": "10",
        "test_cases": [{"input_data": "5", "expected_output": "10", "is_hidden": False}],
    })
    assert p_res.status_code == 200
    pid = p_res.json()["problem_id"]

    # Update preserves secondary concept
    u_res = client.put(f"/api/faculty/problems/{pid}", json={
        "title": "Audit Double Number Updated",
        "description": "Read N and print 2*N",
        "topic": "Math",
        "difficulty": "easy",
        "sample_input": "5",
        "sample_output": "10",
        "expected_output": "10",
    })
    assert u_res.status_code == 200
    p_get = client.get(f"/api/problems/{pid}").json()["problem"]
    assert "Math" in p_get["concepts"] and "Arithmetic" in p_get["concepts"]

    # Assessment validations
    assert client.post("/api/faculty/writeups", json={"title": "", "description": "d", "question_ids": [pid]}).status_code == 400
    assert client.post("/api/faculty/exams", json={"title": "Bad", "description": "d", "duration_minutes": 0, "question_ids": [pid]}).status_code == 400
    assert client.post("/api/faculty/exams", json={"title": "Bad", "description": "d", "question_ids": [999999]}).status_code == 400

    e_res = client.post("/api/faculty/exams", json={"title": "Cascade Exam", "description": "d", "duration_minutes": 20, "question_ids": [pid, 2]})
    assert e_res.status_code == 200
    eid = e_res.json()["exam_id"]

    assert client.delete(f"/api/faculty/problems/{pid}").status_code == 200
    # Verify dangling pid removed from exam
    ex_list = client.get("/api/faculty/exams").json()["exams"]
    target_ex = next(x for x in ex_list if x["id"] == eid)
    assert pid not in target_ex["question_ids"] and 2 in target_ex["question_ids"]
    assert client.delete(f"/api/faculty/exams/{eid}").status_code == 200

    # Invalid review status rejected
    assert client.post("/api/faculty/review_submission/1?status=bogus").status_code == 400
    assert client.post("/api/faculty/review_similarity/1?status=bogus").status_code == 400

    # Dashboard & student roster
    dash = client.get("/api/faculty/dashboard").json()
    assert dash["success"] is True and dash["metrics"]["total_students"] >= 6
    assert client.get("/api/faculty/students").json()["success"] is True
    assert client.get("/api/faculty/students/STU2024001").status_code == 200
    assert client.get("/api/faculty/students/NONEXISTENT").status_code == 404


def test_similarity_and_pdf_validation():
    # Variable-renamed code detected as highly similar
    c1 = '#include <stdio.h>\nint main(){int a,b; scanf("%d %d",&a,&b); int s=a+b; printf("%d",s); return 0;}'
    c2 = '#include <stdio.h>\nint main(){\n // renamed\n int x, y;\n scanf("%d %d", &x, &y);\n int total = x + y;\n printf("%d", total);\n return 0;\n}'
    sim = compute_code_similarity_score(c1, c2)
    assert sim["similarity_percentage"] >= 90.0

    # PDF upload validations
    assert client.post("/api/faculty/manual/upload", files={"file": ("notes.txt", b"hello", "text/plain")}).status_code == 400
    assert client.post("/api/faculty/manual/upload", files={"file": ("empty.pdf", b"", "application/pdf")}).status_code == 400
    corrupt = client.post("/api/faculty/manual/upload", files={"file": ("corrupt.pdf", b"%PDF-NOT-REAL-DATA", "application/pdf")})
    assert corrupt.status_code == 422

    # Heuristic extraction check
    txt = "Experiment 1: Sum\nProblem Statement: Read two numbers.\nSample Input: 2 3\nSample Output: 5\n#include <stdio.h>\nint main(){int a,b; scanf(\"%d %d\",&a,&b); printf(\"%d\",a+b); return 0;}"
    progs = fallback_heuristic_extraction(txt)
    assert len(progs) >= 1 and progs[0]["validation_report"]["valid_syntax"] is True


def test_optional_rbac_middleware_and_realtime_similarity():
    # Verify ENFORCE_AUTH=true enforces bearer token + faculty role
    os.environ["ENFORCE_AUTH"] = "true"
    try:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/faculty/dashboard").status_code == 401
        assert client.get("/api/student/progress").status_code == 401

        stu_tok = client.post("/api/auth/login", json={"user_id": "STU2024001", "role": "student"}).json()["access_token"]
        fac_tok = client.post("/api/auth/login", json={"user_id": "FAC2024001", "role": "faculty"}).json()["access_token"]

        assert client.get("/api/student/progress?student_id=STU2024001", headers={"Authorization": f"Bearer {stu_tok}"}).status_code == 200
        assert client.get("/api/faculty/dashboard", headers={"Authorization": f"Bearer {stu_tok}"}).status_code == 403
        assert client.get("/api/faculty/dashboard", headers={"Authorization": f"Bearer {fac_tok}"}).status_code == 200
    finally:
        os.environ.pop("ENFORCE_AUTH", None)

    # Verify real-time similarity report generated automatically on valid matching submissions & review_similarity toggles is_flagged
    same_code = '#include <stdio.h>\nint main(){int x,y; if(scanf("%d %d",&x,&y)==2) printf("Sum = %d\\n",x+y); return 0;}'
    renamed_code = '#include <stdio.h>\nint main(){int m,n; if(scanf("%d %d",&m,&n)==2) printf("Sum = %d\\n",m+n); return 0;}'
    assert client.post("/api/submissions", json={"student_id": "STU_SIM_A", "problem_id": 2, "code": same_code}).json()["success"] is True
    assert client.post("/api/submissions", json={"student_id": "STU_SIM_B", "problem_id": 2, "code": renamed_code}).json()["success"] is True

    sim_list = client.get("/api/faculty/similarity").json()["similarity_reports"]
    match = next((r for r in sim_list if r["student_id_1"] == "STU_SIM_B" and r["student_id_2"] == "STU_SIM_A"), None)
    assert match is not None and match["similarity_percentage"] >= 90.0 and match["is_flagged"] is True

    assert client.post(f"/api/faculty/review_similarity/{match['id']}?status=dismissed").status_code == 200
    updated = next(r for r in client.get("/api/faculty/similarity").json()["similarity_reports"] if r["id"] == match["id"])
    assert updated["review_status"] == "dismissed" and updated["is_flagged"] is False

