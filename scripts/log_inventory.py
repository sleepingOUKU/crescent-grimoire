#!/usr/bin/env python3
"""生成/更新 docs/日志打印点清单.md —— src/crescent 全部 logging 调用清单（供逐条整改勾选）。

用途：日志级别/信息整改的**可勾选工作清单**。AST 扫描全仓 logging 调用，
按「模块 → 文件 → 行号」自上而下排列，并从既有文档读回勾选状态（增量更新不丢进度）。

用法（在仓库任意目录执行均可，路径基于脚本位置解析）:
    python3 scripts/log_inventory.py                # 更新清单，保留文档里既有勾选
    python3 scripts/log_inventory.py marks.json     # 额外应用 {"路径:行": "x"|"?"|" "} 增量标记

同目录的 log_inventory_ambiguous.json 存「待主人确认」条目的备注（键为 "路径|消息片段"，
按消息片段匹配以容忍行号漂移），这些条目在文档 §0.2 渲染。

勾选读回优先级：**增量标记（强制）> 消息模板 > 行号**。消息模板是内容级 key，
代码改动导致行号整体漂移时不会丢勾选；行号只用于「同文件内已无同模板条目」的补充。
"""
import ast
import json
import os
import re
import sys
from collections import defaultdict

#: 仓库根（脚本位于 scripts/，向上两级）
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.join(REPO_ROOT, "src", "crescent")
OUT = os.path.join(REPO_ROOT, "docs", "日志打印点清单.md")
AMBIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log_inventory_ambiguous.json")
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}
LEVEL_ORDER = ["debug", "info", "warning", "error", "critical", "exception", "warn", "log"]

MODULE_ORDER = [
    "src/crescent/main.py",
    "src/crescent/bootstrap",
    "src/crescent/core",
    "src/crescent/models",
    "src/crescent/storage",
    "src/crescent/capability",
    "src/crescent/execution",
    "src/crescent/routing",
    "src/crescent/channels",
    "src/crescent/io",
    "src/crescent/proactive",
    "src/crescent/web",
    "src/crescent/utils",
    # 兜底：不在上述前缀下的包（如 src/crescent/plugins/*），必须保留在列表末尾，
    # 否则这些文件的日志行不会被渲染，勾选状态也随之丢失。
    "src/crescent/其他",
]

LONG_TOKENS = [
    "text_content", ".result", "response", "answer", "completion",
    "raw_output", "messages", "prompt", "history", "full_call_info",
    'replace("\\n"', "replace('\\n'", "str(params", "str(response",
    "full_response", "content_preview", "llm_feedback", ".content)",
]

RESOLVED = """### 已定夺（2026-09-23）

上一轮留了 16 处「两种读法都成立」的点，主人拍板按下列口径执行完毕。

**已修改（5 处）**

| 位置 | 变更 | 理由 |
| --- | --- | --- |
| `capability/tool/builtins/file_tools.py:145` | `warning` → `info` | 大小驱动的预期行为（有 `_MAX_READ_SIZE` 上限），不是异常 |
| `execution/approval_manager.py:235` | `info` → `debug` | 纯家务；超时本身已由「审批请求超时」警告过 |
| `execution/customer_input_manager.py:177` | `info` → `debug` | 同上 |
| `channels/wechat/monitor.py:101` | `warning` → `info` | 会话守卫暂停是设计内行为（原因已在过期路径 ERROR） |
| `capability/context/parts/persona_resolver.py:31` / `:63` | 保留 WARNING **＋去重** | 人设悬空值得可见，但每次构建上下文都会走到 → 新增 `_warn_persona_missing_once`，按人设 id 只报一次 |

**保持不动（11 处）**：`core/updater.py:120`（uv_path 写错＝配置错误）、
`capability/context/memory_extractor.py:188` / `:200`（事件漏 workspace_id＝链路缺陷）、
`capability/extension/mcp_client.py:146` / `:151`（启动时一次性状态说明）、
`capability/tool/tool_manager.py:132`（多为模型幻觉出的工具名，值得可见）、
`execution/agent_parts/result_persister.py:215`（任务缺 session_id＝异常链路状态）、
`channels/wechat/monitor.py:161`（会话过期需重新扫码登录＝需人工介入）、
`channels/qq/qq_channel.py:542` / `channels/wechat/wechat_channel.py:368`
（`image_storage` 在 `bootstrap/parts/foundation.py` 无条件装配，为 None 即装配缺陷，保持 warning）。
"""

