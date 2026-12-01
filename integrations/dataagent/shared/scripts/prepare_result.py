"""Merge the fragments into one proposal batch and submit it.

The platform checks the batch (design §6, AI-09) and returns every problem at
once; this script only merges, submits, and points each problem back at the
fragment that holds it. It keeps no copy of the platform's rules."""

import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

from runpaths import (
    PARTS,
    WORK_FILES,
    HintParser,
    atomic_write,
    command,
    encode,
    error,
    existing,
    fragment_paths,
    notice,
    plan_not_approved,
    preview,
    relative,
)


class PrepareInputError(ValueError):
    """A precise fragment diagnostic, before any output is replaced."""


def diagnostic(pointer, code, expected, actual, item=None):
    """错误 [CODE]：位置 [项]，期望…；实际…"""
    item = item if isinstance(item, dict) else {}
    label = preview(item.get("client_ref", item.get("target_id", "-")))
    return f"错误 [{code}]：{pointer} [{label}]，期望 {preview(expected)}；实际 {preview(actual)}。"


def effective_ref(item, index):
    """The client_ref merging gives an item: its own, or a generated one for a create."""
    if not isinstance(item, dict):
        return None
    if item.get("operation") in {"update", "delete"}:
        return item.get("client_ref")
    return item.get("client_ref", f"{item.get('target_kind')}-{index + 1}")


def assemble(fragments):
    items, refs = [], set()
    for fragment_index, fragment in enumerate(fragments):
        if not isinstance(fragment, list):
            raise PrepareInputError(
                diagnostic(
                    f"/fragments/{fragment_index}",
                    "PREPARE_INPUT",
                    "items 数组片段",
                    fragment,
                )
            )
        for raw in fragment:
            index = len(items)
            item = deepcopy(raw)

            def fail(
                field, expected, actual, code="PREPARE_INPUT", index=index, item=item
            ):
                raise PrepareInputError(
                    diagnostic(
                        f"/items/{index}/{field}",
                        code,
                        expected,
                        actual,
                        item,
                    )
                )

            if not isinstance(item, dict):
                fail("", "提案对象", item)
            for field in ("operation", "target_kind"):
                if field not in item:
                    fail(field, "必填字段", "缺失")
            if item["operation"] == "delete":
                item.setdefault("after", None)
            elif item["operation"] not in {"update", "delete"}:
                item["client_ref"] = effective_ref(item, index)
            ref = item.get("client_ref")
            if isinstance(ref, str):
                if ref in refs:
                    fail("client_ref", "不重复的 client_ref", ref)
                refs.add(ref)
            items.append(item)
    # SC-08: only the items; the platform supplies the run and pinned facts.
    return {"items": items}


def workspace_path(raw):
    path = Path(raw).resolve()
    if not path.is_relative_to(Path.cwd().resolve()):
        raise ValueError("片段、候选与输出路径必须位于当前工作区")
    return path


def fragment_files(raw_paths):
    """Files in order; a directory such as modeling/parts/ expands to its *.json by name."""
    files = []
    for raw in raw_paths:
        path = workspace_path(raw)
        if path.is_dir():
            found = sorted(p for p in path.glob("*.json") if p.is_file())
            if not found:
                raise ValueError(f"片段目录中没有 JSON 片段：{raw}")
            files.extend(found)
        else:
            files.append(path)
    return files


def located(message, origins):
    """Name the fragment file and index behind a merged /items/N pointer."""
    import re

    match = re.search(r"/items/(\d+)", message)
    if not match or int(match.group(1)) >= len(origins):
        return message
    path, index = origins[int(match.group(1))]
    return message.replace(
        match.group(0), f"{path}#/{index}（合并后 {match.group(0)}）", 1
    )


def load_inputs(raw_fragments):
    """Fragments with each merged item's origin; errors name the file."""
    paths = [p for raw in raw_fragments for p in fragment_paths(raw)]
    fragments, origins = [], []
    try:
        files = fragment_files([str(p) for p in paths])
    except ValueError as exc:
        if "没有 JSON 片段" not in str(exc):
            raise
        raise InputProblem(
            "NO_FRAGMENTS",
            str(exc),
            f"modeling/parts/ 现有：{existing(PARTS, '*.json')}",
            "先把片段写成 modeling/parts/<编号>-<名称>.json 再合并",
        ) from None
    for path in files:
        shown = relative(path)
        try:
            fragment = json.loads(path.read_bytes())
        except FileNotFoundError:
            raise InputProblem(
                "FILE_NOT_FOUND",
                f"片段 {shown} 不存在",
                f"modeling/parts/ 现有：{existing(PARTS, '*.json')}",
                "先写片段再合并；片段可写 01、01-types 或路径",
            ) from None
        except json.JSONDecodeError as exc:
            raise InputProblem(
                "JSON_INVALID",
                f"片段 {shown} 第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}",
                "文件已存在",
                "修正该处后重新合并",
            ) from None
        fragments.append(fragment)
        origins += (
            [(shown, i) for i in range(len(fragment))]
            if isinstance(fragment, list)
            else []
        )
    return fragments, origins


