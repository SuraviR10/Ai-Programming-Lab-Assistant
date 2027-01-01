/* ═══════════════════════════════════════════════════════════════
   CODEVERSE — API Client Engine (api.js)
   Communicates directly with FastAPI backend services
   ═══════════════════════════════════════════════════════════════ */

const API = (() => {
  const BASE_URL = window.location.origin;

  function getStudentId() {
    return localStorage.getItem('codeverse_user_id') || 'STU2024001';
  }

  function getRole() {
    return localStorage.getItem('codeverse_role') || 'student';
  }

  function getToken() {
    return localStorage.getItem('codeverse_token') || '';
  }

  async function request(endpoint, options = {}) {
    const url = `${BASE_URL}${endpoint}`;
    const token = getToken();
    const headers = {
      'Content-Type': 'application/json',
      ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
      ...(options.headers || {})
    };

    try {
      const response = await fetch(url, { ...options, headers });
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new Error(errorData.detail || `Server error (${response.status})`);
      }
      return await response.json();
    } catch (err) {
      console.warn(`[API] Endpoint call failed: ${endpoint}`, err);
      throw err;
    }
  }

  // ── System Health API ──
  async function getHealth() {
    return await request('/api/health');
  }

  // ── Auth API ──
  async function login(userId, role = 'student', password = null) {
    const body = { user_id: userId, role };
    if (password) body.password = password;
    const data = await request('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify(body)
    });
    if (data.success) {
      if (data.access_token) localStorage.setItem('codeverse_token', data.access_token);
      localStorage.setItem('codeverse_user_id', data.user_id);
      localStorage.setItem('codeverse_user_name', data.full_name);
      localStorage.setItem('codeverse_role', data.role);
      localStorage.setItem('codeverse_xp', String(data.current_xp || 0));
      localStorage.setItem('codeverse_streak', String(data.streak_days || 0));
      localStorage.setItem('codeverse_level', String(data.level || 1));
      localStorage.setItem('codeverse_rank', data.rank || 'Novice Coder');
    }
    return data;
  }

  async function register(userId, fullName, password, email = '', section = 'A') {
    const data = await request('/api/auth/register', {
      method: 'POST',
      body: JSON.stringify({ user_id: userId, full_name: fullName, password, email, section, role: 'student' })
    });
    if (data.success) {
      if (data.access_token) localStorage.setItem('codeverse_token', data.access_token);
      localStorage.setItem('codeverse_user_id', data.user_id);
      localStorage.setItem('codeverse_user_name', data.full_name);
      localStorage.setItem('codeverse_role', data.role);
    }
    return data;
  }

  async function getCurrentUser() {
    return await request('/api/auth/me');
  }

  function logout() {
    ['codeverse_token', 'codeverse_user_id', 'codeverse_user_name', 'codeverse_role', 'codeverse_xp', 'codeverse_streak', 'codeverse_level', 'codeverse_rank'].forEach(k => localStorage.removeItem(k));
  }

  // ── Problems API ──
  async function getProblems() {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/problems?student_id=${studentId}`);
  }

  async function getProblem(id) {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/problems/${id}?student_id=${studentId}`);
  }

  // ── Compiler & Submission API ──
  async function runCode(code, problemId = null, inputData = null, mode = 'practice') {
    return await request('/api/compiler/run', {
      method: 'POST',
      body: JSON.stringify({
        code,
        problem_id: problemId,
        input_data: inputData,
        mode,
        student_id: getStudentId()
      })
    });
  }

  async function submitSolution(problemId, code, mode = 'practice') {
    const studentId = getStudentId();
    return await request('/api/submissions', {
      method: 'POST',
      body: JSON.stringify({
        student_id: studentId,
        problem_id: problemId,
        code,
        mode
      })
    });
  }

  async function submitFeedback(problemId, rating, comment = '') {
    const studentId = getStudentId();
    return await request('/api/feedback', {
      method: 'POST',
      body: JSON.stringify({
        student_id: studentId,
        problem_id: problemId,
        difficulty_rating: rating,
        comment
      })
    });
  }

  // ── Write-Ups API ──
  async function getWriteups() {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/writeups?student_id=${studentId}`);
  }

  async function startWriteup(id) {
    const studentId = getStudentId();
    return await request(`/api/writeups/${id}/start`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId })
    });
  }

  async function autosaveWriteup(id, codeMap, analysisMap = null) {
    const studentId = getStudentId();
    return await request(`/api/writeups/${id}/autosave`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, code_map: codeMap, analysis_map: analysisMap })
    });
  }

  async function submitWriteup(id, codeMap, analysisMap = null) {
    const studentId = getStudentId();
    return await request(`/api/writeups/${id}/submit`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, code_map: codeMap, analysis_map: analysisMap })
    });
  }

  // ── Exams API ──
  async function getExams() {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/exams?student_id=${studentId}`);
  }

  async function startExam(id) {
    const studentId = getStudentId();
    return await request(`/api/exams/${id}/start`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId })
    });
  }

  async function autosaveExam(id, codeMap) {
    const studentId = getStudentId();
    return await request(`/api/exams/${id}/autosave`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, code_map: codeMap })
    });
  }

  async function submitExam(id, codeMap) {
    const studentId = getStudentId();
    return await request(`/api/exams/${id}/submit`, {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, code_map: codeMap })
    });
  }

  // ── Student Progress API ──
  async function getStudentProgress() {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/student/progress?student_id=${studentId}`);
  }

  async function getStudentSubmissions() {
    const studentId = encodeURIComponent(getStudentId());
    return await request(`/api/student/submissions?student_id=${studentId}`);
  }

  // ── Faculty Console API ──
  async function getFacultyDashboard() {
    return await request('/api/faculty/dashboard');
  }

  async function getFacultyStudents() {
    return await request('/api/faculty/students');
  }

  async function getFacultyStudentDetail(studentId) {
    return await request(`/api/faculty/students/${encodeURIComponent(studentId)}`);
  }

  async function getFacultyWriteups() {
    return await request('/api/faculty/writeups');
  }

  async function createWriteup(writeupData) {
    return await request('/api/faculty/writeups', {
      method: 'POST',
      body: JSON.stringify(writeupData)
    });
  }

  async function deleteWriteup(writeupId) {
    return await request(`/api/faculty/writeups/${writeupId}`, {
      method: 'DELETE'
    });
  }

  async function getFacultyExams() {
    return await request('/api/faculty/exams');
  }

  async function createExam(examData) {
    return await request('/api/faculty/exams', {
      method: 'POST',
      body: JSON.stringify(examData)
    });
  }

  async function deleteExam(examId) {
    return await request(`/api/faculty/exams/${examId}`, {
      method: 'DELETE'
    });
  }

  async function getSuspiciousSubmissions() {
    return await request('/api/faculty/suspicious_submissions');
  }

  async function reviewSubmission(analysisId, status = 'approved') {
    return await request(`/api/faculty/review_submission/${analysisId}?status=${status}`, {
      method: 'POST'
    });
  }

  async function getSimilarityReports() {
    return await request('/api/faculty/similarity');
  }

  async function reviewSimilarity(similarityId, status = 'dismissed', notes = '') {
    return await request(`/api/faculty/review_similarity/${similarityId}?status=${status}&notes=${encodeURIComponent(notes)}`, {
      method: 'POST'
    });
  }

  async function scanProblemSimilarity(problemId) {
    return await request(`/api/faculty/similarity/scan/${problemId}`, {
      method: 'POST'
    });
  }

  async function getFacultyProblems() {
    return await request('/api/faculty/problems');
  }

  async function createProblemManually(problemData) {
    return await request('/api/faculty/problems/create', {
      method: 'POST',
      body: JSON.stringify(problemData)
    });
  }

  async function updateProblem(problemId, problemData) {
    return await request(`/api/faculty/problems/${problemId}`, {
      method: 'PUT',
      body: JSON.stringify(problemData)
    });
  }

  async function deleteFacultyProblem(problemId) {
    return await request(`/api/faculty/problems/${problemId}`, {
      method: 'DELETE'
    });
  }

  // ── Lab Manuals API ──
  async function getManuals() {
    return await request('/api/faculty/manuals');
  }

  async function getManualPrograms(manualId) {
    return await request(`/api/faculty/manual/${manualId}/programs`);
  }

  async function updateManualProgram(programId, data) {
    return await request(`/api/faculty/manual/program/${programId}`, {
      method: 'PUT',
      body: JSON.stringify(data)
    });
  }

  async function approveManualProgram(programId) {
    return await request(`/api/faculty/manual/program/${programId}/approve`, {
      method: 'POST'
    });
  }

  async function publishAllManualPrograms(manualId) {
    return await request(`/api/faculty/manual/${manualId}/publish-all`, {
      method: 'POST'
    });
  }

  async function uploadManual(formData) {
    const url = `${BASE_URL}/api/faculty/manual/upload`;
    const token = getToken();
    const response = await fetch(url, {
      method: 'POST',
      headers: token ? { 'Authorization': `Bearer ${token}` } : {},
      body: formData
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `Upload failed (${response.status})`);
    }
    return await response.json();
  }

  // ── AI Practice Mode & Activity Logging API ──
  async function generateChallenge(concept = 'Arrays', difficulty = 'medium') {
    const studentId = getStudentId();
    return await request('/api/practice/challenge', {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, concept, difficulty })
    });
  }

  async function logActivity(action, details = '') {
    const studentId = getStudentId();
    return await request('/api/student/activity', {
      method: 'POST',
      body: JSON.stringify({ student_id: studentId, action, details })
    });
  }

  return {
    getHealth,
    getStudentId,
    getRole,
    login,
    register,
    getCurrentUser,
    logout,
    getProblems,
    getProblem,
    runCode,
    submitSolution,
    submitFeedback,
    getWriteups,
    startWriteup,
    autosaveWriteup,
    submitWriteup,
    getExams,
    startExam,
    autosaveExam,
    submitExam,
    getStudentProgress,
    getStudentSubmissions,
    getFacultyDashboard,
    getFacultyStudents,
    getFacultyStudentDetail,
    getFacultyProblems,
    createProblemManually,
    updateProblem,
    deleteFacultyProblem,
    getFacultyWriteups,
    createWriteup,
    deleteWriteup,
    getFacultyExams,
    createExam,
    deleteExam,
    getSuspiciousSubmissions,
    reviewSubmission,
    getSimilarityReports,
    reviewSimilarity,
    scanProblemSimilarity,
    getManuals,
    getManualPrograms,
    updateManualProgram,
    approveManualProgram,
    publishAllManualPrograms,
    uploadManual,
    generateChallenge,
    logActivity
  };
})();