CRITERIA = """## 0.1 · 级别判定标准（本次复核口径）

| 级别 | 判定标准 |
| --- | --- |
| `debug` | 每轮/每次调用的内部细节（计数、预览、缓存命中）、「无事发生」的空结果、周期任务的心跳与逐条明细 |
| `info` | 状态变更与里程碑：启动/加载/创建/更新/删除、任务生命周期、用户可见操作、有实际处理量的周期产出摘要 |
| `warning` | 可恢复异常、降级/回退、坏数据跳过、防护机制触发（熔断、循环强停、权限拦截） |
| `error` | 操作失败、需人工介入（依赖缺失、配置损坏、密钥失效） |
| `exception` | `logger.exception`：异常处理器，带堆栈，等价 ERROR |

**截断纪律（2026-09-22 定）**：日志长度不在 `setup_logging` 里做全局限制，
由**打印点自行决定**——长文本一律用 `truncate_middle(text, N)` 只留头+尾预览，
完整内容走独立观测日志（`llm_request` / `llm_response` / `tool_call`）。
"""


def long_flag(call_src: str) -> bool:
    return any(t in call_src for t in LONG_TOKENS)


def unparse(node):
    try:
        return ast.unparse(node)
    except Exception:
        return "<unparse-error>"


class Visitor(ast.NodeVisitor):
    def __init__(self):
        self.stack = []
        self.rows = []

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in LOG_METHODS:
            v = f.value
            name = v.id if isinstance(v, ast.Name) else (v.attr if isinstance(v, ast.Attribute) else None)
            if name and (name == "logging" or "log" in name.lower()):
                self.rows.append({
                    "line": node.lineno,
                    "level": f.attr,
                    "func": ".".join(self.stack[-2:]) if self.stack else "",
                    "msg": unparse(node.args[0]) if node.args else "",
                    "src": unparse(node),
                    "long": long_flag(unparse(node)),
                })
        self.generic_visit(node)


def module_of(path: str) -> str:
    for m in MODULE_ORDER:
        if path == m or path.startswith(m.rstrip("/") + "/"):
            return m
    return "src/crescent/其他"


def render_msg_cell(msg: str) -> str:
    """渲染表格「消息模板」列（读回与写出必须走同一规则，否则兜底匹配失效）。"""
    m = msg.replace("|", "\\|").replace("\n", " ")
    if len(m) > 90:
        m = m[:87] + "..."
    return m


def load_marks(path):
    """从既有文档读回勾选状态。

    两级 key（行号会随代码改动漂移，只靠行号会丢进度）：
    - ``by_line[(路径, 行号)]``：未漂移时精确命中；
    - ``by_snip[(路径, 消息模板)] -> [mark, ...]``：漂移时按消息模板兜底配对，
      同一 (路径, 消息模板) 的多条按文档出现顺序 FIFO 消费。

    注意函数名分组必须用 ``(.*?)`` 而非 ``(.+?)``：模块级 logging 调用的函数名为空
    （渲染成 `` `` ``），用 ``.+?`` 会让这些行整行匹配失败、勾选静默丢失。

    Returns:
        ``(by_line, by_snip)``
    """
    by_line: dict[tuple[str, int], str] = {}
    by_snip: dict[tuple[str, str], list[str]] = {}
    if not os.path.exists(path):
        return by_line, by_snip
    cur = None
    for ln in open(path, encoding="utf-8"):
        m = re.match(r"### `(.+?)`（", ln)
        if m:
            cur = m.group(1)
            continue
        m = re.match(r"\| \[( |x|\?)\] \| (\d+) \| `(\w+)` \| `(.*?)` \| `(.*?)` \|", ln)
        if m and cur:
            mark, line, _level, _func, msg = m.groups()
            by_line[(cur, int(line))] = mark
            by_snip.setdefault((cur, msg), []).append(mark)
    return by_line, by_snip


