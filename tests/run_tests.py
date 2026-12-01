"""
测试执行脚本 — 运行所有自动化测试。

使用方法:
    python tests/run_tests.py              # 运行所有测试
    python tests/run_tests.py --module core  # 运行指定模块测试
    python tests/run_tests.py --coverage    # 生成覆盖率报告
    python tests/run_tests.py --verbose    # 详细输出
"""

import argparse
import subprocess
import sys
from pathlib import Path


def run_tests(modules=None, coverage=False, verbose=False):
    """运行测试。"""
    cmd = [sys.executable, "-m", "pytest"]

    if verbose:
        cmd.append("-v")

    if coverage:
        cmd.append("--cov=src/crescent")
        cmd.append("--cov-report=html")
        cmd.append("--cov-report=term")

    # 确定要运行的测试文件
    test_dir = Path(__file__).parent
    if modules:
        test_files = [test_dir / f"test_{module}.py" for module in modules.split(",")]
    else:
        test_files = list(test_dir.glob("test_*.py"))

    for test_file in test_files:
        if test_file.exists():
            cmd.append(str(test_file))

    print(f"执行命令: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=test_dir.parent)
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description="运行 crescent-grimoire 测试")
    parser.add_argument("--module", type=str, help="指定模块 (core, storage, routing, execution, capability, web)")
    parser.add_argument("--coverage", action="store_true", help="生成覆盖率报告")
    parser.add_argument("--verbose", "-v", action="store_true", help="详细输出")

    args = parser.parse_args()

    return run_tests(
        modules=args.module,
        coverage=args.coverage,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    sys.exit(main())
