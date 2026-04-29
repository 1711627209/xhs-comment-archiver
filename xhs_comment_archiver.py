from __future__ import annotations

import argparse
import logging
import os
import random
import re
import sys
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR
DEFAULT_BROWSER_DIR = PROJECT_ROOT / ".pw-browsers"

ID_KEYS = ("id", "comment_id", "commentId")
CONTENT_KEYS = ("content", "text", "desc")
NICKNAME_KEYS = ("nickname", "nick_name", "name", "display_name")
COMMENT_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{24}$")
EXPAND_TEXTS = (
    "展开",
    "更多回复",
    "查看更多回复",
    "展开更多回复",
    "加载更多",
    "查看全部评论",
    "更多评论",
)
RISK_TEXTS = (
    "请完成安全验证",
    "操作频繁",
    "行为异常",
    "访问受限",
    "验证码",
)
DOM_NOISE_ID_PREFIXES = (
    "app",
    "global",
    "mfContainer",
    "channel-container",
    "homefeed",
    "explore-guide-refresh",
    "noteContainer",
    "detail-title",
    "detail-desc",
    "hash-tag",
    "note-page-collect-board-guide",
    "exploreFeeds",
)
DEFAULT_ENV = os.getenv("XHS_ENV", "dev")
RUN_ID = uuid.uuid4().hex[:8]


class RunIdFilter(logging.Filter):
    def __init__(self, run_id: str) -> None:
        super().__init__()
        self.run_id = run_id

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "run_id"):
            record.run_id = self.run_id
        return True


def build_logger(level: str = "INFO") -> logging.LoggerAdapter:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | run=%(run_id)s | %(message)s",
    )
    logging.getLogger().addFilter(RunIdFilter(RUN_ID))
    return logging.LoggerAdapter(logging.getLogger("xhs-comment-archiver"), {"run_id": RUN_ID})


def ensure_playwright_browser_path() -> None:
    if DEFAULT_BROWSER_DIR.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(DEFAULT_BROWSER_DIR.resolve()))


def normalize_text(value: Any) -> str:
    text = str(value or "")
    return re.sub(r"\s+", " ", text).strip()


def safe_filename(value: str, default_name: str = "xhs_comment_archive") -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "_", value).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned[:120] or default_name