def main():
    files = defaultdict(list)
    for dirpath, _, fnames in os.walk(ROOT):
        for fn in sorted(fnames):
            if not fn.endswith(".py"):
                continue
            # 统一用仓库根相对路径作为清单键（与 docs/审查与方案/存储选型评估.md 的标题、marks.json 一致）
            path = os.path.relpath(os.path.join(dirpath, fn), REPO_ROOT)
            try:
                tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
            except Exception as e:
                print(f"PARSE_ERR {path}: {e}", file=sys.stderr)
                continue
            v = Visitor()
            v.visit(tree)
            if v.rows:
                files[path] = sorted(v.rows, key=lambda r: r["line"])

    # 勾选状态：文档既有 + 增量覆盖
    marks, marks_by_snip = load_marks(OUT)
    forced_marks: dict[tuple[str, int], str] = {}
    if len(sys.argv) > 1:
        overrides = json.load(open(sys.argv[1], encoding="utf-8"))
        for k, v in overrides.items():
            path, _, line = k.rpartition(":")
            forced_marks[(path, int(line))] = v

    # (路径, 消息模板) -> 已消费条数：兜底匹配按文档出现顺序 FIFO，避免同模板串号
    snip_used = defaultdict(int)

    def mark_of(path: str, row: dict) -> str:
        """取某条打印点的勾选。优先级：增量标记（强制）> 消息模板 > 行号。

        消息模板是内容级 key，代码改动导致行号漂移时不丢勾选；行号只作为
        「同文件内已无同模板条目」时的补充。只调用一次并缓存（池按序消费）。
        """
        forced = forced_marks.get((path, row["line"]))
        if forced is not None:
            return forced
        key = (path, render_msg_cell(row["msg"]))
        pool = marks_by_snip.get(key)
        if pool:
            i = snip_used[key]
            if i < len(pool):
                snip_used[key] += 1
                return pool[i]
        return marks.get((path, row["line"]), " ")

    notes = {}
    if os.path.exists(AMBIG):
        notes = json.load(open(AMBIG, encoding="utf-8"))

    total = sum(len(r) for r in files.values())
    by_level = defaultdict(int)
    long_count = 0
    done = 0
    ambiguous = []
    for path, rows in files.items():
        for r in rows:
            by_level[r["level"]] += 1
            if r["long"]:
                long_count += 1
            mk = mark_of(path, r)
            r["mark"] = mk  # 缓存：兜底匹配按序消费，不能重复调用
            if mk == "x":
                done += 1
            elif mk == "?":
                note = ""
                for k, v in notes.items():
                    ap, _, frag = k.partition("|")
                    if ap == path and frag in r["msg"]:
                        note = v
                        break
                ambiguous.append((path, r["line"], r["level"], r["func"], r["msg"], note))

    mod_files = defaultdict(list)
    for path in sorted(files):
        mod_files[module_of(path)].append(path)

    L = []
    L.append("# 日志打印点清单与整改")
    L.append("")
    L.append("> 全量清单：`src/crescent` 共 **%d** 处 logging 调用（%d 个文件）。" % (total, len(files)))
    L.append("> 勾选含义：`[x]` 已整改或已复核确认无需改 / `[ ]` 待整改 / `[?]` 待主人定夺（见 §0.2）。")
    L.append("> 顺序：模块 → 文件 → 行号，自上而下。「疑似长内容」列提示需核对是否要截断。")
    L.append(">")
    L.append("> 本文档由 `scripts/log_inventory.py` 扫描生成，可重复执行（会读回既有勾选，不丢进度）："
             "`python3 scripts/log_inventory.py`。")
    L.append("")
    L.append(CRITERIA)
    L.append("")
    L.append("## 0 · 汇总")
    L.append("")
    L.append("| 级别 | 处数 |")
    L.append("| --- | --- |")
    for lv in LEVEL_ORDER:
        if by_level.get(lv):
            L.append("| `%s` | %d |" % (lv, by_level[lv]))
    L.append("")
    L.append("疑似含长内容（需截断核对）：**%d** 处。" % long_count)
    L.append("")
    L.append("| 模块 | 文件数 | 处数 |")
    L.append("| --- | --- | --- |")
    for mod in MODULE_ORDER:
        if mod in mod_files:
            n = sum(len(files[p]) for p in mod_files[mod])
            L.append("| `%s` | %d | %d |" % (mod, len(mod_files[mod]), n))
    L.append("")
    L.append("**复核进度**：已复核 %d / %d（%.0f%%），待确认 %d 处。"
             % (done, total, 100.0 * done / max(1, total), len(ambiguous)))
    L.append("")
    L.append("---")
    L.append("")
    L.append("## 0.2 · 待主人定夺（%d 处）" % len(ambiguous))
    L.append("")
    if ambiguous:
        L.append("这些点在级别取舍上存在两种合理读法，我给了倾向，最终按主人的口径定。")
        L.append("")
        L.append("| 位置 | 现级别 | 消息 | 我的倾向 |")
        L.append("| --- | --- | --- | --- |")
        for path, line, level, func, msg, note in ambiguous:
            m = msg.replace("|", "\\|").replace("\n", " ")
            if len(m) > 70:
                m = m[:67] + "..."
            L.append("| `%s:%d` | `%s` | `%s` | %s |" % (path, line, level, m, note or "—"))
        L.append("")
    else:
        L.append("（无待定夺项）")
        L.append("")
    L.append(RESOLVED)
    L.append("---")
    L.append("")

    for mod in MODULE_ORDER:
        if mod not in mod_files:
            continue
        L.append("## `%s`" % mod)
        L.append("")
        for path in mod_files[mod]:
            rows = files[path]
            L.append("### `%s`（%d 处）" % (path, len(rows)))
            L.append("")
            L.append("| ✓ | 行 | 级别 | 函数 | 消息模板 | 备注 |")
            L.append("| --- | --- | --- | --- | --- | --- |")
            for r in rows:
                msg = render_msg_cell(r["msg"])
                note = "疑似长内容" if r["long"] else ""
                mk = r.get("mark", " ")
                L.append("| [%s] | %d | `%s` | `%s` | `%s` | %s |" % (
                    mk, r["line"], r["level"], r["func"], msg, note))
            L.append("")

    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    print("WROTE %s: %d calls / %d files, 已复核 %d, 待确认 %d" % (
        OUT, total, len(files), done, len(ambiguous)))
    print("BY_LEVEL: " + ", ".join("%s=%d" % (l, by_level.get(l, 0)) for l in LEVEL_ORDER))


if __name__ == "__main__":
    main()
