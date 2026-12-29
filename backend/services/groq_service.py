"""
Groq AI Service
Provides progressive C compiler error guidance & AI diagnostics.
Includes intelligent line-offset detection (previous line vs reported line),
complete code context analysis, beginner-friendly explanations in simple language,
point-wise reasons (why it happened) and point-wise step-by-step fixes (how to correct),
test case failure analysis, and memorable concept tips.
Respects exam policy (disabled in exams) and never raises unhandled errors.
"""

import os
import json
import re
from groq import Groq
from dotenv import load_dotenv

# Load .env from both project root and backend/ directory regardless of CWD
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT_DIR = os.path.dirname(_BACKEND_DIR)
load_dotenv(os.path.join(_ROOT_DIR, ".env"))
load_dotenv(os.path.join(_BACKEND_DIR, ".env"), override=False)

_api_key = (os.getenv("GROQ_API_KEY") or "").strip()
_client = Groq(api_key=_api_key, timeout=10.0, max_retries=0) if _api_key and "your_groq_api_key" not in _api_key else None


def get_groq_client():
    """Returns a live Groq client using the configured GROQ_API_KEY, or None."""
    global _api_key, _client
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not key or "your_groq_api_key" in key:
        _client = None
        return None
    if _client is None or key != _api_key:
        _api_key = key
        _client = Groq(api_key=_api_key, timeout=10.0, max_retries=0)
    return _client


def is_groq_configured() -> bool:
    return get_groq_client() is not None


def _is_connection_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ["connection", "timed out", "timeout", "name or service", "nodename", "getaddrinfo", "network", "unreachable"])


def format_code_with_line_numbers(code: str) -> str:
    """
    Formats complete student C code with explicit 1-based line numbers.
    This guarantees the LLM has exact line-by-line visibility over the entire program.
    """
    lines = code.splitlines()
    if not lines:
        return "  1 | [Empty File]"
    return "\n".join(f"{i+1:3d} | {line}" for i, line in enumerate(lines))


def _strip_comments_and_strings(line: str, in_block_comment: bool = False) -> tuple[str, bool]:
    """Removes // comments, /* */ comments, string literals, and char literals from a single line."""
    out = []
    i = 0
    n = len(line)
    in_str = False
    in_chr = False
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if in_chr:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_chr = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_str = True
            out.append('""')
            i += 1
            continue
        if ch == "'":
            in_chr = True
            out.append("''")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), in_block_comment


def _find_unclosed_block_line(lines: list[str]) -> int | None:
    """
    Finds the most likely line where an unclosed '{' block started.
    Correctly identifies an unclosed inner block (if/for/while/else/switch) even when
    the closing '}' at the end of main() steals the match.
    """
    open_stack: list[tuple[int, str, int]] = []  # (line_no, stripped_text, indent)
    in_block = False
    control_re = re.compile(r'^\s*(if|else|for|while|do|switch)\b')

    last_inner_block_line = None
    for i, raw in enumerate(lines, start=1):
        clean, in_block = _strip_comments_and_strings(raw, in_block)
        stripped = clean.strip()
        indent = len(raw) - len(raw.lstrip())
        for ch in clean:
            if ch == "{":
                open_stack.append((i, stripped, indent))
                if control_re.search(raw):
                    last_inner_block_line = i
            elif ch == "}":
                if open_stack:
                    popped_line, popped_text, popped_indent = open_stack.pop()
                    # If the closing '}' is at top-level indent (<= 0) while the popped '{'
                    # was a control block indented deeper, that inner block was the unclosed one!
                    if indent == 0 and popped_indent > 0 and control_re.search(lines[popped_line - 1]):
                        return popped_line
                    if open_stack and indent == 0 and popped_indent > open_stack[-1][2]:
                        return popped_line

    if open_stack:
        # Return innermost unclosed control block if any, else top of stack
        for line_no, _txt, _ind in reversed(open_stack):
            if control_re.search(lines[line_no - 1]):
                return line_no
        return open_stack[-1][0]
    if last_inner_block_line is not None:
        return last_inner_block_line
    return None


def detect_actual_error_line_heuristic(code: str, compiler_error: str, reported_line: int | None) -> int | None:
    """
    Heuristic analyzer to detect if a C syntax error actually belongs on a previous line or unclosed block.
    Returns None for runtime/timeout errors that genuinely have no source line number.
    """
    if not code:
        return reported_line

    err_lower = (compiler_error or "").lower()

    # Runtime/timeout errors without a reported line should NOT claim Line 1
    if reported_line is None and any(k in err_lower for k in [
        "timed out", "timeout", "infinite loop", "segmentation fault",
        "division by zero", "runtime error", "undefined reference", "compiler not found"
    ]):
        return None

    lines = code.splitlines()
    total_lines = len(lines)

    # 1. Unclosed Brace / Block Analysis
    if any(k in err_lower for k in [
        "expected declaration or statement at end of input",
        "expected '}' at end of input",
        "expected '}' before",
        "reached end of file while parsing"
    ]):
        culprit = _find_unclosed_block_line(lines)
        if culprit is not None:
            return culprit

    if not reported_line or reported_line < 1:
        return reported_line

    if reported_line > total_lines:
        return total_lines

    # 2. Missing Semicolon or Delimiter on Preceding Statement
    # Note: Do NOT shift backward for missing ')' / ']' / undeclared / unterminated string / implicit declaration
    if any(k in err_lower for k in [
        "expected ';'", "expected ',' or ';'", "expected '=', ',', ';'",
        "expected declaration or statement before", "expected expression before"
    ]) and "at end of input" not in err_lower and "expected ')'" not in err_lower and "expected ']'" not in err_lower:
        idx = reported_line - 2  # 0-indexed line right above reported_line
        while idx >= 0:
            raw_line = lines[idx]
            stripped = re.sub(r'//.*$', '', raw_line).strip()
            if stripped and not stripped.startswith("/*") and not stripped.startswith("*"):
                if (
                    not stripped.endswith(";")
                    and not stripped.endswith("{")
                    and not stripped.endswith("}")
                    and not stripped.endswith(":")
                    and not stripped.endswith(",")
                    and not stripped.startswith("#")
                    and not re.match(r'^(if|for|while|else|switch)\b', stripped)
                ):
                    return idx + 1
                break
            idx -= 1

    return reported_line


