"""Streaming provider invocation: process supervision, event summarising, and verdict extraction."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from .contract import (
    CLAUDE_DISALLOWED_TOOLS,
    CLAUDE_ISOLATION_SETTINGS,
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_MAX_RUNAWAY_SECONDS,
    DEFAULT_STALL_TIMEOUT_SECONDS,
    POST_EOF_WAIT_TIMEOUT_SECONDS,
    ReviewScope,
    ReviewTimeoutError,
    build_agy_readonly_settings,
    build_review_output_schema,
    CODEX_DISABLED_FEATURES,
    ReviewOutput,
    validate_review_output,
)
from .provider import _format_toml_key, discover_codex_mcp_servers, isolated_codex_home
from .repository import current_branch_name, git_common_dir
from .session import ReviewRunLogger


def _extract_verdict_json(raw_output: str) -> dict[str, Any]:
    text = raw_output.strip()
    if not text:
        raise ValueError("Empty output from reviewer agent")

    def _try_candidate(obj: Any) -> dict[str, Any] | None:
        if isinstance(obj, dict):
            if "verdict" in obj:
                return obj
            for key in (
                "structured_output",
                "result",
                "response",
                "output",
                "content",
                "text",
                "message",
            ):
                if key in obj:
                    nested = _try_candidate(obj[key])
                    if nested is not None:
                        return nested
        elif isinstance(obj, list):
            for item in reversed(obj):
                nested = _try_candidate(item)
                if nested is not None:
                    return nested
        elif isinstance(obj, str):
            s = obj.strip()
            if not s:
                return None
            fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
            if fenced:
                try:
                    return _try_candidate(json.loads(fenced.group(1)))
                except json.JSONDecodeError:
                    pass
            start, end = s.find("{"), s.rfind("}")
            if start != -1 and end > start:
                try:
                    return _try_candidate(json.loads(s[start : end + 1]))
                except json.JSONDecodeError:
                    pass
        return None

    for candidate_str in (*reversed(text.splitlines()), text):
        candidate_str = candidate_str.strip()
        if not candidate_str:
            continue
        try:
            found = _try_candidate(json.loads(candidate_str))
        except json.JSONDecodeError:
            found = _try_candidate(candidate_str)
        if found is not None:
            return found

    raise ValueError(
        f"Could not extract structured review JSON from output: {text[:400]}"
    )


def _compact_command(cmd_str: str) -> str:
    compact = re.sub(r"\s+", " ", cmd_str).strip()
    compact = re.sub(r"^git\s+-C\s+\S+\s+", "git ", compact)
    return (compact[:45] + "...") if len(compact) > 48 else compact


def _compact_tool_target(inp: dict[str, Any]) -> str:
    raw_path = str(inp.get("file_path") or inp.get("path") or "").strip()
    short_path = "/".join(PurePosixPath(raw_path).parts[-2:]) if raw_path else ""
    pattern = str(inp.get("pattern") or "").strip()
    if pattern and short_path:
        return f"{pattern[:20]} in {short_path}"[:48]
    if short_path:
        return short_path[:48]
    if "command" in inp:
        return _compact_command(str(inp.get("command") or ""))
    if pattern:
        return pattern[:40]
    return ""


def _summarize_event_dict(ev: dict[str, Any]) -> str | None:
    if "event" in ev:
        ename = str(ev.get("event"))
        if ename == "step_update" and isinstance(ev.get("step_update"), dict):
            su = ev["step_update"]
            stype = su.get("step_type", "")
            tname = su.get("tool_name", "")
            base = f"step:{stype}" + (f":{tname}" if tname else "")
            target = _compact_tool_target(su)
            return f"{base}({target})" if target else base
        return ename

    if "type" in ev:
        etype = str(ev.get("type"))
        if etype == "assistant" and isinstance(ev.get("message"), dict):
            content = ev["message"].get("content")
            if isinstance(content, list):
                for block in reversed(content):
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tname = str(block.get("name") or "tool")
                        inp = (
                            block.get("input")
                            if isinstance(block.get("input"), dict)
                            else {}
                        )
                        target = _compact_tool_target(inp)
                        return f"{tname}({target})" if target else f"tool:{tname}"
                for block in reversed(content):
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "text"
                        and str(block.get("text") or "").strip()
                    ):
                        return "drafting-verdict"
                for block in reversed(content):
                    if isinstance(block, dict) and block.get("type") == "thinking":
                        return "thinking"
            return "assistant"

        if etype in ("item.started", "item.completed") and isinstance(
            ev.get("item"), dict
        ):
            item = ev["item"]
            itype = str(item.get("type") or "")
            if itype == "command_execution":
                target = _compact_command(str(item.get("command") or ""))
                return f"Bash({target})" if target else "Bash"
            if itype == "agent_message":
                return "drafting-verdict"
            if itype == "reasoning":
                return "thinking"
            return f"{etype}:{itype}" if itype else etype

        if etype in {
            "user",
            "attachment",
            "file-history-snapshot",
            "last-prompt",
            "mode",
            "permission-mode",
            "atis-latch",
            "rate_limit_event",
        }:
            return None
        if etype == "system":
            sub = str(ev.get("subtype") or "")
            return "init" if sub == "init" else None
        return etype
    return None


def _summarize_stream_line(line: str) -> str | None:
    s = line.strip()
    if not s.startswith("{"):
        return None
    try:
        ev = json.loads(s)
    except json.JSONDecodeError:
        return None
    return _summarize_event_dict(ev) if isinstance(ev, dict) else None


def _extract_session_id_from_stream(stdout_text: str) -> str:
    found = ""
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        for key in (
            "session_id",
            "sessionId",
            "conversation_id",
            "conversationId",
            "thread_id",
            "threadId",
        ):
            val = ev.get(key)
            if isinstance(val, str) and val.strip():
                found = val.strip()
                break
    return found


def _is_multi_agent_deprecation(message: str) -> bool:
    lowered = message.lower()
    return "[features].multi_agent" in lowered and "deprecat" in lowered


def _structured_provider_errors(stdout_text: str) -> list[str]:
    """Extract provider-reported failures from JSON stream lines."""
    messages: list[str] = []
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            event = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "turn.failed":
            error = event.get("error")
            message = (
                str(error.get("message") or "")
                if isinstance(error, dict)
                else str(error or "")
            )
        elif event.get("type") == "error":
            message = str(event.get("message") or "")
        elif (
            event.get("event") == "result"
            and isinstance(event.get("result"), dict)
            and str(event["result"].get("status") or "").upper() == "ERROR"
        ):
            message = str(event["result"].get("error") or "")
        else:
            continue
        message = message.strip()
        if message and message not in messages:
            messages.append(message)
    substantive = [
        message for message in messages if not _is_multi_agent_deprecation(message)
    ]
    return substantive or messages


def _provider_failure_detail(stdout_text: str, stderr_text: str) -> str:
    """Combine stderr with structured stdout errors so warnings cannot mask quota failures."""
    stderr_detail = stderr_text.strip()[:300]
    stdout_detail = " | ".join(_structured_provider_errors(stdout_text))[:600]
    details = [detail for detail in (stderr_detail, stdout_detail) if detail]
    return " | ".join(details) if details else stdout_text.strip()[:300]


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def _register_process_streams(
    sel: selectors.BaseSelector, proc: subprocess.Popen[bytes], has_stdin: bool
) -> None:
    if has_stdin and proc.stdin is not None:
        os.set_blocking(proc.stdin.fileno(), False)
        sel.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
    if proc.stdout is not None:
        os.set_blocking(proc.stdout.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
    if proc.stderr is not None:
        os.set_blocking(proc.stderr.fileno(), False)
        sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")


def _close_unregistered_stdin(
    sel: selectors.BaseSelector,
    key: selectors.SelectorKey,
    proc: subprocess.Popen[bytes],
) -> None:
    sel.unregister(key.fileobj)
    if proc.stdin is not None and not proc.stdin.closed:
        proc.stdin.close()


def _pump_stdin_chunk(
    sel: selectors.BaseSelector,
    key: selectors.SelectorKey,
    proc: subprocess.Popen[bytes],
    stdin_buf: memoryview,
    stdin_offset: int,
    provider: str,
) -> tuple[int, bool, str | None]:
    try:
        written = os.write(key.fd, stdin_buf[stdin_offset : stdin_offset + 16384])
    except BlockingIOError:
        return stdin_offset, False, None
    except OSError as exc:
        _close_unregistered_stdin(sel, key, proc)
        return (
            stdin_offset,
            False,
            f"{provider} stdin write failed at {stdin_offset}/{len(stdin_buf)} bytes: {exc}",
        )
    if written <= 0:
        _close_unregistered_stdin(sel, key, proc)
        return (
            stdin_offset,
            False,
            f"{provider} closed stdin early at {stdin_offset}/{len(stdin_buf)} bytes",
        )
    new_offset = stdin_offset + written
    if new_offset >= len(stdin_buf):
        _close_unregistered_stdin(sel, key, proc)
    return new_offset, True, None


def _drain_stdout_lines(buffer: str) -> tuple[str, int, str | None]:
    added = 0
    last_desc: str | None = None
    while "\n" in buffer:
        line, buffer = buffer.split("\n", 1)
        s = line.strip()
        if s.startswith("{"):
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                ev = None
            if isinstance(ev, dict):
                added += 1
                desc = _summarize_event_dict(ev)
                if desc:
                    last_desc = desc
    return buffer, added, last_desc


def _wait_for_exit_bounded(proc: subprocess.Popen[bytes], provider: str) -> int:
    try:
        return proc.wait(timeout=POST_EOF_WAIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        _terminate_process(proc)
        raise ReviewTimeoutError(
            f"{provider} did not exit within {int(POST_EOF_WAIT_TIMEOUT_SECONDS)}s after closing output streams"
        ) from exc


def _run_streaming_cmd(
    provider: str,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
    run_logger: ReviewRunLogger | None = None,
) -> tuple[int, str, str]:
    stall_limit = float(
        env.get("THE_GUARD_REVIEW_STALL_SECONDS") or DEFAULT_STALL_TIMEOUT_SECONDS
    )
    heartbeat_sec = float(
        env.get("THE_GUARD_REVIEW_HEARTBEAT_SECONDS") or DEFAULT_HEARTBEAT_SECONDS
    )
    max_runaway_limit = float(
        env.get("THE_GUARD_REVIEW_MAX_SECONDS") or DEFAULT_MAX_RUNAWAY_SECONDS
    )

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    sel = selectors.DefaultSelector()
    stdin_buf = (
        memoryview(stdin_text.encode("utf-8"))
        if stdin_text is not None
        else memoryview(b"")
    )
    stdin_offset = 0
    stdin_error: str | None = None
    _register_process_streams(sel, proc, has_stdin=stdin_text is not None)

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_line_buf = ""
    start_ts = time.monotonic()
    last_activity_ts = start_ts
    last_heartbeat_ts = start_ts
    event_count = 0
    last_event_desc = "initializing"

    log_suffix = (
        f" (mode={run_logger.mode}, log={run_logger.events_path})"
        if run_logger is not None
        else ""
    )
    sys.stderr.write(
        f"[arch-review][{provider}] started independent architecture review{log_suffix}...\n"
    )
    sys.stderr.flush()

    try:
        while sel.get_map():
            events = sel.select(timeout=1.0)
            now = time.monotonic()
            for key, _ in events:
                if key.data == "stdin":
                    stdin_offset, progressed, err = _pump_stdin_chunk(
                        sel, key, proc, stdin_buf, stdin_offset, provider
                    )
                    if progressed:
                        last_activity_ts = now
                    if err is not None and stdin_error is None:
                        stdin_error = err
                    continue

                try:
                    chunk = os.read(key.fd, 8192)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                last_activity_ts = now
                decoded_chunk = chunk.decode("utf-8", errors="replace")
                if key.data == "stdout":
                    stdout_chunks.append(chunk)
                    if run_logger is not None:
                        run_logger.append_stream_chunk("stdout", decoded_chunk)
                    stdout_line_buf += decoded_chunk
                    stdout_line_buf, added, desc = _drain_stdout_lines(stdout_line_buf)
                    event_count += added
                    if desc is not None:
                        last_event_desc = desc
                else:
                    stderr_chunks.append(chunk)
                    if run_logger is not None:
                        run_logger.append_stream_chunk("stderr", decoded_chunk)

            if now - last_heartbeat_ts >= heartbeat_sec:
                elapsed = int(now - start_ts)
                sys.stderr.write(
                    f"[arch-review][{provider}] +{elapsed}s | events={event_count} | last={last_event_desc}\n"
                )
                sys.stderr.flush()
                last_heartbeat_ts = now

            if now - last_activity_ts > stall_limit:
                _terminate_process(proc)
                raise ReviewTimeoutError(
                    f"{provider} stalled with no output for {int(stall_limit)}s"
                )

            if now - start_ts > max_runaway_limit:
                _terminate_process(proc)
                raise ReviewTimeoutError(
                    f"{provider} exceeded runaway safety limit of {int(max_runaway_limit)}s"
                )

        if stdout_line_buf.strip() and stdout_line_buf.strip().startswith("{"):
            try:
                if isinstance(json.loads(stdout_line_buf.strip()), dict):
                    event_count += 1
            except json.JSONDecodeError:
                pass
        if run_logger is not None:
            run_logger.event_count = event_count
        rc = _wait_for_exit_bounded(proc, provider)
    finally:
        sel.close()
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        _terminate_process(proc)

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    if stdin_error is not None or stdin_offset < len(stdin_buf):
        reason = (
            stdin_error
            or f"{provider} closed stdin before receiving full review prompt ({stdin_offset}/{len(stdin_buf)} bytes)"
        )
        detail = (stderr_text or stdout_text).strip()[:200]
        raise RuntimeError(f"{reason} (output: {detail})" if detail else reason)
    return rc, stdout_text, stderr_text


def _build_provider_cmd(
    provider: str,
    binary_path: str,
    schema_str: str,
    schema_file: Path | None = None,
    out_file: Path | None = None,
    *,
    session_id: str | None = None,
    resume_session_id: str | None = None,
    model: str = "",
    effort: str = "",
    common_dir: Path | None = None,
    disabled_mcp_servers: Sequence[str] = (),
) -> list[str]:
    if provider == "agy":
        cmd = [
            binary_path,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            "plan",
            "--sandbox",
            "--settings",
            build_agy_readonly_settings(common_dir),
            "--json-schema",
            schema_str,
        ]
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if resume_session_id:
            cmd.extend(["--conversation", resume_session_id])
        return cmd
    if provider == "claude":
        # The prompt travels over stdin: argv has an OS size ceiling (E2BIG) once a
        # review prompt approaches 1 MB.
        cmd = [
            binary_path,
            "-p",
            "--permission-mode",
            "plan",
            "--disallowedTools",
            CLAUDE_DISALLOWED_TOOLS,
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--settings",
            CLAUDE_ISOLATION_SETTINGS,
            "--output-format",
            "stream-json",
            "--verbose",
            "--json-schema",
            schema_str,
        ]
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        elif session_id:
            cmd.extend(["--session-id", session_id])
        return cmd
    if provider == "codex":
        isolated_args = ["--ignore-rules"]
        for feature in CODEX_DISABLED_FEATURES:
            isolated_args.extend(["--disable", feature])
        isolated_args.extend([
            "-c", "check_for_update_on_startup=false",
            "-c", 'approval_policy="never"',
        ])
        if disabled_mcp_servers:
            servers = ",".join(
                f"{_format_toml_key(name)}={{enabled=false}}" for name in disabled_mcp_servers
            )
            isolated_args.extend(["-c", f"mcp_servers={{{servers}}}"])
        if model:
            isolated_args.extend(["-m", model])
        if effort:
            isolated_args.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        if resume_session_id:
            return [
                binary_path,
                "exec",
                "resume",
                "-c",
                'sandbox_mode="read-only"',
                "--json",
                "--output-schema",
                str(schema_file or ""),
                "-o",
                str(out_file or ""),
                *isolated_args,
                resume_session_id,
                "-",
            ]
        return [
            binary_path,
            "exec",
            "-s",
            "read-only",
            "--json",
            "--output-schema",
            str(schema_file or ""),
            "-o",
            str(out_file or ""),
            *isolated_args,
            "-",
        ]
    raise ValueError(f"Unsupported provider: {provider}")


def _verify_session_continuation(
    provider: str, resume_session_id: str | None, observed_session_id: str
) -> None:
    if not resume_session_id:
        return
    if not observed_session_id or observed_session_id != resume_session_id:
        raise RuntimeError(
            f"{provider} did not confirm session continuation "
            f"(requested={resume_session_id}, observed={observed_session_id or 'none'})"
        )


def _is_persistent_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, ReviewTimeoutError):
        return False
    msg = str(exc).lower()
    if (
        "prompt is too long" in msg
        or "too_few_groups" in msg
        or "context length" in msg
    ):
        return False
    persistent_markers = (
        "quota exceeded",
        "insufficient_quota",
        "usage limit",
        "hit your usage limit",
        "purchase more credits",
        "auth expired",
        "authentication failed",
        "not logged in",
        "login required",
        "invalid api key",
        "unauthorized",
        "account suspended",
    )
    return any(marker in msg for marker in persistent_markers)


def _is_transient_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, ReviewTimeoutError) or _is_persistent_provider_failure(exc):
        return False
    message = str(exc).lower()
    if any(marker in message for marker in (
        "input_too_large", "prompt is too long", "argument list too long",
    )):
        return False
    return bool(re.search(r"\b(?:429|502|503|529)\b", message)) or any(
        marker in message for marker in (
            "at capacity", "rate limit", "stream disconnected", "overloaded",
            "temporarily unavailable", "connection reset",
        )
    )


def _build_provider_env(env: dict[str, str]) -> dict[str, str]:
    child_env = {
        **env,
        "THE_GUARD_REVIEW_ACTIVE": "1",
        "THE_GUARD_SESSION_MODE": "readonly",
    }
    child_env.pop("CLAUDECODE", None)
    return child_env


def _encode_agy_stream_prompt(prompt: str) -> str:
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def _invoke_provider(
    provider: str,
    binary_path: str,
    prompt: str,
    repo_root: Path,
    env: dict[str, str],
    *,
    scope: ReviewScope,
    mode: str = "full",
    full_review_reason: str = "",
    resume_session_id: str | None = None,
    codex_home_key: str | None = None,
    prev_head_sha: str | None = None,
    reviewer_note: str = "",
    model: str = "",
    effort: str = "",
    allowed_rule_ids: Sequence[str] | None = None,
    contract_change_causes: tuple[str, ...] = (),
    contract_change_details: tuple[str, ...] = (),
    update_latest: bool = True,
    run_tag: str = "",
) -> tuple[ReviewOutput, str, str]:
    schema_str = json.dumps(build_review_output_schema(allowed_rule_ids), separators=(",", ":"))
    child_env = _build_provider_env(env)

    common_dir = git_common_dir(repo_root)
    branch = current_branch_name(repo_root)
    run_logger = ReviewRunLogger(
        common_dir,
        worktree_path=repo_root,
        branch=branch,
        provider=provider,
        mode=mode,
        merge_base=scope.merge_base,
        head_sha=scope.head_sha,
        patch_digest=scope.patch_digest,
        reviewable_file_count=len(scope.reviewable_files),
        prompt=prompt,
        resume_session_id=resume_session_id,
        prev_head_sha=prev_head_sha,
        reviewer_note=reviewer_note,
        full_review_reason=full_review_reason,
        model=model,
        effort=effort,
        contract_change_causes=contract_change_causes,
        contract_change_details=contract_change_details,
        env=env,
        update_latest=update_latest,
        run_tag=run_tag,
    )
    initial_session_id = (
        str(uuid.uuid4()) if (provider == "claude" and not resume_session_id) else ""
    )

    if provider in ("agy", "claude"):
        cmd = _build_provider_cmd(
            provider,
            binary_path,
            schema_str,
            session_id=initial_session_id or None,
            resume_session_id=resume_session_id,
            model=model,
            effort=effort,
            common_dir=common_dir,
        )
        try:
            rc, out, err = _run_streaming_cmd(
                provider,
                cmd,
                cwd=repo_root,
                env=child_env,
                stdin_text=_encode_agy_stream_prompt(prompt) if provider == "agy" else prompt,
                run_logger=run_logger,
            )
            if rc != 0:
                raise RuntimeError(
                    f"{provider} exited {rc}: {_provider_failure_detail(out, err)}"
                )
            try:
                verdict = _extract_verdict_json(out)
            except ValueError as exc:
                if provider == "agy" and _structured_provider_errors(out):
                    raise RuntimeError(f"{provider} failed: {_provider_failure_detail(out, err)}") from exc
                raise
            verdict_payload = validate_review_output(
                verdict, expected_head_sha=scope.head_sha,
                allow_implicit_origin=True, allowed_rule_ids=allowed_rule_ids,
            )
            observed_session_id = _extract_session_id_from_stream(out)
            _verify_session_continuation(
                provider, resume_session_id, observed_session_id
            )
            log_path = run_logger.finish(
                status="completed",
                session_id=observed_session_id,
                verdict=verdict_payload.verdict,
                summary=verdict_payload.summary,
                blocking_findings=verdict_payload.blocking_findings,
            )
            return verdict_payload, observed_session_id, str(log_path)
        except Exception as exc:
            run_logger.finish(status="failed", error=str(exc))
            raise

    if provider == "codex":
        try:
            with isolated_codex_home(
                common_dir,
                worktree_path=repo_root,
                branch=branch,
                env=env,
                scope_key=codex_home_key,
            ) as isolated_home:
                schema_file = isolated_home / "review-output-schema.json"
                out_file = isolated_home / "review-output.json"
                schema_file.write_text(schema_str, encoding="utf-8")
                try:
                    codex_env = {**child_env, "CODEX_HOME": str(isolated_home)}
                    cmd = _build_provider_cmd(
                        provider,
                        binary_path,
                        schema_str,
                        schema_file=schema_file,
                        out_file=out_file,
                        resume_session_id=resume_session_id,
                        model=model,
                        effort=effort,
                        disabled_mcp_servers=discover_codex_mcp_servers(repo_root),
                    )
                    rc, out, err = _run_streaming_cmd(
                        provider,
                        cmd,
                        cwd=repo_root,
                        env=codex_env,
                        stdin_text=prompt,
                        run_logger=run_logger,
                    )
                    if rc != 0:
                        raise RuntimeError(
                            f"codex exited {rc}: {_provider_failure_detail(out, err)}"
                        )
                    raw = out_file.read_text(encoding="utf-8") if out_file.is_file() else out
                finally:
                    out_file.unlink(missing_ok=True)
                verdict_payload = validate_review_output(
                    _extract_verdict_json(raw), expected_head_sha=scope.head_sha,
                    allow_implicit_origin=True, allowed_rule_ids=allowed_rule_ids,
                )
                observed_session_id = _extract_session_id_from_stream(out)
                _verify_session_continuation(
                    provider, resume_session_id, observed_session_id
                )
                log_path = run_logger.finish(
                    status="completed",
                    session_id=observed_session_id,
                    verdict=verdict_payload.verdict,
                    summary=verdict_payload.summary,
                    blocking_findings=verdict_payload.blocking_findings,
                )
                return verdict_payload, observed_session_id, str(log_path)
        except Exception as exc:
            run_logger.finish(status="failed", error=str(exc))
            raise

    raise ValueError(f"Unsupported provider: {provider}")
