#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
变异测试（v3.6.2 专项）：验证「保存目录整体消失」判定与站点删种措辞的防护有效。

覆盖三类风险，每一类都对应一条真实事故路径：

- 父目录可见性判断失效 → 目录被整体删除的种子永久回收不掉（本次要修的问题）
- 父目录判断过度激进（恒为真）→ 卷未挂载 / 路径映射不一致时误删完好种子
- 兜底分支与站点措辞失效 → 无记录无清单时判不出、站点已删种的种子留在下载器

跳过等同于失败：锚点与源码不匹配时脚本变红，避免「防护静默失效」。

用法（在插件目录下）::

    python tests/mutation_v362.py
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
TARGET = os.path.join(PLUGIN_DIR, "__init__.py")


# ① 父目录可见性判断恒为 False（回退到旧行为：整链判断失效）
PARENT_FALSE_OLD = (
    "        parent = os.path.dirname(os.path.normpath(base))\n"
    "        return bool(parent and parent != base and os.path.isdir(parent))\n"
)
PARENT_FALSE_NEW = (
    "        return False\n"
)

# ② 父目录可见性判断恒为 True（过度激进：卷未挂载也会被判定为已删除）
PARENT_TRUE_OLD = PARENT_FALSE_OLD
PARENT_TRUE_NEW = (
    "        return True\n"
)

# ③ 空壳预检里的父目录放行被拆除
MAY_BE_EMPTY_OLD = (
    "        return self._parent_visible(base)\n"
)
MAY_BE_EMPTY_NEW = (
    "        return False\n"
)

# ④ 完整判定的兜底分支不再看父目录
FULLY_REMOVED_OLD = (
    "            if base and self._parent_visible(base):\n"
    "                return True\n"
)
FULLY_REMOVED_NEW = (
    "            if False:\n"
    "                return True\n"
)

# ⑤ 站点删种措辞白名单丢失 Transmission 的写法
SITE_PATTERN_OLD = (
    "    # Transmission / 部分站点对「种子已被删除」的标准措辞（v3.6.2 补）\n"
    "    \"torrent not exists\",\n"
)
SITE_PATTERN_NEW = (
    "    # （v3.6.2 变异：措辞被移除）\n"
)


MUTANTS = [
    (
        "父目录判断恒为假（目录被整体删除的种子永远回收不掉）",
        PARENT_FALSE_OLD,
        PARENT_FALSE_NEW,
        "上一级可见时必须放行完整判定",
    ),
    (
        "父目录判断恒为真（卷未挂载时误删完好种子）",
        PARENT_TRUE_OLD,
        PARENT_TRUE_NEW,
        "整链不可见时不得回收",
    ),
    (
        "空壳预检拆除父目录放行",
        MAY_BE_EMPTY_OLD,
        MAY_BE_EMPTY_NEW,
        "预检必须对本轮候选返回 True",
    ),
    (
        "完整判定兜底不再看父目录",
        FULLY_REMOVED_OLD,
        FULLY_REMOVED_NEW,
        "兜底分支必须判定已删空",
    ),
    (
        "站点删种措辞丢失 torrent not exists",
        SITE_PATTERN_OLD,
        SITE_PATTERN_NEW,
        "dstudio 实测措辞必须命中",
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