_COMPILER_ERROR_PROMPT_TEMPLATE = """You are an expert C Programming Tutor in a college laboratory.

A student attempted to compile the following C program:

Complete Student C Code (with line numbers):
{numbered_student_code}

Full Compiler Error Output:
{compiler_error}

Compiler Flagged Line Number: {line_number}
Mode: {mode}

Strict Teaching & Multi-Error Debugging Guidelines:
1. COMPLETE SOURCE CODE & ERROR TRACE:
   - Carefully analyze the student's COMPLETE source code and the compiler output.
   - Count open and close curly braces '{{' vs '}}', parentheses '()', brackets '[]', and semicolons ';'.
   - Determine whether the mistake occurred on the reported line, on a preceding statement (e.g. missing semicolon on line 4 when line 5 is reported), or inside an unclosed block (e.g. an 'if (...) {{' on line 5 that was never closed before 'return 0;').
   - If there is a single error or MULTIPLE compiler errors, provide a comprehensive breakdown for each issue.
2. DO NOT provide the full copy-paste solution. Explain what is missing, why it happened, and how to fix it step-by-step.
3. Structure your response as JSON with:
   - "actual_error_line": The exact line number in the student's code where the primary fix must be applied.
   - "reported_line": The line number reported by GCC.
   - "explanation": Simple plain-language summary of what happened.
   - "why_it_happened": List of clear bullet points explaining why this happened in simple words.
   - "how_to_fix": List of step-by-step action items explaining how to correct the code.
   - "errors": An array containing an object for each error detected (if multiple or 1 error):
     [
       {{
         "actual_error_line": integer,
         "reported_line": integer,
         "title": "Short descriptive title (e.g. Unclosed if-statement block / Missing semicolon / Undeclared variable)",
         "explanation": "Simple plain-language description",
         "why_it_happened": ["Point 1...", "Point 2..."],
         "how_to_fix": ["Step 1...", "Step 2..."]
       }}
     ]
   - "remember_tip": A memorable rule of thumb for students to remember.
   - "concept": Core C concept involved.

Return ONLY valid JSON in this exact structure:
{{
  "actual_error_line": {prev_line},
  "reported_line": {line_number},
  "explanation": "Simple plain-language summary",
  "why_it_happened": [
    "Point 1 explaining why this happened in simple words",
    "Point 2 explaining compiler token scanning or delimiter expectations"
  ],
  "how_to_fix": [
    "Step 1: Check line X for...",
    "Step 2: Add or modify..."
  ],
  "errors": [
    {{
      "actual_error_line": {prev_line},
      "reported_line": {line_number},
      "title": "Error Title",
      "explanation": "Explanation for this error",
      "why_it_happened": ["Point 1...", "Point 2..."],
      "how_to_fix": ["Step 1...", "Step 2..."]
    }}
  ],
  "remember_tip": "Memorable rule of thumb for students to remember",
  "concept": "C Concept Name"
}}"""


_TEST_FAILURE_PROMPT_TEMPLATE = """You are an expert C Programming Laboratory Tutor.

A student wrote a C program that compiled successfully, but when tested against test cases, the output did not match the expected result.

Problem Title: {problem_title}
Problem Description:
{problem_description}

Complete Student C Code (with line numbers):
{numbered_student_code}

Failed Test Case Details:
{test_cases_summary}

Mode: {mode}

Strict Teaching & Diagnostic Guidelines:
1. COMPLETE CODE LOGIC ANALYSIS:
   - Inspect the algorithmic logic (input reading with scanf, format specifiers, variable types, arithmetic calculations, loop conditions/boundaries, conditional branching, output formatting with printf, newline characters '\\n').
   - Determine "actual_error_line" (the line number where the logic deviates or where the fix is required).
2. Explain clearly in simple, beginner-friendly language why the student's output differs from expected.
3. Provide structured POINT-WISE explanations:
   - "why_it_happened": A list of clear bullet points explaining WHY the calculation or output formatting produced a different result.
   - "how_to_fix": A list of step-by-step action items guiding how to fix the logic without giving away the full code copy-paste.
4. Provide a "remember_tip": A memorable rule of thumb for this programming concept.
5. Identify the core C concept involved.

Return ONLY valid JSON in this exact structure:
{{
  "actual_error_line": 1,
  "explanation": "Simple plain-language explanation of why the output did not match",
  "why_it_happened": [
    "Point 1 explaining the logical or format discrepancy",
    "Point 2 explaining variable values or loop iterations"
  ],
  "how_to_fix": [
    "Step 1: Look at line X and check...",
    "Step 2: Ensure your calculation or format matches..."
  ],
  "remember_tip": "Memorable rule of thumb for future C programming",
  "concept": "C concept involved"
}}"""


GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
]


def _extract_raw_gcc_entries(compiler_error: str) -> list[dict]:
    """Extracts individual error/warning entries from cleaned GCC stderr text."""
    entries = []
    if not compiler_error:
        return entries
    diag_re = re.compile(r'^(?:main\.c|[^:\n]+\.c):(\d+):(?:(\d+):)?\s*(fatal error|error|warning|note):\s*(.+)$', re.IGNORECASE)
    dym_re = re.compile(r"did you mean '([^']+)'", re.IGNORECASE)
    inc_re = re.compile(r"include '(<[^>]+>)'", re.IGNORECASE)
    last = None
    for line in compiler_error.splitlines():
        m = diag_re.match(line.strip())
        if m:
            sev = m.group(3).lower()
            msg = m.group(4).strip()
            if sev == "note":
                if last is not None:
                    ih = inc_re.search(msg)
                    if ih and not last.get("include_hint"):
                        last["include_hint"] = ih.group(1)
                    dy = dym_re.search(msg)
                    if dy and not last.get("suggestion"):
                        last["suggestion"] = dy.group(1)
                continue
            dy = dym_re.search(msg)
            item = {
                "line": int(m.group(1)),
                "severity": "error" if "error" in sev else "warning",
                "message": msg,
                "suggestion": dy.group(1) if dy else None,
                "include_hint": None,
            }
            entries.append(item)
            last = item
        else:
            lm = re.search(r"undefined reference to [`']([^`']+)[`']", line, re.IGNORECASE)
            if lm:
                item = {
                    "line": None,
                    "severity": "error",
                    "message": f"undefined reference to '{lm.group(1)}'",
                    "suggestion": None,
                    "include_hint": None,
                }
                entries.append(item)
                last = item
    return entries


