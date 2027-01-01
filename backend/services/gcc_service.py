import subprocess
import os
import re
import uuid
import time
import shutil
import tempfile
import threading

TEMP_DIR = os.path.join(tempfile.gettempdir(), "ai_lab_compiler")

# Suppress Windows Error Reporting popup/hang on crashed child processes (segfault, div-by-zero)
if os.name == "nt":
    try:
        import ctypes
        _SEM_FAILCRITICALERRORS = 0x0001
        _SEM_NOGPFAULTERRORBOX = 0x0002
        ctypes.windll.kernel32.SetErrorMode(_SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX)
    except Exception:
        pass

_GCC_CACHE_LOCK = threading.Lock()
_GCC_CACHE: dict | None = None

_WINDOWS_GCC_CANDIDATES = [
    r"C:\msys64\ucrt64\bin\gcc.exe",
    r"C:\msys64\mingw64\bin\gcc.exe",
    r"C:\msys64\clang64\bin\gcc.exe",
    r"C:\msys64\mingw32\bin\gcc.exe",
    r"C:\mingw64\bin\gcc.exe",
    r"C:\TDM-GCC-64\bin\gcc.exe",
    r"C:\CodeBlocks\MinGW\bin\gcc.exe",
    r"C:\Program Files\CodeBlocks\MinGW\bin\gcc.exe",
    r"C:\Program Files (x86)\Dev-Cpp\MinGW64\bin\gcc.exe",
    r"C:\MinGW\bin\gcc.exe",
]


_MAX_OUTPUT_CHARS = 65536


def _build_gcc_env(gcc_path: str | None) -> dict:
    """
    Returns a copy of os.environ with the resolved GCC bin directory prepended to PATH.
    Used for invoking GCC (compiler toolchain only — NOT student binaries).
    """
    env = dict(os.environ)
    if gcc_path:
        gcc_bin = os.path.dirname(os.path.abspath(gcc_path))
        if gcc_bin and os.path.isdir(gcc_bin):
            current_path = env.get("PATH", "")
            parts = [p for p in current_path.split(os.pathsep) if p and os.path.normcase(os.path.abspath(p)) != os.path.normcase(os.path.abspath(gcc_bin))]
            env["PATH"] = os.pathsep.join([gcc_bin] + parts)
    return env


def _build_sandbox_run_env(gcc_path: str | None, sandbox_dir: str) -> dict:
    """
    Returns a minimal allowlisted environment for executing untrusted student binaries.
    Prevents leaking backend secrets (GROQ_API_KEY, DATABASE_URL, AUTH_SECRET, etc.)
    via getenv() inside student C programs.
    """
    safe_paths = []
    if gcc_path:
        gcc_bin = os.path.dirname(os.path.abspath(gcc_path))
        if gcc_bin and os.path.isdir(gcc_bin):
            safe_paths.append(gcc_bin)

    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        safe_paths.extend([os.path.join(sys_root, "System32"), sys_root])
        return {
            "SystemRoot": sys_root,
            "WINDIR": sys_root,
            "PATH": os.pathsep.join(safe_paths),
            "TEMP": sandbox_dir,
            "TMP": sandbox_dir,
        }
    else:
        safe_paths.extend(["/usr/bin", "/bin"])
        return {
            "PATH": os.pathsep.join(safe_paths),
            "TMPDIR": sandbox_dir,
            "HOME": sandbox_dir,
        }


def _posix_resource_limits(timeout_sec: int):
    """Returns a preexec_fn applying CPU, memory, and file-size caps on POSIX systems."""
    if os.name == "nt":
        return None
    try:
        import resource

        def _apply():
            cpu_limit = max(2, int(timeout_sec) + 1)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
            # 256 MB virtual address space cap
            mem_limit = 256 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem_limit, mem_limit))
            # 1 MB max file write
            resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
            # Limit spawned processes if supported
            if hasattr(resource, "RLIMIT_NPROC"):
                resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))

        return _apply
    except Exception:
        return None


def _truncate_output(text: str | None) -> str:
    if not text:
        return ""
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n...[Output truncated at 64 KB]"
    return text


