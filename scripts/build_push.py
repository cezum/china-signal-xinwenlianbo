#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""推送总编层：在检测层（run_daily.py）产出日报后，做"值不值得推送"的终审。

背景（2026-11 升级）：日报本体是研究台账（71 主题、生命周期事件、静默检测表），
作为推送没人愿意读。本层用独立 prompt（PROMPT_PUSH.md）把当日蒸馏材料
（要点 + 生命周期事件）+ 跟踪表摘要 + 近 7 天推送历史交给 LLM 终审，
按"3 条雷达线 + 3 条硬标准"产出 ≤500 字推送稿，或判定静默（不推送）。

可靠性设计：
- 无事件不调用：当日报告既无信号块又无生命周期事件时，Python 直接判静默，
  不调 LLM，杜绝无中生有；
- 输出严格 JSON（{"silent": true} 或 {"silent": false, "topics": [...], "push": "..."}），
  推送正文做硬校验（禁内部编号 / ≤500 字 / 三字段齐全），失败重试一次，
  再失败降级为当日静默——宁缺勿滥；
- push_log.json 记录已推送条目（去重与"跨天升温"判断的输入），只留最近 30 条；
- 任何异常向上抛出，由调用方（run_daily.py）降级为警告并回退旧推送格式。

用法：
    python scripts/build_push.py --date 2026-10-03
    python scripts/build_push.py --date 2026-10-03 --mock   # 不调 API，用内置样例
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from common import read_text, write_atomic, read_json, write_json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
REPORTS = os.path.join(ROOT, "reports")
PUSH_DIR = os.path.join(ROOT, "push")
PUSH_LOG = os.path.join(DATA, "push_log.json")
DIGEST = os.path.join(DATA, "tracking_table_digest.md")
PROMPT_PUSH_MD = os.path.join(ROOT, "PROMPT_PUSH.md")

SILENT_LINE = "今日无高置信度信号跃迁（3条雷达线静默）。"
MAX_PUSH_CHARS = 500
LOOKBACK_DAYS = 7
LOG_KEEP = 30

REQUIRED_LABELS = ("变化节点", "合规/投资含义", "可证伪观察点")
_INTERNAL_ID = re.compile(r"主题\s*\d+")


def env_or(name, default=""):
    return os.environ.get(name) or default


def is_silent(text):
    """推送文本是否为静默判定（兼容模型自由发挥的静默表述）。"""
    head = (text or "").strip()[:60]
    return "无高置信度信号" in head or head.startswith("今日无")


def validate_push_text(text):
    """推送正文硬校验，返回错误列表（空=通过）。只看格式，不信模型自觉。"""
    errors = []
    if _INTERNAL_ID.search(text):
        errors.append("出现内部编号（主题N），违反严禁事项")
    if len(text) > MAX_PUSH_CHARS:
        errors.append(f"正文 {len(text)} 字超过 {MAX_PUSH_CHARS} 字上限")
    missing = [lb for lb in REQUIRED_LABELS if lb not in text]
    if missing:
        errors.append(f"缺少必备字段：{'、'.join(missing)}")
    return errors


def extract_today_materials(report_md):
    """从日报提取 (今日要点, 今日生命周期事件, 是否有信号块)。"""
    def section(heading):
        m = re.search(rf"^##\s*{heading}\s*(.*?)(?=^##\s|\n---|\Z)",
                      report_md, flags=re.MULTILINE | re.DOTALL)
        return m.group(1).strip() if m else ""

    key_points = section("今日要点")
    events = section("今日生命周期事件")
    if not events:
        events = section("生命周期事件")
    has_signals = bool(re.search(r"^###\s*信号", report_md, flags=re.MULTILINE))
    return key_points, events, has_signals


def has_pushable_events(events_text, has_signals):
    """粗闸门：无信号块且无生命周期事件 → 不值得打扰 LLM，直接静默。"""
    if has_signals:
        return True
    # 生命周期事件表里有数据行（| 日期 | ... |）才算有事件
    return bool(re.search(r"^\|\s*\d{4}-\d{2}-\d{2}\s*\|", events_text,
                          flags=re.MULTILINE))


def load_recent_pushes(log_path, target_date, days=LOOKBACK_DAYS):
    """读取近 N 天已推送条目（静默日不记录，故日志里全是有效推送）。"""
    if not os.path.exists(log_path):
        return []
    try:
        log = read_json(log_path)
    except Exception:
        return []
    try:
        end = datetime.strptime(target_date, "%Y-%m-%d").date()
    except ValueError:
        return []
    start = end - timedelta(days=days)
    recent = []
    for e in log.get("entries", []):
        try:
            d = datetime.strptime(str(e.get("date", "")), "%Y-%m-%d").date()
        except ValueError:
            continue
        if start <= d < end:
            recent.append(e)
    return recent