def _diagnose_single_gcc_issue(student_code: str, msg: str, reported_line: int | None, suggestion: str | None = None, include_hint: str | None = None) -> dict:
    """Produces accurate, specific, student-friendly diagnostic guidance for a single GCC error/warning or runtime error."""
    low = (msg or "").lower()
    lines = (student_code or "").splitlines()
    act_line = detect_actual_error_line_heuristic(student_code, msg, reported_line)

    # 1. Missing semicolon
    if ("expected ';'" in low or "expected ',' or ';'" in low or "expected '=', ',', ';'" in low) and "expected ')'" not in low:
        before_tok = re.search(r"before '([^']+)'", msg)
        tok_txt = f" before `{before_tok.group(1)}`" if before_tok else ""
        src_preview = lines[act_line - 1].strip() if (act_line and 1 <= act_line <= len(lines)) else ""
        return {
            "actual_error_line": act_line,
            "reported_line": reported_line,
            "title": "Missing Semicolon (;)",
            "explanation": f"Line {act_line} appears to be missing a semicolon `;` at the end of the statement (GCC detected it{tok_txt} on Line {reported_line})." if (act_line and reported_line and act_line != reported_line) else f"A semicolon `;` is missing on Line {act_line or reported_line}{tok_txt}.",
            "why_it_happened": [
                "In C, every simple statement (declarations, assignments, printf, scanf, return) must end with `;`.",
                f"Without `;`, the compiler keeps reading into Line {reported_line or act_line} expecting the previous statement to finish."
            ],
            "how_to_fix": [
                f"Check Line {act_line}" + (f" (`{src_preview}`)" if src_preview else "") + " and verify it ends with `;`.",
                "Re-run your code to confirm no other statements nearby are missing `;`."
            ],
            "concept": "Statement Termination (;)",
            "remember_tip": "In C, when GCC says `expected ';' before ...`, look at the END of the previous non-empty statement line!"
        }

    # 2. Unclosed brace / block at end of input
    if "expected declaration or statement at end of input" in low or "expected '}' at end of input" in low:
        culprit = _find_unclosed_block_line(lines) or act_line or reported_line
        src_preview = lines[culprit - 1].strip() if (culprit and 1 <= culprit <= len(lines)) else ""
        return {
            "actual_error_line": culprit,
            "reported_line": reported_line,
            "title": "Unclosed Curly Brace ({ ... })",
            "explanation": f"A code block opened on Line {culprit}" + (f" (`{src_preview}`)" if src_preview else "") + f" is missing its matching closing brace `}}` (GCC reached the end of the file at Line {reported_line}).",
            "why_it_happened": [
                "Every opening `{` (for `main`, `if`, `else`, `for`, `while`, or a function) must have a matching closing `}`.",
                "The `}` at the end of the file ended up closing the inner block instead of `main()`, leaving the compiler expecting another `}`."
            ],
            "how_to_fix": [
                f"Go to Line {culprit} and trace the block until its last intended statement.",
                "Add the missing closing `}` where that block should end, and verify total `{` equals total `}`."
            ],
            "concept": "Block Delimiters ({ })",
            "remember_tip": "Whenever GCC reports `expected declaration or statement at end of input`, count your `{` and `}` — one block is still open!"
        }

    # 3. Extra closing brace '}'
    if "expected identifier or '(' before '}' token" in low or "extraneous '}'" in low:
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Extra Closing Brace (})",
            "explanation": f"Line {reported_line} has an extra closing curly brace `}}` outside of any function or block.",
            "why_it_happened": [
                "Your program has more closing `}` braces than opening `{` braces.",
                "A function or block already ended on an earlier line, leaving the brace on this line unmatched."
            ],
            "how_to_fix": [
                f"Check Line {reported_line} and remove the extra `}}` (or verify whether an opening `{{` was accidentally deleted above).",
                "Make sure every `{` matches exactly one `}`."
            ],
            "concept": "Block Delimiters ({ })",
            "remember_tip": "Use indentation consistently: each `{` indents one level deeper and each `}` returns one level back."
        }

    # 4. Missing closing parenthesis ')'
    if "expected ')'" in low:
        before_tok = re.search(r"before '([^']+)'", msg)
        tok = before_tok.group(1) if before_tok else "token"
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Missing Closing Parenthesis ())",
            "explanation": f"On Line {reported_line}, an opening parenthesis `(` is missing its matching closing `)` before `{tok}`.",
            "why_it_happened": [
                "Conditions (`if (...)`, `while (...)`, `for (...)`) and function calls (`printf(...)`, `scanf(...)`) require balanced parentheses.",
                f"GCC encountered `{tok}` before seeing the closing `)` it expected."
            ],
            "how_to_fix": [
                f"Inspect Line {reported_line} and count `(` vs `)`.",
                f"Place the missing `)` before `{tok}` to properly close the condition or function call."
            ],
            "concept": "Parentheses & Expressions",
            "remember_tip": "Always type `()` as a pair first, then fill in the condition or arguments inside."
        }

    # 5. Unterminated string or char literal
    if "missing terminating \"" in low or "missing terminating '" in low:
        quote_type = "double quote `\"`" if '"' in msg else "single quote `'`"
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Unterminated String / Character Literal",
            "explanation": f"Line {reported_line} opens a {quote_type} that is never closed on the same line.",
            "why_it_happened": [
                "In C, string literals (`\"...\"`) and character literals (`'...'`) must start and end on the same line.",
                "Forgetting the closing quote causes the compiler to treat the rest of the line (including `);`) as text."
            ],
            "how_to_fix": [
                f"Look at Line {reported_line} and add the missing closing {quote_type} right at the end of the text.",
                "Verify that the closing `);` is outside the quotes."
            ],
            "concept": "Strings & Character Literals",
            "remember_tip": "Syntax highlighting makes unclosed quotes easy to spot — code after them turns the string color!"
        }

    # 6. Undeclared identifier / variable
    undec = re.search(r"'([^']+)' undeclared", msg)
    if undec:
        name = undec.group(1)
        hint_extra = f" (Did you mean `{suggestion}`?)" if suggestion else ""
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": f"Undeclared Variable: '{name}'",
            "explanation": f"On Line {reported_line}, the variable or identifier `{name}` is used without being declared first{hint_extra}.",
            "why_it_happened": [
                "C requires every variable to be declared with a data type (such as `int`, `float`, `double`, or `char`) before use.",
                f"`{name}` is either missing a declaration, spelled differently (C is case-sensitive!), or declared inside another block's scope."
            ],
            "how_to_fix": [
                f"If `{name}` is a typo{(' for `' + suggestion + '`') if suggestion else ''}, correct the spelling on Line {reported_line}.",
                f"Otherwise, declare `{name}` with its appropriate type before Line {reported_line} (e.g., inside `main()`)."
            ],
            "concept": "Variable Declaration & Scope",
            "remember_tip": "In C, variable names are case-sensitive (`Sum` and `sum` are different) and must be declared before use."
        }

    # 7. Implicit declaration / missing header / function typo
    imp = re.search(r"implicit declaration of function '([^']+)'", msg)
    if imp:
        fn = imp.group(1)
        header_map = {"printf": "<stdio.h>", "scanf": "<stdio.h>", "puts": "<stdio.h>", "fgets": "<stdio.h>",
                      "sqrt": "<math.h>", "pow": "<math.h>", "strlen": "<string.h>", "strcpy": "<string.h>",
                      "strcmp": "<string.h>", "malloc": "<stdlib.h>", "free": "<stdlib.h>", "abs": "<stdlib.h>",
                      "tolower": "<ctype.h>", "toupper": "<ctype.h>"}
        needed_hdr = include_hint or header_map.get(fn)
        if suggestion:
            expl = f"Line {reported_line} calls `{fn}()`, which is not declared. Did you mean `{suggestion}()`?"
            fixes = [
                f"Check the spelling of `{fn}` on Line {reported_line} — change it to `{suggestion}` if that is the function you meant.",
                f"Ensure the matching header (e.g. `#include {header_map.get(suggestion, '<stdio.h>')}`) is at the top of your file."
            ]
        elif needed_hdr:
            expl = f"Line {reported_line} calls `{fn}()`, but the required header `{needed_hdr}` is missing."
            fixes = [
                f"Add `#include {needed_hdr}` at the very top of your program.",
                "Re-run your code to verify the function is now recognized."
            ]
        else:
            expl = f"Line {reported_line} calls `{fn}()`, which has not been declared or defined before use."
            fixes = [
                f"Check the spelling of `{fn}` on Line {reported_line}.",
                f"If `{fn}` is your own helper function, define it (or add its prototype) above `main()`."
            ]
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": f"Unknown Function: '{fn}()'",
            "explanation": expl,
            "why_it_happened": [
                "Standard C requires every function to be declared (via `#include <...>` or a prototype) before it is called.",
                "This usually happens because of a typo in the function name or a missing `#include` header."
            ],
            "how_to_fix": fixes,
            "concept": "Header Files & Function Declarations",
            "remember_tip": "Include `<stdio.h>` for `printf`/`scanf`, `<math.h>` for `sqrt`/`pow`, `<string.h>` for `strlen`/`strcmp`, and `<stdlib.h>` for `malloc`/`free`."
        }

    # 8. Format specifier / scanf missing '&'
    if "expects argument of type" in low and "format" in low:
        is_scanf_ptr = "expects argument of type" in low and "*'" in low and "has type" in low and "*'" not in low.split("has type")[-1]
        if is_scanf_ptr:
            return {
                "actual_error_line": reported_line,
                "reported_line": reported_line,
                "title": "Missing Address-Of (&) in scanf / Pointer Type Mismatch",
                "explanation": f"On Line {reported_line}, a format specifier expects a memory address (pointer), but a plain value was passed ({msg}).",
                "why_it_happened": [
                    "`scanf()` needs the memory address of a variable (using `&`) so it knows where to store the input value.",
                    "Passing a variable without `&` causes undefined behavior or a segmentation fault crash at runtime."
                ],
                "how_to_fix": [
                    f"On Line {reported_line}, add `&` before numeric/char variables passed to `scanf()` (do NOT add `&` for char arrays/strings).",
                    "Verify every format specifier (`%d`, `%f`, `%lf`, `%c`, `%s`) matches its variable's exact type."
                ],
                "concept": "scanf() & Format Specifiers",
                "remember_tip": "`printf` reads values (no `&`); `scanf` modifies variables so it needs their address (`&x`) — except for arrays/strings!"
            }
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Format Specifier Type Mismatch",
            "explanation": f"On Line {reported_line}, the format specifier does not match the variable type ({msg}).",
            "why_it_happened": [
                "A mismatched specifier (like `%d` for a `double`/`float`, or `%f` for an `int`) reads the wrong bytes and prints garbage numbers.",
                "GCC flags these mismatches automatically when compiled with `-Wall`."
            ],
            "how_to_fix": [
                f"Match the format specifier on Line {reported_line} to the variable's declared type: `%d` (`int`), `%lld` (`long long`), `%f` (`float`/`double` in `printf`, `float` in `scanf`), `%lf` (`double` in `scanf`), `%c` (`char`), `%s` (string)."
            ],
            "concept": "Format Specifiers & Data Types",
            "remember_tip": "Use `%d` for `int`, `%lf` for reading `double` with `scanf`, and `%f` (or `%.2f`) for printing `float`/`double`."
        }

    # 9. Assignment inside condition: if (x = 5)
    if "suggest parentheses around assignment used as truth value" in low:
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Assignment (=) Used Inside Condition",
            "explanation": f"On Line {reported_line}, a single `=` (assignment) is used inside a condition instead of `==` (comparison).",
            "why_it_happened": [
                "`=` assigns a new value to the variable and evaluates to that assigned value.",
                "`==` compares two values without changing them — using `=` by mistake causes logical bugs where the branch always (or never) executes."
            ],
            "how_to_fix": [
                f"Check Line {reported_line} and change `=` to `==` if you intended to compare values."
            ],
            "concept": "Equality (==) vs Assignment (=)",
            "remember_tip": "Single `=` stores a value; double `==` asks 'are these equal?'."
        }

    # 10. Uninitialized variable
    if "uninitialized" in low:
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Uninitialized Variable Used",
            "explanation": f"On Line {reported_line}, a variable is read before being given an initial value ({msg}).",
            "why_it_happened": [
                "Local variables in C do NOT automatically start at 0 — they contain unpredictable garbage memory until initialized or read via `scanf()`."
            ],
            "how_to_fix": [
                f"Initialize the variable (e.g., `= 0` or `= 1` for products) or make sure `scanf()` sets it before Line {reported_line}."
            ],
            "concept": "Variable Initialization",
            "remember_tip": "Always initialize counters/sums to `0` and multiplicative accumulators (like factorial) to `1`."
        }

    # 11. Missing return in non-void function
    if "control reaches end of non-void function" in low:
        return {
            "actual_error_line": reported_line,
            "reported_line": reported_line,
            "title": "Missing Return Statement",
            "explanation": f"A function declared with a non-`void` return type can finish at Line {reported_line} without returning a value.",
            "why_it_happened": [
                "Every execution path (including `else` branches) in a function returning `int`/`float`/etc. must execute a `return` statement."
            ],
            "how_to_fix": [
                f"Ensure every path in the function ending at Line {reported_line} returns an appropriate value (or change its return type to `void` if it shouldn't return anything)."
            ],
            "concept": "Function Return Values",
            "remember_tip": "Check both the `if` and `else` paths in functions that promise to return a value."
        }

    # 12. Linker error
    if "undefined reference to" in low:
        sym = re.search(r"undefined reference to [`']([^`']+)[`']", msg)
        sym_name = sym.group(1) if sym else "function"
        return {
            "actual_error_line": None,
            "reported_line": None,
            "title": f"Undefined Reference: '{sym_name}'",
            "explanation": f"The linker could not find the definition of `{sym_name}`.",
            "why_it_happened": [
                "A function was called (or declared) but its actual implementation/body was never provided, or its name is misspelled.",
                "If it's `main`, your program is missing the entry point `int main()`."
            ],
            "how_to_fix": [
                f"Check spelling and capitalization of `{sym_name}`.",
                f"Verify that `{sym_name}` has a complete body `{sym_name}(...) {{ ... }}` in your code."
            ],
            "concept": "Linking & Function Definitions",
            "remember_tip": "Every declared function that you call must have a matching definition."
        }

    # 13. Runtime: Division by zero
    if "division by zero" in low:
        return {
            "actual_error_line": act_line,
            "reported_line": reported_line,
            "title": "Runtime Error: Division by Zero",
            "explanation": "Your program attempted to divide or take modulo (`%`) by zero during execution" + (f" near Line {act_line}." if act_line else "."),
            "why_it_happened": [
                "Integer division or modulo by `0` is mathematically undefined and causes the operating system to terminate the program."
            ],
            "how_to_fix": [
                "Check all `/` and `%` expressions and ensure the divisor is non-zero before dividing (e.g., with an `if (b != 0)` guard)."
            ],
            "concept": "Runtime Safety & Edge Cases",
            "remember_tip": "Always guard divisors against `0` before performing `/` or `%`."
        }

    # 14. Runtime: Segmentation fault
    if "segmentation fault" in low:
        return {
            "actual_error_line": act_line,
            "reported_line": reported_line,
            "title": "Runtime Error: Segmentation Fault (Invalid Memory Access)",
            "explanation": "Your program crashed while trying to access invalid memory" + (f" (check near Line {act_line})." if act_line else "."),
            "why_it_happened": [
                "Common causes in C: forgetting `&` in `scanf(\"%d\", x)`, accessing an array outside `0..n-1`, dereferencing a `NULL`/uninitialized pointer, or infinite recursion."
            ],
            "how_to_fix": [
                "Verify every `scanf()` uses `&` for non-array variables.",
                "Check array loop bounds (`i < n`, not `i <= n`) and ensure pointers point to valid memory before dereferencing."
            ],
            "concept": "Memory Safety & Pointers",
            "remember_tip": "A segfault almost always means missing `&` in `scanf()`, an out-of-bounds array index, or a bad pointer."
        }

    # 15. Timeout / infinite loop
    if "timed out" in low or "timeout" in low or "infinite loop" in low:
        lim_match = re.search(r"Limit:\s*(\d+s)", msg)
        lim_txt = lim_match.group(1) if lim_match else "the time limit"
        return {
            "actual_error_line": None,
            "reported_line": None,
            "title": f"Execution Timed Out ({lim_txt})",
            "explanation": f"Your program did not finish within {lim_txt}. It may contain an infinite loop or be waiting for input.",
            "why_it_happened": [
                "A `while`/`for` loop condition never became false (e.g., forgetting to increment/decrement the loop counter).",
                "Or the program called `scanf()` expecting more input than was provided in Custom Input / test cases."
            ],
            "how_to_fix": [
                "Check every loop condition and ensure the loop variable moves toward the exit condition on every iteration.",
                "Confirm the number of `scanf()` inputs matches the problem's sample input."
            ],
            "concept": "Loop Termination & Input Handling",
            "remember_tip": "Trace your loop for 2–3 iterations by hand to confirm the loop condition eventually becomes false."
        }

    # Generic fallback (still includes the real GCC message — never vague!)
    line_label = f"Line {act_line}" if act_line else "your program"
    return {
        "actual_error_line": act_line,
        "reported_line": reported_line,
        "title": f"Compiler Issue on {line_label}",
        "explanation": f"GCC reported on {line_label}: {msg}",
        "why_it_happened": [
            f"The compiler could not parse or validate the code at {line_label}: `{msg}`."
        ],
        "how_to_fix": [
            f"Inspect {line_label} and check syntax, variable types, matching delimiters (`()`, `{{}}`, `[]`), and semicolons (`;`).",
            "Review the exact GCC message in Program Output for the highlighted column position."
        ],
        "concept": "C Syntax & Type Checking",
        "remember_tip": "Read GCC errors from the FIRST error downward — fixing the first issue often clears cascading errors below it."
    }