def _iter_gcc_candidates() -> list[str]:
    """Builds an ordered, deduplicated list of candidate GCC executable paths."""
    seen = set()
    candidates = []

    def _add(p: str | None):
        if not p:
            return
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen and os.path.isfile(p):
            seen.add(norm)
            candidates.append(os.path.abspath(p))

    # 1. Explicit override via GCC_PATH env var
    env_override = os.getenv("GCC_PATH", "").strip().strip('"')
    if env_override:
        if os.path.isdir(env_override):
            exe = "gcc.exe" if os.name == "nt" else "gcc"
            _add(os.path.join(env_override, exe))
        else:
            _add(env_override)

    # 2. All gcc executables found along PATH (not just the first one)
    exe_names = ["gcc.exe", "gcc"] if os.name == "nt" else ["gcc"]
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        directory = directory.strip().strip('"')
        if not directory or not os.path.isdir(directory):
            continue
        for name in exe_names:
            _add(os.path.join(directory, name))

    # 3. shutil.which fallback (handles PATHEXT edge cases)
    which_gcc = shutil.which("gcc")
    if which_gcc:
        _add(which_gcc)

    # 4. Well-known Windows MinGW / MSYS2 install locations
    if os.name == "nt":
        for p in _WINDOWS_GCC_CANDIDATES:
            _add(p)

    return candidates


