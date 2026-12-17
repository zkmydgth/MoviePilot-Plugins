#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
变异测试：攻击综艺正片守卫的关键判定，验证回归测试是否真能拦住。

设计原则：每个变异体都对应一处"真实可能写错"的防护，而不是随机改字符。
退出码约定与仓库其它插件一致：**有逃逸或有跳过即返回 1**。
"""

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
TARGET = os.path.join(PLUGIN_DIR, "__init__.py")
BACKUP = "/tmp/varietyguard_backup.py"


# (名称, 原文, 变异后, 期望被捕获的说明)
MUTANTS = [
    (
        "作用域守卫失效：去掉媒体类型/分类判定（非综艺也被过滤）",
        """        mediainfo = kwargs.get("mediainfo")
        if not self._in_scope(mediainfo):""",
        """        mediainfo = kwargs.get("mediainfo")
        if False:""",
        "应导致 test_other_media_types_untouched / test_movie_media_type_untouched 失败",
    ),
    (
        "白名单失效：不再优先保留命中白名单的文件",
        """        allowed = self._match_first(self._allow_keywords, text)
        if allowed:
            return ACTION_ALLOW, allowed""",
        """        allowed = None
        if allowed:
            return ACTION_ALLOW, allowed""",
        "应导致 test_allowlist_wins_over_exclude 失败",
    ),
    (
        "强词判定反转：命中强词的文件反被保留",
        """        strong = self._match_first(self._exclude_keywords, text)
        if strong:
            return ACTION_SKIP, strong""",
        """        strong = self._match_first(self._exclude_keywords, text)
        if strong:
            return ACTION_KEEP, strong""",
        "应导致 test_variety_skips_non_main_episode 失败",
    ),
    (
        "候选过滤失效：命中非正片的文件仍留在本轮候选里（会被建任务入库）",
        """            len(kept_numbered),
        )
        self._settle_excluded_candidates(kwargs, skipped_items)
        return {**kwargs, "file_items": kept}""",
        """            len(kept_numbered),
        )
        return kwargs""",
        "应导致 test_variety_skips_non_main_episode / test_all_non_main_leaves_no_candidate_or_record 失败",
    ),
    (
        "试运行失效：试运行模式下真的执行过滤",
        """        if self._dry_run:
            logger.info(
                "【综艺正片守卫】试运行：%s 本轮命中 %d 个非正片候选（未过滤）：%s",""",
        """        if False:
            logger.info(
                "【综艺正片守卫】试运行：%s 本轮命中 %d 个非正片候选（未过滤）：%s",""",
        "应导致 test_dry_run_records_but_keeps_items 失败",
    ),
    (
        "试运行与正式统计混算：试运行命中计入「累计跳过」",
        """                counter_key = "total_skipped" if applied else "total_dry_run_hits\"""",
        """                counter_key = "total_skipped\"""",
        "应导致 test_dry_run_counted_separately 失败",
    ),
    (
        "整季跳过标记丢失：记录不再标记 scope=all",
        """                scope = "all" if full_skip else "partial\"""",
        """                scope = "partial\"""",
        "应导致 test_stats_and_records_written / test_full_skip_notifies_even_when_switch_off 失败",
    ),
    (
        "整季跳过不再强制通知：通知开关关闭时静默",
        """        if not skipped or not (self._notify or full_skip):""",
        """        if not skipped or not self._notify:""",
        "应导致 test_full_skip_notifies_even_when_switch_off 失败",
    ),
    (
        "词边界机制失效：包装函数直接返回裸关键词（MAXPLUS / StartUp 会被误伤）",
        """    parts = [re.escape(part) for part in re.split(r"[ ._-]+", keyword) if part]
    body = r"[ ._-]*".join(parts)
    return rf"(?<![A-Za-z]){body}(?![A-Za-z])"
""",
        """    return keyword
""",
        "应导致 test_default_boundary_does_not_hit_word_containing_strings 失败",
    ),
    (
        "零集号标记退化：收回无边界 E00（四位集号 S04E0012 会被误杀）",
        """    r"(?<![A-Za-z])E0+(?![0-9])",""",
        """    r"E00",""",
        "应导致 test_zero_episode_markers_only_match_zero_episode 失败",
    ),
    (
        "旧配置字面量不再迁移：E00 / EP00 原样留在词表里",
        """            replacement = _LEGACY_ZERO_EPISODE.get(value.strip().casefold())
            migrated.append(replacement or value)""",
        """            migrated.append(value)""",
        "应导致 test_legacy_zero_episode_literal_migrated 失败",
    ),
    (
        "歧义词降档失效：旧配置里的 Live / 巅峰 仍按强词处理",
        """            if canonical in ambiguous_canonical:
                continue""",
        """            if False:
                continue""",
        "应导致 test_legacy_ambiguous_word_downgraded_on_load 失败",
    ),
    (
        "歧义词不再参考集号证据：命中即跳过（回到 v1.0.x 的误杀行为）",
        """        if self._keep_numbered and self._has_episode_evidence(text):
            return ACTION_KEEP_NUMBERED, ambiguous""",
        """        if False:
            return ACTION_KEEP_NUMBERED, ambiguous""",
        "应导致 test_ambiguous_live_keeps_numbered_episode 失败",
    ),
    (
        "集号证据判定恒假：任何歧义词都被当成衍生内容",
        """        return any(pattern.search(text) for pattern in _EPISODE_EVIDENCE)""",
        """        return False""",
        "应导致 test_ambiguous_live_keeps_numbered_episode 失败",
    ),
    (
        "停用开关失效：补丁层残留时仍然过滤",
        """            filtered = kwargs
            if self._enabled:""",
        """            filtered = kwargs
            if True:""",
        "应导致 test_patch_does_not_strip_foreign_wrapper 失败",
    ),
    (
        "补丁所有权判定失效：没有本插件层也当成已还原",
        """                if not layers:""",
        """                if False:""",
        "应导致 test_patch_does_not_strip_foreign_wrapper 失败",
    ),
    (
        "补丁多层残留只摘一层：旧实例的包装留在调用链上",
        """                while (
                    getattr(current, PATCH_TAG, None) == PATCH_TAG_NAME
                    and layers < PATCH_MAX_LAYERS
                ):""",
        """                while (
                    getattr(current, PATCH_TAG, None) == PATCH_TAG_NAME
                    and layers < 1
                ):""",
        "应导致 test_stacked_own_layers_unwound_together 失败",
    ),
    (
        "外部条目不再保留：整条覆盖用户手加的词",
        """            foreign = self._foreign_rule_entries(current, desired)
            merged = [item for item in foreign + desired_words if item]""",
        """            foreign = self._foreign_rule_entries(current, desired)
            merged = [item for item in desired_words if item]""",
        "应导致 test_rule_sync_mirrors_keywords_into_rule 失败",
    ),
    (
        "规则原文不再留档：覆盖后无法回滚",
        """            self._save_rule_snapshot(current)""",
        """            pass""",
        "应导致 test_rule_sync_saves_snapshot_before_overwrite 失败",
    ),
    (
        "合并后正则不再校验：坏词会让整条规则失效",
        """            try:
                re.compile(final)
            except re.error as err:
                logger.error("【综艺正片守卫】词表同步已跳过：合并后的正则不合法（%s）", err)
                return""",
        """            pass""",
        "应导致 test_rule_sync_skips_when_merged_regex_invalid 失败",
    ),
    (
        "异常不再放行：内部异常被抛出（会中断整理链）",
        """                except Exception as err:  # pragma: no cover - 兜底防御
                    logger.error(
                        "【综艺正片守卫】过滤失败，按原候选放行：%s", err, exc_info=True
                    )
                    filtered = kwargs""",
        """                except Exception as err:  # pragma: no cover
                    logger.error("【综艺正片守卫】过滤失败：%s", err, exc_info=True)
                    raise""",
        "应导致 test_fail_open_on_internal_error 失败",
    ),
    (
        "词表同步忽略集号保留开关：开关开启时仍把歧义词写进规则",
        """        words = list(self._exclude_keywords)
        if not self._keep_numbered:
            words.extend(self._ambiguous_keywords)""",
        """        words = list(self._exclude_keywords)
        if True:
            words.extend(self._ambiguous_keywords)""",
        "应导致 test_rule_sync_only_writes_strong_words_when_keep_numbered_on 失败",
    ),
    (
        "词表同步漏掉歧义词：开关关闭时也只写强词",
        """        words = list(self._exclude_keywords)
        if not self._keep_numbered:
            words.extend(self._ambiguous_keywords)""",
        """        words = list(self._exclude_keywords)
        if False:
            words.extend(self._ambiguous_keywords)""",
        "应导致 test_rule_sync_writes_ambiguous_when_keep_numbered_off 失败",
    ),
    (
        "词表同步安全闸失效：词表异常（项数越界/含 | 或换行/正则非法）也照写目标规则",
        """        if not RULE_SYNC_MIN_ITEMS <= len(items) <= RULE_SYNC_MAX_ITEMS:""",
        """        if False:""",
        "应导致 test_rule_sync_guard_rejects_abnormal_keywords 失败",
    ),
    (
        "旧版零集号字面量不再清理：规则里残留 E00 / EP00 继续误杀四位集号",
        """        owned |= set(_LEGACY_ZERO_EPISODE)""",
        """        pass""",
        "应导致 test_rule_sync_replaces_legacy_zero_episode_literals 失败",
    ),
    (
        "批次聚合失效：每次回调都新建批次（同一整季包逐条通知）",
        """            bucket = self._pending_batches.get(key)
            if bucket is None:""",
        """            bucket = None
            if bucket is None:""",
        "应导致 test_batch_files_merge_into_one_notification 失败",
    ),
    (
        "通知去重失效：同一文件跨种子/跨重载反复通知与计数",
        """                if not self._recently_notified(name, now, dry_run)""",
        """                if True""",
        "应导致 test_repeated_scan_does_not_notify_twice / "
        "test_same_file_across_torrents_notifies_once / "
        "test_notify_dedupe_survives_plugin_reload 失败",
    ),
    (
        "保留计数丢失：通知里永远写「保留 0 个正片」",
        """            bucket["kept"] = int(bucket.get("kept") or 0) + max(0, int(kept_count))""",
        """            bucket["kept"] = 0""",
        "应导致 test_batch_files_merge_into_one_notification 失败",
    ),
    (
        "批次无正片判定恒假：整包跳过不再强制通知、不再单独计数",
        """        full_skip = (not dry_run) and kept <= 0""",
        """        full_skip = False""",
        "应导致 test_full_skip_notifies_even_when_switch_off 失败",
    ),
    (
        "预览也记账：预览时产生统计与通知（会造成重复计数与误报）",
        """        if kwargs.get("preview"):
            # 预览不产生副作用，只需要让预览结果与实际整理一致。""",
        """        if False:
            # 预览不产生副作用，只需要让预览结果与实际整理一致。""",
        "应导致 test_preview_filters_without_records_or_notify 失败",
    ),
    (
        "试运行记账口径反转：试运行命中被记成真正跳过",
        """            applied=not dry_run,""",
        """            applied=True,""",
        "应导致 test_dry_run_counted_separately 失败",
    ),
    (
        "回落未启用：主接缝缺失时不再回落到整理计划过滤",
        """            plan_reason = self._install_plan_patch()
            if plan_reason is None:""",
        """            plan_reason = self._install_plan_patch()
            if False:""",
        "应导致 test_fallback_installs_plan_seam_when_candidate_seam_missing 失败",
    ),
    (
        "恢复后不清告警：回到主接缝时保留旧状态，下次失效不再提醒",
        """            if candidate_reason is None:
                # 主接缝正常：清掉历史告警状态，下次失效仍会提醒
                self._clear_patch_alert()
                return""",
        """            if candidate_reason is None:
                # 主接缝正常：清掉历史告警状态，下次失效仍会提醒
                pass
                return""",
        "应导致 test_recovered_candidate_seam_clears_alert 失败",
    ),
    (
        "告警去重失效：同一失效原因每次重载都重复提醒",
        """            if (
                isinstance(last, dict)
                and last.get("level") == level
                and last.get("reason") == reason
            ):
                return""",
        """            if False:
                return""",
        "应导致 test_degraded_alert_not_repeated_on_reload / test_failed_alert_not_repeated_on_reload 失败",
    ),
    (
        "告警不再发送：失效与降级都只写日志",
        """            self.post_message(
                mtype=MessageType.Plugin,
                title=title,
                text=text,
                rich_content=_text_content(title, text),
                notice_type="patch_degraded" if level == "degraded" else "patch_failed",
            )""",
        """            pass""",
        "应导致 test_seam_missing_disables_without_raise 失败",
    ),
    (
        "回落模式整批跳过丢失 skip_reason：候选择空但宿主不知道要跳过",
        """                skip_reason=f"综艺非正片已全部跳过（{len(skipped)} 个文件）",""",
        """                skip_reason=None,""",
        "应导致 test_plan_seam_full_skip_uses_failure_channel 失败",
    ),
    (
        "回落模式预览也过滤：预览计划被改写，与实际口径互相污染",
        """        if kwargs.get("preview"):
            # 预览不产生副作用，保持宿主原计划，避免预览与实际口径互相污染
            return checkpoint""",
        """        if False:
            # 预览不产生副作用，保持宿主原计划，避免预览与实际口径互相污染
            return checkpoint""",
        "应导致 test_plan_seam_preview_untouched 失败",
    ),
    (
        "恢复按钮重新带上 apikey（管理员 API Token 回到页面 JSON）",
        '            params: Dict[str, Any] = {}',
        '            params: Dict[str, Any] = {"apikey": "leak-test"}',
        "应导致 test_page_has_no_apikey 失败",
    ),
    (
        "HTTP 端点不读请求体：前端 POST 的 confirm 丢失（点确认/取消都没反应）",
        "            body = await request.json()",
        "            body = None",
        "应导致 test_http_endpoint_reads_confirm_from_body 失败",
    ),
    (
        "HTTP 端点忽略查询参数：curl / 脚本直连的 confirm 失效",
        "        merged.update(dict(request.query_params))",
        "        merged.update({})",
        "应导致 test_http_endpoint_reads_confirm_from_query 失败",
    ),
    (
        "注册端点退回纯逻辑方法：POST 参数再次全部丢失",
        '                "endpoint": self.api_restore_default_keywords_http,',
        '                "endpoint": self.api_restore_default_keywords,',
        "应导致 test_api_endpoint_uses_http_wrapper 失败",
    ),
    (
        "整理回执适配失效：摘掉候选后不结算 skipped（整批失败时被误记成整理失败）",
        """        self._settle_excluded_candidates(kwargs, skipped_items)
        return {**kwargs, "file_items": kept}""",
        """        return {**kwargs, "file_items": kept}""",
        "应导致 test_excluded_candidates_settle_as_skipped_in_submission 失败",
    ),
]