def build_smart_diagnostics(student_code: str, compiler_error: str, line_number: int | None, parsed_errors: list | None = None, parsed_warnings: list | None = None) -> dict:
    """Builds accurate single- or multi-error structured diagnostics directly from GCC output."""
    raw_items = []
    if parsed_errors:
        raw_items.extend(parsed_errors)
    else:
        raw_items.extend([e for e in _extract_raw_gcc_entries(compiler_error) if e["severity"] == "error"])

    # If a runtime crash/timeout happened with important scanf/format warnings, include them!
    if not raw_items and parsed_warnings:
        raw_items.extend(parsed_warnings)

    if not raw_items:
        single = _diagnose_single_gcc_issue(student_code, compiler_error or "Unknown compiler error", line_number)
        return {
            "ai_disabled": False,
            "actual_error_line": single["actual_error_line"],
            "reported_line": single["reported_line"],
            "explanation": single["explanation"],
            "reason": "; ".join(single["why_it_happened"]),
            "why_it_happened": single["why_it_happened"],
            "how_to_fix": single["how_to_fix"],
            "hint": "; ".join(single["how_to_fix"]),
            "errors": [single],
            "remember_tip": single["remember_tip"],
            "concept": single["concept"],
            "source": "smart_diagnostics"
        }

    # Deduplicate errors pointing to the same (line, title)
    diagnosed = []
    seen = set()
    for item in raw_items[:6]:
        d = _diagnose_single_gcc_issue(
            student_code,
            item.get("message", ""),
            item.get("line", line_number),
            suggestion=item.get("suggestion"),
            include_hint=item.get("include_hint"),
        )
        key = (d["actual_error_line"], d["title"])
        if key not in seen:
            seen.add(key)
            diagnosed.append(d)

    primary = diagnosed[0]
    return {
        "ai_disabled": False,
        "actual_error_line": primary["actual_error_line"],
        "reported_line": primary["reported_line"],
        "explanation": primary["explanation"],
        "reason": "; ".join(primary["why_it_happened"]),
        "why_it_happened": primary["why_it_happened"],
        "how_to_fix": primary["how_to_fix"],
        "hint": "; ".join(primary["how_to_fix"]),
        "errors": diagnosed,
        "remember_tip": primary["remember_tip"],
        "concept": primary["concept"],
        "source": "smart_diagnostics"
    }