def append_push_log(log_path, entry, keep=LOG_KEEP):
    """追加一条推送记录，只保留最近 keep 条。同日重跑覆盖旧条目（幂等）。"""
    log = {"entries": []}
    if os.path.exists(log_path):
        try:
            log = read_json(log_path)
        except Exception:
            pass
    entries = [e for e in log.get("entries", []) if e.get("date") != entry.get("date")]
    entries.append(entry)
    entries.sort(key=lambda e: str(e.get("date", "")))
    write_json(log_path, {"entries": entries[-keep:]}, backup=True)


def build_user_message(target_date, key_points, events, digest_text, recent_pushes):
    parts = [f"## 当日日期\n{target_date}"]
    if key_points:
        parts.append(f"## 当日要点\n{key_points}")
    if events:
        parts.append(f"## 当日生命周期事件\n{events}")
    if digest_text:
        parts.append(f"## 信号跟踪表摘要\n{digest_text}")
    if recent_pushes:
        lines = [f"- {e.get('date')}：{e.get('text', '')}" for e in recent_pushes]
        parts.append("## 近期推送历史（避免重复推送）\n" + "\n".join(lines))
    else:
        parts.append("## 近期推送历史\n近 7 天无推送。")
    parts.append("请按系统指令输出严格 JSON。")
    return "\n\n".join(parts)


def call_editor_llm(system, user, retry_error=None):
    """调用 OpenAI 兼容接口，返回解析后的 dict。失败抛异常由调用方降级。"""
    api_key = env_or("LLM_API_KEY")
    if not api_key:
        raise RuntimeError("缺少环境变量 LLM_API_KEY")
    base = env_or("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = env_or("LLM_MODEL", "deepseek-chat")

    if retry_error:
        user = user + f"\n\n上次输出解析/校验失败：{retry_error}\n请重新输出严格 JSON。"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
    }

    def post(pl):
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps(pl).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = post(payload)
    except urllib.error.HTTPError as e:
        if e.code == 400 and payload.get("response_format"):
            payload.pop("response_format")
            data = post(payload)
        else:
            raise RuntimeError(f"LLM 调用失败 HTTP {e.code}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"LLM 网络错误：{e.reason}")

    content = data["choices"][0]["message"]["content"]
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(),
                  flags=re.MULTILINE)
    return json.loads(text)


def decide_push(target_date, report_path=REPORTS + "/{date}.md",
                digest_path=DIGEST, log_path=PUSH_LOG, mock=False,
                llm_caller=None):
    """总编终审主逻辑，返回 (silent, push_text, topics)。

    - 无事件粗闸门命中 → 直接静默，不调 LLM；
    - LLM 输出校验失败重试一次，再失败降级静默（宁缺勿滥）。
    llm_caller 可注入替身（测试用），签名为 (system, user, retry_error) -> dict。
    """
    report_path = report_path.format(date=target_date)
    if not os.path.exists(report_path):
        raise FileNotFoundError(f"当日报告不存在：{report_path}")
    report_md = read_text(report_path)
    key_points, events, has_signals = extract_today_materials(report_md)

    if not has_pushable_events(events, has_signals):
        return True, SILENT_LINE, []

    digest_text = read_text(digest_path) if os.path.exists(digest_path) else ""
    recent = load_recent_pushes(log_path, target_date)
    user = build_user_message(target_date, key_points, events, digest_text, recent)

    if mock:
        return True, SILENT_LINE, []

    system = read_text(PROMPT_PUSH_MD)
    caller = llm_caller or call_editor_llm
    result, retry_error = None, None
    for attempt in (1, 2):
        result = caller(system, user, retry_error=retry_error)
        if not isinstance(result, dict):
            retry_error = "输出不是 JSON 对象"
            continue
        if result.get("silent") is True:
            return True, SILENT_LINE, []
        push_text = str(result.get("push") or "").strip()
        if not push_text:
            retry_error = "silent 不为 true 时 push 字段缺失或为空"
            continue
        errors = validate_push_text(push_text)
        if errors:
            retry_error = "；".join(errors)
            if attempt == 1:
                print(f"        [push] 校验失败，回传重试一次：{retry_error}")
            continue
        topics = [str(t) for t in result.get("topics") or []]
        return False, push_text, topics
    # 两次均不合格 → 降级静默，不把不合格内容推出去
    print(f"        [push] 两次输出均未通过校验（{retry_error}），降级为当日静默")
    return True, SILENT_LINE, []


def main():
    ap = argparse.ArgumentParser(description="推送总编层")
    ap.add_argument("--date", required=True, help="分析日期 YYYY-MM-DD")
    ap.add_argument("--mock", action="store_true", help="不调 API，内置样例（静默）")
    args = ap.parse_args()

    silent, text, topics = decide_push(args.date, mock=args.mock)

    os.makedirs(PUSH_DIR, exist_ok=True)
    push_path = os.path.join(PUSH_DIR, f"{args.date}.md")
    write_atomic(push_path, text + "\n")
    if silent:
        print(f"静默：{push_path}")
    else:
        append_push_log(PUSH_LOG,
                        {"date": args.date, "topics": topics, "text": text})
        print(f"推送稿：{push_path}（{len(text)} 字，议题：{'、'.join(topics) or '未标注'}）")


if __name__ == "__main__":
    main()