class InputProblem(Exception):
    def __init__(self, code, reason, state, next_step=None, retry=True):
        super().__init__(code)
        self.args_ = (code, reason, state, next_step, retry)

    def text(self, outcome):
        code, reason, state, next_step, retry = self.args_
        return error(
            code, reason, "；".join(x for x in (state, outcome) if x), next_step, retry
        )


def submit_failure_detail(exc, url, authorization):
    """Keep transport diagnostics bounded and strip credentials and URL details."""
    import re
    from urllib.error import URLError
    from urllib.parse import parse_qsl, urlsplit

    target = "未确定"
    secrets = [authorization] if isinstance(authorization, str) else []
    if secrets:
        secrets.extend(authorization.split())
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname:
            host = parts.hostname
            if ":" in host:
                host = f"[{host}]"
            target = f"{parts.scheme}://{host}:{parts.port or (443 if parts.scheme == 'https' else 80)}"
        secrets.extend([url, parts.path, parts.query, parts.fragment,
                        parts.username, parts.password])
        secrets.extend(parts.path.split("/"))
        secrets.extend(value for _, value in parse_qsl(parts.query))
    except (ValueError, TypeError):
        pass
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, OSError):
        reason = reason.strerror or str(reason)
    elif not isinstance(exc, URLError):
        reason = type(exc).__name__
    reason = re.sub(r"https?://\S+", "[地址已隐藏]", str(reason))
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        reason = reason.replace(secret, "[已隐藏]")
    reason = " ".join(reason.split())
    if len(reason) > 200:
        reason = reason[:197] + "..."
    return f"{type(exc).__name__}: {reason}；目标 {target}"


LATEST_CHECK = Path("modeling/checks/latest-content-check.json")
# Rejections about the run or its budget say nothing about the content; they
# must not replace the last report that does.
NOT_CONTENT = {"REPAIR_BUDGET_EXHAUSTED", "RUN_NOT_CURRENT", "RUN_ALREADY_SUBMITTED", "RUN_NOT_ACTIVE"}
SHOWN_BYTES = 2700


def save_latest_check(source, errors, candidate):
    """Keep the last content check where a later run (resume) can find it."""
    try:
        atomic_write(workspace_path(str(LATEST_CHECK)), encode({
            "source": source, "candidate": relative(candidate), "errors": errors,
        }))
    except (OSError, ValueError):
        print(notice("LATEST_CHECK_NOT_SAVED", "最近一次检查报告未另存", "不影响本轮"))


def archive_submitted(pack):
    """After the platform stored the batch, move its fragments out of the way so
    no later merge can submit them again."""
    token = str((pack.get("run") or {}).get("run_token") or "unknown")
    target = Path("modeling/submitted") / token
    moved = 0
    try:
        # The whole run's work, so the next run starts clean and is not told
        # that "previous work was moved" after a success.
        for name in WORK_FILES:
            source = Path("modeling") / name
            if source.is_dir() and any(source.iterdir()):
                (target / name).mkdir(parents=True, exist_ok=True)
                for item in source.iterdir():
                    item.replace(target / name / item.name)
                moved += 1
            elif source.is_file():
                target.mkdir(parents=True, exist_ok=True)
                source.replace(target / name)
                moved += 1
    except OSError as exc:
        print(notice("SUBMITTED_PARTS_NOT_MOVED", f"已入库，但片段未能移到 {relative(target)}（{type(exc).__name__}）",
                     "提案已入库，照常作答；下一轮初始化会整体归档"))
        return
    if moved:
        print(f"本轮成果已移到 {relative(target)}/，下一轮不会重复提交。")