def explain_warnings(student_code: str, warnings: list) -> dict | None:
    """Produces concise educational guidance for compiler warnings on a program that compiled successfully."""
    if not warnings:
        return None
    # Filter to meaningful student warnings
    important = [
        w for w in warnings
        if any(k in (w.get("message") or "").lower() for k in [
            "format", "parentheses", "uninitialized", "return", "implicit", "overflow", "conversion", "unused variable"
        ])
    ]
    if not important:
        return None
    items = []
    for w in important[:4]:
        d = _diagnose_single_gcc_issue(student_code, w.get("message", ""), w.get("line"), w.get("suggestion"), w.get("include_hint"))
        items.append(d)
    primary = items[0]
    return {
        "ai_disabled": False,
        "actual_error_line": primary["actual_error_line"],
        "reported_line": primary["reported_line"],
        "explanation": f"Your program compiled, but GCC detected {len(items)} warning(s) that can cause wrong output or crashes: {primary['explanation']}",
        "reason": "; ".join(primary["why_it_happened"]),
        "why_it_happened": primary["why_it_happened"],
        "how_to_fix": primary["how_to_fix"],
        "hint": "; ".join(primary["how_to_fix"]),
        "errors": items,
        "remember_tip": primary["remember_tip"],
        "concept": primary["concept"],
        "source": "smart_diagnostics"
    }