def first_scalar(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key not in data:
            continue
        val = data[key]
        if isinstance(val, (str, int, float)):
            normalized = normalize_text(val)
            if normalized:
                return normalized
    return ""


def looks_like_comment_node(data: dict[str, Any]) -> bool:
    if not isinstance(data, dict):
        return False
    has_id = any(k in data for k in ID_KEYS)
    has_content = any(k in data for k in CONTENT_KEYS)
    has_comment_shape = any(
        k in data for k in ("user_info", "sub_comments", "target_comment", "like_count", "at_users")
    )
    return has_id and has_content and has_comment_shape


def extract_comment_nickname(data: dict[str, Any]) -> str:
    user_info = data.get("user_info")
    if isinstance(user_info, dict):
        nickname = first_scalar(user_info, NICKNAME_KEYS)
        if nickname:
            return nickname

    user = data.get("user")
    if isinstance(user, dict):
        nickname = first_scalar(user, NICKNAME_KEYS)
        if nickname:
            return nickname

    return first_scalar(data, ("nickname", "author_name", "user_name"))


def parse_note_id_from_url(url: str) -> str:
    match = re.search(r"/explore/([^/?#]+)", url)
    if match:
        return normalize_text(match.group(1))
    return ""


@dataclass
class CommentRecord:
    comment_id: str
    nickname: str
    content: str


@dataclass
class NoteMetrics:
    like_count: str = ""
    comment_count: str = ""
    collect_count: str = ""


@dataclass
class CrawlPolicy:
    safety_mode: str
    min_wait_ms: int
    max_wait_ms: int
    min_scroll_px: int
    max_scroll_px: int
    max_expand_clicks: int
    initial_wait_ms: int


class CommentStore:
    def __init__(self) -> None:
        self._records: OrderedDict[str, CommentRecord] = OrderedDict()

    def add(self, comment_id: str, nickname: str, content: str) -> None:
        cid = normalize_text(comment_id)
        name = normalize_text(nickname) or "未知用户"
        text = normalize_text(content)
        if not cid or not text:
            return
        if cid not in self._records:
            self._records[cid] = CommentRecord(comment_id=cid, nickname=name, content=text)

    def __len__(self) -> int:
        return len(self._records)

    def items(self) -> list[CommentRecord]:
        return list(self._records.values())


def apply_output_filter(records: list[CommentRecord], strict_id_filter: bool) -> tuple[list[CommentRecord], int]:
    if not strict_id_filter:
        return records, 0

    kept: list[CommentRecord] = []
    dropped = 0
    for record in records:
        if COMMENT_ID_PATTERN.fullmatch(record.comment_id):
            kept.append(record)
        else:
            dropped += 1
    if records and not kept:
        return records, 0
    return kept, dropped


def extract_comments_from_json(node: Any, store: CommentStore) -> None:
    if isinstance(node, dict):
        if looks_like_comment_node(node):
            cid = first_scalar(node, ID_KEYS)
            content = first_scalar(node, CONTENT_KEYS)
            nickname = extract_comment_nickname(node)
            store.add(cid, nickname, content)
        for value in node.values():
            if isinstance(value, (dict, list)):
                extract_comments_from_json(value, store)
    elif isinstance(node, list):
        for item in node:
            extract_comments_from_json(item, store)


def normalize_metric_value(value: Any) -> str:
    if isinstance(value, (int, float)):
        return str(value)
    return normalize_text(value)


def _extract_metrics_from_dict(data: dict[str, Any], context_note_id: str) -> tuple[NoteMetrics, int, str]:
    like_count = first_scalar(
        data,
        (
            "liked_count",
            "like_count",
            "likedCount",
            "likeCount",
        ),
    )
    comment_count = first_scalar(
        data,
        (
            "comment_count",
            "comments_count",
            "commentCount",
            "commentsTotal",
            "total_comment_count",
            "comment_num",
        ),
    )
    collect_count = first_scalar(
        data,
        (
            "collected_count",
            "collect_count",
            "collectCount",
            "collectedCount",
            "favorite_count",
            "favorites_count",
            "fav_count",
        ),
    )

    interact_info = data.get("interact_info")
    if isinstance(interact_info, dict):
        like_count = like_count or first_scalar(interact_info, ("liked_count", "like_count", "likedCount"))
        comment_count = comment_count or first_scalar(interact_info, ("comment_count", "commentCount"))
        collect_count = collect_count or first_scalar(interact_info, ("collected_count", "collect_count", "collectCount"))

    filled = sum(1 for item in (like_count, comment_count, collect_count) if item)
    metrics = NoteMetrics(
        like_count=normalize_metric_value(like_count),
        comment_count=normalize_metric_value(comment_count),
        collect_count=normalize_metric_value(collect_count),
    )
    note_id = first_scalar(data, ("note_id", "noteId", "id")) or context_note_id
    return metrics, filled, note_id


def extract_note_metrics_from_json(node: Any, target_note_id: str) -> NoteMetrics | None:
    best_metrics: NoteMetrics | None = None
    best_score = -1

    def walk(obj: Any, context_note_id: str = "") -> None:
        nonlocal best_metrics, best_score
        if isinstance(obj, dict):
            metrics, filled, note_id = _extract_metrics_from_dict(obj, context_note_id)
            if filled >= 2:
                score = filled * 10
                if target_note_id and note_id and note_id == target_note_id:
                    score += 5
                elif target_note_id and note_id and note_id != target_note_id:
                    score -= 6
                if score > best_score:
                    best_score = score
                    best_metrics = metrics

            child_note_id = note_id or context_note_id
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    walk(value, child_note_id)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, context_note_id)

    walk(node)
    return best_metrics


def merge_metrics(base: NoteMetrics, update: NoteMetrics | None) -> None:
    if update is None:
        return
    if update.like_count:
        base.like_count = update.like_count
    if update.comment_count:
        base.comment_count = update.comment_count
    if update.collect_count:
        base.collect_count = update.collect_count