def run_tests() -> int:
    """用 unittest 跑插件回归测试并返回退出码。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [
            os.path.join(PLUGIN_DIR, "tests", "_stub_host"),
            PLUGIN_DIR,
            env.get("PYTHONPATH", ""),
        ]
    )
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_varietyguard", "-q"],
        cwd=PLUGIN_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()
        print("    " + "\n    ".join(tail[-4:]))
    return completed.returncode


def main() -> int:
    """逐个注入变异体并统计捕获情况；跳过等同于失败。"""
    with open(TARGET, encoding="utf-8") as handle:
        source = handle.read()
    shutil.copyfile(TARGET, BACKUP)

    caught = escaped = skipped = 0
    escaped_names = []
    try:
        for index, mutant in enumerate(MUTANTS, 1):
            if len(mutant) == 4:
                name, old, new, expect = mutant
                pairs = [(old, new)]
            else:
                name, pairs, expect = mutant
            missing = [old for old, _ in pairs if old not in source]
            if missing:
                skipped += 1
                print(f"[{index:2d}] ⚠️  跳过（定位失败，{len(missing)} 段未匹配）：{name}")
                continue
            mutated = source
            for old, new in pairs:
                mutated = mutated.replace(old, new, 1)
            with open(TARGET, "w", encoding="utf-8") as handle:
                handle.write(mutated)
            code = run_tests()
            if code != 0:
                caught += 1
                print(f"[{index:2d}] ✅ 已捕获：{name}")
            else:
                escaped += 1
                escaped_names.append(name)
                print(f"[{index:2d}] ❌ 逃逸：{name} —— {expect}")
    finally:
        with open(TARGET, "w", encoding="utf-8") as handle:
            handle.write(source)
        shutil.copyfile(BACKUP, TARGET)

    print(
        f"\n结果：捕获 {caught} / 逃逸 {escaped} / 跳过 {skipped} / 合计 {caught + escaped + skipped}"
    )
    if escaped_names:
        print("逃逸清单：" + "；".join(escaped_names))
    if skipped:
        print(f"⚠️  {skipped} 个跳过（防护未生效！）")
    if escaped_names or skipped:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