def analyze_compiler_error(
    student_code: str,
    compiler_error: str,
    line_number: int | None,
    mode: str = "practice",
    parsed_errors: list | None = None,
    parsed_warnings: list | None = None
) -> dict:
    """
    Sends complete student code and compiler error to Groq LLM when available.
    Uses exact GCC-parsed multi-error smart diagnostics as the grounded fallback.
    Enforces mode policy: 'exam' mode strictly returns disabled AI status.
    """
    # Exam mode policy check — AI disabled
    if mode == "exam":
        return {
            "ai_disabled": True,
            "actual_error_line": line_number,
            "reported_line": line_number,
            "explanation": "AI Guidance is disabled during official examination sessions.",
            "reason": "Exam policy in effect.",
            "why_it_happened": ["Official laboratory examination in progress."],
            "how_to_fix": ["Inspect the compiler error output and debug independently."],
            "hint": "Inspect the technical compiler error above to debug your code.",
            "errors": [],
            "remember_tip": "During examinations, verify syntax independently.",
            "concept": "Examination Policy"
        }

    # Build accurate, GCC-aware multi-error diagnostics first (grounds both fallback and validation)
    fallback = build_smart_diagnostics(
        student_code=student_code,
        compiler_error=compiler_error,
        line_number=line_number,
        parsed_errors=parsed_errors,
        parsed_warnings=parsed_warnings
    )
    actual_line = fallback["actual_error_line"]

    client = get_groq_client()
    if not client:
        return fallback

    numbered_code = format_code_with_line_numbers(student_code)
    total_lines = max(1, len(student_code.splitlines()))

    prompt = _COMPILER_ERROR_PROMPT_TEMPLATE.format(
        numbered_student_code=numbered_code,
        compiler_error=compiler_error,
        line_number=line_number if line_number is not None else "unknown",
        prev_line=actual_line if actual_line is not None else "unknown",
        mode=mode
    )

    for model_name in GROQ_MODELS:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=900,
            )

            raw_text = response.choices[0].message.content.strip()
            raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
            raw_text = re.sub(r"\s*```$", "", raw_text)

            parsed = json.loads(raw_text)

            why_list = parsed.get("why_it_happened")
            if not isinstance(why_list, list) or len(why_list) == 0:
                why_list = [parsed.get("reason", fallback["reason"])]

            how_list = parsed.get("how_to_fix")
            if not isinstance(how_list, list) or len(how_list) == 0:
                how_list = [parsed.get("hint", fallback["hint"])]

            act_line = parsed.get("actual_error_line")
            try:
                act_line = int(act_line)
                if act_line < 1 or act_line > total_lines:
                    act_line = actual_line
            except (ValueError, TypeError):
                act_line = actual_line

            errors_list = parsed.get("errors")
            if not isinstance(errors_list, list) or len(errors_list) == 0:
                errors_list = fallback["errors"]

            return {
                "ai_disabled": False,
                "actual_error_line": act_line,
                "reported_line": line_number,
                "explanation": parsed.get("explanation", fallback["explanation"]),
                "reason": parsed.get("reason", "; ".join(why_list)),
                "why_it_happened": why_list,
                "how_to_fix": how_list,
                "hint": parsed.get("hint", "; ".join(how_list)),
                "errors": errors_list,
                "remember_tip": parsed.get("remember_tip", fallback["remember_tip"]),
                "concept": parsed.get("concept", fallback["concept"]),
                "source": f"groq:{model_name}"
            }
        except Exception as exc:
            if _is_connection_error(exc):
                break
            continue

    return fallback



