#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
变异测试（v3.6.7 专项）：验证「可见祖先」多层查找的防护有效。

覆盖五类风险：

- 不向上查找（回退成只查一层）→「系列 / 剧场版」两层同时消失的空壳永久滞留
- 空目录守卫失效 → 未挂载的挂载点被当作「挂载正常」，误摘仍完好的种子
- 根目录守卫失效 → 任何不可见路径都因走到根而被放行，误摘完好种子
- 层数上限失效 → 异常深层结构下无限向上查找，判定失控
- 非空判断失效（恒假）→ 正常有内容的祖先被当成空目录，功能静默失效

跳过等同于失败：锚点与源码不匹配时脚本变红，避免「防护静默失效」。

用法（在插件目录下）::

    python tests/mutation_v367.py
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
TARGET = os.path.join(PLUGIN_DIR, "__init__.py")


# ① 不再向上多层查找（回退到只查一层）
LOOP_OLD = "        for _ in range(ORPHAN_ANCESTOR_MAX_DEPTH):\n"
LOOP_NEW = "        for _ in range(1):\n"

# ② 空目录也被当成可见祖先证据（去掉空目录守卫）
EMPTY_GUARD_OLD = "                return SeedSpaceGuard._dir_has_entries(parent)\n"
EMPTY_GUARD_NEW = "                return True\n"

# ③ 根目录守卫失效
ROOT_GUARD_OLD = (
    "            # 文件系统根（\"/\" 或 \"C:\\\\\"）不能当作可见证据\n"
    "            if parent == os.path.dirname(parent):\n"
    "                return False\n"
)
ROOT_GUARD_NEW = (
    "            if False:\n"
    "                return False\n"
)

# ④ 层数上限失效
DEPTH_CONST_OLD = "ORPHAN_ANCESTOR_MAX_DEPTH: int = 4\n"
DEPTH_CONST_NEW = "ORPHAN_ANCESTOR_MAX_DEPTH: int = 9999\n"

# ⑤ 非空判断恒假（有内容的祖先被误判为空目录）
NONEMPTY_OLD = "                return next(entries, None) is not None\n"
NONEMPTY_NEW = "                return False\n"

MUTANTS = [
    (
        "不再向上多层查找（两层同时消失的空壳回收不掉）",
        LOOP_OLD,
        LOOP_NEW,
        "多层目录消失时仍须放行完整判定",
    ),
    (
        "空目录守卫失效（未挂载挂载点被当成挂载正常）",
        EMPTY_GUARD_OLD,
        EMPTY_GUARD_NEW,
        "空祖先目录不得当作可见证据",
    ),
    (
        "根目录守卫失效（根被当作可见祖先，全部路径放行）",
        ROOT_GUARD_OLD,
        ROOT_GUARD_NEW,
        "祖先链只剩根时不得回收",
    ),
    (
        "层数上限失效（向上查找无界）",
        DEPTH_CONST_OLD,
        DEPTH_CONST_NEW,
        "超过层数上限必须保守保留",
    ),
    (
        "非空判断恒假（正常祖先被当成空目录）",
        NONEMPTY_OLD,
        NONEMPTY_NEW,
        "有内容的祖先必须算可见证据",
    ),
]


def run_tests():
    """跑全部测试，返回 (是否全过, 尾部摘要)。"""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", "--no-header"],
        cwd=PLUGIN_DIR, capture_output=True, text=True,
    )
    tail = (proc.stdout or proc.stderr or "").strip().splitlines()
    return proc.returncode == 0, (tail[-1] if tail else "")


def main() -> int:
    """逐个植入变异体并确认测试变红。"""
    original = open(TARGET, encoding="utf-8").read()
    baseline_ok, baseline_tail = run_tests()
    if not baseline_ok:
        print(f"基线测试未通过，终止：{baseline_tail}")
        return 1
    print("基线：✅ 全部通过")

    caught = escaped = skipped = 0
    escaped_names = []
    try:
        for index, (name, old, new, expect) in enumerate(MUTANTS, 1):
            if original.count(old) != 1:
                skipped += 1
                print(f"[{index:2d}] ⚠️ 跳过（锚点失配 {original.count(old)} 处）：{name}")
                continue
            mutated = original.replace(old, new, 1)
            open(TARGET, "w", encoding="utf-8").write(mutated)
            ok, _tail = run_tests()
            open(TARGET, "w", encoding="utf-8").write(original)
            if ok:
                escaped += 1
                escaped_names.append(name)
                print(f"[{index:2d}] ❌ 逃逸：{name}（期望：{expect}）")
            else:
                caught += 1
                print(f"[{index:2d}] ✅ 捕获：{name}")
    finally:
        open(TARGET, "w", encoding="utf-8").write(original)
        print("已还原原始源码。")

    print()
    print("=" * 72)
    total = caught + escaped
    print(f"变异测试结果：{caught}/{total} 被捕获，{escaped} 个逃逸"
          + (f"，{skipped} 个跳过" if skipped else ""))
    if escaped_names:
        print("逃逸清单：")
        for name in escaped_names:
            print(f"  - {name}")
        return 1
    if skipped:
        print("❌ 存在被跳过的变异体：定义与源码不匹配即等于该缺陷无人守护")
        return 1
    print("🎉 全部变异被捕获，测试防护有效")
    return 0


if __name__ == "__main__":
    sys.exit(main())
