#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Muse 看盘台 -> 本地生成器 持仓名单同步模块

协议要点：
- 通过只读 IMAP 从收件箱（及 Gmail 全部邮件兜底）检索标题包含 `[持仓同步]` 的最新邮件
- 解析优先级：JSON 附件 (`holdings-sync.json` / `*.json`) > 正文 JSON 代码块
- 严格校验：version == 1、source == "muse-kanpan"、updatedAt 合法、每只 code 为 6 位数字
- 幂等：记录已应用的 updatedAt，不晚于已应用值则跳过覆盖
- 全量覆盖：支持空仓 (`holdings: []`)；只决定诊断哪些股票，不回写任何邮件
- 容错：无邮件 / 邮箱异常 / 解析失败均不中断出包，沿用上次或本地名单并生成规范摘要
"""

from __future__ import annotations

import datetime as dt
import email
import email.header
import email.policy
import email.utils
import html as html_lib
import imaplib
import json
import os
import re
import ssl
import sys
from pathlib import Path
from typing import Any


SYNC_SUBJECT_TAG = "[持仓同步]"
SYNC_ATTACHMENT_NAME = "holdings-sync.json"
SYNC_VERSION = 1
SYNC_SOURCE = "muse-kanpan"
DEFAULT_STATE_FILENAME = "holdings_sync_state.json"

TZ_CN = dt.timezone(dt.timedelta(hours=8))
CODE_RE = re.compile(r"^\d{6}$")
FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


class SyncValidationError(ValueError):
    """同步邮件内容缺失或字段校验未通过。"""


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    out: list[str] = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out)


def parse_iso_datetime(value: str) -> dt.datetime:
    """解析 ISO-8601 时间戳（支持末尾 Z 或 +08:00），无时区时默认东八区。"""
    if not isinstance(value, str) or not value.strip():
        raise SyncValidationError("updatedAt 缺失或为空")
    s = value.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise SyncValidationError(f"updatedAt 格式非法: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_CN)
    return parsed


def format_hhmm(updated_at: str) -> str:
    try:
        parsed = parse_iso_datetime(updated_at)
        return parsed.astimezone(TZ_CN).strftime("%H:%M")
    except Exception:
        return "--:--"


def derive_imap_host(smtp_host: str) -> str:
    host = (smtp_host or "").strip()
    if not host:
        return "imap.gmail.com"
    if host.lower().startswith("smtp."):
        return "imap." + host[5:]
    return host


def resolve_imap_settings(config: dict[str, Any]) -> dict[str, Any]:
    email_cfg = config.get("email") or {}
    sync_cfg = config.get("holdings_sync") or {}

    enabled = sync_cfg.get("enabled") is True
    smtp_host = str(email_cfg.get("smtp_host") or "smtp.gmail.com").strip()
    imap_host = str(
        sync_cfg.get("imap_host")
        or email_cfg.get("imap_host")
        or derive_imap_host(smtp_host)
    ).strip()
    imap_port = int(sync_cfg.get("imap_port") or email_cfg.get("imap_port") or 993)

    username = str(
        sync_cfg.get("email")
        or email_cfg.get("sender_email")
        or os.environ.get("MUSE_EMAIL_SENDER", "")
    ).strip()
    raw_pwd = str(
        os.environ.get("MUSE_EMAIL_PASSWORD")
        or sync_cfg.get("app_password")
        or email_cfg.get("app_password")
        or ""
    )
    password = raw_pwd.replace(" ", "").strip()
    timeout = int(sync_cfg.get("timeout_seconds") or 20)
    mailboxes = sync_cfg.get("mailboxes")
    if isinstance(mailboxes, list) and mailboxes:
        mailbox_list = [str(m).strip() for m in mailboxes if str(m).strip()]
    else:
        mailbox_list = ["INBOX"]

    return {
        "enabled": enabled,
        "imap_host": imap_host,
        "imap_port": imap_port,
        "username": username,
        "password": password,
        "timeout": timeout,
        "mailboxes": mailbox_list,
    }


def validate_sync_payload(data: Any) -> dict[str, Any]:
    """严格校验同步 JSON 协议，返回规范化结果。"""
    if not isinstance(data, dict):
        raise SyncValidationError("JSON 顶层必须为对象")

    version = data.get("version")
    if type(version) is not int or version != SYNC_VERSION:
        raise SyncValidationError(f"version 必须为 {SYNC_VERSION}，实际为 {version!r}")

    source = data.get("source")
    if source != SYNC_SOURCE:
        raise SyncValidationError(f"source 必须为 {SYNC_SOURCE!r}，实际为 {source!r}")

    updated_at = data.get("updatedAt")
    parsed_dt = parse_iso_datetime(updated_at)

    holdings_raw = data.get("holdings")
    if not isinstance(holdings_raw, list):
        raise SyncValidationError("holdings 必须为数组")

    normalized: list[dict[str, str]] = []
    seen_codes: set[str] = set()
    for idx, item in enumerate(holdings_raw):
        if not isinstance(item, dict):
            raise SyncValidationError(f"holdings[{idx}] 必须为对象")
        code_val = item.get("code")
        name_val = item.get("name")
        if not isinstance(code_val, str) or not CODE_RE.fullmatch(code_val.strip()):
            raise SyncValidationError(f"holdings[{idx}].code 必须为 6 位数字字符串，实际为 {code_val!r}")
        if not isinstance(name_val, str) or not name_val.strip():
            raise SyncValidationError(f"holdings[{idx}].name 必须为非空字符串")
        code = code_val.strip()
        name = name_val.strip()
        if code in seen_codes:
            continue
        seen_codes.add(code)
        normalized.append({"code": code, "name": name})

    return {
        "version": SYNC_VERSION,
        "source": SYNC_SOURCE,
        "updatedAt": updated_at.strip(),
        "updated_dt": parsed_dt,
        "holdings": normalized,
    }


def _strip_html(text: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", text)
    cleaned = re.sub(r"(?i)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?i)</(p|div|pre|li|tr)>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return html_lib.unescape(cleaned)


def _extract_json_candidates_from_text(text: str) -> list[str]:
    candidates: list[str] = []
    if not text:
        return candidates

    # 1. 优先提取 Markdown 代码块
    for match in FENCED_JSON_RE.finditer(text):
        block = match.group(1).strip()
        if block:
            candidates.append(block)

    # 2. 兜底：尝试从文本中直接扫描 JSON 对象
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            _, end_idx = decoder.raw_decode(text, idx)
            snippet = text[idx:end_idx].strip()
            if snippet and snippet not in candidates:
                candidates.append(snippet)
            pos = end_idx
        except json.JSONDecodeError:
            pos = idx + 1
    return candidates


def _part_text(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def parse_sync_email(raw_bytes: bytes) -> dict[str, Any]:
    """
    解析 `[持仓同步]` 邮件并做严格协议校验。
    解析优先级：附件 (`holdings-sync.json` / `*.json`) > 正文 JSON 块。
    """
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    last_error: Exception | None = None

    # 1. 附件优先：先找 holdings-sync.json，再找其它 .json 附件
    exact_attachments: list[bytes] = []
    other_json_attachments: list[bytes] = []
    plain_bodies: list[str] = []
    html_bodies: list[str] = []

    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = decode_mime_header(part.get_filename()).strip()
        disposition = (part.get_content_disposition() or "").lower()
        ctype = (part.get_content_type() or "").lower()

        if filename or disposition == "attachment":
            fname_lower = filename.lower()
            raw_payload = part.get_payload(decode=True)
            if raw_payload is None:
                continue
            if fname_lower == SYNC_ATTACHMENT_NAME:
                exact_attachments.append(raw_payload)
            elif fname_lower.endswith(".json") or ctype == "application/json":
                other_json_attachments.append(raw_payload)
        elif ctype == "text/plain":
            plain_bodies.append(_part_text(part))
        elif ctype == "text/html":
            html_bodies.append(_strip_html(_part_text(part)))

    for raw_att in exact_attachments + other_json_attachments:
        try:
            text = raw_att.decode("utf-8-sig")
            parsed = json.loads(text)
            validated = validate_sync_payload(parsed)
            validated["parsed_from"] = "attachment"
            return validated
        except Exception as exc:
            last_error = exc

    # 2. 正文 JSON 块回退（纯文本优先，其次 HTML 去标签）
    for body_text in plain_bodies + html_bodies:
        for candidate in _extract_json_candidates_from_text(body_text):
            try:
                parsed = json.loads(candidate)
                validated = validate_sync_payload(parsed)
                validated["parsed_from"] = "body"
                return validated
            except Exception as exc:
                last_error = exc

    if last_error is not None:
        raise SyncValidationError(f"同步邮件解析或校验失败: {last_error}") from last_error
    raise SyncValidationError("同步邮件中未找到合法的 JSON 附件或正文 JSON 块")


def _parse_email_timestamp(header_bytes: bytes, meta_bytes: bytes | None = None) -> float:
    """解析邮件时间戳（优先 Date 头，回退 IMAP INTERNALDATE）。"""
    try:
        msg = email.message_from_bytes(header_bytes)
        date_hdr = msg.get("Date")
        if date_hdr:
            parsed = email.utils.parsedate_to_datetime(date_hdr)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.timestamp()
    except Exception:
        pass

    if meta_bytes:
        try:
            tup = imaplib.Internaldate2tuple(meta_bytes)
            if tup:
                return dt.datetime(*tup[:6], tzinfo=dt.timezone.utc).timestamp()
        except Exception:
            pass
    return 0.0


def _find_gmail_all_mail_box(imap: imaplib.IMAP4_SSL) -> str | None:
    try:
        typ, boxes = imap.list()
        if typ != "OK" or not boxes:
            return None
        for raw_box in boxes:
            line = raw_box.decode("utf-8", errors="replace") if isinstance(raw_box, bytes) else str(raw_box)
            if "\\All" in line:
                m = re.search(r'"([^"]+)"\s*$', line)
                if m:
                    return f'"{m.group(1)}"'
                parts = line.split()
                if parts:
                    return parts[-1]
    except Exception:
        return None
    return None


def _search_matching_uids(
    imap: imaplib.IMAP4_SSL,
    is_gmail: bool,
    fallback_scan_limit: int = 100,
) -> list[bytes]:
    """在当前选中的邮箱目录中检索可能包含 `[持仓同步]` 的邮件 UID。"""
    # 策略 1：Gmail 原生 X-GM-RAW 精确主题检索（排除垃圾箱/已删除）
    if is_gmail:
        try:
            imap.literal = f'subject:"{SYNC_SUBJECT_TAG}" -in:trash -in:spam'.encode("utf-8")
            typ, data = imap.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
            if typ == "OK" and data:
                return [u for u in (data[0] or b"").split() if u]
        except Exception:
            pass

    # 策略 2：标准 IMAP UTF-8 SUBJECT 检索
    try:
        imap.literal = SYNC_SUBJECT_TAG.encode("utf-8")
        typ, data = imap.uid("SEARCH", "CHARSET", "UTF-8", "SUBJECT")
        if typ == "OK" and data:
            return [u for u in (data[0] or b"").split() if u]
    except Exception:
        pass

    # 策略 3：兜底批量拉取最近 N 封的 Subject 头本地筛选
    typ, data = imap.uid("SEARCH", None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return []
    all_uids = data[0].split()
    return all_uids[-fallback_scan_limit:]


def _collect_box_candidates(
    imap: imaplib.IMAP4_SSL,
    mailbox: str,
    is_gmail: bool,
) -> list[tuple[float, int, str, bytes]]:
    """返回 [(timestamp, uid_int, mailbox, uid_bytes), ...] 仅保留标题确实含 `[持仓同步]` 的邮件。"""
    typ, _ = imap.select(mailbox, readonly=True)
    if typ != "OK":
        return []

    candidate_uids = _search_matching_uids(imap, is_gmail=is_gmail)
    if not candidate_uids:
        return []

    uid_set = b",".join(candidate_uids)
    typ, fetch_data = imap.uid(
        "FETCH",
        uid_set,
        "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])",
    )
    if typ != "OK" or not fetch_data:
        return []

    results: list[tuple[float, int, str, bytes]] = []
    for item in fetch_data:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta_bytes, header_bytes = item[0], item[1]
        if not isinstance(header_bytes, (bytes, bytearray)):
            continue
        msg_hdr = email.message_from_bytes(header_bytes)
        subject = decode_mime_header(msg_hdr.get("Subject", ""))
        if SYNC_SUBJECT_TAG not in subject:
            continue

        uid_match = re.search(rb"UID\s+(\d+)", meta_bytes or b"")
        if not uid_match:
            continue
        uid_bytes = uid_match.group(1)
        uid_int = int(uid_bytes.decode("ascii"))
        ts = _parse_email_timestamp(bytes(header_bytes), meta_bytes)
        results.append((ts, uid_int, mailbox, uid_bytes))

    return results


def fetch_latest_sync_email_bytes(imap_cfg: dict[str, Any]) -> bytes | None:
    """只读方式连接 IMAP，按邮件时间取最新一封标题含 `[持仓同步]` 的完整邮件原文。"""
    host = imap_cfg["imap_host"]
    port = int(imap_cfg["imap_port"])
    username = imap_cfg["username"]
    password = imap_cfg["password"]
    timeout = int(imap_cfg.get("timeout") or 20)
    mailboxes = list(imap_cfg.get("mailboxes") or ["INBOX"])
    is_gmail = "gmail.com" in host.lower()

    context = ssl.create_default_context()
    with imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=timeout) as imap:
        imap.login(username, password)

        candidates: list[tuple[float, int, str, bytes]] = []
        searched: set[str] = set()
        for box in mailboxes:
            if box in searched:
                continue
            searched.add(box)
            candidates.extend(_collect_box_candidates(imap, box, is_gmail=is_gmail))

        # 若 INBOX 未命中且是 Gmail，回退检索 Gmail All Mail（防自发邮件被归档/仅在已发送）
        if not candidates and is_gmail:
            all_mail = _find_gmail_all_mail_box(imap)
            if all_mail and all_mail not in searched:
                candidates.extend(_collect_box_candidates(imap, all_mail, is_gmail=True))

        if not candidates:
            return None

        # 按邮件时间最新排序（同秒以 UID 较大者优先）
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        _, _, best_box, best_uid = candidates[0]

        typ, _ = imap.select(best_box, readonly=True)
        if typ != "OK":
            return None
        typ, msg_data = imap.uid("FETCH", best_uid, "(BODY.PEEK[])")
        if typ != "OK" or not msg_data:
            return None
        for item in msg_data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                return bytes(item[1])
        return None


def load_sync_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def save_sync_state(state_path: Path, updated_at: str, holdings: list[dict[str, str]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": SYNC_VERSION,
        "source": SYNC_SOURCE,
        "last_applied_updated_at": updated_at,
        "last_synced_at": dt.datetime.now(TZ_CN).isoformat(timespec="seconds"),
        "holdings": holdings,
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_effective_holdings(
    synced_holdings: list[dict[str, str]],
    local_config_holdings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    以同步名单为唯一真相源做全量覆盖；
    对同时存在于本地 config.json 的股票，仅保留其本地可选元数据（如细分概念 concepts），
    绝不保留已被看盘台删除的股票。
    """
    local_by_code: dict[str, dict[str, Any]] = {}
    for item in local_config_holdings or []:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        local_by_code[str(item["code"]).zfill(6)] = item

    effective: list[dict[str, Any]] = []
    for item in synced_holdings:
        code = str(item["code"]).zfill(6)
        name = str(item["name"]).strip()
        local_meta = local_by_code.get(code)
        if local_meta:
            merged = dict(local_meta)
            merged["code"] = code
            merged["name"] = name
            effective.append(merged)
        else:
            effective.append({
                "code": code,
                "name": name,
                "concepts": [],
            })
    return effective


