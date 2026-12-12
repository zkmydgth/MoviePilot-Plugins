#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
变异测试（v3.6.3 专项）：验证可乐PT「审核未通过」措辞防护真的有效。

覆盖六条真实事故路径：

  1. 措辞白名单丢失 → 可乐PT 已删的种子永远留在下载器里（本次修的问题）；
  2. 判定不再做大小写归一 → 站点换大小写就漏判；
  3. 「任一 tracker 公告成功即保留」被拆除 → 多站辅种被误摘；
  4. 错误码限制被拆除 → 本地数据缺失（error=3）被当成站点删种抢跑；
  5. 「无公告、非 tracker 警告」的保守垫被拆除 → 单凭本地错误串就摘种；
  6. 站点删种连带删文件 → 数据丢失级（本该只摘种子）。

跳过等同于失败：锚点与源码不匹配时脚本变红，避免「防护静默失效」。

用法（在插件目录下）::

    python tests/mutation_v363.py
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
TARGET = os.path.join(PLUGIN_DIR, "__init__.py")


# ① 可乐PT 措辞从白名单移除
PATTERN_OLD = (
    "    # 可乐PT（2026-12-12 实测）：站点删除/拒绝种子后，tracker 公告只回\n"
    "    # 「torrent review not approved (retry in 120s)」，种子仍留在下载器里\n"
    "    # 做无效做种；错误码 2、无任何 Success 公告，符合站点删种判定前提。\n"
    "    \"torrent review not approved\",\n"
)
PATTERN_NEW = (
    "    # （v3.6.3 变异：可乐PT 措辞被移除）\n"
)

# ② 判定不再做大小写归一
CASEFOLD_OLD = (
    "            lowered = text.casefold()\n"
)
CASEFOLD_NEW = (
    "            lowered = text\n"
)

# ③ 「任一公告成功即保留」被拆除
SUCCESS_GUARD_OLD = (
    "        if any(text.casefold() == \"success\" for text in results):\n"
    "            return \"\"\n"
)
SUCCESS_GUARD_NEW = (
    "        if False:\n"
    "            return \"\"\n"
)

# ④ 错误码限制被拆除（error=3 也会被当成站点删种）
CODE_GUARD_OLD = (
    "        if code not in (0, 2):\n"
    "            return \"\"\n"
)
CODE_GUARD_NEW = (
    "        if False:\n"
    "            return \"\"\n"
)

# ⑤ 保守垫被拆除（只有本地错误串也摘种）
CONSERVATIVE_OLD = (
    "                    if not results and code != 2:\n"
    "                        return \"\"\n"
)
CONSERVATIVE_NEW = (
    "                    if False:\n"
    "                        return \"\"\n"
)

# ⑥ 站点删种连带删文件（数据丢失）
DELETE_FILES_OLD = (
    "                        delete_file=False,\n"
    "                        downloader=site_downloader,\n"
)
DELETE_FILES_NEW = (
    "                        delete_file=True,\n"
    "                        downloader=site_downloader,\n"
)


MUTANTS = [
    (
        "可乐PT 措辞从站点删种白名单消失",
        PATTERN_OLD,
        PATTERN_NEW,
        "实测措辞必须命中",
    ),
    (
        "判定不再做大小写归一",
        CASEFOLD_OLD,
        CASEFOLD_NEW,
        "大小写变体必须同样命中",
    ),
    (
        "任一 tracker 公告成功即保留被拆除",
        SUCCESS_GUARD_OLD,
        SUCCESS_GUARD_NEW,
        "多站辅种不得被误摘",
    ),
    (
        "错误码限制被拆除（error=3 抢跑站点删种）",
        CODE_GUARD_OLD,
        CODE_GUARD_NEW,
        "本地数据缺失必须交给空壳链路",
    ),
    (
        "无公告时的保守垫被拆除",
        CONSERVATIVE_OLD,
        CONSERVATIVE_NEW,
        "单凭本地错误串不得摘种",
    ),
    (
        "站点删种连带删除文件",
        DELETE_FILES_OLD,
        DELETE_FILES_NEW,
        "回收站点已删种只摘种子、不删文件",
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