def capture_note_metrics_from_dom(page: Any) -> NoteMetrics:
    script = r"""
    () => {
      const html = document.documentElement ? document.documentElement.innerHTML : '';
      const text = document.body ? (document.body.innerText || '') : '';

      const pickFromRegex = (patterns) => {
        for (const p of patterns) {
          const m = html.match(p) || text.match(p);
          if (m && m[1]) return (m[1] || '').trim();
        }
        return '';
      };

      const like = pickFromRegex([
        /"liked_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /"like_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)\s*(?:??|?)/,
      ]);

      const comment = pickFromRegex([
        /"comment_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /"comments_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)\s*??/,
      ]);

      const collect = pickFromRegex([
        /"collected_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /"collect_count"\s*:\s*"?([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)"?/i,
        /([0-9]+(?:\.[0-9]+)?(?:?|w|W)?)\s*??/,
      ]);

      return {
        like_count: like,
        comment_count: comment,
        collect_count: collect,
      };
    }
    """
    try:
        raw = page.evaluate(script)
    except Exception:
        return NoteMetrics()
    if not isinstance(raw, dict):
        return NoteMetrics()
    return NoteMetrics(
        like_count=normalize_metric_value(raw.get("like_count")),
        comment_count=normalize_metric_value(raw.get("comment_count")),
        collect_count=normalize_metric_value(raw.get("collect_count")),
    )


def render_markdown(title: str, records: list[CommentRecord], metrics: NoteMetrics) -> str:
    lines = [f"# {title}", "", "## 帖子互动指标"]
    lines.append(f"- 点赞: {metrics.like_count or '未知'}")
    lines.append(f"- 评论: {metrics.comment_count or str(len(records))}")
    lines.append(f"- 已抓取: {len(records)}")
    lines.append(f"- 收藏: {metrics.collect_count or '未知'}")
    lines.append("")
    lines.append("## 评论列表")
    lines.append("")

    if not records:
        lines.append("_未抓取到评论。_")
        lines.append("")
        return "\n".join(lines)

    for record in records:
        nickname = normalize_text(record.nickname) or "未知用户"
        lines.append(f"- {nickname}: {record.content}")

    lines.append("")
    return "\n".join(lines)


def should_use_dom_extractor(extractor: str, current_count: int) -> bool:
    if extractor == "dom":
        return True
    if extractor == "auto":
        # Keep DOM extractor active as a fallback path in auto mode.
        return True
    return False


def normalize_comment_id(raw_id: str) -> str:
    cid = normalize_text(raw_id)
    if cid.lower().startswith("comment-"):
        return cid.split("-", 1)[1]
    return cid


def is_likely_dom_comment_id(raw_id: str) -> bool:
    cid = normalize_text(raw_id)
    if not cid:
        return False
    lower = cid.lower()
    if any(lower.startswith(prefix.lower()) for prefix in DOM_NOISE_ID_PREFIXES):
        return False
    if " " in cid:
        return False
    normalized = normalize_comment_id(cid)
    return bool(COMMENT_ID_PATTERN.fullmatch(normalized))


def require_playwright() -> Any:
    if sys.version_info >= (3, 14):
        raise RuntimeError(
            "Python 3.14+ is not supported for Playwright runtime here. Use Python 3.13 or 3.12."
        )
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 Playwright。请先执行: pip install -r requirements.txt && python -m playwright install chromium"
        ) from exc
    return sync_playwright


def wait_jitter(page: Any, min_ms: int, max_ms: int) -> int:
    if min_ms < 0:
        min_ms = 0
    if max_ms < min_ms:
        max_ms = min_ms
    duration = random.randint(min_ms, max_ms)
    page.wait_for_timeout(duration)
    return duration


def click_expand_buttons(page: Any, policy: CrawlPolicy) -> int:
    clicked = 0
    texts = list(EXPAND_TEXTS)
    random.shuffle(texts)
    for text in texts:
        if clicked >= policy.max_expand_clicks:
            break
        locator = page.get_by_text(text, exact=False)
        try:
            count = locator.count()
        except Exception:
            continue
        if count <= 0:
            continue
        # Spread clicks across more candidates to avoid repeatedly hitting
        # the same two nodes on long reply threads.
        candidates = list(range(min(count, 20)))
        random.shuffle(candidates)
        for idx in candidates:
            if clicked >= policy.max_expand_clicks:
                break
            try:
                node = locator.nth(idx)
                node.click(timeout=900)
                wait_jitter(page, 280, 950)
                clicked += 1
            except Exception:
                continue
    return clicked


