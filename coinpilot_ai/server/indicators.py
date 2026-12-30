"""云端自定义指标库（纯 Python，无 PyQt6 依赖）。

负责在服务端存储、校验与编译自定义 Pine / CoinPilot / AI 指标源码，
供云端远端回测与 7×24 量化执行引擎统一加载。
"""
from __future__ import annotations

import hashlib
import time
from uuid import uuid4

from coinpilot_ai.indicators.catalog import IndicatorCatalog
from coinpilot_ai.indicators.models import SourceKind
from coinpilot_ai.indicators.script.compiler import compile_source
from coinpilot_ai.server.db import StorageProtocol

INDICATOR_KIND = "indicator_definition"
INDICATOR_SCOPE = "global"
MAX_CLOUD_INDICATORS = 512


def _language(value: object) -> SourceKind:
    if value == "pine":
        return "pine"
    if value == "coinpilot":
        return "coinpilot"
    if value == "ai":
        return "ai"
    raise ValueError("指标语言无效，仅支持 pine / coinpilot / ai")


def _record_key(identity: str, revision: int) -> str:
    return f"{identity}/{revision}"


def list_cloud_indicators(store: StorageProtocol) -> list[dict[str, object]]:
    """按创建时间/更新时间列出全部云端自定义指标版本记录。"""
    records = store.list_records(INDICATOR_KIND, INDICATOR_SCOPE, limit=MAX_CLOUD_INDICATORS)
    result: list[dict[str, object]] = []
    for _key, value in records:
        if isinstance(value, dict) and value.get("version") == 1:
            result.append(dict(value))
    return result


def load_cloud_catalog(store: StorageProtocol) -> IndicatorCatalog:
    """构建包含内置指标及云端全部合法自定义指标的目录。"""
    catalog = IndicatorCatalog()
    hidden: set[str] = set()
    records = store.list_records(INDICATOR_KIND, INDICATOR_SCOPE, limit=MAX_CLOUD_INDICATORS)
    for key, value in records:
        if not isinstance(value, dict) or value.get("version") != 1 or value.get("compiler_version") != 1:
            continue
        identity = value.get("id")
        revision = value.get("revision")
        source = value.get("source")
        if (
            not isinstance(identity, str)
            or not identity.startswith("custom.")
            or isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 1
            or key != _record_key(identity, revision)
            or not isinstance(source, str)
        ):
            continue
        if hashlib.sha256(source.encode("utf-8")).hexdigest() != value.get("source_hash"):
            continue
        try:
            lang = _language(value.get("language"))
            program = compile_source(source, identity=identity, revision=revision, language=lang)
        except (ValueError, RecursionError, OverflowError):
            continue
        catalog.register_program(program)
        if value.get("hidden") is True:
            hidden.add(identity)
    for identity in hidden:
        try:
            catalog.hide(identity)
        except ValueError:
            pass
    return catalog


def save_cloud_indicator(
    store: StorageProtocol,
    *,
    source: str,
    language: str = "pine",
    identity: str | None = None,
    expected_revision: int | None = None,
    revision_override: int | None = None,
) -> dict[str, object]:
    """编译校验并保存自定义指标至云端存储；支持指定 identity 以与客户端对齐。"""
    lang = _language(language)
    existing_records = store.list_records(INDICATOR_KIND, INDICATOR_SCOPE, limit=MAX_CLOUD_INDICATORS + 1)
    if len(existing_records) >= MAX_CLOUD_INDICATORS:
        raise ValueError("云端自定义指标版本已达上限（512 项）")

    clean_id = identity.strip() if isinstance(identity, str) and identity.strip() else None
    if clean_id is None:
        clean_id = "custom." + uuid4().hex
        revision = 1
    else:
        if not clean_id.startswith("custom.") or "/" in clean_id or len(clean_id) > 80:
            raise ValueError("自定义指标标识须以 custom. 开头且不含斜杠")
        revs: list[int] = []
        for _k, row in existing_records:
            if isinstance(row, dict) and row.get("id") == clean_id:
                raw_rev = row.get("revision")
                if isinstance(raw_rev, int) and not isinstance(raw_rev, bool):
                    revs.append(raw_rev)
        latest = max(revs) if revs else 0
        if revision_override is not None:
            if revision_override < 1:
                raise ValueError("指标版本号须为正整数")
            revision = int(revision_override)
        else:
            if expected_revision is not None and latest > 0 and expected_revision != latest:
                raise ValueError("云端指标版本已变化，请刷新后再保存")
            revision = latest + 1 if latest > 0 else 1

    program = compile_source(source, identity=clean_id, revision=revision, language=lang)
    now = time.time()
    record: dict[str, object] = {
        "version": 1,
        "id": clean_id,
        "name": program.definition.name,
        "language": lang,
        "source": source,
        "source_hash": program.source_hash,
        "revision": revision,
        "created_at": now,
        "updated_at": now,
        "compiler_version": program.compiler_version,
        "hidden": False,
    }
    store.put_record(INDICATOR_KIND, _record_key(clean_id, revision), record, INDICATOR_SCOPE)
    return record


def delete_cloud_indicator(store: StorageProtocol, identity: str) -> int:
    """删除云端指定自定义指标的全部版本，返回删除数量。"""
    clean_id = identity.strip()
    if not clean_id.startswith("custom.") or "/" in clean_id:
        raise ValueError("只能删除 custom.* 自定义指标")
    records = store.list_records(INDICATOR_KIND, INDICATOR_SCOPE, limit=MAX_CLOUD_INDICATORS)
    deleted = 0
    for key, row in records:
        if isinstance(row, dict) and row.get("id") == clean_id:
            if store.delete_record(INDICATOR_KIND, key, INDICATOR_SCOPE):
                deleted += 1
    return deleted
