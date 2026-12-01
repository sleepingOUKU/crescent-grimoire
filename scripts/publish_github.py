"""把「当前版本」发布到 GitHub（Gitee 为主开发仓，GitHub 只在大版本时更新）。

为什么不是简单的 `git push github master`：
    仓库历史里出现过 config/.secret_key 与 config/global_config.json，前者与当前本机
    在用的密钥逐字节一致，后者含 5 个 `enc:` 密文，两者一起公开等于把在用 API Key
    的密文和钥匙一起送出去。所以默认走 snapshot 模式：只拿走某个分支「此刻的文件树」，
    在 GitHub 侧重建一条「一次发布一个提交」的干净历史。

两种模式：
    snapshot（默认）
        取 --branch 指向提交的文件树，按「上一个发布提交」为父，生成一个发布提交，
        推成 GitHub 的 release 分支，并打 v<版本> 标签。GitHub 上看到的是
        v0.1.0 → v0.2.0 → … 的发布线，不含任何旧历史与旧密钥。
        附带好处：首次推送只有当前文件（几 MB），比 35MB 全量历史更容易在不稳网络下成功。
    mirror
        把真实提交历史原样推过去（同一批 SHA），适合 GitHub 仓库为私有、
        或已经确认历史干净（做过 filter-repo 清洗）的情况。

用法:
    python scripts/publish_github.py --check          # 只预检：连通性、将推什么，不改远端
    python scripts/publish_github.py                  # 按 src/crescent/__init__.py 的版本发布
    python scripts/publish_github.py --tag v0.1.0     # 手工指定标签
    python scripts/publish_github.py --mode mirror --branch master
    python scripts/publish_github.py --remote github  # 远端名，默认 github
    python scripts/publish_github.py --attempts 8 --timeout 900   # 网络差时加大重试

前置条件:
    git remote add github git@github.com:<账号>/crescent-grimoire.git
    并把 ~/.ssh/id_ed25519.pub 的内容加到 GitHub → Settings → SSH and GPG keys。
    22 端口不通时改走 443，见 docs/开发与部署/双远端发布流程.md。

脚本只依赖标准库（与 scripts/install.py 一致），在 .venv 建好前也能跑。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = "src/crescent/__init__.py"
CHANGELOG_FILE = "CHANGELOG.md"

# 绝不允许出现在发布快照里的路径（gitignore 兜不住时由这里兜底）
SENSITIVE_PATTERNS = (
    re.compile(r"(^|/)\.env(\.local)?$"),
    re.compile(r"(^|/)\.secret_key$"),
    re.compile(r"(^|/)global_config\.(json|ya?ml)$"),
    re.compile(r"(^|/)[^/]*\.(pem|p12|key)$"),
    re.compile(r"(^|/)data/crescent\.db"),
)

DEFAULT_REMOTE = "github"
# GitHub Release 需要 API 写权限；git push 用的 SSH 密钥不顶用，必须单独的 token
DEFAULT_TOKEN_FILE = "~/.config/crescent/github_token"
TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")
# 留空 = 自动跟随远端默认分支（GitHub 新建仓库默认 main），避免推了 release 但首页 main 还是空的
DEFAULT_RELEASE_BRANCH = ""
FALLBACK_RELEASE_BRANCH = "main"

# 让 ssh 在坏网络下尽快失败而不是挂着不动
SSH_OPTS = (
    "ssh -o BatchMode=yes -o ConnectTimeout=15 "
    "-o ServerAliveInterval=15 -o ServerAliveCountMax=4"
)


class PublishError(RuntimeError):
    """发布链路上的可预期失败；main() 捕获后打印人话并退出码 1。"""


def log(msg: str) -> None:
    print(f"[publish] {msg}", flush=True)


def git(
    *args: str,
    check: bool = True,
    timeout: float | None = 120,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_SSH_COMMAND", SSH_OPTS)
    env["GIT_TERMINAL_PROMPT"] = "0"  # 取凭据时直接失败，别卡在交互提示上
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True,
            text=True,
            input=input_text,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise PublishError(f"git {' '.join(args)} 超时（{timeout}s）：网络或远端无响应") from exc
    except FileNotFoundError as exc:
        raise PublishError("找不到 git 可执行文件") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PublishError(
            f"git {' '.join(args)} 失败（退出码 {proc.returncode}）:\n{detail}{ssh_hint(detail)}"
        )
    return proc


def ssh_hint(detail: str) -> str:
    """把 git 的原始报错翻译成下一步动作，省得每次都要回头翻文档。"""
    if "Permission denied (publickey)" in detail:
        return (
            "\n\n【这是密钥问题，不是网络问题】GitHub 不认本机的 SSH 公钥：\n"
            "  1. 打开 https://github.com/settings/keys 点 New SSH key\n"
            "  2. 粘贴本机公钥（ssh-ed25519 开头那一整行）\n"
            "  3. ssh -T git@github.com 看到 \"Hi <账号>!\" 即可重跑本脚本\n"
            "  本机公钥：cat ~/.ssh/id_ed25519.pub"
        )
    if "Repository not found" in detail:
        return (
            "\n\n【仓库地址或权限问题】确认 GitHub 上仓库已创建，且地址拼写、"
            "大小写与账号一致（GitHub 用户名不区分大小写，但路径区分）。"
        )
    if "Could not resolve host" in detail or "Connection timed out" in detail:
        return (
            "\n\n【网络不通】可换时段重试、加大 --timeout，"
            "或按 docs/开发与部署/双远端发布流程.md §2 改走 ssh.github.com:443。"
        )
    return ""


def git_out(*args: str, timeout: float | None = 120) -> str:
    return git(*args, timeout=timeout).stdout.strip()


def read_version() -> str:
    path = REPO_ROOT / VERSION_FILE
    if not path.exists():
        raise PublishError(f"找不到版本文件 {VERSION_FILE}")
    matched = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', path.read_text(encoding="utf-8"))
    if not matched:
        raise PublishError(f"{VERSION_FILE} 里没有 __version__ 定义")
    return matched.group(1)


def changelog_excerpt(version: str, limit: int = 4000) -> str:
    """取 CHANGELOG 的 [Unreleased]（或该版本）小节正文，做发布提交的说明。"""
    path = REPO_ROOT / CHANGELOG_FILE
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    headings = list(re.finditer(r"^## \[([^\]]+)\]", text, re.MULTILINE))
    for index, heading in enumerate(headings):
        if heading.group(1) in ("Unreleased", version):
            start = heading.end()
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            body = text[start:end].strip()
            if not body:
                continue
            body = re.sub(r"\n{3,}", "\n\n", body)
            return body[:limit].rstrip() + ("\n…" if len(body) > limit else "")
    return ""


def probe_remote(remote: str, timeout: float) -> str:
    """返回远端 ls-remote 原始输出；不通就抛错。这是整个脚本唯一的连通性判据。"""
    log(f"探测 {remote} 连通性（超时 {timeout:.0f}s）…")
    proc = git("ls-remote", "--heads", "--tags", remote, timeout=timeout)
    return proc.stdout


def remote_refs(remote: str, timeout: float) -> dict[str, str]:
    out = probe_remote(remote, timeout)
    refs: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            refs[parts[1]] = parts[0]
    return refs


def scan_tree_for_secrets(tree_sha: str) -> list[str]:
    listing = git_out("ls-tree", "-r", "--name-only", tree_sha)
    hits = [
        name
        for name in listing.splitlines()
        if any(pattern.search(name) for pattern in SENSITIVE_PATTERNS)
    ]
    return hits


def build_release_message(version: str, branch: str) -> str:
    head = f"Release v{version}"
    body = changelog_excerpt(version)
    if body:
        return f"{head}\n\n{body}\n"
    return f"{head}\n\n由 {branch} 发布的版本快照。\n"


def make_annotated_tag_object(commit_sha: str, tag_name: str, message: str) -> str | None:
    """生成 annotated tag 对象并返回其 SHA（不落本地 ref，避免误推到 Gitee）。

    失败返回 None，调用方退回 lightweight tag。
    """
    name = git_out("config", "user.name", timeout=10) or "crescent"
    email = git_out("config", "user.email", timeout=10) or "crescent@localhost"
    now = time.time()
    stamp = time.strftime("%s %z", time.localtime(now))
    content = (
        f"object {commit_sha}\n"
        f"type commit\n"
        f"tag {tag_name}\n"
        f"tagger {name} <{email}> {stamp}\n"
        f"\n"
        f"{message.rstrip()}\n"
    )
    try:
        out = git(
            "hash-object", "-t", "tag", "-w", "--stdin",
            input_text=content,
            timeout=30,
        ).stdout.strip()
    except PublishError:
        return None
    return out if re.fullmatch(r"[0-9a-f]{40,64}", out or "") else None


def push_with_retry(
    remote: str,
    refspecs: list[str],
    attempts: int,
    base_delay: float,
    timeout: float,
    dry_run: bool,
    atomic: bool = True,
) -> None:
    args = ["push"]
    if atomic:
        args.append("--atomic")
    args.extend([remote, *refspecs])
    last_error = ""
    for attempt in range(1, attempts + 1):
        log(f"推送第 {attempt}/{attempts} 次：git {' '.join(args)}")
        if dry_run:
            log("  --check 模式：不执行")
            return
        proc = git(*args, check=False, timeout=timeout)
        if proc.returncode == 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()
            for line in tail[-4:]:
                log(f"  {line}")
            log("推送成功")
            return
        last_error = (proc.stderr or proc.stdout).strip()
        if "Everything up-to-date" in last_error:
            log("远端已是最新，无需推送")
            return
        log(f"  失败：{last_error.splitlines()[-1] if last_error else '(无输出)'}")
        if attempt < attempts:
            delay = min(base_delay * (2 ** (attempt - 1)), 60.0)
            log(f"  {delay:.0f}s 后重试（git 只补传缺失对象，重试不会白跑）")
            time.sleep(delay)
    raise PublishError(f"{attempts} 次推送均失败，最后一次错误：\n{last_error}")


def verify(remote: str, expected: dict[str, str], timeout: float, dry_run: bool) -> None:
    if dry_run:
        log("--check 模式：跳过远端校验")
        return
    refs = remote_refs(remote, timeout)
    problems = []
    for ref, want in expected.items():
        got = refs.get(ref)
        if got != want:
            problems.append(f"  {ref}: 期望 {want[:12]}，实际 {(got or '(不存在)')[:12]}")
    if problems:
        raise PublishError("远端校验不一致：\n" + "\n".join(problems))
    log("远端校验通过：" + "、".join(f"{ref}@{sha[:8]}" for ref, sha in expected.items()))


def check_remote_exists(remote: str) -> None:
    proc = git("remote", "get-url", remote, check=False, timeout=10)
    if proc.returncode != 0:
        raise PublishError(
            f"没有名为 {remote} 的远端。先执行：\n"
            f"    git remote add {remote} git@github.com:<你的账号>/crescent-grimoire.git"
        )
    log(f"远端 {remote} = {proc.stdout.strip()}")


def ensure_tracking_warning(branch: str, allow_unpushed: bool) -> None:
    """快照取自本地分支，若本地领先 origin 则 GitHub 会先于 Gitee 看到代码，提示一下。"""
    proc = git("rev-list", "--count", f"origin/{branch}..{branch}", check=False, timeout=30)
    if proc.returncode != 0:
        log(f"提示：本地没有 origin/{branch}，跳过「是否已推到 Gitee」的检查")
        return
    ahead = int(proc.stdout.strip() or "0")
    if ahead <= 0:
        return
    msg = f"本地 {branch} 比 Gitee 超前 {ahead} 个提交（Gitee 还没收到这段代码）"
    if allow_unpushed:
        log(f"提示：{msg}，按 --allow-unpushed 继续")
    else:
        raise PublishError(f"{msg}。先 git push origin {branch}，或加 --allow-unpushed 跳过硬来。")


def resolve_release_branch(remote: str, configured: str, timeout: float) -> str:
    """选定发布分支：显式指定 > 远端默认分支 > main。

    空仓库 ls-remote 查不到 HEAD，只能退回 main；已发布过的仓库能读到
    `ref: refs/heads/xxx HEAD`，跟随它才能保证 GitHub 首页展示的就是发布内容。
    """
    if configured:
        return configured
    proc = git("ls-remote", "--symref", remote, "HEAD", check=False, timeout=timeout)
    for line in (proc.stdout or "").splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            name = line[5:].split("\t")[0].strip()
            if name.startswith("refs/heads/"):
                picked = name[len("refs/heads/"):]
                log(f"跟随远端默认分支：{picked}")
                return picked
    log(f"远端还没有默认分支，发布到 {FALLBACK_RELEASE_BRANCH}")
    return FALLBACK_RELEASE_BRANCH


def publish_snapshot(args: argparse.Namespace) -> None:
    remote, branch = args.remote, args.branch
    version = args.tag.lstrip("v") if args.tag else read_version()
    tag_name = args.tag or f"v{version}"
    check_remote_exists(remote)
    release_branch = resolve_release_branch(remote, args.release_branch, args.timeout)
    release_ref = f"refs/heads/{release_branch}"

    ensure_tracking_warning(branch, args.allow_unpushed)

    tree_sha = git_out("rev-parse", f"{branch}^{{tree}}")
    log(f"源分支 {branch} 的树 {tree_sha[:12]}，版本 {version}，标签 {tag_name}")

    author_name = git_out("config", "user.name", timeout=10) or "(未设置)"
    author_email = git_out("config", "user.email", timeout=10) or "(未设置)"
    log(f"发布提交身份：{author_name} <{author_email}>")
    if "@users.noreply.github.com" not in author_email:
        log("  提示：这个邮箱可能不会归属到 GitHub 账号（用 noreply 地址或已验证邮箱才会显示头像）")

    secrets_found = scan_tree_for_secrets(tree_sha)
    if secrets_found:
        raise PublishError(
            "发布内容里含敏感文件，已中止（公开仓库会直接泄露）：\n  "
            + "\n  ".join(secrets_found)
            + "\n检查 .gitignore 或先 git rm --cached 把它们移出跟踪。"
        )

    refs = remote_refs(remote, args.timeout)
    remote_release = refs.get(release_ref)
    shown = remote_release[:12] if remote_release else "(尚未创建，将作为首发)"
    log(f"远端 {release_branch}: {shown}")

    parent_sha = None
    parent_tree = None
    if remote_release:
        git(
            "fetch", "--force", "--no-tags", remote,
            f"{release_ref}:refs/remotes/{remote}/{release_branch}",
            timeout=args.timeout,
        )
        parent_sha = git_out("rev-parse", f"refs/remotes/{remote}/{release_branch}")
        parent_tree = git_out("rev-parse", f"{parent_sha}^{{tree}}")

    tag_ref = f"refs/tags/{tag_name}"
    message = args.message or build_release_message(version, branch)

    # 文件树没变化的两种情况要分开处理：标签也在了才是真没事；标签缺了只补标签，
    # 不为了补个标签再凭空多出一个内容重复的发布提交。
    if parent_sha and parent_tree == tree_sha and not args.force:
        if refs.get(tag_ref):
            log(f"文件树与已发布的 {parent_sha[:12]} 一致，且 {tag_name} 已在远端，无需发布"
                "（--force 可强制再发一个提交）")
            return
        log(f"文件树与已发布的 {parent_sha[:12]} 一致，只补推缺失的标签 {tag_name}")
        tag_object = make_annotated_tag_object(parent_sha, tag_name, message)
        push_with_retry(remote, [f"{tag_object or parent_sha}:{tag_ref}"],
                        args.attempts, args.base_delay, args.timeout, args.check)
        verify(remote, {tag_ref: tag_object or parent_sha}, args.timeout, args.check)
        log(f"完成：补推标签 {tag_name}")
        return

    commit_args = ["commit-tree", tree_sha]
    if parent_sha:
        commit_args += ["-p", parent_sha]
    commit_sha = git(*commit_args, input_text=message, timeout=60).stdout.strip()
    parent_note = f"（父 {parent_sha[:12]}）" if parent_sha else "（首发，无父）"
    log(f"生成发布提交 {commit_sha[:12]}{parent_note}")

    tag_object = make_annotated_tag_object(commit_sha, tag_name, message)
    tag_payload = tag_object or commit_sha
    log(f"标签 {tag_name} → {'annotated' if tag_object else 'lightweight'}")

    push_args = [f"{commit_sha}:{release_ref}"]
    if tag_ref not in refs:
        push_args.append(f"{tag_payload}:{tag_ref}")
    elif refs[tag_ref] == tag_payload:
        log(f"标签 {tag_name} 已指向本次发布提交")
    elif args.retag:
        log(f"标签 {tag_name} 从 {refs[tag_ref][:12]} 移到 {tag_payload[:12]}（--retag）")
        push_args.append(f"+{tag_payload}:{tag_ref}")
    else:
        log(f"警告：远端已有 {tag_name}（{refs[tag_ref][:12]}），保留不覆盖；"
            "要让标签跟随本次发布请加 --retag")
    if parent_sha:
        push_args.insert(0, f"--force-with-lease={release_ref}:{parent_sha}")

    push_with_retry(remote, push_args, args.attempts, args.base_delay, args.timeout, args.check)
    verify(remote, {release_ref: commit_sha}, args.timeout, args.check)
    log(f"完成：GitHub {release_branch} = v{version}")


def publish_mirror(args: argparse.Namespace) -> None:
    remote, branch = args.remote, args.branch
    check_remote_exists(remote)
    refs = remote_refs(remote, args.timeout)
    local_sha = git_out("rev-parse", f"{branch}^{{commit}}")
    remote_sha = refs.get(f"refs/heads/{branch}")
    if remote_sha == local_sha:
        log("远端分支已与本地一致，无需推送")
        return
    if remote_sha:
        ancestor = git(
            "merge-base", "--is-ancestor", remote_sha, local_sha,
            check=False, timeout=30,
        )
        if ancestor.returncode != 0:
            log("警告：远端分支不是本地的祖先（历史被改写过），将强制覆盖")

    push_with_retry(
        remote, [f"{branch}:refs/heads/{branch}"],
        args.attempts, args.base_delay, args.timeout, args.check,
    )
    if args.tags:
        push_with_retry(
            remote, ["--tags"],
            args.attempts, args.base_delay, args.timeout, args.check, atomic=False,
        )
    verify(remote, {f"refs/heads/{branch}": local_sha}, args.timeout, args.check)


def parse_remote_slug(remote: str) -> tuple[str, str]:
    """从远端地址解析 owner/repo，兼容 ssh 与 https 两种写法。"""
    url = git_out("remote", "get-url", remote, timeout=10)
    matched = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    if not matched:
        raise PublishError(f"无法从远端地址解析 owner/repo：{url}")
    return matched.group(1), matched.group(2)


def load_token(explicit_file: str) -> str:
    for env_name in TOKEN_ENV_VARS:
        value = os.environ.get(env_name, "").strip()
        if value:
            log(f"使用环境变量 {env_name} 里的 token")
            return value
    path = Path(explicit_file).expanduser()
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            log(f"使用 {path} 里的 token")
            return value
    raise PublishError(
        "创建 GitHub Release 需要 API token（SSH 推送密钥不能用于 API）。二选一：\n"
        f"  a) 把 token 写进 {path}（chmod 600），脚本自动读取\n"
        "  b) 设环境变量 GITHUB_TOKEN / GH_TOKEN\n"
        "token 在 https://github.com/settings/tokens 生成，"
        "fine-grained 勾 Contents: Read and write，或 classic 勾 repo。"
    )


def ssl_context() -> ssl.SSLContext:
    """macOS 上 python.org 的独立安装常自带空的 openssl 目录，导致所有 HTTPS 报
    certificate verify failed。按「系统信任库 → certifi」顺序兜底。"""
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0) > 0:
        return context
    for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if Path(candidate).is_file():
            return ssl.create_default_context(cafile=candidate)
    try:
        import certifi  # 仅当解释器里装了才用得上

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return context


def github_request(
    method: str, api_path: str, token: str, payload: dict[str, object] | None,
) -> dict[str, object]:
    url = f"https://api.github.com{api_path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=60, context=ssl_context()) as response:
            parsed = json.loads(response.read().decode("utf-8") or "{}")
            return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        if exc.code == 404:
            return {}
        hint = ""
        if exc.code == 401:
            hint = "\n\n【token 无效或已过期】重新生成后更新 token 文件。"
        elif exc.code == 403:
            hint = ("\n\n【token 权限不足或触发限流】fine-grained token 需要 "
                    "Contents: Read and write；classic token 需要 repo 权限。")
        raise PublishError(
            f"GitHub API {method} {api_path} 返回 {exc.code}：{detail}{hint}"
        ) from exc
    except urllib.error.URLError as exc:
        raise PublishError(f"访问 GitHub API 失败：{exc.reason}") from exc


def create_release(args: argparse.Namespace, tag_name: str, version: str) -> None:
    """把已推送的标签转成正式 Release；已存在则更新正文。"""
    owner, repo = parse_remote_slug(args.remote)
    token = load_token(args.token_file)
    notes = ""
    if args.notes_file:
        notes = Path(args.notes_file).expanduser().read_text(encoding="utf-8")
    if not notes:
        notes = changelog_excerpt(version) or f"Release {tag_name}"
    title = args.release_title or f"v{version}"

    if args.check:
        log(f"--check 模式：将创建 Release {tag_name}（{title}），正文 {len(notes)} 字符")
        return
    existing = github_request(
        "GET", f"/repos/{owner}/{repo}/releases/tags/{tag_name}", token, None,
    )
    if existing and existing.get("id"):
        log(f"Release {tag_name} 已存在，更新正文")
        result = github_request(
            "PATCH", f"/repos/{owner}/{repo}/releases/{existing['id']}", token,
            {"name": title, "body": notes},
        )
    else:
        log(f"创建 Release {tag_name}（{title}），正文 {len(notes)} 字符")
        result = github_request(
            "POST", f"/repos/{owner}/{repo}/releases", token,
            {
                "tag_name": tag_name,
                "name": title,
                "body": notes,
                "draft": False,
                "prerelease": args.prerelease,
            },
        )
    log(f"完成：{result.get('html_url', '(无返回地址)')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把当前版本发布到 GitHub（Gitee 为主仓，GitHub 只在大版本更新）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--mode", choices=("snapshot", "mirror"), default="snapshot",
                        help="snapshot：干净发布历史（默认）；mirror：原样推真实历史")
    parser.add_argument("--remote", default=DEFAULT_REMOTE,
                        help=f"GitHub 远端名（默认 {DEFAULT_REMOTE}）")
    parser.add_argument("--branch", default="master", help="源分支（默认 master）")
    parser.add_argument("--release-branch", default=DEFAULT_RELEASE_BRANCH,
                        help="GitHub 上的发布分支名；留空则跟随远端默认分支（空仓库用 main）")
    parser.add_argument("--tag", default="", help="标签名，默认 v<版本>；留空则读 __version__")
    parser.add_argument("--message", default="", help="覆盖发布提交说明")
    parser.add_argument("--check", action="store_true", help="只预检、不推送")
    parser.add_argument("--force", action="store_true", help="文件树没变也强制发一个提交")
    parser.add_argument("--retag", action="store_true",
                        help="同版本重发时把已存在的标签移到新发布提交")
    parser.add_argument("--tags", action="store_true", help="mirror 模式下连本地标签一起推")
    parser.add_argument("--release", action="store_true",
                        help="推送成功后把标签转成正式 GitHub Release（需要 API token）")
    parser.add_argument("--release-title", default="", help="Release 标题，默认 v<版本>")
    parser.add_argument("--notes-file", default="", help="Release 正文文件，默认摘 CHANGELOG")
    parser.add_argument("--prerelease", action="store_true", help="标记为预发布")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE,
                        help=f"GitHub API token 文件（默认 {DEFAULT_TOKEN_FILE}）")
    parser.add_argument("--allow-unpushed", action="store_true", help="允许本地领先 Gitee 时发布")
    parser.add_argument("--attempts", type=int, default=5, help="推送最大尝试次数（默认 5）")
    parser.add_argument("--base-delay", type=float, default=5.0, help="首次重试等待秒数，之后翻倍")
    parser.add_argument("--timeout", type=float, default=600.0, help="单次 git 网络操作超时秒数")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (REPO_ROOT / ".git").exists():
        print(f"[publish] 错误：{REPO_ROOT} 不是 git 仓库", file=sys.stderr)
        return 1
    try:
        git("rev-parse", "--git-dir", timeout=10)
        if args.mode == "snapshot":
            publish_snapshot(args)
        else:
            publish_mirror(args)
        if args.release:
            version = args.tag.lstrip("v") if args.tag else read_version()
            create_release(args, args.tag or f"v{version}", version)
    except PublishError as exc:
        print(f"[publish] 失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[publish] 已中断", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