def capture_from_dom(page: Any, store: CommentStore) -> int:
    script = """
    () => {
      const nodes = Array.from(document.querySelectorAll('*'));
      const result = [];
      const idAttrs = ['data-id', 'id', 'data-comment-id'];
      for (const node of nodes) {
        if (!(node instanceof HTMLElement)) continue;
        const text = (node.innerText || '').trim();
        if (!text || text.length < 2) continue;
        if (!/评论|回复|赞|展开/.test(text) && text.length > 120) continue;
        let cid = '';
        for (const attr of idAttrs) {
          const v = node.getAttribute(attr);
          if (v && v.length > 2) { cid = v; break; }
        }
        if (!cid) continue;
        result.push({ id: cid, content: text.split('\\n')[0] });
      }
      return result.slice(0, 5000);
    }
    """
    added_before = len(store)
    try:
        rows = page.evaluate(script)
    except Exception:
        return 0
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = normalize_text(row.get("id"))
            content = normalize_text(row.get("content"))
            if not cid or not content:
                continue
            if not is_likely_dom_comment_id(cid):
                continue
            store.add(normalize_comment_id(cid), "未知用户", content)
    return len(store) - added_before


def detect_risk_control(page: Any) -> str:
    for text in RISK_TEXTS:
        try:
            if page.get_by_text(text, exact=False).count() > 0:
                return text
        except Exception:
            continue
    return ""


def is_logged_in(page: Any) -> bool:
    selectors = (
        ".main-container .user .link-wrapper .channel",
        ".user.side-bar-component .channel",
    )
    for selector in selectors:
        try:
            if page.locator(selector).count() > 0:
                return True
        except Exception:
            continue
    return False


def build_policy(args: argparse.Namespace) -> CrawlPolicy:
    defaults = {
        "safe": {
            "min_wait_ms": 2200,
            "max_wait_ms": 5200,
            "min_scroll_px": 420,
            "max_scroll_px": 980,
            "max_expand_clicks": 3,
            "initial_wait_ms": 3600,
        },
        "standard": {
            "min_wait_ms": 1200,
            "max_wait_ms": 2600,
            "min_scroll_px": 900,
            "max_scroll_px": 1600,
            "max_expand_clicks": 6,
            "initial_wait_ms": 2200,
        },
        "fast": {
            "min_wait_ms": 650,
            "max_wait_ms": 1100,
            "min_scroll_px": 1600,
            "max_scroll_px": 2200,
            "max_expand_clicks": 12,
            "initial_wait_ms": 1600,
        },
    }[args.safety_mode]
    return CrawlPolicy(
        safety_mode=args.safety_mode,
        min_wait_ms=args.min_wait_ms if args.min_wait_ms is not None else defaults["min_wait_ms"],
        max_wait_ms=args.max_wait_ms if args.max_wait_ms is not None else defaults["max_wait_ms"],
        min_scroll_px=args.min_scroll_px if args.min_scroll_px is not None else defaults["min_scroll_px"],
        max_scroll_px=args.max_scroll_px if args.max_scroll_px is not None else defaults["max_scroll_px"],
        max_expand_clicks=args.max_expand_clicks if args.max_expand_clicks is not None else defaults["max_expand_clicks"],
        initial_wait_ms=args.initial_wait_ms if args.initial_wait_ms is not None else defaults["initial_wait_ms"],
    )


def resolve_local_path(raw: str | None, default_path: Path) -> Path:
    if not raw:
        return default_path
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else PROJECT_ROOT / candidate