def sync_holdings_before_report(
    config: dict[str, Any],
    base_dir: Path,
    skip_sync: bool = False,
    email_fetcher: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    出包流程最前面的持仓同步入口。
    返回 (最终生效的 holdings 列表, 同步元信息 dict)。
    无论发生何种异常，均不会抛出中断出包。
    """
    local_holdings = list(config.get("holdings") or [])
    sync_cfg = config.get("holdings_sync") or {}
    state_filename = str(sync_cfg.get("state_file") or DEFAULT_STATE_FILENAME)
    state_path = Path(state_filename)
    if not state_path.is_absolute():
        state_path = base_dir / state_path

    prev_state = load_sync_state(state_path)
    has_prev_synced = bool(
        prev_state
        and isinstance(prev_state.get("holdings"), list)
        and prev_state.get("last_applied_updated_at")
    )

    if has_prev_synced:
        fallback_holdings = build_effective_holdings(prev_state["holdings"], local_holdings)
        fallback_label = "上次名单"
    else:
        fallback_holdings = local_holdings
        fallback_label = "本地名单"

    imap_cfg = resolve_imap_settings(config)
    if skip_sync or not imap_cfg["enabled"]:
        note = f"未收到持仓同步，沿用{fallback_label}"
        return fallback_holdings, {
            "status": "skipped",
            "summary_note": note,
            "count": len(fallback_holdings),
            "updated_at": prev_state.get("last_applied_updated_at") if has_prev_synced else None,
            "error": None,
        }

    fetcher = email_fetcher or fetch_latest_sync_email_bytes
    if email_fetcher is None and (not imap_cfg["username"] or not imap_cfg["password"]):
        note = f"未收到持仓同步，沿用{fallback_label}"
        return fallback_holdings, {
            "status": "no_credentials",
            "summary_note": note,
            "count": len(fallback_holdings),
            "updated_at": prev_state.get("last_applied_updated_at") if has_prev_synced else None,
            "error": "未配置邮箱账号或应用专用密码",
        }

    # 1. 拉取最新 `[持仓同步]` 邮件
    try:
        raw_email = fetcher(imap_cfg)
    except Exception as exc:
        print("[Holdings] Could not read mailbox. Continuing with saved holdings." if config.get("language") == "en"
              else "[持仓同步] 邮箱读取异常（不中断出包）", type(exc).__name__, file=sys.stderr)
        note = f"未收到持仓同步，沿用{fallback_label}"
        return fallback_holdings, {
            "status": "fetch_error",
            "summary_note": note,
            "count": len(fallback_holdings),
            "updated_at": prev_state.get("last_applied_updated_at") if has_prev_synced else None,
            "error": type(exc).__name__,
        }

    if not raw_email:
        note = f"未收到持仓同步，沿用{fallback_label}"
        return fallback_holdings, {
            "status": "not_found",
            "summary_note": note,
            "count": len(fallback_holdings),
            "updated_at": prev_state.get("last_applied_updated_at") if has_prev_synced else None,
            "error": None,
        }

    # 2. 解析并严格校验协议
    try:
        parsed = parse_sync_email(raw_email)
    except Exception as exc:
        print("[Holdings] Invalid holdings message ignored." if config.get("language") == "en"
              else "[持仓同步] 解析/校验失败，整封弃用", type(exc).__name__, file=sys.stderr)
        return fallback_holdings, {
            "status": "parse_error",
            "summary_note": "持仓同步解析失败，沿用上次名单",
            "count": len(fallback_holdings),
            "updated_at": prev_state.get("last_applied_updated_at") if has_prev_synced else None,
            "error": type(exc).__name__,
        }

    incoming_updated_at: str = parsed["updatedAt"]
    incoming_dt: dt.datetime = parsed["updated_dt"]
    incoming_holdings: list[dict[str, str]] = parsed["holdings"]

    # 3. 幂等检查：若最新同步邮件的 updatedAt 不晚于已应用值，跳过覆盖
    if has_prev_synced:
        try:
            prev_dt = parse_iso_datetime(prev_state["last_applied_updated_at"])
            if incoming_dt <= prev_dt:
                hhmm = format_hhmm(prev_state["last_applied_updated_at"])
                note = f"持仓名单已同步（{hhmm}）：共 {len(fallback_holdings)} 只"
                return fallback_holdings, {
                    "status": "idempotent_skip",
                    "summary_note": note,
                    "count": len(fallback_holdings),
                    "updated_at": prev_state["last_applied_updated_at"],
                    "parsed_from": parsed.get("parsed_from"),
                    "error": None,
                }
        except Exception:
            pass

    # 4. 全量覆盖并持久化已应用的同步状态
    try:
        save_sync_state(state_path, incoming_updated_at, incoming_holdings)
    except Exception as exc:
        print("[Holdings] State save failed. Using this sync for this run." if config.get("language") == "en"
              else "[持仓同步] 写入状态文件失败（仍应用本次名单）", type(exc).__name__, file=sys.stderr)

    effective_holdings = build_effective_holdings(incoming_holdings, local_holdings)
    hhmm = format_hhmm(incoming_updated_at)
    note = f"持仓名单已同步（{hhmm}）：共 {len(effective_holdings)} 只"
    return effective_holdings, {
        "status": "synced",
        "summary_note": note,
        "count": len(effective_holdings),
        "updated_at": incoming_updated_at,
        "parsed_from": parsed.get("parsed_from"),
        "error": None,
    }
