"""build_push 推送总编层单元测试。"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import build_push as bp  # noqa: E402


VALID_PUSH = (
    "**[10-03] 储能标准从征求意见进入报批，责任追溯正式挂钩**\n"
    "- **变化节点**：工信部今日发布报批稿，明确2027年1月1日实施。\n"
    "- **合规/投资含义**：供应链准入门槛抬升，小厂出清加速。\n"
    "- **可证伪观察点**：90天内看正式稿是否挂网。"
)

REPORT_WITH_EVENTS = """# 新闻联播风向标 | 2026-10-03

## 今日要点

今日有实质变化。

## 信号详析

### 信号1：示例

内容。

## 今日生命周期事件

| 日期 | 主题 | 类型 | 动作 |
|------|------|------|------|
| 2026-10-03 | 26 | status_change | A → B |

## 验证打卡

- 无到期检验点。
"""

REPORT_QUIET = """# 新闻联播风向标 | 2026-10-03

## 今日要点

假期常规报道，无实质变化。

## 验证打卡

- 无到期检验点。
"""


class TestSilentDetection(unittest.TestCase):
    def test_silent_line(self):
        self.assertTrue(bp.is_silent(bp.SILENT_LINE))
        self.assertTrue(bp.is_silent("今日无高置信度信号跃迁（3条雷达线静默）。"))

    def test_non_silent(self):
        self.assertFalse(bp.is_silent(VALID_PUSH))
        self.assertFalse(bp.is_silent(""))


class TestValidatePushText(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(bp.validate_push_text(VALID_PUSH), [])

    def test_internal_id_rejected(self):
        errors = bp.validate_push_text(VALID_PUSH + "已纳入主题56。")
        self.assertTrue(any("内部编号" in e for e in errors))

    def test_too_long(self):
        errors = bp.validate_push_text(VALID_PUSH + "长" * bp.MAX_PUSH_CHARS)
        self.assertTrue(any("上限" in e for e in errors))

    def test_missing_labels(self):
        errors = bp.validate_push_text("**[10-03] 只有判断，没有字段。**")
        self.assertTrue(any("缺少必备字段" in e for e in errors))
        self.assertEqual(len([e for e in errors if "缺少" in e]), 1)


class TestExtractMaterials(unittest.TestCase):
    def test_extract(self):
        key, events, has_signals = bp.extract_today_materials(REPORT_WITH_EVENTS)
        self.assertIn("实质变化", key)
        self.assertIn("status_change", events)
        self.assertTrue(has_signals)
        self.assertTrue(bp.has_pushable_events(events, has_signals))

    def test_quiet_report_gated(self):
        key, events, has_signals = bp.extract_today_materials(REPORT_QUIET)
        self.assertFalse(has_signals)
        self.assertFalse(bp.has_pushable_events(events, has_signals))


class TestPushLog(unittest.TestCase):
    def test_recent_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "push_log.json")
            bp.append_push_log(log_path, {"date": "2026-09-28", "topics": [], "text": "t1"})
            bp.append_push_log(log_path, {"date": "2026-10-02", "topics": [], "text": "t2"})
            bp.append_push_log(log_path, {"date": "2026-08-01", "topics": [], "text": "old"})
            recent = bp.load_recent_pushes(log_path, "2026-10-03")
            dates = [e["date"] for e in recent]
            self.assertEqual(dates, ["2026-09-28", "2026-10-02"])

    def test_idempotent_same_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "push_log.json")
            bp.append_push_log(log_path, {"date": "2026-10-03", "topics": [], "text": "v1"})
            bp.append_push_log(log_path, {"date": "2026-10-03", "topics": [], "text": "v2"})
            log = json.loads(open(log_path, encoding="utf-8").read())
            self.assertEqual(len(log["entries"]), 1)
            self.assertEqual(log["entries"][0]["text"], "v2")

    def test_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "push_log.json")
            for i in range(40):
                bp.append_push_log(log_path,
                                   {"date": f"2026-01-{i % 28 + 1:02d}",
                                    "topics": [], "text": str(i)},
                                   keep=30)
            log = json.loads(open(log_path, encoding="utf-8").read())
            self.assertLessEqual(len(log["entries"]), 30)


class TestDecidePush(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.report_tpl = os.path.join(self.tmp.name, "{date}.md")
        self.log_path = os.path.join(self.tmp.name, "push_log.json")
        self.digest = os.path.join(self.tmp.name, "digest.md")

    def tearDown(self):
        self.tmp.cleanup()

    def _write_report(self, content, date="2026-10-03"):
        with open(self.report_tpl.format(date=date), "w", encoding="utf-8") as f:
            f.write(content)

    def test_gate_silent_without_llm(self):
        self._write_report(REPORT_QUIET)

        def fail_caller(*a, **kw):
            raise AssertionError("闸门命中时不应调用 LLM")

        silent, text, topics = bp.decide_push(
            "2026-10-03", report_path=self.report_tpl, digest_path=self.digest,
            log_path=self.log_path, llm_caller=fail_caller)
        self.assertTrue(silent)
        self.assertEqual(text, bp.SILENT_LINE)

    def test_llm_silent(self):
        self._write_report(REPORT_WITH_EVENTS)
        silent, text, _ = bp.decide_push(
            "2026-10-03", report_path=self.report_tpl, digest_path=self.digest,
            log_path=self.log_path,
            llm_caller=lambda *a, **kw: {"silent": True})
        self.assertTrue(silent)

    def test_valid_push(self):
        self._write_report(REPORT_WITH_EVENTS)
        silent, text, topics = bp.decide_push(
            "2026-10-03", report_path=self.report_tpl, digest_path=self.digest,
            log_path=self.log_path,
            llm_caller=lambda *a, **kw: {
                "silent": False, "topics": ["储能标准"], "push": VALID_PUSH})
        self.assertFalse(silent)
        self.assertEqual(text, VALID_PUSH)
        self.assertEqual(topics, ["储能标准"])

    def test_retry_then_success(self):
        self._write_report(REPORT_WITH_EVENTS)
        calls = []

        def caller(system, user, retry_error=None):
            calls.append(retry_error)
            if retry_error is None:
                return {"silent": False, "push": "含主题9的违规文本"}
            return {"silent": False, "topics": [], "push": VALID_PUSH}

        silent, text, _ = bp.decide_push(
            "2026-10-03", report_path=self.report_tpl, digest_path=self.digest,
            log_path=self.log_path, llm_caller=caller)
        self.assertFalse(silent)
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(calls[1])

    def test_degrade_to_silent_after_two_failures(self):
        self._write_report(REPORT_WITH_EVENTS)
        silent, text, _ = bp.decide_push(
            "2026-10-03", report_path=self.report_tpl, digest_path=self.digest,
            log_path=self.log_path,
            llm_caller=lambda *a, **kw: {"silent": False, "push": "违规主题1"})
        self.assertTrue(silent)
        self.assertEqual(text, bp.SILENT_LINE)

    def test_missing_report_raises(self):
        with self.assertRaises(FileNotFoundError):
            bp.decide_push("2026-10-04", report_path=self.report_tpl,
                           digest_path=self.digest, log_path=self.log_path,
                           llm_caller=lambda *a, **kw: {"silent": True})


if __name__ == "__main__":
    unittest.main()