def crawl_single_url(
    url: str,
    state_path: Path,
    output_path: Path | None,
    env: str,
    extractor: str,
    headless: bool,
    max_rounds: int,
    stable_rounds: int,
    policy: CrawlPolicy,
    manual_confirm: bool,
    save_partial_on_risk: bool,
    strict_id_filter: bool,
    logger: logging.LoggerAdapter,
) -> Path:
    if not state_path.exists():
        raise FileNotFoundError(f"未找到登录态文件: {state_path}")

    sync_playwright = require_playwright()
    store = CommentStore()
    metrics = NoteMetrics()
    target_note_id = parse_note_id_from_url(url)

    def parse_metric_count(raw: str) -> int | None:
        text = normalize_text(raw).lower()
        if not text or text == "未知":
            return None
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([w万]?)", text)
        if not match:
            return None
        base = float(match.group(1))
        unit = match.group(2)
        if unit in ("w", "万"):
            base *= 10000
        return int(base)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(storage_state=str(state_path))
        page = context.new_page()

        def on_response(response: Any) -> None:
            if response.request.resource_type not in ("xhr", "fetch"):
                return
            try:
                payload = response.json()
            except Exception:
                return

            lower_url = response.url.lower()
            if "comment" in lower_url:
                before = len(store)
                extract_comments_from_json(payload, store)
                added = len(store) - before
                if added > 0:
                    logger.info("response新增评论 %s 条", added)

            found_metrics = extract_note_metrics_from_json(payload, target_note_id)
            if found_metrics is not None:
                merge_metrics(metrics, found_metrics)

        if extractor in ("auto", "network"):
            page.on("response", on_response)

        logger.info("打开页面: %s", url)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(policy.initial_wait_ms)
        merge_metrics(metrics, capture_note_metrics_from_dom(page))

        initial_risk = detect_risk_control(page)
        if initial_risk:
            raise RuntimeError(f"页面初始加载即出现风控提示: {initial_risk}。已停止抓取。")

        if manual_confirm:
            print("\n请确认页面已稳定展示，再按 Enter 开始抓取。")
            input("继续请按 Enter: ")

        last_count = len(store)
        stable_count = 0
        risk_reason = ""

        for round_idx in range(1, max_rounds + 1):
            risk_text = detect_risk_control(page)
            if risk_text:
                risk_reason = risk_text
                logger.warning("检测到风控提示，立即停止抓取: %s", risk_text)
                break

            clicked = click_expand_buttons(page, policy)
            scroll_px = random.randint(policy.min_scroll_px, policy.max_scroll_px)
            page.mouse.wheel(0, scroll_px)
            waited_ms = wait_jitter(page, policy.min_wait_ms, policy.max_wait_ms)

            risk_text_after_action = detect_risk_control(page)
            if risk_text_after_action:
                risk_reason = risk_text_after_action
                logger.warning("检测到风控提示，立即停止抓取: %s", risk_text_after_action)
                break

            if should_use_dom_extractor(extractor, len(store)):
                dom_added = capture_from_dom(page, store)
                if dom_added > 0:
                    logger.info("DOM新增评论 %s 条", dom_added)

            current = len(store)
            if current == last_count:
                stable_count += 1
            else:
                stable_count = 0
                last_count = current

            logger.info(
                "轮次=%s 评论数=%s 展开点击=%s 滚动像素=%s 等待毫秒=%s 稳定轮次=%s",
                round_idx,
                current,
                clicked,
                scroll_px,
                waited_ms,
                stable_count,
            )
            if stable_count >= stable_rounds:
                target_total = parse_metric_count(metrics.comment_count)
                # If the page-reported total is much larger than collected count,
                # do not stop too early on temporary stabilization.
                if target_total is not None and current < int(target_total * 0.9):
                    logger.info(
                        "评论数暂时稳定，但未接近目标总量(当前=%s, 目标约=%s)，继续抓取。",
                        current,
                        target_total,
                    )
                    stable_count = max(0, stable_rounds - 2)
                else:
                    logger.info("评论数连续稳定，停止抓取。")
                    break

        merge_metrics(metrics, capture_note_metrics_from_dom(page))

        if not metrics.comment_count:
            metrics.comment_count = str(len(store))
        elif metrics.comment_count.isdigit() and int(metrics.comment_count) < len(store):
            metrics.comment_count = str(len(store))

        raw_title = normalize_text(page.title())
        title = re.sub(r"\s*-\s*小红书.*$", "", raw_title) or "小红书帖子评论归档"
        raw_records = store.items()
        records, dropped_count = apply_output_filter(raw_records, strict_id_filter)
        markdown = render_markdown(title, records, metrics)
        logger.info(
            "输出过滤统计: raw=%s kept=%s dropped=%s strict_id_filter=%s",
            len(raw_records),
            len(records),
            dropped_count,
            strict_id_filter,
        )

        if output_path is None:
            out_dir = PROJECT_ROOT / "outputs" / env
            out_dir.mkdir(parents=True, exist_ok=True)
            if risk_reason and save_partial_on_risk:
                output_path = out_dir / f"{safe_filename(title)}_risk_stopped.md"
            else:
                output_path = out_dir / f"{safe_filename(title)}.md"
        else:
            output_path.parent.mkdir(parents=True, exist_ok=True)

        if risk_reason and not save_partial_on_risk:
            context.close()
            browser.close()
            raise RuntimeError(f"页面出现风控提示: {risk_reason}。已停止抓取。")

        output_path.write_text(markdown, encoding="utf-8")
        logger.info("写入文件: %s", output_path.resolve())
        logger.info("评论总数: %s", len(records))
        logger.info(
            "帖子指标: 点赞=%s 评论=%s 收藏=%s",
            metrics.like_count or "未知",
            metrics.comment_count or str(len(records)),
            metrics.collect_count or "未知",
        )
        target_total = parse_metric_count(metrics.comment_count)
        if target_total is not None and len(records) < int(target_total * 0.9):
            logger.warning(
                "抓取完整性可能不足: 已抓取=%s, 页面评论指标约=%s。",
                len(records),
                metrics.comment_count,
            )
        if risk_reason:
            logger.warning("本次抓取因风控提示提前停止: %s", risk_reason)

        context.close()
        browser.close()
        return output_path