def _probe_gcc_candidate(gcc_path: str) -> tuple[bool, str | None, str | None]:
    """
    Verifies that a candidate GCC binary actually runs and can compile a trivial C file.
    Returns (is_working, version_line, error_reason).
    """
    env = _build_gcc_env(gcc_path)
    try:
        ver_res = subprocess.run(
            [gcc_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=5,
        )
        if ver_res.returncode != 0:
            detail = (ver_res.stderr or ver_res.stdout or "").strip().splitlines()
            return False, None, (detail[0] if detail else f"exit code {ver_res.returncode}")
        version_line = (ver_res.stdout or "").splitlines()[0].strip() if ver_res.stdout else "gcc"
    except OSError as e:
        return False, None, f"OSError: {e}"
    except Exception as e:
        return False, None, str(e)

    # Quick compile probe to confirm cc1/ld/DLLs work (catches partial or broken installs)
    probe_dir = tempfile.gettempdir()
    probe_id = f"ailab_probe_{uuid.uuid4().hex}"
    probe_c = os.path.join(probe_dir, f"{probe_id}.c")
    probe_out = os.path.join(probe_dir, f"{probe_id}.exe" if os.name == "nt" else probe_id)
    try:
        with open(probe_c, "w", encoding="utf-8") as f:
            f.write("int main(void){return 0;}\n")
        comp_res = subprocess.run(
            [gcc_path, probe_c, "-o", probe_out],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=10,
        )
        if comp_res.returncode != 0:
            err = (comp_res.stderr or comp_res.stdout or "").strip().splitlines()
            return False, version_line, (err[0] if err else f"compile probe failed (exit code {comp_res.returncode})")
        return True, version_line, None
    except OSError as e:
        return False, version_line, f"OSError during compile probe: {e}"
    except Exception as e:
        return False, version_line, str(e)
    finally:
        for p in (probe_c, probe_out):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


def get_gcc_info(force_refresh: bool = False) -> dict:
    """
    Discovers, verifies, and caches a working GCC toolchain.
    Automatically skips broken installations (e.g. Windows WinError 623 MinGW installs).
    """
    global _GCC_CACHE
    with _GCC_CACHE_LOCK:
        if _GCC_CACHE is not None and not force_refresh:
            cached_path = _GCC_CACHE.get("path")
            if cached_path is None or os.path.isfile(cached_path):
                return dict(_GCC_CACHE)

        skipped = []
        for candidate in _iter_gcc_candidates():
            ok, version, reason = _probe_gcc_candidate(candidate)
            if ok:
                _GCC_CACHE = {
                    "available": True,
                    "path": candidate,
                    "version": version,
                    "skipped": skipped,
                }
                return dict(_GCC_CACHE)
            skipped.append({"path": candidate, "reason": reason})

        _GCC_CACHE = {
            "available": False,
            "path": None,
            "version": None,
            "skipped": skipped,
        }
        return dict(_GCC_CACHE)


def resolve_gcc(force_refresh: bool = False) -> str | None:
    """Returns the verified path to a working gcc executable, or None if unavailable."""
    return get_gcc_info(force_refresh=force_refresh).get("path")


def parse_gcc_diagnostics(raw_stderr: str, src_path: str, file_id: str) -> dict:
    """
    Cleans temporary filenames from GCC stderr and extracts structured
    error and warning records with line number, column, message, and
    any 'did you mean ...' or header suggestions.
    """
    if not raw_stderr:
        return {"clean_text": "", "errors": [], "warnings": [], "first_error_line": None}

    lines = raw_stderr.splitlines()
    clean_lines = []
    for line in lines:
        if file_id in line or src_path in line:
            line = line.replace(src_path, "main.c").replace(f"{file_id}.c", "main.c")
        clean_lines.append(line)

    clean_text = "\n".join(clean_lines)
    errors = []
    warnings = []

    diag_re = re.compile(r'^main\.c:(\d+):(?:(\d+):)?\s*(fatal error|error|warning|note):\s*(.+)$', re.IGNORECASE)
    did_you_mean_re = re.compile(r"did you mean '([^']+)'", re.IGNORECASE)
    include_hint_re = re.compile(r"include '(<[^>]+>)'", re.IGNORECASE)
    linker_re = re.compile(r"undefined reference to [`']([^`']+)[`']", re.IGNORECASE)

    last_diag = None
    for line in clean_lines:
        m = diag_re.match(line.strip())
        if m:
            line_num = int(m.group(1))
            col_num = int(m.group(2)) if m.group(2) else None
            severity = m.group(3).lower()
            message = m.group(4).strip()

            dym = did_you_mean_re.search(message)
            suggestion = dym.group(1) if dym else None

            if severity == "note":
                if last_diag is not None:
                    inc = include_hint_re.search(message)
                    if inc and not last_diag.get("include_hint"):
                        last_diag["include_hint"] = inc.group(1)
                    if dym and not last_diag.get("suggestion"):
                        last_diag["suggestion"] = dym.group(1)
                continue

            entry = {
                "line": line_num,
                "column": col_num,
                "severity": "error" if "error" in severity else "warning",
                "message": message,
                "suggestion": suggestion,
                "include_hint": None,
            }
            if entry["severity"] == "error":
                errors.append(entry)
            else:
                warnings.append(entry)
            last_diag = entry
        else:
            lm = linker_re.search(line)
            if lm:
                entry = {
                    "line": None,
                    "column": None,
                    "severity": "error",
                    "message": f"undefined reference to '{lm.group(1)}'",
                    "suggestion": None,
                    "include_hint": None,
                }
                errors.append(entry)
                last_diag = entry

    first_error_line = errors[0]["line"] if errors else None
    if first_error_line is None and warnings:
        first_error_line = warnings[0]["line"]

    return {
        "clean_text": clean_text,
        "errors": errors,
        "warnings": warnings,
        "first_error_line": first_error_line,
    }


def _describe_runtime_exit_code(code: int) -> str | None:
    if code == 0:
        return None
    # Normalize Windows unsigned NTSTATUS codes
    if code in (-11, 139, 3221225477, 0xC0000005):
        return "Segmentation fault (invalid memory access — often caused by missing '&' in scanf, out-of-bounds array index, or NULL pointer dereference)."
    if code in (-8, 136, 3221225620, 0xC0000094):
        return "Arithmetic error / Division by zero (check denominators and modulo '%' divisors)."
    if code in (-6, 134, 3221226505, 0xC0000409):
        return "Buffer overflow or stack corruption detected (program aborted)."
    if code in (3221225725, 0xC00000FD):
        return "Stack overflow (likely infinite recursion or overly large local array)."
    if code < 0 or code >= 3221225472:
        return f"Program crashed unexpectedly during execution (exit code {code})."
    return None


def compile_and_run(code: str, input_data: str | None = None, timeout_sec: int = 10) -> dict:
    """
    Compiles student C code using GCC / MinGW with -Wall -Wextra warnings enabled.
    If compilation succeeds, executes the binary with optional input_data stdin piping.
    Returns structured results with line numbers, parsed errors, compiler warnings, and stdout.
    """
    target_dir = TEMP_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
    except (OSError, PermissionError):
        target_dir = tempfile.gettempdir()

    file_id = uuid.uuid4().hex
    src_path = os.path.join(target_dir, f"{file_id}.c")
    exe_name = f"{file_id}.exe" if os.name == "nt" else file_id
    exe_path = os.path.join(target_dir, exe_name)

    start_time = time.time()
    parsed_warnings = []

    try:
        # Write student code to temp file
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(code)

        # 0. Resolve a verified working GCC compiler (skips broken installs like WinError 623 MinGW)
        gcc_info = get_gcc_info()
        gcc_path = gcc_info.get("path")
        if not gcc_path:
            skipped = gcc_info.get("skipped") or []
            details = ""
            if skipped:
                detail_lines = [f"  - {s['path']}: {s['reason']}" for s in skipped]
                details = "\nDetected compiler(s) failed verification:\n" + "\n".join(detail_lines)
            return {
                "success": False,
                "compiler_error": (
                    "No working GCC/MinGW compiler found. Please ensure MSYS2 UCRT64 or MinGW-w64 is installed "
                    "and working (or set GCC_PATH in .env)." + details
                ),
                "line": None,
                "errors": [],
                "warnings": [],
                "execution_time_ms": 0,
            }

        gcc_env = _build_gcc_env(gcc_path)

        # 1. Compile with -Wall -Wextra and link math library (-lm)
        compile_cmd = [gcc_path, "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path, "-lm"]
        try:
            compile_result = subprocess.run(
                compile_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=gcc_env,
                timeout=15,
            )
        except OSError:
            # Cached compiler may have moved or broken — refresh once and retry
            gcc_info = get_gcc_info(force_refresh=True)
            gcc_path = gcc_info.get("path")
            if not gcc_path:
                raise FileNotFoundError("No working GCC compiler available after refresh.")
            gcc_env = _build_gcc_env(gcc_path)
            compile_cmd[0] = gcc_path
            compile_result = subprocess.run(
                compile_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=gcc_env,
                timeout=15,
            )

        # If -lm caused an issue on an unusual toolchain, retry without -lm
        if compile_result.returncode != 0 and "cannot find -lm" in (compile_result.stderr or "").lower():
            compile_result = subprocess.run(
                [gcc_path, "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=gcc_env,
                timeout=15,
            )

        diag = parse_gcc_diagnostics((compile_result.stderr or "").strip(), src_path, file_id)
        parsed_warnings = diag["warnings"]

        if compile_result.returncode != 0:
            err_text = diag["clean_text"]
            if not err_text:
                stdout_hint = (compile_result.stdout or "").strip()
                err_text = stdout_hint or (
                    f"GCC compiler ({gcc_path}) exited with code {compile_result.returncode} without printing an error. "
                    "This usually means a missing toolchain DLL, broken MinGW installation, or antivirus blocking cc1.exe."
                )
            return {
                "success": False,
                "compiler_error": err_text,
                "line": diag["first_error_line"],
                "errors": diag["errors"],
                "warnings": parsed_warnings,
                "execution_time_ms": round((time.time() - start_time) * 1000, 2),
            }

        # 2. Execute compiled binary in an isolated temp directory with a secret-free environment
        sandbox_dir = os.path.join(target_dir, f"run_{file_id}")
        os.makedirs(sandbox_dir, exist_ok=True)
        run_env = _build_sandbox_run_env(gcc_path, sandbox_dir)
        run_kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": run_env,
            "cwd": sandbox_dir,
            "timeout": timeout_sec,
        }
        preexec = _posix_resource_limits(timeout_sec)
        if preexec is not None:
            run_kwargs["preexec_fn"] = preexec
        if input_data is not None and input_data != "":
            run_kwargs["input"] = input_data if input_data.endswith("\n") else input_data + "\n"

        run_result = subprocess.run([exe_path], **run_kwargs)
        exec_time = round((time.time() - start_time) * 1000, 2)

        crash_msg = _describe_runtime_exit_code(run_result.returncode)
        if crash_msg:
            scanf_warn = next((w for w in parsed_warnings if "expects argument of type" in (w.get("message") or "").lower() and "scanf" in (w.get("message") or "").lower() or ("expects argument of type" in (w.get("message") or "").lower() and "*'" in (w.get("message") or ""))), None)
            err_line = scanf_warn["line"] if scanf_warn else (parsed_warnings[0]["line"] if parsed_warnings else None)
            err_entries = [{"line": err_line, "severity": "error", "message": crash_msg}]
            if scanf_warn:
                err_entries.insert(0, scanf_warn)
            return {
                "success": False,
                "compiler_error": f"Runtime Error (exit code {run_result.returncode}): {crash_msg} {_truncate_output(run_result.stderr).strip()}".strip(),
                "error_type": "runtime",
                "line": err_line,
                "errors": err_entries,
                "warnings": parsed_warnings,
                "execution_time_ms": exec_time,
            }

        return {
            "success": True,
            "output": _truncate_output(run_result.stdout).strip(),
            "stderr": _truncate_output(run_result.stderr).strip(),
            "return_code": run_result.returncode,
            "warnings": parsed_warnings,
            "execution_time_ms": exec_time,
        }

    except FileNotFoundError:
        return {
            "success": False,
            "compiler_error": "No working GCC/MinGW compiler found. Please ensure MSYS2 UCRT64 or MinGW-w64 is installed and working (or set GCC_PATH in .env).",
            "line": None,
            "errors": [],
            "warnings": [],
            "execution_time_ms": 0,
        }
    except subprocess.TimeoutExpired:
        scanf_warn = next((w for w in parsed_warnings if "scanf" in w.get("message", "").lower() or "expects argument of type" in w.get("message", "").lower()), None)
        if scanf_warn:
            msg = (
                f"Runtime crash or hang near Line {scanf_warn['line']}: {scanf_warn['message']} "
                "(missing '&' address-of operator in scanf or wrong format specifier)."
            )
            return {
                "success": False,
                "compiler_error": msg,
                "error_type": "runtime",
                "line": scanf_warn["line"],
                "errors": [{"line": scanf_warn["line"], "severity": "error", "message": msg}],
                "warnings": parsed_warnings,
                "execution_time_ms": timeout_sec * 1000,
            }
        # Check for obvious division by literal zero if Windows WER caused a hang
        div_zero_line = None
        for idx, src_line in enumerate(code.splitlines(), start=1):
            cleaned_l = re.sub(r'//.*$', '', src_line)
            if re.search(r'[/\%]\s*0\b', cleaned_l):
                div_zero_line = idx
                break
        if div_zero_line is not None:
            msg = f"Runtime Error (Division by Zero) near Line {div_zero_line}: dividing or taking modulo by 0 crashes a C program."
            return {
                "success": False,
                "compiler_error": msg,
                "error_type": "runtime",
                "line": div_zero_line,
                "errors": [{"line": div_zero_line, "severity": "error", "message": msg}],
                "warnings": parsed_warnings,
                "execution_time_ms": timeout_sec * 1000,
            }
        return {
            "success": False,
            "compiler_error": f"Execution timed out (Limit: {timeout_sec}s). Your code may contain an infinite loop, crash, or wait for missing input (scanf).",
            "error_type": "timeout",
            "line": None,
            "errors": [],
            "warnings": parsed_warnings,
            "execution_time_ms": timeout_sec * 1000,
        }
    except Exception as e:
        return {
            "success": False,
            "compiler_error": f"Internal execution error: {str(e)}",
            "line": None,
            "errors": [],
            "warnings": parsed_warnings,
            "execution_time_ms": 0,
        }
    finally:
        # Clean up temporary files and isolated sandbox directory
        for p in [src_path, exe_path]:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        sandbox_dir = os.path.join(target_dir, f"run_{file_id}")
        if os.path.isdir(sandbox_dir):
            shutil.rmtree(sandbox_dir, ignore_errors=True)


def compile_and_run_multiple(code: str, inputs: list[str | None], timeout_sec: int = 5) -> dict:
    """
    Compiles student C code ONCE using the verified GCC toolchain, then executes the
    compiled binary against each input in an isolated secret-free temp directory.
    Returns {"compiled": bool, "warnings": [...], "results": [...]} or compile error fields.
    """
    target_dir = TEMP_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
    except (OSError, PermissionError):
        target_dir = tempfile.gettempdir()

    file_id = uuid.uuid4().hex
    src_path = os.path.join(target_dir, f"{file_id}.c")
    exe_name = f"{file_id}.exe" if os.name == "nt" else file_id
    exe_path = os.path.join(target_dir, exe_name)
    sandbox_dir = os.path.join(target_dir, f"run_{file_id}")
    start_time = time.time()
    parsed_warnings = []

    try:
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(code)

        gcc_info = get_gcc_info()
        gcc_path = gcc_info.get("path")
        if not gcc_path:
            return {
                "compiled": False,
                "success": False,
                "compiler_error": "No working GCC/MinGW compiler found. Please ensure MSYS2 UCRT64 or MinGW-w64 is installed and working (or set GCC_PATH in .env).",
                "line": None,
                "errors": [],
                "warnings": [],
                "results": [],
                "execution_time_ms": 0,
            }

        gcc_env = _build_gcc_env(gcc_path)
        compile_cmd = [gcc_path, "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path, "-lm"]
        compile_result = subprocess.run(
            compile_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=gcc_env, timeout=15
        )
        if compile_result.returncode != 0 and "cannot find -lm" in (compile_result.stderr or "").lower():
            compile_result = subprocess.run(
                [gcc_path, "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=gcc_env, timeout=15
            )

        diag = parse_gcc_diagnostics((compile_result.stderr or "").strip(), src_path, file_id)
        parsed_warnings = diag["warnings"]

        if compile_result.returncode != 0:
            err_text = diag["clean_text"] or (compile_result.stdout or "").strip() or (
                f"GCC compiler ({gcc_path}) exited with code {compile_result.returncode} without printing an error."
            )
            return {
                "compiled": False,
                "success": False,
                "compiler_error": err_text,
                "line": diag["first_error_line"],
                "errors": diag["errors"],
                "warnings": parsed_warnings,
                "results": [],
                "execution_time_ms": round((time.time() - start_time) * 1000, 2),
            }

        os.makedirs(sandbox_dir, exist_ok=True)
        run_env = _build_sandbox_run_env(gcc_path, sandbox_dir)
        preexec = _posix_resource_limits(timeout_sec)

        results = []
        for input_data in inputs:
            case_start = time.time()
            try:
                run_kwargs = {
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "env": run_env,
                    "cwd": sandbox_dir,
                    "timeout": timeout_sec,
                }
                if preexec is not None:
                    run_kwargs["preexec_fn"] = preexec
                if input_data is not None and input_data != "":
                    run_kwargs["input"] = input_data if input_data.endswith("\n") else input_data + "\n"

                run_result = subprocess.run([exe_path], **run_kwargs)
                exec_ms = round((time.time() - case_start) * 1000, 2)
                crash_msg = _describe_runtime_exit_code(run_result.returncode)
                if crash_msg:
                    scanf_warn = next((w for w in parsed_warnings if "expects argument of type" in (w.get("message") or "").lower() and "scanf" in (w.get("message") or "").lower() or ("expects argument of type" in (w.get("message") or "").lower() and "*'" in (w.get("message") or ""))), None)
                    err_line = scanf_warn["line"] if scanf_warn else (parsed_warnings[0]["line"] if parsed_warnings else None)
                    err_entries = [{"line": err_line, "severity": "error", "message": crash_msg}]
                    if scanf_warn:
                        err_entries.insert(0, scanf_warn)
                    results.append({
                        "success": False,
                        "compiler_error": f"Runtime Error (exit code {run_result.returncode}): {crash_msg} {_truncate_output(run_result.stderr).strip()}".strip(),
                        "error_type": "runtime",
                        "line": err_line,
                        "errors": err_entries,
                        "warnings": parsed_warnings,
                        "execution_time_ms": exec_ms,
                    })
                else:
                    results.append({
                        "success": True,
                        "output": _truncate_output(run_result.stdout).strip(),
                        "stderr": _truncate_output(run_result.stderr).strip(),
                        "return_code": run_result.returncode,
                        "warnings": parsed_warnings,
                        "execution_time_ms": exec_ms,
                    })
            except subprocess.TimeoutExpired:
                results.append({
                    "success": False,
                    "compiler_error": f"Execution timed out (Limit: {timeout_sec}s). Your code may contain an infinite loop, crash, or wait for missing input (scanf).",
                    "error_type": "timeout",
                    "line": None,
                    "errors": [],
                    "warnings": parsed_warnings,
                    "execution_time_ms": timeout_sec * 1000,
                })

        return {
            "compiled": True,
            "success": True,
            "warnings": parsed_warnings,
            "results": results,
            "execution_time_ms": round((time.time() - start_time) * 1000, 2),
        }
    except Exception as e:
        return {
            "compiled": False,
            "success": False,
            "compiler_error": f"Internal execution error: {str(e)}",
            "line": None,
            "errors": [],
            "warnings": parsed_warnings,
            "results": [],
            "execution_time_ms": 0,
        }
    finally:
        for p in (src_path, exe_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        if os.path.isdir(sandbox_dir):
            shutil.rmtree(sandbox_dir, ignore_errors=True)