def platform_submit(pack, candidate, retry_command, origins=()):
    """Submit to the platform, which checks and stores in one step (SC-05).
    Never duplicate graph rules here: the platform's verdict is the only one."""
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlsplit
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    submit_file = pack.get("platform_check_file")
    if not submit_file:
        print(error("PLATFORM_SUBMIT_CONFIG_MISSING", "工作包没有平台提交配置", "未提交，最终文件未替换", "重新发起建模以获取提交配置", retry=False))
        return False
    url, authorization = "", None
    try:
        config = json.loads(Path(submit_file).read_bytes())
        url = config["submit_url"]
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("提交地址无效")
        authorization = config["headers"]["Authorization"]
        request = Request(
            url,
            data=candidate.read_bytes(),
            method="POST",
            headers={
                "Authorization": authorization,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        # Submitting can probe query datasets on the business source.
        with build_opener(NoRedirect()).open(request, timeout=60) as response:
            report = json.load(response)
        if (
            not isinstance(report, dict)
            or not isinstance(report.get("passed"), bool)
            or type(report.get("reviewable_count")) is not int
            or report["reviewable_count"] < 0
            or not isinstance(report.get("errors"), list)
            or not isinstance(report.get("warnings", []), list)
            or any(
                not isinstance(problem, dict) or not isinstance(problem.get("message"), str)
                for problem in [*report["errors"], *report.get("warnings", [])]
            )
            or report["passed"] != (not report["errors"])
        ):
            raise ValueError("平台未返回有效的提交结果")
    except HTTPError as exc:
        if exc.code < 500:
            print(error("PLATFORM_SUBMIT_REJECTED", f"平台提交请求被拒绝（HTTP {exc.code}）", "未提交，最终文件未替换", "重新发起建模以获取有效运行凭据", retry=False))
            return False
        detail = submit_failure_detail(exc, url, authorization)
        print(error("PLATFORM_SUBMIT_UNAVAILABLE", f"平台暂时不可达（HTTP {exc.code}；{detail}），未完成提交", "最终文件未替换", f"稍后重试 {retry_command}；仍不可达时不交结果，在回答中说明是平台不可用"))
        return False
    except (OSError, ValueError, KeyError, TypeError, URLError) as exc:
        detail = submit_failure_detail(exc, url, authorization)
        print(error("PLATFORM_SUBMIT_UNAVAILABLE", f"平台提交未执行或未完成（{detail}），结果未入库", "最终文件未替换", f"稍后重试 {retry_command}；仍不可达时不交结果，在回答中说明是平台不可用"))
        if isinstance(exc, (URLError, ConnectionError, TimeoutError)):
            print("沙箱可能无法访问平台：检查 DataAgent 沙箱网络是否开启，以及 OntoFoundry 的 ONTOFOUNDRY_PUBLIC_BASE_URL 是否为沙箱可达地址")
        return False
    report_path = candidate.with_suffix(".platform-submit.json")
    atomic_write(report_path, encode(report))
    for warning in report.get("warnings", []):
        print("提示：" + warning["message"])
    if report["passed"]:
        print(f"平台检查通过并已入库：{report['reviewable_count']} 条待审。")
        try:
            kinds = Counter(item.get("target_kind") for item in json.loads(candidate.read_bytes())["items"])
            print("按类型：" + "、".join(f"{kind} {count}" for kind, count in kinds.most_common()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        print("已完成：直接按收尾第 3 步作答；不必再读结果文件，也不补写 modeling/ 下的文件。")
        return True
    print(f"平台检查未通过，未入库。最终文件未替换。完整报告：{relative(report_path)}")
    if isinstance(report.get("repair_used"), int) and isinstance(report.get("repair_limit"), int):
        print(f"修正轮次：已用 {report['repair_used']}/{report['repair_limit']}（平台计数）")
    if not {problem.get("code") for problem in report["errors"]} & NOT_CONTENT:
        save_latest_check("platform", report["errors"], candidate)
    # Print a bounded summary: every repeated line is replayed in later turns.
    shown = []
    for problem in report["errors"]:
        message = located(problem["message"], origins)
        if len("\n".join([*shown, message]).encode()) > SHOWN_BYTES:
            break
        shown.append(message)
    print("\n".join(shown))
    if len(shown) < len(report["errors"]):
        print(f"共 {len(report['errors'])} 条，已显示 {len(shown)} 条；其余见完整报告：" + command("read_input.py", relative(report_path), "--pointer", f"/errors/{len(shown)}"))
    print("下一步：修正片段后重试 " + retry_command)
    return False


def platform_no_change(pack, reason, retry_command):
    """Mark an answer-only turn on the platform without submitting a proposal batch."""
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlsplit
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    submit_file = pack.get("platform_check_file")
    if not submit_file:
        print(error("PLATFORM_SUBMIT_CONFIG_MISSING", "工作包没有平台提交配置", "未登记仅答复", "重新发起会话以获取运行凭据", retry=False))
        return False
    url, authorization = "", None
    try:
        config = json.loads(Path(submit_file).read_bytes())
        url = config["no_change_url"]
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("登记地址无效")
        authorization = config["headers"]["Authorization"]
        request = Request(
            url,
            data=encode({"reason": reason or ""}),
            method="POST",
            headers={
                "Authorization": authorization,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            report = json.load(response)
        if (
            not isinstance(report, dict)
            or not isinstance(report.get("passed"), bool)
            or not isinstance(report.get("errors", []), list)
            or any(not isinstance(problem, dict) or not isinstance(problem.get("message"), str) for problem in report.get("errors", []))
            or report["passed"] != (not report.get("errors", []))
        ):
            raise ValueError("平台未返回有效的登记结果")
    except HTTPError as exc:
        if exc.code < 500:
            print(error("PLATFORM_SUBMIT_REJECTED", f"平台登记请求被拒绝（HTTP {exc.code}）", "未登记仅答复", "重新发起会话以获取有效运行凭据", retry=False))
            return False
        detail = submit_failure_detail(exc, url, authorization)
        print(error("PLATFORM_SUBMIT_UNAVAILABLE", f"平台暂时不可达（HTTP {exc.code}；{detail}）", "未登记仅答复", f"稍后重试 {retry_command}"))
        return False
    except (OSError, ValueError, KeyError, TypeError, URLError) as exc:
        detail = submit_failure_detail(exc, url, authorization)
        print(error("PLATFORM_SUBMIT_UNAVAILABLE", f"平台登记未完成（{detail}）", "未登记仅答复", f"稍后重试 {retry_command}"))
        return False
    if report["passed"]:
        print("本轮已登记为仅答复（未修改提案），请直接回答用户问题。")
        return True
    for problem in report.get("errors", []):
        print(problem["message"])
    return False


def main():
    parser = HintParser(description="合并 modeling/parts/ 的片段并提交平台检查")
    parser.add_argument("--work-pack", required=True, help="本轮工作包（init_workflow 打印的路径）")
    parser.add_argument("--no-changes", action="store_true", help="本轮仅解答疑问、不修改提案，向平台登记无改动结单")
    parser.add_argument("--reason", default="", help="配合 --no-changes 使用，简述本轮仅答复的原因")
    parser.add_argument("fragments", nargs="*", help="片段文件、简称（01、01-types）或目录；省略时合并 modeling/parts/")
    args = parser.parse_args()
    if args.no_changes:
        retry_command = command("prepare_result.py", "--work-pack", args.work_pack, "--no-changes")
        try:
            pack = json.loads(Path(args.work_pack).read_bytes())
        except FileNotFoundError:
            print(error("FILE_NOT_FOUND", f"工作包 {args.work_pack} 不存在", "未登记仅答复", "路径照 init_workflow 打印的本轮工作包复制"))
            return 1
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(error("INPUT_UNREADABLE", f"工作包 {args.work_pack} 无法使用（{type(exc).__name__}）", "未登记仅答复", retry=False))
            return 1
        return 0 if platform_no_change(pack, args.reason, retry_command) else 1
    if refusal := plan_not_approved():
        print(refusal)
        return 1
    outcome = "未提交，最终文件未替换"
    retry_command = command("prepare_result.py", "--work-pack", args.work_pack)
    if "-" in args.fragments:
        print(error("INVALID_ARGUMENT", "片段不能从标准输入读取", outcome, "先写到 modeling/parts/ 再合并：" + retry_command))
        return 2
    try:
        pack = json.loads(Path(args.work_pack).read_bytes())
        output = workspace_path(pack["result_file"])
    except FileNotFoundError:
        print(error("FILE_NOT_FOUND", f"工作包 {args.work_pack} 不存在", outcome, "路径照 init_workflow 打印的本轮工作包复制"))
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(error("INPUT_UNREADABLE", f"工作包 {args.work_pack} 无法使用（{type(exc).__name__}）", outcome, retry=False))
        return 1
    origins = []
    try:
        fragments, origins = load_inputs(args.fragments or [str(PARTS) + "/"])
        candidate = output.with_suffix(".pending.json")
        # Evidence may give lines only: the platform quotes them.
        atomic_write(candidate, encode(assemble(fragments)))
    except (InputProblem, PrepareInputError) as exc:
        print(exc.text(outcome) if isinstance(exc, InputProblem) else located(str(exc), origins) + f"\n{outcome}")
        return 1
    except ValueError as exc:
        print(error("PATH_OUT_OF_SCOPE", str(exc), outcome, "片段与输出都用工作区相对路径", retry=False))
        return 1
    except OSError as exc:
        print(error("WRITE_FAILED", f"写入 {relative(output)} 失败：{type(exc).__name__}", outcome, retry=False))
        return 1
    if not platform_submit(pack, candidate, retry_command, origins):
        return 1
    atomic_write(output, candidate.read_bytes())
    archive_submitted(pack)
    print(f"已保存结果留档：{relative(output)}；提案已入库，等待用户审核")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