def save_login_state(
    state_path: Path,
    headless: bool,
    login_url: str,
    max_retries: int,
    logger: logging.LoggerAdapter,
) -> None:
    sync_playwright = require_playwright()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if max_retries < 1:
        max_retries = 1

    with sync_playwright() as p:
        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            browser = None
            context = None
            try:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context()
                page = context.new_page()
                logger.info("打开登录页: %s (attempt=%s/%s)", login_url, attempt, max_retries)
                page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
                print("\n请在浏览器中完成登录，然后回终端按回车保存登录态。")
                input("完成后按 Enter: ")
                context.storage_state(path=str(state_path))
                logger.info("登录态已保存: %s", state_path.resolve())
                context.close()
                browser.close()
                return
            except Exception as exc:
                last_error = exc
                logger.warning("登录保存失败 (attempt=%s/%s): %s", attempt, max_retries, exc)
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass

        if last_error is not None:
            raise last_error


def check_login_state(
    state_path: Path,
    headless: bool,
    logger: logging.LoggerAdapter,
) -> bool:
    if not state_path.exists():
        logger.info("登录态文件不存在: %s", state_path)
        return False

    sync_playwright = require_playwright()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(storage_state=str(state_path))
        page = context.new_page()
        try:
            page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
            ok = is_logged_in(page)
            logger.info("登录状态检查结果: %s", ok)
            return ok
        finally:
            context.close()
            browser.close()