def _build_smart_test_failure_feedback(student_code: str, failed_test_cases: list, warnings: list | None = None) -> dict:
    """Compares actual vs expected output accurately and highlights any related compiler warnings."""
    tc = failed_test_cases[0] if failed_test_cases else {}
    inp = str(tc.get("input", "")).strip()
    exp = str(tc.get("expected", "")).strip()
    act = str(tc.get("actual", "")).strip()

    # Priority 1: Critical compiler warnings (e.g. format specifier mismatch / assignment in if)
    if warnings:
        w_fb = explain_warnings(student_code, warnings)
        if w_fb:
            return {
                "ai_disabled": False,
                "actual_error_line": w_fb["actual_error_line"],
                "explanation": f"Output mismatch (`{act}` vs expected `{exp}`). A compiler warning likely caused this: {w_fb['explanation']}",
                "reason": w_fb["reason"],
                "why_it_happened": w_fb["why_it_happened"] + [f"Expected `{exp}` but your program printed `{act}`."],
                "how_to_fix": w_fb["how_to_fix"],
                "hint": w_fb["hint"],
                "errors": w_fb["errors"],
                "remember_tip": w_fb["remember_tip"],
                "concept": w_fb["concept"],
                "source": "smart_diagnostics"
            }

    # Priority 2: Hidden test case mismatch
    if exp == "[HIDDEN TEST CASE]":
        return {
            "ai_disabled": False,
            "actual_error_line": None,
            "explanation": "Your solution passed visible cases or produced output, but failed one or more hidden evaluation test cases.",
            "reason": "Edge cases or different input values produced an unexpected result.",
            "why_it_happened": [
                "Your logic may only work for the sample input, or it misses edge cases (zero, negative numbers, single element, boundary conditions).",
                "Check whether values are hardcoded or whether loop/if conditions miss equality (`<=`, `>=`)."
            ],
            "how_to_fix": [
                "Test your program with Custom Input using edge cases (0, negative numbers, large values, minimum/maximum sizes).",
                "Trace your algorithm step by step to ensure it computes the result dynamically from `scanf()` input."
            ],
            "hint": "Test edge cases using Custom Input and check loop/branch boundaries.",
            "remember_tip": "Never assume only the sample input will be tested — always verify boundary cases like 0, negative numbers, and equal values.",
            "concept": "Edge Cases & General Logic",
            "source": "smart_diagnostics"
        }

    # Priority 3: Empty output
    if not act:
        return {
            "ai_disabled": False,
            "actual_error_line": None,
            "explanation": f"Your program compiled and ran, but produced NO output (expected `{exp}`).",
            "reason": "No `printf()` statement executed on the given input.",
            "why_it_happened": [
                "You may have forgotten a `printf()` statement, or your `if` condition prevented it from running.",
                f"If `scanf()` did not receive the expected format for input `{inp}`, it may have exited early."
            ],
            "how_to_fix": [
                "Check that `printf()` is reachable on all valid input paths.",
                "Verify your `scanf()` format specifiers match the sample input format."
            ],
            "hint": "Confirm your `printf()` executes for the given input.",
            "remember_tip": "If output is blank, check both `scanf()` return conditions and `if` branches guarding `printf()`.",
            "concept": "Control Flow & Output",
            "source": "smart_diagnostics"
        }

    # Priority 4: Floating-point precision difference (check BEFORE substring match so '3.00' inside '3.000000' is classified accurately)
    nums_exp = re.findall(r'-?\d+(?:\.\d+)?', exp)
    nums_act = re.findall(r'-?\d+(?:\.\d+)?', act)
    if nums_exp and nums_act and len(nums_exp) == len(nums_act) and act != exp:
        try:
            if all(abs(float(a) - float(b)) < 1e-3 for a, b in zip(nums_act, nums_exp)) and any("." in a or "." in b for a, b in zip(nums_act, nums_exp)):
                return {
                    "ai_disabled": False,
                    "actual_error_line": None,
                    "explanation": f"Your numeric result matches closely, but decimal precision/formatting differs (`{act}` vs expected `{exp}`).",
                    "reason": "Floating-point values printed with `%f` default to 6 decimal places.",
                    "why_it_happened": [
                        f"Actual output: `{act}`",
                        f"Expected output: `{exp}`"
                    ],
                    "how_to_fix": [
                        "Use the exact precision specifier in `printf()` (for example `%.2f` for two decimal places or `%.1f` for one)."
                    ],
                    "hint": "Check decimal places (`%.2f`, `%.1f`) in your `printf()`.",
                    "remember_tip": "`%f` prints 6 decimal places by default — use `%.2f` when 2 decimals are expected.",
                    "concept": "Floating-Point Formatting",
                    "source": "smart_diagnostics"
                }
        except ValueError:
            pass

    # Priority 5: Extra interactive prompt text printed before the expected answer
    norm_exp = re.sub(r'\s+', ' ', exp).strip().lower()
    norm_act = re.sub(r'\s+', ' ', act).strip().lower()
    if norm_exp and norm_exp in norm_act and norm_act != norm_exp:
        extra = act.replace(exp, "").strip()
        return {
            "ai_disabled": False,
            "actual_error_line": None,
            "explanation": f"Your calculation is right! However, your program printed extra text (`{extra[:60]}`) in addition to the expected output (`{exp}`).",
            "reason": "Automated graders compare your exact stdout against the expected output.",
            "why_it_happened": [
                f"Actual output: `{act}`",
                f"Expected output: `{exp}`",
                "Interactive prompt strings like `printf(\"Enter two numbers: \");` get included in stdout and cause a mismatch."
            ],
            "how_to_fix": [
                "Remove prompt `printf()` statements used before `scanf()`.",
                f"Make sure your program outputs only the exact required format: `{exp}`."
            ],
            "hint": "Remove extra prompt text before `scanf()`.",
            "remember_tip": "In automated C lab grading, do NOT print prompts like `Enter N:` — print only the required result!",
            "concept": "Output Formatting",
            "source": "smart_diagnostics"
        }

    # Priority 6: Spacing / punctuation / capitalization difference only
    compact_exp = re.sub(r'[^a-z0-9]', '', norm_exp)
    compact_act = re.sub(r'[^a-z0-9]', '', norm_act)
    if compact_exp and compact_exp == compact_act:
        return {
            "ai_disabled": False,
            "actual_error_line": None,
            "explanation": f"Your answer value matches, but the formatting/spacing differs (`{act}` vs expected `{exp}`).",
            "reason": "Spaces, capitalization, or punctuation differ from the required output template.",
            "why_it_happened": [
                f"Your program printed: `{act}`",
                f"Expected format is: `{exp}`"
            ],
            "how_to_fix": [
                f"Compare character-by-character against `{exp}` and update the `printf()` format string (spaces, `=`, `,`, capitalization)."
            ],
            "hint": f"Adjust `printf()` formatting to match `{exp}`.",
            "remember_tip": "Check exact spacing, colons, equals signs, and uppercase/lowercase letters in your `printf()` format.",
            "concept": "Output Formatting",
            "source": "smart_diagnostics"
        }

    # Priority 7: General logic mismatch with exact input/expected/actual values
    return {
        "ai_disabled": False,
        "actual_error_line": None,
        "explanation": f"For input `{inp or '[none]'}`, your program printed `{act}` instead of the expected `{exp}`.",
        "reason": "The calculated result or conditional output does not match the problem specification.",
        "why_it_happened": [
            f"Input given: `{inp or '[none]'}`",
            f"Your output: `{act}`",
            f"Expected output: `{exp}`",
            "Check your arithmetic operators, integer vs floating-point division, loop bounds, or `if`/`else` conditions."
        ],
        "how_to_fix": [
            f"Trace your variables step-by-step with input `{inp or '[none]'}` to find where your value diverges from `{exp}`.",
            "Verify operator choice (`+`, `-`, `*`, `/`, `%`) and ensure `scanf()` reads all required inputs in the right order."
        ],
        "hint": f"Trace input `{inp or '[none]'}` to see why output was `{act}` instead of `{exp}`.",
        "remember_tip": "When output is wrong, dry-run your code on paper with the sample input, writing down every variable's value at each step.",
        "concept": "Logic & Output Verification",
        "source": "smart_diagnostics"
    }


