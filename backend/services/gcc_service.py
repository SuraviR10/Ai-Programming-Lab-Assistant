import subprocess
import os
import re
import uuid
import time
import tempfile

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

        # 1. Compile with -Wall -Wextra and link math library (-lm)
        compile_cmd = ["gcc", "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path, "-lm"]
        compile_result = subprocess.run(
            compile_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )

        # If -lm caused an issue on an unusual toolchain, retry without -lm
        if compile_result.returncode != 0 and "cannot find -lm" in (compile_result.stderr or "").lower():
            compile_result = subprocess.run(
                ["gcc", "-Wall", "-Wextra", "-Wno-unused-parameter", src_path, "-o", exe_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )

        diag = parse_gcc_diagnostics((compile_result.stderr or "").strip(), src_path, file_id)
        parsed_warnings = diag["warnings"]

        if compile_result.returncode != 0:
            return {
                "success": False,
                "compiler_error": diag["clean_text"] or "Compilation failed.",
                "line": diag["first_error_line"],
                "errors": diag["errors"],
                "warnings": parsed_warnings,
                "execution_time_ms": round((time.time() - start_time) * 1000, 2),
            }

        # 2. Execute compiled binary with optional stdin
        run_kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout_sec,
        }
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
                "compiler_error": f"Runtime Error (exit code {run_result.returncode}): {crash_msg} {(run_result.stderr or '').strip()}".strip(),
                "error_type": "runtime",
                "line": err_line,
                "errors": err_entries,
                "warnings": parsed_warnings,
                "execution_time_ms": exec_time,
            }

        return {
            "success": True,
            "output": (run_result.stdout or "").strip(),
            "stderr": (run_result.stderr or "").strip(),
            "return_code": run_result.returncode,
            "warnings": parsed_warnings,
            "execution_time_ms": exec_time,
        }

    except FileNotFoundError:
        return {
            "success": False,
            "compiler_error": "GCC compiler not found. Please verify MinGW/GCC installation and PATH.",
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
        # Clean up temporary files
        for p in [src_path, exe_path]:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