def clear_login_state(state_path: Path, logger: logging.LoggerAdapter) -> None:
    if state_path.exists():
        state_path.unlink()
        logger.info("已删除登录态文件: %s", state_path)
    else:
        logger.info("登录态文件不存在，无需删除: %s", state_path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xhs_comment_archiver",
        description="抓取小红书单条帖子评论（含二级回复）并导出 Markdown",
    )
    parser.add_argument("--env", default=DEFAULT_ENV, choices=("dev", "staging", "prod"))
    parser.add_argument("--engine", default="local", choices=("local", "mcp"))
    parser.add_argument("--log-level", default="INFO")

    subparsers = parser.add_subparsers(dest="command", required=True)

    login_parser = subparsers.add_parser("login", help="手动登录并保存会话")
    login_parser.add_argument("--state", default=None, help="登录态文件路径")
    login_parser.add_argument("--login-url", default="https://www.xiaohongshu.com")
    login_parser.add_argument("--headless", action="store_true")
    login_parser.add_argument("--max-retries", type=int, default=2)

    check_login_parser = subparsers.add_parser("check-login", help="检查当前登录态是否有效")
    check_login_parser.add_argument("--state", default=None, help="登录态文件路径")
    check_login_parser.add_argument("--headless", action="store_true")

    clear_state_parser = subparsers.add_parser("clear-state", help="删除当前登录态文件")
    clear_state_parser.add_argument("--state", default=None, help="登录态文件路径")

    crawl_parser = subparsers.add_parser("crawl", help="抓取单条帖子评论")
    crawl_parser.add_argument("url", help="帖子 URL")
    crawl_parser.add_argument("--state", default=None, help="登录态文件路径")
    crawl_parser.add_argument("--output", default=None, help="输出 md 文件路径")
    crawl_parser.add_argument("--headless", action="store_true")
    crawl_parser.add_argument("--extractor", default="auto", choices=("auto", "network", "dom"))
    crawl_parser.add_argument("--safety-mode", default="safe", choices=("safe", "standard", "fast"))
    crawl_parser.add_argument("--manual-confirm", action="store_true", help="开始抓取前手动确认页面状态")
    crawl_parser.add_argument("--save-partial-on-risk", action="store_true", default=True)
    crawl_parser.add_argument("--no-save-partial-on-risk", dest="save_partial_on_risk", action="store_false")
    crawl_parser.add_argument("--strict-id-filter", action="store_true", default=True)
    crawl_parser.add_argument("--no-strict-id-filter", dest="strict_id_filter", action="store_false")
    crawl_parser.add_argument("--max-rounds", type=int, default=140)
    crawl_parser.add_argument("--stable-rounds", type=int, default=20)
    crawl_parser.add_argument("--min-wait-ms", type=int, default=None)
    crawl_parser.add_argument("--max-wait-ms", type=int, default=None)
    crawl_parser.add_argument("--min-scroll-px", type=int, default=None)
    crawl_parser.add_argument("--max-scroll-px", type=int, default=None)
    crawl_parser.add_argument("--max-expand-clicks", type=int, default=None)
    crawl_parser.add_argument("--initial-wait-ms", type=int, default=None)

    return parser


def resolve_state_path(env: str, custom: str | None) -> Path:
    default_path = PROJECT_ROOT / "state" / f"xhs_state_{env}.json"
    return resolve_local_path(custom, default_path)


def resolve_output_path(raw: str | None, env: str) -> Path | None:
    if raw is None:
        return None
    default_path = PROJECT_ROOT / "outputs" / env / "output.md"
    return resolve_local_path(raw, default_path)


def main() -> int:
    ensure_playwright_browser_path()
    parser = build_parser()
    args = parser.parse_args()
    logger = build_logger(args.log_level)
    state_path = resolve_state_path(args.env, getattr(args, "state", None))

    try:
        if args.command == "login":
            save_login_state(
                state_path=state_path,
                headless=args.headless,
                login_url=args.login_url,
                max_retries=args.max_retries,
                logger=logger,
            )
            return 0

        if args.command == "check-login":
            ok = check_login_state(
                state_path=state_path,
                headless=args.headless,
                logger=logger,
            )
            print("LOGGED_IN" if ok else "NOT_LOGGED_IN")
            return 0 if ok else 3

        if args.command == "clear-state":
            clear_login_state(state_path=state_path, logger=logger)
            return 0

        if args.command == "crawl":
            if args.engine == "mcp":
                raise RuntimeError("MCP engine is not wired yet; use --engine local for now.")
            policy = build_policy(args)
            output = resolve_output_path(args.output, args.env)
            out_file = crawl_single_url(
                url=args.url,
                state_path=state_path,
                output_path=output,
                env=args.env,
                extractor=args.extractor,
                headless=args.headless,
                max_rounds=args.max_rounds,
                stable_rounds=args.stable_rounds,
                policy=policy,
                manual_confirm=args.manual_confirm,
                save_partial_on_risk=args.save_partial_on_risk,
                strict_id_filter=args.strict_id_filter,
                logger=logger,
            )
            print(f"\n完成。输出文件: {out_file.resolve()}")
            return 0

        parser.print_help()
        return 1
    except KeyboardInterrupt:
        logger.error("用户中断执行。")
        return 130
    except Exception as exc:
        logger.error("执行失败: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())