def analyze_test_failure(
    student_code: str,
    problem_title: str,
    problem_description: str,
    failed_test_cases: list,
    mode: str = "practice",
    warnings: list | None = None
) -> dict:
    """
    Sends complete student code and failed test case details to Groq LLM when outputs do not match.
    Uses accurate actual-vs-expected comparison + compiler warnings as grounded fallback.
    Enforces mode policy: 'exam' mode strictly returns disabled AI status.
    """
    if mode == "exam":
        return {
            "ai_disabled": True,
            "actual_error_line": None,
            "explanation": "AI Guidance is disabled during official examination sessions.",
            "reason": "Exam policy in effect.",
            "why_it_happened": ["Examination session active."],
            "how_to_fix": ["Verify your output format and calculation logic."],
            "hint": "Compare your program output with the problem requirements.",
            "remember_tip": "During examinations, test your logic with manual trace tables.",
            "concept": "Examination Policy"
        }

    # Format test cases summary
    tc_summary_lines = []
    for idx, tc in enumerate(failed_test_cases, start=1):
        inp = tc.get("input", "[None]")
        exp = tc.get("expected", "[Expected Output]")
        act = tc.get("actual", "[Actual Output]")
        tc_summary_lines.append(f"Test Case #{idx}:\n  Input: {inp}\n  Expected Output: {exp}\n  Student Actual Output: {act}")
    test_cases_summary = "\n\n".join(tc_summary_lines) if tc_summary_lines else "Test case output mismatch."
    if warnings:
        warn_lines = [f"Line {w.get('line')}: {w.get('message')}" for w in warnings[:4]]
        test_cases_summary += "\n\nCompiler Warnings:\n" + "\n".join(warn_lines)

    fallback = _build_smart_test_failure_feedback(student_code, failed_test_cases, warnings=warnings)

    client = get_groq_client()
    if not client:
        return fallback

    numbered_code = format_code_with_line_numbers(student_code)

    prompt = _TEST_FAILURE_PROMPT_TEMPLATE.format(
        problem_title=problem_title or "C Programming Problem",
        problem_description=problem_description or "Write a C program according to the specification.",
        numbered_student_code=numbered_code,
        test_cases_summary=test_cases_summary,
        mode=mode
    )

    for model_name in GROQ_MODELS:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=700,
            )

            raw_text = response.choices[0].message.content.strip()
            raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
            raw_text = re.sub(r"\s*```$", "", raw_text)

            parsed = json.loads(raw_text)

            why_list = parsed.get("why_it_happened")
            if not isinstance(why_list, list) or len(why_list) == 0:
                why_list = [parsed.get("reason", fallback["reason"])]

            how_list = parsed.get("how_to_fix")
            if not isinstance(how_list, list) or len(how_list) == 0:
                how_list = [parsed.get("hint", fallback["hint"])]

            act_line = parsed.get("actual_error_line")
            try:
                act_line = int(act_line) if act_line is not None else None
            except (ValueError, TypeError):
                act_line = None

            return {
                "ai_disabled": False,
                "actual_error_line": act_line,
                "explanation": parsed.get("explanation", fallback["explanation"]),
                "reason": parsed.get("reason", "; ".join(why_list)),
                "why_it_happened": why_list,
                "how_to_fix": how_list,
                "hint": parsed.get("hint", "; ".join(how_list)),
                "remember_tip": parsed.get("remember_tip", fallback["remember_tip"]),
                "concept": parsed.get("concept", fallback["concept"]),
                "source": f"groq:{model_name}"
            }
        except Exception as exc:
            if _is_connection_error(exc):
                break
            continue

    fallback["source"] = "heuristic"
    return fallback


_SOLUTION_ANALYSIS_PROMPT = """You are an AI C Programming Laboratory Evaluator.

Problem Title: {problem_title}
Problem Description: {problem_description}

Complete Student C Code (with line numbers):
{numbered_student_code}

Static Analysis Findings:
{static_analysis}

Test Case Results:
{test_results}

Tasks:
1. Determine if the student's solution is genuine (implements logic) or fake/hardcoded (simply prints static answers without using input).
2. Note that if the problem does NOT require input, printing fixed output is completely valid.
3. If valid, check if the student used a creative/alternative valid approach (e.g. ternary operators, bitwise logic, custom functions).

Return ONLY valid JSON in this format:
{{
  "classification": "VALID",
  "confidence": 0.95,
  "reasoning": "Simple educational explanation",
  "is_creative_approach": false,
  "creative_summary": ""
}}"""


def analyze_solution_semantics(student_code: str, problem_title: str, problem_description: str, static_analysis: dict, test_results: dict) -> dict:
    """
    Sends compiled complete code & static findings to Groq LLM to verify semantic integrity
    and detect hardcoding vs creative alternative solutions.
    """
    fallback = {
        "classification": "SUSPICIOUS" if static_analysis.get("is_suspicious") else "VALID",
        "confidence": 0.85,
        "reasoning": "Static analysis indicates potential hardcoded output without input processing." if static_analysis.get("is_suspicious") else "Solution follows valid logic structure.",
        "is_creative_approach": False,
        "creative_summary": ""
    }

    client = get_groq_client()
    if not client:
        return fallback

    numbered_code = format_code_with_line_numbers(student_code)

    prompt = _SOLUTION_ANALYSIS_PROMPT.format(
        problem_title=problem_title,
        problem_description=problem_description,
        numbered_student_code=numbered_code,
        static_analysis=json.dumps(static_analysis),
        test_results=json.dumps(test_results)
    )

    for model_name in GROQ_MODELS:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=400,
            )

            raw_text = response.choices[0].message.content.strip()
            raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
            raw_text = re.sub(r"\s*```$", "", raw_text)

            parsed = json.loads(raw_text)

            return {
                "classification": parsed.get("classification", fallback["classification"]),
                "confidence": float(parsed.get("confidence", fallback["confidence"])),
                "reasoning": parsed.get("reasoning") or parsed.get("reason") or fallback["reasoning"],
                "is_creative_approach": bool(parsed.get("is_creative_approach", False)),
                "creative_summary": parsed.get("creative_summary", "")
            }
        except Exception as exc:
            if _is_connection_error(exc):
                break
            continue

    return fallback

