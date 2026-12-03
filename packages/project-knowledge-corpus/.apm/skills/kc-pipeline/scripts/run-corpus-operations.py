#!/usr/bin/env python3
"""Plan corpus work, run explicitly configured commands, and rebuild indexes.

The script supports the optional portable corpus layout. Project-specific
adapters remain project code: this controller only reads their declarative
commands and never invokes them unless --run-commands is given.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable


# Сообщения и результаты сохраняют UTF-8 независимо от кодировки консоли.
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _reconfigure is not None:
        _reconfigure(encoding="utf-8", errors="replace")

try:
    import yaml
except ImportError:  # pragma: no cover - depends on the target project environment.
    yaml = None


DEFAULT_NORMALIZED_ARTIFACTS = ("normalized.md", "message.md", "stenogram.txt")
QUEUE_ORDER = (
    "content_selection",
    "fetch",
    "transcribe",
    "normalize",
    "statements",
    "coverage_gap",
    "traceability",
    "semantic_review",
    "strong_review",
    "corroboration",
    "source_check",
    "verification",
    "concepts",
    "impact_audit",
    "apply_changes",
    "corpus_validation",
    "human_decision",
)
GLOBAL_STAGES = (
    "concepts",
    "impact_audit",
    "apply_changes",
    "corpus_validation",
)
PRIMARY_QUEUES = tuple(
    name for name in QUEUE_ORDER if name not in {*GLOBAL_STAGES, "human_decision"}
)
AUTOMATED_QUEUES = tuple(name for name in QUEUE_ORDER if name != "human_decision")
RUN_STATUSES = {
    "running",
    "paused_limit",
    "paused_resources",
    "awaiting_agent_task",
    "waiting_external",
    "environment_limited",
    "failed",
    "completed",
}
RUN_EXIT_CODES = {
    "completed": 0,
    "paused_limit": 10,
    "paused_resources": 11,
    "awaiting_agent_task": 12,
    "waiting_external": 20,
    "environment_limited": 21,
    "failed": 1,
}
# Очереди, задачи которых обращаются к самому источнику. Для источника,
# не проверенного в текущей среде, они откладываются, остальная работа идёт.
SOURCE_ACCESS_QUEUES = ("fetch", "source_check", "verification")
COMMAND_FAILURE_REASONS = ("command_failed", "command_unavailable", "command_no_progress")
UNIT_PARAMETER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
# Итоги обновления индекса, которые требуют правки настройки проекта, а не
# другой среды.
CONFIGURATION_INDEX_STATUSES = {"invalid-registry", "unsupported-adapter", "terms-decision-required"}
INDEX_BASELINE_FILE = "index-baseline.yml"
INDEX_BASELINE_CONTRACT_VERSION = 1
BLOCKER_CODES = {
    "access_unavailable",
    "source_unavailable",
    "provenance_missing",
    "write_scope_violation",
    "storage_not_permitted",
    "publication_not_permitted",
    "credential_exposure",
    "conflicting_change",
    "validation_failed",
    "user_prohibited",
    "owner_decision_required",
}
ACCESS_BLOCKER_CODES = {"access_unavailable", "source_unavailable"}
BLOCKER_ACTIONS = {
    "access_unavailable": "Предоставить доступ или выбрать разрешённый маршрут получения.",
    "source_unavailable": "Указать доступный экземпляр источника или исключить его из области прохода.",
    "provenance_missing": "Подтвердить происхождение материала или запретить его использование.",
    "write_scope_violation": "Разрешить точную область записи или изменить исполнитель.",
    "storage_not_permitted": "Выбрать разрешённый способ хранения.",
    "publication_not_permitted": "Разрешить публикацию либо оставить материал во внутреннем слое.",
    "credential_exposure": "Удалить секрет из отслеживаемого слоя и заменить способ доступа.",
    "conflicting_change": "Выбрать способ совместить конфликтующие изменения.",
    "validation_failed": "Устранить ошибку проверки или принять документированное исключение.",
    "user_prohibited": "Изменить явный запрет пользователя или исключить действие.",
    "owner_decision_required": "Принять указанное решение владельца проекта.",
}
DEFAULT_MAX_ACTIVE_DECISION_GROUPS = 20
ADAPTER_STATUSES = {
    "synced",
    "partial",
    "changed",
    "unchanged",
    "new",
    "removed",
    "manual-required",
    "access-limited",
    "fetch-error",
    "unsupported-adapter",
    "invalid-registry",
}
ADAPTER_OPERATIONS = {"probe", "index", "fetch", "verify", "authorize"}
AGENT_ADAPTER = "agent"
LEGACY_MANUAL_ADAPTER = "manual"
TRANSFER_POLICIES = {"apply_now", "propose_only"}
AGENT_INDEX_PROCESSING_FIELDS = {"workflow_stage", "item_contract_version"}
DEFAULT_TECHNICAL_INDEX_FIELDS = {
    "content_hash",
    "hash",
    "hash_algorithm",
    "etag",
    "format",
    "size",
    "size_bytes",
    "byte_size",
    "content_length",
    "metadata_hash",
    "index_hash",
    "updated_at",
    "last_checked_at",
    "retrieved_at",
    "path",
    "processing_scope",
} | AGENT_INDEX_PROCESSING_FIELDS
PROCESSING_INDEX_FIELDS = {
    "path",
    "processing_scope",
    "checked_by",
    "retrieved_at",
    "last_checked_at",
} | AGENT_INDEX_PROCESSING_FIELDS
# Изменение только этих полей утверждения не требует повторного анализа влияния.
STATEMENT_PROCESSING_FIELDS = {
    "processing_status",
    "checked_at",
    "checked_by",
    "last_checked_at",
}
REMOVED_PUBLICATION_STATUSES = {"removed", "unpublished", "archived", "withdrawn"}
ALLOWED_IMPACT_SURFACES = {
    "requirements",
    "decisions",
    "skills_and_rules",
    "code",
    "configuration",
    "data",
    "tests_and_model_scenarios",
    "build",
    "delivery",
    "user_documentation",
}
ADAPTER_PROBE_STATUSES = {
    "ready",
    "profile-missing",
    "interactive-login-required",
    "permission-denied",
    "terms-decision-required",
    "technical-unavailable",
    "unsupported-adapter",
}
ADAPTER_VERIFY_STATUSES = {
    "verified",
    "partially-verified",
    "unverified",
    "mismatch",
    "access-limited",
    "fetch-error",
}
ADAPTER_AUTHORIZE_STATUSES = {
    "ready",
    "interactive-login-required",
    "permission-denied",
    "technical-unavailable",
}
ADAPTER_SUCCESS_STATUSES = {
    "probe": {"ready"},
    "index": {"synced", "partial", "changed", "unchanged", "no_change", "new", "removed"},
    "fetch": {"synced", "partial", "changed", "unchanged", "new", "removed"},
    "verify": {"verified", "partially-verified", "unverified"},
    "authorize": {"ready"},
}
NEGATIVE_SELECTION_VALUES = {
    "rejected",
    "irrelevant",
    "not_relevant",
    "non_relevant",
    "excluded",
    "not_selected",
}
SENSITIVE_SETTING_NAMES = {"token", "password", "cookie", "secret", "authorization", "api_key", "apikey"}
SENSITIVE_OUTPUT_PATTERN = re.compile(
    r"(?i)\b(token|password|secret|cookie|authorization|api[_-]?key)\b\s*[:=]\s*\S+"
)


class OperationsError(RuntimeError):
    """The project operations contract or its observable state is invalid."""


class CommandLaunchError(OperationsError):
    """A registered command could not be started, for example a missing tool."""


def process_is_alive(pid: int) -> bool:
    """Return whether a locally recorded child process is still alive."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_started_ticks(pid: int) -> str | None:
    """Return the Linux process start tick when it is available."""
    try:
        payload = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = payload.rsplit(") ", maxsplit=1)[1].split()
        return fields[19]
    except (IndexError, OSError):
        return None


def active_process_matches(active: dict[str, Any]) -> bool:
    pid = active.get("pid")
    if not isinstance(pid, int) or not process_is_alive(pid):
        return False
    expected_ticks = active.get("process_started_ticks")
    if not isinstance(expected_ticks, str) or not expected_ticks:
        return False
    return process_started_ticks(pid) == expected_ticks


@dataclass(frozen=True)
class CorpusItem:
    source_id: str
    source_dir: Path
    source_card: dict[str, Any]
    index_item: dict[str, Any]
    item_dir: Path | None
    item_card: dict[str, Any] | None

    def value(self, key: str, default: Any = None) -> Any:
        if self.item_card is not None and key in self.item_card:
            return self.item_card[key]
        return self.index_item.get(key, default)

    @property
    def item_id(self) -> str:
        value = self.value("id")
        return value if isinstance(value, str) else "<unknown>"

    @property
    def stage(self) -> str:
        value = self.value("workflow_stage")
        return value if isinstance(value, str) else ""

    @property
    def storage_strategy(self) -> str:
        value = self.source_card.get("storage_strategy")
        return value if isinstance(value, str) else ""

    @property
    def contract_version(self) -> int:
        value = self.value("item_contract_version", 1)
        if value not in {1, 2}:
            raise OperationsError(
                f"Единица {self.item_id} содержит неподдерживаемую item_contract_version: {value}"
            )
        return value


@dataclass(frozen=True)
class CorpusSource:
    source_id: str
    source_dir: Path
    card: dict[str, Any]

    @property
    def adapter(self) -> str:
        value = self.card.get("adapter")
        return value if isinstance(value, str) else ""

    @property
    def locator(self) -> str:
        value = self.card.get("locator", self.card.get("url", ""))
        return value if isinstance(value, str) else ""

    @property
    def profile_name(self) -> str:
        requirements = self.card.get("access_requirements")
        value = requirements.get("profile_name") if isinstance(requirements, dict) else ""
        return value if isinstance(value, str) else ""

    @property
    def agent_route(self) -> dict[str, Any] | None:
        value = self.card.get("agent_route")
        return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class CommandResult:
    command_id: str
    returncode: int
    changed_paths: tuple[str, ...]
    output: str
    executor: str = "trusted_project_executor"


@dataclass(frozen=True)
class AdapterResult:
    source_id: str
    adapter: str
    operation: str
    status: str
    message: str
    changed_paths: tuple[str, ...]
    observation: dict[str, Any] | None = None


@dataclass(frozen=True)
class OperationalCheckResult:
    returncode: int
    contract_errors: tuple[str, ...]
    blockers: tuple[dict[str, Any], ...]
    quality_warnings: tuple[dict[str, Any], ...]
    suppressed: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class PipelineResult:
    status: str
    reason_code: str
    queues: dict[str, list[dict[str, str]]]
    command_results: tuple[CommandResult, ...]
    steps: int
    message: str
    completed_global_stages: tuple[str, ...] = ()
    resource_waiting: tuple[dict[str, str], ...] = ()
    index_sync: dict[str, Any] | None = None
    owner_summary: dict[str, Any] | None = None
    transfer_evidence: tuple[dict[str, Any], ...] = ()


def require_yaml() -> None:
    if yaml is None:
        raise OperationsError("Для работы нужен пакет PyYAML.")


def load_yaml(path: Path) -> Any:
    require_yaml()
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise OperationsError(f"Не удалось прочитать {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise OperationsError(f"Файл YAML содержит ошибку: {path}: {exc}") from exc


def dump_yaml_atomically(path: Path, data: Any) -> None:
    require_yaml()
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        stream.write(rendered)
        temporary_path = Path(stream.name)
    try:
        os.replace(temporary_path, path)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


def repo_relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError as exc:
        raise OperationsError(f"Путь выходит за пределы проекта: {path}") from exc


def resolve_inside(root: Path, raw_path: str, label: str) -> Path:
    candidate = (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise OperationsError(f"{label} выходит за пределы проекта: {raw_path}") from exc
    return candidate


def relative_path(raw_path: str, label: str) -> PurePosixPath:
    path = PurePosixPath(raw_path)
    if path.is_absolute() or ".." in path.parts:
        raise OperationsError(f"{label} должен быть относительным путём внутри корпуса: {raw_path}")
    return path


def corpus_paths(corpus_root: Path) -> tuple[Path, Path, Path]:
    contract_path = corpus_root / "corpus.yml"
    catalog_path = corpus_root / "catalog.yml"
    if not contract_path.is_file() or not catalog_path.is_file():
        raise OperationsError("В корне корпуса нужны corpus.yml и catalog.yml.")
    contract = load_yaml(contract_path)
    if not isinstance(contract, dict):
        raise OperationsError("corpus.yml должен быть словарём YAML.")
    tracked_data = contract.get("tracked_data")
    if not isinstance(tracked_data, dict) or not isinstance(tracked_data.get("root"), str):
        raise OperationsError("corpus.yml должен задавать tracked_data.root.")
    return contract_path, catalog_path, corpus_root / tracked_data["root"]


def source_directories(corpus_root: Path) -> list[Path]:
    _, _, data_root = corpus_paths(corpus_root)
    if not data_root.exists():
        return []
    return sorted(path.parent for path in data_root.glob("*/source.yml"))


def load_sources(corpus_root: Path) -> list[CorpusSource]:
    sources: list[CorpusSource] = []
    for source_dir in source_directories(corpus_root):
        source = load_yaml(source_dir / "source.yml")
        if not isinstance(source, dict) or not isinstance(source.get("id"), str):
            raise OperationsError(f"Карточка источника должна задавать строковый id: {source_dir / 'source.yml'}")
        sources.append(CorpusSource(source["id"], source_dir, source))
    return sources


def load_items(corpus_root: Path) -> list[CorpusItem]:
    items: list[CorpusItem] = []
    for source_dir in source_directories(corpus_root):
        source = load_yaml(source_dir / "source.yml")
        if not isinstance(source, dict) or not isinstance(source.get("id"), str):
            continue
        source_items_path = source_dir / "items.yml"
        if not source_items_path.is_file():
            continue
        source_items = load_yaml(source_items_path)
        rows = source_items.get("items") if isinstance(source_items, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_dir: Path | None = None
            item_card: dict[str, Any] | None = None
            raw_item_path = row.get("path")
            if isinstance(raw_item_path, str):
                item_dir = source_dir / relative_path(raw_item_path, "path единицы")
                item_path = item_dir / "item.yml"
                if not item_path.is_file():
                    item_id = row.get("id") if isinstance(row.get("id"), str) else "<unknown>"
                    if item_dir.is_file():
                        raise OperationsError(
                            f"path единицы {source['id']}/{item_id} указывает на файл "
                            f"({raw_item_path}), а должен указывать на папку единицы, "
                            "содержащую item.yml."
                        )
                    raise OperationsError(
                        f"path единицы {source['id']}/{item_id} не находит item.yml: "
                        f"{item_path}"
                    )
                loaded = load_yaml(item_path)
                if not isinstance(loaded, dict):
                    raise OperationsError(f"item.yml должен быть словарём YAML: {item_path}")
                item_card = loaded
            items.append(CorpusItem(source["id"], source_dir, source, row, item_dir, item_card))
    return items


def load_operations(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    data = load_yaml(path)
    if not isinstance(data, dict):
        raise OperationsError("Файл настроек операций должен быть словарём YAML.")
    version = data.get("operations_version")
    if version != 1:
        raise OperationsError("Поддерживается только operations_version: 1.")
    reject_sensitive_settings(data)
    validate_operation_extensions(data)
    return data


def validate_operation_extensions(data: dict[str, Any]) -> None:
    operational_check = data.get("operational_check")
    if operational_check is not None:
        policy = operational_check.get("policy") if isinstance(operational_check, dict) else None
        if not isinstance(policy, str) or not policy.strip():
            raise OperationsError("operational_check должен задавать строковый policy.")
        relative_path(policy, "operational_check.policy")
    transfer_policy = data.get("transfer_policy")
    if transfer_policy is not None:
        if not isinstance(transfer_policy, dict):
            raise OperationsError("transfer_policy должен быть словарём.")
        mode = transfer_policy.get("mode", "apply_now")
        if mode not in TRANSFER_POLICIES:
            raise OperationsError(
                "transfer_policy.mode должен быть apply_now или propose_only."
            )
    impact_report = data.get("impact_report")
    if impact_report is not None:
        if not isinstance(impact_report, dict) or not isinstance(impact_report.get("path"), str):
            raise OperationsError("impact_report должен задавать строковый path.")
        report_path = relative_path(impact_report["path"], "impact_report.path")
        if ".local" not in report_path.parts and not any(
            part.endswith(".local") for part in report_path.parts
        ):
            raise OperationsError("impact_report.path должен находиться в локальном *.local слое.")
    profiles = data.get("access_profiles")
    if profiles is not None:
        if not isinstance(profiles, dict) or not isinstance(profiles.get("path"), str):
            raise OperationsError("access_profiles должен задавать строковый path.")
        profile_path = relative_path(profiles["path"], "access_profiles.path")
        if ".local" not in profile_path.parts and not any(
            part.endswith(".local") for part in profile_path.parts
        ):
            raise OperationsError("access_profiles.path должен находиться в локальном *.local слое.")
    attention = data.get("human_attention")
    if attention is not None:
        if not isinstance(attention, dict):
            raise OperationsError("human_attention должен быть словарём.")
        maximum = attention.get(
            "max_active_groups", DEFAULT_MAX_ACTIVE_DECISION_GROUPS
        )
        if (
            not isinstance(maximum, int)
            or isinstance(maximum, bool)
            or not 1 <= maximum <= 100
        ):
            raise OperationsError(
                "human_attention.max_active_groups должен быть целым числом от 1 до 100."
            )
    stages = data.get("stages")
    if stages is None:
        return
    if not isinstance(stages, dict):
        raise OperationsError("stages должен быть словарём.")
    for stage, settings in stages.items():
        if not isinstance(stage, str) or not isinstance(settings, dict):
            raise OperationsError("Каждая стадия должна иметь строковое имя и словарь настроек.")
        commands = settings.get("commands", [])
        scopes = {
            command.get("scope") for command in commands if isinstance(command, dict)
        } if isinstance(commands, list) else set()
        if scopes - {None, "unit"}:
            raise OperationsError(f"stages.{stage}.commands[].scope поддерживает только unit.")
        if "unit" in scopes and (len(scopes) != 1 or stage in GLOBAL_STAGES):
            raise OperationsError(
                f"stages.{stage}: scope unit задаётся всем командам стадии первичного контура."
            )
        task_contract = settings.get("task_contract")
        if task_contract is not None and task_contract != "compound_media":
            raise OperationsError(
                f"stages.{stage}.task_contract поддерживает только compound_media."
            )
        resources = settings.get("resources")
        if resources is None:
            continue
        if not isinstance(resources, dict):
            raise OperationsError(f"stages.{stage}.resources должен быть словарём.")
        for name in ("min_free_disk_bytes", "estimated_peak_disk_bytes"):
            value = resources.get(name, 0)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise OperationsError(
                    f"stages.{stage}.resources.{name} должен быть целым числом байтов."
                )


def reject_sensitive_settings(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and key.lower().replace("-", "_") in SENSITIVE_SETTING_NAMES:
                raise OperationsError(f"В настройках операций запрещено поле с секретом: {path}{key}")
            reject_sensitive_settings(child, f"{path}{key}.")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            reject_sensitive_settings(child, f"{path}{index}.")
    elif isinstance(value, str) and ("?token=" in value.lower() or "authorization:" in value.lower()):
        raise OperationsError(f"В настройках операций найдено значение, похожее на секрет: {path.rstrip('.')}")


def normalized_artifacts(operations: dict[str, Any]) -> tuple[str, ...]:
    value = operations.get("normalized_artifacts")
    if value is None:
        return DEFAULT_NORMALIZED_ARTIFACTS
    if not isinstance(value, list) or not value or not all(isinstance(name, str) and name for name in value):
        raise OperationsError("normalized_artifacts должен быть непустым списком имён файлов.")
    return tuple(value)


def has_normalized_artifact(item: CorpusItem, names: tuple[str, ...]) -> bool:
    return bool(item.item_dir and any((item.item_dir / name).is_file() for name in names))


def has_raw_transcript(item: CorpusItem) -> bool:
    return bool(item.item_dir and (item.item_dir / "transcript.txt").is_file())


def has_statements(item: CorpusItem) -> bool:
    return bool(item.item_dir and (item.item_dir / "statements.yml").is_file())


def record_is_negatively_selected(record: dict[str, Any]) -> bool:
    if record.get("rejected") is True:
        return True
    for field in ("selection_status", "relevance", "selection_result", "selection"):
        value = record.get(field)
        if isinstance(value, str) and value.strip().lower() in NEGATIVE_SELECTION_VALUES:
            return True
    return isinstance(record.get("status"), str) and record["status"].strip().lower() in NEGATIVE_SELECTION_VALUES


def unit_eligibility(record: dict[str, Any] | None) -> tuple[bool, str]:
    """The single admission gate for source units at every content boundary."""
    if not isinstance(record, dict):
        return False, "missing"
    if record_is_negatively_selected(record):
        return False, "rejected_or_irrelevant"
    return True, "eligible"


def item_is_negatively_selected(item: CorpusItem) -> bool:
    values = {
        key: item.value(key)
        for key in ("rejected", "selection_status", "relevance", "selection_result", "selection", "status")
    }
    return not unit_eligibility(values)[0]


def validate_access_escalation(
    blocker_code: Any,
    automatic_attempts: Any,
    subject: str,
) -> None:
    """Reject a one-shot access failure presented as a human blocker."""
    if blocker_code not in ACCESS_BLOCKER_CODES:
        return
    if not isinstance(automatic_attempts, list):
        raise OperationsError(
            f"{subject} с blocker_code={blocker_code} должен сохранять не менее двух автоматических попыток доступа."
        )
    attempts = {
        attempt.strip()
        for attempt in automatic_attempts
        if isinstance(attempt, str) and attempt.strip()
    }
    if len(attempts) < 2:
        raise OperationsError(
            f"{subject} с blocker_code={blocker_code} должен сохранять не менее двух разных автоматических попыток доступа."
        )


def statement_processing_tasks(item: CorpusItem, root: Path) -> list[tuple[str, dict[str, str]]]:
    if not item.item_dir or item.stage in {"blocked", "rejected"} or item_is_negatively_selected(item):
        return []
    path = item.item_dir / "statements.yml"
    if not path.is_file():
        return []
    data = load_yaml(path)
    statements = data.get("statements") if isinstance(data, dict) else None
    if not isinstance(statements, list):
        return []
    tasks: list[tuple[str, dict[str, str]]] = []
    contract_version = data.get("statement_contract_version", 1) if isinstance(data, dict) else 1
    if contract_version not in {1, 2}:
        raise OperationsError(
            f"Неподдерживаемая statement_contract_version в {repo_relative(root, path)}: "
            f"{contract_version}"
        )
    for position, statement in enumerate(statements, start=1):
        if not isinstance(statement, dict):
            continue
        statement_id = statement.get("id")
        task_id = statement_id if isinstance(statement_id, str) else f"{item.item_id}#statement-{position}"
        base = {
            "id": task_id,
            "source_id": item.source_id,
            "path": repo_relative(root, path),
            "title": str(statement.get("text", "")),
        }
        escalation = {
            key: statement[key]
            for key in ("action_required", "automatic_attempts")
            if key in statement
        }
        if contract_version != 2:
            status = statement.get("status")
            if status == "candidate":
                tasks.append(
                    (
                        "semantic_review",
                        {
                            **base,
                            "reason": "устаревший status=candidate требует переноса в раздельную оценку",
                        },
                    )
                )
            elif status == "blocked":
                blocker_code = statement.get("blocker_code")
                if blocker_code not in BLOCKER_CODES:
                    raise OperationsError(
                        f"Заблокированное утверждение {task_id} должно задавать blocker_code."
                    )
                validate_access_escalation(
                    blocker_code, statement.get("automatic_attempts"), f"Заблокированное утверждение {task_id}"
                )
                tasks.append(
                    (
                        "human_decision",
                        {
                            **base,
                            **escalation,
                            "reason": "устаревший status=blocked требует конкретного решения или блокера",
                            "blocker_code": blocker_code,
                        },
                    )
                )
            continue
        processing = statement.get("processing_status")
        if not isinstance(processing, dict):
            tasks.append(("traceability", {**base, "reason": "нет processing_status"}))
            continue
        blocked_stages = [name for name, value in processing.items() if value == "blocked"]
        if blocked_stages:
            blocker_code = statement.get("blocker_code")
            if blocker_code not in BLOCKER_CODES:
                raise OperationsError(
                    f"Заблокированное утверждение {task_id} должно задавать blocker_code."
                )
            validate_access_escalation(
                blocker_code, statement.get("automatic_attempts"), f"Заблокированное утверждение {task_id}"
            )
            tasks.append(
                (
                    "human_decision",
                    {
                        **base,
                        **escalation,
                        "reason": f"заблокированы проверки: {', '.join(sorted(blocked_stages))}",
                        "blocker_code": blocker_code,
                    },
                )
            )
            continue
        if processing.get("extraction") != "complete" or processing.get("traceability") != "passed":
            tasks.append(("traceability", {**base, "reason": "извлечение или прослеживаемость не проверены"}))
            continue
        if processing.get("semantic_review") == "pending":
            tasks.append(("semantic_review", {**base, "reason": "смысловая проверка не завершена"}))
            continue
        if processing.get("semantic_review") == "failed":
            tasks.append(
                (
                    "strong_review",
                    {**base, "reason": "обычная смысловая проверка выявила спорный случай"},
                )
            )
            continue
        if processing.get("strong_review") not in {"not_required", "passed"}:
            tasks.append(("strong_review", {**base, "reason": "усиленная проверка не завершена"}))
            continue
        if processing.get("corroboration_check") != "complete":
            tasks.append(("corroboration", {**base, "reason": "сопоставление источников не завершено"}))
    return tasks


def queue_name(
    item: CorpusItem,
    normalized_names: tuple[str, ...],
) -> tuple[str, str, str | None] | None:
    if item_is_negatively_selected(item):
        return None
    stage = item.stage
    if stage == "needs_fetch":
        return "fetch", "workflow_stage=needs_fetch", None
    if stage == "indexed":
        processing_scope = item.value("processing_scope")
        if processing_scope in {"selected_fragments", "full", "full_redacted"}:
            return (
                "fetch",
                f"единица выбрана для точечного получения: processing_scope={processing_scope}",
                None,
            )
        if item.storage_strategy == "index_only":
            return None
        return (
            "content_selection",
            "проиндексированная единица ожидает содержательного отбора",
            None,
        )
    if stage == "needs_transcript":
        if has_statements(item):
            return "source_check", "утверждения уже есть, требуется сверка стадии", None
        if has_normalized_artifact(item, normalized_names):
            return "statements", "подготовленный артефакт уже есть", None
        if has_raw_transcript(item):
            return "normalize", "сырая расшифровка уже есть", None
        return "transcribe", "workflow_stage=needs_transcript", None
    if stage in {"fetched", "raw_transcribed"}:
        return "normalize", f"workflow_stage={stage}", None
    if stage == "normalized":
        return (
            "source_check",
            "утверждения уже есть, требуется сверка стадии",
            None,
        ) if has_statements(item) else (
            "statements",
            "материал нормализован, утверждения отсутствуют",
            None,
        )
    if stage == "statements_extracted":
        reason = (
            "нужно определить и записать проверку происхождения снимка"
            if item.contract_version == 2
            else "workflow_stage=statements_extracted"
        )
        return "source_check", reason, None
    if stage == "blocked":
        blocker_code = item.value("blocker_code")
        if blocker_code not in BLOCKER_CODES:
            raise OperationsError(
                f"Заблокированная единица {item.item_id} должна задавать blocker_code."
            )
        validate_access_escalation(
            blocker_code, item.value("automatic_attempts"), f"Заблокированная единица {item.item_id}"
        )
        return "human_decision", "workflow_stage=blocked", blocker_code
    if stage == "verification_assessed":
        if item.contract_version != 2:
            raise OperationsError(
                f"Единица {item.item_id} использует verification_assessed без item_contract_version: 2"
            )
        return None
    if stage == "source_checked" and item.contract_version == 2:
        raise OperationsError(
            f"Единица {item.item_id} договора версии 2 должна использовать verification_assessed."
        )
    if stage == "source_checked":
        # Старый договор не требует миграции только из-за отсутствия verification.yml.
        return None
    if stage in {"rejected", ""}:
        return None
    raise OperationsError(
        f"Единица {item.item_id} содержит неизвестную или неподдерживаемую стадию: {stage}"
    )


def empty_queues() -> dict[str, list[dict[str, str]]]:
    return {name: [] for name in QUEUE_ORDER}


def build_queues(items: list[CorpusItem], normalized_names: tuple[str, ...], root: Path) -> dict[str, list[dict[str, str]]]:
    queues = empty_queues()
    for item in items:
        statement_tasks = statement_processing_tasks(item, root)
        if statement_tasks:
            for name, task in statement_tasks:
                queues[name].append(task)
            continue
        result = queue_name(item, normalized_names)
        if result is None:
            continue
        name, reason, blocker_code = result
        relative_path = repo_relative(root, item.item_dir) if item.item_dir else ""
        task = {
            "id": item.item_id,
            "source_id": item.source_id,
            "path": relative_path,
            "title": str(item.value("title", "")),
            "reason": reason,
        }
        if blocker_code is not None:
            task["blocker_code"] = blocker_code
            action_required = item.value("action_required")
            automatic_attempts = item.value("automatic_attempts")
            if isinstance(action_required, str) and action_required:
                task["action_required"] = action_required
            if isinstance(automatic_attempts, list) and all(
                isinstance(attempt, str) and attempt for attempt in automatic_attempts
            ):
                task["automatic_attempts"] = automatic_attempts
        queues[name].append(task)
    return queues


def coverage_gap_tasks(
    corpus_root: Path, root: Path
) -> list[tuple[str, dict[str, str]]]:
    """Build coverage_gap/human_decision tasks from long-source coverage maps.

    Only sources with long_source: true and an existing source-map.yml are
    inspected. Structure units without a matching coverage.units entry, with
    a status outside the closed set, or postponed without a valid blocker
    code become coverage_gap tasks. Postponed units with a valid blocker code
    escalate to human_decision, mirroring the item.yml/statements.yml
    escalation path.
    """
    tasks: list[tuple[str, dict[str, str]]] = []
    for source in load_sources(corpus_root):
        if source.card.get("long_source") is not True:
            continue
        source_map_path = source.source_dir / "source-map.yml"
        if not source_map_path.is_file():
            continue
        data = load_yaml(source_map_path)
        if not isinstance(data, dict):
            raise OperationsError(f"source-map.yml должен быть словарём YAML: {source_map_path}")
        structure = data.get("structure")
        structure_units = structure.get("units") if isinstance(structure, dict) else None
        if not isinstance(structure_units, list):
            continue
        expected_ids = [
            unit["id"]
            for unit in structure_units
            if isinstance(unit, dict) and isinstance(unit.get("id"), str)
        ]
        coverage = data.get("coverage")
        coverage_units = coverage.get("units") if isinstance(coverage, dict) else None
        coverage_by_id: dict[str, dict[str, Any]] = {}
        if isinstance(coverage_units, list):
            for unit in coverage_units:
                if isinstance(unit, dict) and isinstance(unit.get("unit_id"), str):
                    coverage_by_id[unit["unit_id"]] = unit
        relative_map_path = repo_relative(root, source_map_path)
        for unit_id in expected_ids:
            task_id = f"{source.source_id}:{unit_id}"
            title = f"{source.source_id}: {unit_id}"
            record = coverage_by_id.get(unit_id)
            if record is None:
                tasks.append(
                    (
                        "coverage_gap",
                        {
                            "id": task_id,
                            "source_id": source.source_id,
                            "path": relative_map_path,
                            "title": title,
                            "reason": "структурная единица отсутствует в coverage.units",
                        },
                    )
                )
                continue
            status = record.get("status")
            if status not in {"extracted", "no_significant_content", "postponed"}:
                tasks.append(
                    (
                        "coverage_gap",
                        {
                            "id": task_id,
                            "source_id": source.source_id,
                            "path": relative_map_path,
                            "title": title,
                            "reason": f"недопустимый статус охвата: {status!r}",
                        },
                    )
                )
                continue
            if status != "postponed":
                continue
            blocker_code = record.get("blocker_code")
            if blocker_code not in BLOCKER_CODES:
                tasks.append(
                    (
                        "coverage_gap",
                        {
                            "id": task_id,
                            "source_id": source.source_id,
                            "path": relative_map_path,
                            "title": title,
                            "reason": "статус postponed без кода блокера из закрытого перечня",
                        },
                    )
                )
                continue
            validate_access_escalation(
                blocker_code,
                record.get("automatic_attempts"),
                f"Отложенная структурная единица {task_id}",
            )
            escalated = {
                "id": task_id,
                "source_id": source.source_id,
                "path": relative_map_path,
                "title": title,
                "reason": "структурная единица отложена с кодом блокера, требуется решение владельца",
                "blocker_code": blocker_code,
            }
            action_required = record.get("action_required")
            automatic_attempts = record.get("automatic_attempts")
            if isinstance(action_required, str) and action_required:
                escalated["action_required"] = action_required
            if isinstance(automatic_attempts, list) and all(
                isinstance(attempt, str) and attempt for attempt in automatic_attempts
            ):
                escalated["automatic_attempts"] = automatic_attempts
            tasks.append(("human_decision", escalated))
    return tasks


def build_run_queues(
    corpus_root: Path,
    normalized_names: tuple[str, ...],
    root: Path,
    completed_global_stages: set[str],
) -> dict[str, list[dict[str, str]]]:
    queues = build_queues(load_items(corpus_root), normalized_names, root)
    for name, task in coverage_gap_tasks(corpus_root, root):
        queues[name].append(task)
    for stage in GLOBAL_STAGES:
        if stage in completed_global_stages:
            continue
        queues[stage].append(
            {
                "id": f"global:{stage}",
                "source_id": "",
                "path": "",
                "title": stage,
                "reason": "обязательная глобальная стадия полного прохода не завершена",
            }
        )
    return queues


def unchecked_source_ids(index_sync: dict[str, Any] | None) -> set[str]:
    entries = index_sync.get("unchecked_sources", []) if isinstance(index_sync, dict) else []
    return {
        entry["source_id"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
    }


def defer_unchecked_source_tasks(
    queues: dict[str, list[dict[str, str]]],
    unchecked_sources: set[str] | frozenset[str],
) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, str]]]:
    """Set aside tasks that need a source not checked in this environment."""
    deferred: list[dict[str, str]] = []
    if not unchecked_sources:
        return queues, deferred
    for name in SOURCE_ACCESS_QUEUES:
        kept: list[dict[str, str]] = []
        for task in queues[name]:
            if task.get("source_id") in unchecked_sources:
                deferred.append({**task, "queue": name, "reason": "source_not_checked_in_environment"})
            else:
                kept.append(task)
        queues[name] = kept
    return queues, deferred


def available_task_count(queues: dict[str, list[dict[str, str]]]) -> int:
    return sum(len(queues[name]) for name in AUTOMATED_QUEUES)


def stage_fingerprint(queues: dict[str, list[dict[str, str]]], stage: str) -> str:
    return json.dumps(queues[stage], ensure_ascii=False, sort_keys=True)


def next_automated_queue(queues: dict[str, list[dict[str, str]]]) -> str | None:
    return next((name for name in AUTOMATED_QUEUES if queues[name]), None)


def index_paths(corpus_root: Path) -> tuple[Path, Path]:
    contract = load_yaml(corpus_root / "corpus.yml")
    indexes = contract.get("indexes") if isinstance(contract, dict) else None
    if not isinstance(indexes, dict):
        return corpus_root / "index" / "items.yml", corpus_root / "index" / "statements.yml"
    items = indexes.get("items", "index/items.yml")
    statements = indexes.get("statements", "index/statements.yml")
    if not isinstance(items, str) or not isinstance(statements, str):
        raise OperationsError("Пути indexes.items и indexes.statements должны быть строками.")
    return corpus_root / relative_path(items, "indexes.items"), corpus_root / relative_path(
        statements,
        "indexes.statements",
    )


def canonical_data(value: Any) -> Any:
    """Make YAML values safe and stable for persisted JSON snapshots."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise OperationsError(f"Не удалось нормализовать данные индекса: {exc}") from exc


def source_index_snapshot(
    corpus_root: Path,
    only: str | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Read the provider index without treating processing state as source content."""
    snapshot: dict[str, dict[str, dict[str, Any]]] = {}
    for source in load_sources(corpus_root):
        if only is not None and source.source_id != only:
            continue
        path = source.source_dir / "items.yml"
        if not path.is_file():
            continue
        data = load_yaml(path)
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        source_rows: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            if row["id"] in source_rows:
                raise OperationsError(
                    f"Источник {source.source_id} содержит повторяющийся id единицы: {row['id']}"
                )
            record = canonical_data(row)
            item_path = row.get("path")
            if isinstance(item_path, str):
                item_card_path = source.source_dir / relative_path(item_path, "path единицы") / "item.yml"
                if item_card_path.is_file():
                    item_card = load_yaml(item_card_path)
                    if isinstance(item_card, dict):
                        record["_item_card"] = canonical_data(item_card)
            source_rows[row["id"]] = record
        snapshot[source.source_id] = source_rows
    return snapshot


def source_change_policy(source: CorpusSource) -> set[str]:
    policy = source.card.get("change_policy")
    if policy is None:
        return set(DEFAULT_TECHNICAL_INDEX_FIELDS)
    if not isinstance(policy, dict):
        raise OperationsError(f"change_policy источника {source.source_id} должен быть словарём.")
    fields = policy.get("technical_fields", [])
    if not isinstance(fields, list) or not all(isinstance(field, str) and field for field in fields):
        raise OperationsError(
            f"change_policy.technical_fields источника {source.source_id} должен быть списком строк."
        )
    return set(DEFAULT_TECHNICAL_INDEX_FIELDS) | set(fields)


def flatten_values(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        flattened: dict[str, Any] = {}
        for key, child in value.items():
            key_prefix = f"{prefix}.{key}" if prefix else str(key)
            flattened.update(flatten_values(child, key_prefix))
        return flattened
    if isinstance(value, list):
        return {prefix: canonical_data(value)}
    return {prefix: canonical_data(value)}


def item_is_unpublished(record: dict[str, Any]) -> bool:
    published = record.get("published")
    if published is False:
        return True
    status = record.get("publication_status", record.get("status"))
    return isinstance(status, str) and status.lower() in REMOVED_PUBLICATION_STATUSES


def source_index_delta(
    source: CorpusSource,
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    technical_fields = source_change_policy(source)
    added: list[str] = []
    changed: list[str] = []
    unchanged: list[str] = []
    removed: list[str] = []
    technical_only: list[str] = []
    rejected: list[str] = []
    for item_id in sorted(set(before) | set(after)):
        previous = before.get(item_id)
        current = after.get(item_id)
        if current is None or item_is_unpublished(current):
            if previous is not None:
                removed.append(item_id)
                if not unit_eligibility(previous)[0]:
                    rejected.append(item_id)
            continue
        if not unit_eligibility(current)[0]:
            rejected.append(item_id)
        if previous is None:
            added.append(item_id)
            continue
        previous_flat = flatten_values(previous)
        current_flat = flatten_values(current)
        differences = {
            key
            for key in previous_flat.keys() | current_flat.keys()
            if previous_flat.get(key) != current_flat.get(key)
        }
        if not differences:
            unchanged.append(item_id)
            continue
        changed.append(item_id)
        if all(key.rsplit(".", 1)[-1] in technical_fields for key in differences):
            technical_only.append(item_id)
    return {
        "source_id": source.source_id,
        "added": added,
        "changed": changed,
        "removed": removed,
        "unchanged": unchanged,
        "technical_only": technical_only,
        "rejected": rejected,
        "counts": {
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
            "unchanged": len(unchanged),
            "technical_only": len(technical_only),
            "rejected": len(rejected),
        },
    }


def content_fingerprint(source: CorpusSource, record: dict[str, Any]) -> str:
    """Fingerprint a unit record without the technical fields of the source change policy."""
    technical_fields = source_change_policy(source)
    content = {
        key: value
        for key, value in flatten_values(record).items()
        if key.rsplit(".", 1)[-1] not in technical_fields
    }
    return sha256_bytes(json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def index_baseline_path(source: CorpusSource) -> Path:
    return source.source_dir / INDEX_BASELINE_FILE


def validate_index_baseline(data: Any, source_id: str, label: str) -> dict[str, Any]:
    """Check the portable baseline: identifiers, locators, fingerprints and dates only."""
    if not isinstance(data, dict) or data.get("contract_version") != INDEX_BASELINE_CONTRACT_VERSION:
        raise OperationsError(f"{label}: неподдерживаемый договор базы сравнения источника.")
    allowed = {"contract_version", "source_id", "checked_at", "reviewed_at", "units", "observation"}
    if not set(data) <= allowed or data.get("source_id") != source_id:
        raise OperationsError(f"{label}: база сравнения содержит лишние поля или чужой source_id.")
    for field in ("checked_at", "reviewed_at"):
        if data.get(field) is not None and not isinstance(data[field], str):
            raise OperationsError(f"{label}: {field} должен быть строкой даты.")
    units = data.get("units")
    if not isinstance(units, dict):
        raise OperationsError(f"{label}: units должен быть словарём единиц.")
    for unit_id, unit in units.items():
        if (
            not isinstance(unit_id, str)
            or not isinstance(unit, dict)
            or not set(unit) <= {"fingerprint", "eligible"}
            or not isinstance(unit.get("fingerprint"), str)
            or re.fullmatch(r"[0-9a-f]{64}", unit["fingerprint"]) is None
            or unit.get("eligible", False) is not False
        ):
            raise OperationsError(
                f"{label}: единица базы хранит только fingerprint SHA-256 и необязательный eligible: false."
            )
    observation = data.get("observation")
    if observation is not None:
        if (
            not isinstance(observation, dict)
            or set(observation) != {"scope", "units"}
            or not isinstance(observation.get("scope"), str)
            or not isinstance(observation.get("units"), dict)
        ):
            raise OperationsError(f"{label}: observation базы хранит только scope и units.")
        for unit_id, unit in observation["units"].items():
            if (
                not isinstance(unit_id, str)
                or not isinstance(unit, dict)
                or set(unit) != {"locator", "fingerprint"}
                or not isinstance(unit.get("locator"), str)
                or not isinstance(unit.get("fingerprint"), str)
                or re.fullmatch(r"[0-9a-f]{64}", unit["fingerprint"]) is None
            ):
                raise OperationsError(f"{label}: единица observation базы хранит только locator и fingerprint.")
    return canonical_data(data)


def load_index_baseline(source: CorpusSource) -> dict[str, Any] | None:
    path = index_baseline_path(source)
    if not path.is_file():
        return None
    return validate_index_baseline(load_yaml(path), source.source_id, str(path))


def portable_baseline_records(
    source: CorpusSource,
    current_records: dict[str, dict[str, Any]],
    baseline_doc: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Restore comparable records of the last reviewed state from fingerprints.

    A unit whose current content matches the reviewed fingerprint keeps its
    current record. Otherwise a stub stands in for the reviewed record, so the
    unreviewed difference appears in the delta instead of becoming the base.
    """
    records: dict[str, dict[str, Any]] = {}
    for unit_id, unit in baseline_doc["units"].items():
        current = current_records.get(unit_id)
        if current is not None and content_fingerprint(source, current) == unit["fingerprint"]:
            records[unit_id] = current
            continue
        stub: dict[str, Any] = {"id": unit_id, "_baseline_fingerprint": unit["fingerprint"]}
        if unit.get("eligible") is False:
            stub["rejected"] = True
        records[unit_id] = stub
    return canonical_data(records)


def write_index_baseline(
    source: CorpusSource,
    records: dict[str, dict[str, Any]],
    observation: dict[str, Any] | None,
    checked_at: str | None,
    reviewed_at: str | None,
) -> None:
    units: dict[str, dict[str, Any]] = {}
    for unit_id, record in sorted(records.items()):
        if isinstance(record.get("_baseline_fingerprint"), str):
            fingerprint = record["_baseline_fingerprint"]
        else:
            fingerprint = content_fingerprint(source, record)
        entry: dict[str, Any] = {"fingerprint": fingerprint}
        if not unit_eligibility(record)[0]:
            entry["eligible"] = False
        units[unit_id] = entry
    data: dict[str, Any] = {
        "contract_version": INDEX_BASELINE_CONTRACT_VERSION,
        "source_id": source.source_id,
        "checked_at": checked_at,
        "reviewed_at": reviewed_at,
        "units": units,
    }
    if isinstance(observation, dict):
        data["observation"] = {"scope": observation["scope"], "units": observation["units"]}
    dump_yaml_atomically(index_baseline_path(source), data)


def record_index_check(corpus_root: Path, source_ids: set[str], checked_at: str) -> None:
    """Move only the check date; the compared composition waits for the impact review."""
    for source in load_sources(corpus_root):
        if source.source_id not in source_ids:
            continue
        baseline_doc = load_index_baseline(source)
        if baseline_doc is None:
            continue
        baseline_doc["checked_at"] = checked_at
        dump_yaml_atomically(index_baseline_path(source), baseline_doc)


def commit_reviewed_baselines(corpus_root: Path, index_sync: dict[str, Any], reviewed_at: str) -> list[str]:
    """Shift the portable base of every source whose delta passed the impact review."""
    checked = set(index_sync.get("checked_sources", []))
    partial = {
        entry["source_id"]
        for entry in index_sync.get("partial_sources", [])
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
    }
    written: list[str] = []
    for source in load_sources(corpus_root):
        source_id = source.source_id
        if source_id not in checked and source_id not in partial:
            continue
        previous = load_index_baseline(source) or {}
        checked_at = index_sync.get("checked_at") if source_id in checked else previous.get("checked_at")
        write_index_baseline(
            source,
            index_sync.get("after", {}).get(source_id, {}),
            index_sync.get("observations", {}).get(source_id),
            checked_at,
            reviewed_at,
        )
        written.append(source_id)
    return written


def apply_portable_baselines(
    corpus_root: Path,
    baseline: dict[str, dict[str, dict[str, Any]]],
    observations: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, Any]]:
    """Start a new pass from the last reviewed state shared through the tracked layer."""
    baseline = canonical_data(baseline)
    observations = canonical_data(observations or {})
    current = source_index_snapshot(corpus_root)
    for source in load_sources(corpus_root):
        baseline_doc = load_index_baseline(source)
        if baseline_doc is None:
            continue
        baseline[source.source_id] = portable_baseline_records(
            source, current.get(source.source_id, {}), baseline_doc
        )
        if isinstance(baseline_doc.get("observation"), dict):
            observations[source.source_id] = {
                **baseline_doc["observation"],
                "complete": True,
                "evidence": ["Переносимая база сравнения источника."],
            }
    return baseline, observations


def aggregate_index_delta(deltas: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {name: 0 for name in ("added", "changed", "removed", "unchanged", "technical_only", "rejected")}
    for delta in deltas:
        for name in counts:
            counts[name] += int(delta.get("counts", {}).get(name, 0))
    return {"sources": deltas, "counts": counts}


def statement_snapshot(corpus_root: Path) -> dict[str, dict[str, Any]]:
    snapshot: dict[str, dict[str, Any]] = {}
    for item in load_items(corpus_root):
        if not item.item_dir or item_is_negatively_selected(item):
            continue
        path = item.item_dir / "statements.yml"
        if not path.is_file():
            continue
        data = load_yaml(path)
        statements = data.get("statements") if isinstance(data, dict) else None
        if not isinstance(statements, list):
            continue
        for statement in statements:
            if isinstance(statement, dict) and isinstance(statement.get("id"), str):
                snapshot[statement["id"]] = canonical_data(statement)
    return snapshot


def statement_delta(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(
        statement_id
        for statement_id in set(before) & set(after)
        if before[statement_id] != after[statement_id]
    )
    obsolete = sorted(
        statement_id
        for statement_id, statement in after.items()
        if statement.get("status") in {"obsolete", "superseded", "rejected"}
    )
    unverified = sorted(
        statement_id
        for statement_id, statement in after.items()
        if statement.get("status") in {"unverified", "candidate"}
        or (
            isinstance(statement.get("processing_status"), dict)
            and any(
                value in {"pending", "failed", "blocked"}
                for value in statement["processing_status"].values()
            )
        )
        or statement.get("evidence_strength") in {"weak", "unknown"}
    )
    return {
        "added": added,
        "changed": changed,
        "obsolete": obsolete,
        "unverified": unverified,
        "counts": {
            "added": len(added),
            "changed": len(changed),
            "obsolete": len(obsolete),
            "unverified": len(unverified),
        },
        "approximate": False,
    }


def statements_requiring_review(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[str]:
    """Return new or content-changed statements that impact findings must cover."""
    def content(statement: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in statement.items() if key not in STATEMENT_PROCESSING_FIELDS}

    return sorted(
        statement_id
        for statement_id, statement in after.items()
        if statement_id not in before or content(before[statement_id]) != content(statement)
    )


def run_statement_baseline(state: dict[str, Any] | None) -> dict[str, dict[str, Any]] | None:
    """Statement snapshot the current pass compares against until it completes."""
    if not isinstance(state, dict):
        return None
    for key in ("statement_baseline", "statement_snapshot"):
        value = state.get(key)
        if isinstance(value, dict):
            return value
    return None


def effective_transfer_policy(operations: dict[str, Any], override: str | None = None) -> str:
    if override is not None:
        if override not in TRANSFER_POLICIES:
            raise OperationsError(f"Неизвестная политика переноса: {override}")
        return override
    policy = operations.get("transfer_policy")
    if not isinstance(policy, dict):
        return "apply_now"
    mode = policy.get("mode", "apply_now")
    if mode not in TRANSFER_POLICIES:
        raise OperationsError("transfer_policy.mode должен быть apply_now или propose_only.")
    return mode


def impact_report_path(root: Path, operations: dict[str, Any]) -> Path | None:
    report = operations.get("impact_report")
    if not isinstance(report, dict) or not isinstance(report.get("path"), str):
        return None
    return resolve_inside(root, report["path"], "impact_report.path")


def impact_report_gap(root: Path, operations: dict[str, Any]) -> str:
    """Name the missing report behind a coverage refusal, so the cause is not hidden as empty findings."""
    path = impact_report_path(root, operations)
    if path is None:
        return (
            " Путь к отчёту влияния не задан: укажите impact_report.path в настройках операций,"
            " например .local/reports/impact-findings.yml. Контроллер читает находки только из этого файла."
        )
    if not path.is_file():
        return f" Отчёт влияния не найден: {repo_relative(root, path)}."
    return ""


def surface_path_contract(operations: dict[str, Any]) -> dict[str, list[str]]:
    """Read consumer-owned surface -> path mappings without guessing them."""
    mapping = operations.get("surface_paths")
    if not isinstance(mapping, dict) or not mapping:
        raise OperationsError(
            "Для переноса нужен surface_paths: проект-потребитель должен явно сопоставить поверхности с путями."
        )
    validated: dict[str, list[str]] = {}
    for surface, patterns in mapping.items():
        if surface not in ALLOWED_IMPACT_SURFACES:
            raise OperationsError(f"surface_paths содержит неизвестную поверхность: {surface!r}.")
        if not isinstance(patterns, list) or not patterns:
            raise OperationsError(f"surface_paths.{surface} должен быть непустым списком путей или шаблонов.")
        checked: list[str] = []
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern or pattern in {".", "*", "**", "/"}:
                raise OperationsError(f"surface_paths.{surface} содержит пустую или чрезмерно широкую область.")
            relative_path(pattern.replace("*", "safe"), f"surface_paths.{surface}")
            checked.append(pattern.rstrip("/"))
        validated[surface] = checked
    return validated


def path_matches_surface(path: str, patterns: list[str]) -> bool:
    candidate = PurePosixPath(path)
    return any(
        candidate.match(pattern)
        or ("*" not in pattern and (path == pattern or path.startswith(f"{pattern}/")))
        for pattern in patterns
    )


def finding_path_surfaces(
    finding: dict[str, Any], operations: dict[str, Any]
) -> dict[str, str]:
    """Make the finding -> surface -> target path chain explicit and checkable."""
    targets = finding.get("target_paths", [])
    if not targets:
        return {}
    contract = surface_path_contract(operations)
    declared = finding.get("target_surfaces")
    if declared is None and len(finding["affected_surfaces"]) == 1:
        declared = {path: finding["affected_surfaces"][0] for path in targets}
    if not isinstance(declared, dict) or set(declared) != set(targets):
        raise OperationsError(
            f"Находка {finding['id']} должна однозначно сопоставить каждый target_path с affected_surface."
        )
    result: dict[str, str] = {}
    for path, surface in declared.items():
        if not isinstance(surface, str) or surface not in finding["affected_surfaces"]:
            raise OperationsError(f"Находка {finding['id']} содержит target_path без объявленной поверхности.")
        relative_path(path, f"target_paths находки {finding['id']}")
        if not path_matches_surface(path, contract.get(surface, [])):
            raise OperationsError(
                f"target_path {path} находки {finding['id']} не разрешён поверхностью {surface}."
            )
        result[path] = surface
    return result


def validate_finding_source_units(
    corpus_root: Path,
    finding: dict[str, Any],
    index_sync: dict[str, Any] | None,
) -> None:
    """Apply the same eligibility gate to impact, proposals and product changes."""
    delta = finding.get("source_delta")
    if (
        not isinstance(delta, dict)
        or not isinstance(delta.get("source_id"), str)
        or not isinstance(delta.get("categories"), list)
        or not delta["categories"]
        or not all(isinstance(value, str) for value in delta["categories"])
        or not isinstance(delta.get("unit_ids"), list)
        or not delta["unit_ids"]
        or not all(isinstance(value, str) and value for value in delta["unit_ids"])
    ):
        raise OperationsError(f"Находка {finding['id']} должна ссылаться на устойчивые unit_ids текущей дельты.")
    source_delta = next(
        (
            entry for entry in (index_sync or {}).get("delta", {}).get("sources", [])
            if isinstance(entry, dict) and entry.get("source_id") == delta["source_id"]
        ),
        None,
    )
    if source_delta is None:
        raise OperationsError(f"Находка {finding['id']} не связана с дельтой источника.")
    if finding.get("source") != delta["source_id"]:
        raise OperationsError(f"Источник находки {finding['id']} не совпадает с source_delta.source_id.")
    categories = ("added", "changed", "removed", "unchanged", "technical_only")
    if not set(delta["categories"]) <= set(categories):
        raise OperationsError(f"Находка {finding['id']} содержит неизвестную категорию дельты.")
    category_ids = {
        unit_id for category in delta["categories"]
        for unit_id in source_delta.get(category, []) if isinstance(unit_id, str)
    }
    if mismatched := sorted(set(delta["unit_ids"]) - category_ids):
        details = []
        for unit_id in mismatched:
            actual = ", ".join(category for category in categories if unit_id in source_delta.get(category, []))
            details.append(f"{unit_id}: {actual or 'нет в дельте'}")
        raise OperationsError(
            f"Находка {finding['id']} не соответствует текущей дельте источника {delta['source_id']}. "
            f"Указаны категории {', '.join(delta['categories'])}. Ожидается: {', '.join(details)}."
        )
    sync = index_sync or {}
    observation = sync.get("observations", {}).get(delta["source_id"], {})
    current = observation.get("units", sync.get("after", {}).get(delta["source_id"], {}))
    local = source_index_snapshot(corpus_root).get(delta["source_id"], {})
    previous_observation = sync.get("baseline_observations", {}).get(delta["source_id"], {})
    previous = previous_observation.get("units", sync.get("baseline", {}).get(delta["source_id"], {}))
    for unit_id in delta["unit_ids"]:
        record = current.get(unit_id, previous.get(unit_id) if unit_id in source_delta.get("removed", []) else None)
        eligible, reason = unit_eligibility(local.get(unit_id, record))
        if not eligible:
            raise OperationsError(
                f"Находка {finding['id']} использует недопустимую единицу {unit_id}: {reason}."
            )


def validate_impact_findings(
    root: Path,
    corpus_root: Path,
    operations: dict[str, Any],
    findings: list[dict[str, Any]],
    index_sync: dict[str, Any] | None,
    *,
    require_coverage: bool = True,
    statement_baseline: dict[str, dict[str, Any]] | None = None,
) -> None:
    for finding in findings:
        validate_finding_source_units(corpus_root, finding, index_sync)
        if finding["status"] in {"apply_now", "owner_decision"}:
            try:
                finding["path_surfaces"] = finding_path_surfaces(finding, operations)
            except OperationsError as exc:
                # A proposal remains useful when a consumer has not yet mapped a
                # product surface.  It is deliberately not made eligible for a
                # later apply: the missing mapping is part of its evidence.
                if (
                    effective_transfer_policy(operations) == "propose_only"
                    and finding["status"] == "apply_now"
                ):
                    finding["path_surfaces"] = {}
                    finding["apply_status"] = "needs_configuration"
                    finding["configuration_gap"] = str(exc)
                else:
                    raise
    if require_coverage:
        covered: dict[str, set[str]] = {}
        for finding in findings:
            delta = finding["source_delta"]
            covered.setdefault(delta["source_id"], set()).update(delta["unit_ids"])
        for delta in (index_sync or {}).get("delta", {}).get("sources", []):
            required = set(delta.get("added", [])) | set(delta.get("changed", [])) | set(delta.get("removed", []))
            required -= set(delta.get("technical_only", [])) | set(delta.get("rejected", []))
            missing = required - covered.get(delta["source_id"], set())
            if missing:
                raise OperationsError(
                    f"Анализ влияния не покрывает изменения {delta['source_id']}: {', '.join(sorted(missing))}."
                    + impact_report_gap(root, operations)
                )
    referenced = {
        statement_id for finding in findings for statement_id in finding.get("statements", [])
    }
    if not referenced and not (require_coverage and statement_baseline is not None):
        return
    current_statements = statement_snapshot(corpus_root)
    unknown = referenced - set(current_statements) - set(statement_baseline or {})
    if unknown:
        raise OperationsError(
            "Отчёт влияния ссылается на неизвестные утверждения: " + ", ".join(sorted(unknown))
        )
    if require_coverage and statement_baseline is not None:
        missing_statements = set(statements_requiring_review(statement_baseline, current_statements)) - referenced
        if missing_statements:
            raise OperationsError(
                "Анализ влияния не покрывает утверждения дельты: "
                + ", ".join(sorted(missing_statements))
                + ". Каждое новое или изменённое утверждение должно войти в statements хотя бы одной находки."
                + impact_report_gap(root, operations)
            )


def impact_review_digest(root: Path, corpus_root: Path, operations: dict[str, Any], index_sync: dict[str, Any] | None) -> str:
    """Bind a review to its source inputs and report, without a second coverage registry."""
    sync = index_sync or {}
    report = impact_report_path(root, operations)
    def source_content(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: source_content(child) for key, child in value.items() if key not in PROCESSING_INDEX_FIELDS}
        if isinstance(value, list):
            return [source_content(child) for child in value]
        return value
    return snapshot_digest({
        "baseline": source_content(sync.get("baseline")),
        "after": source_content(source_index_snapshot(corpus_root)),
        "locators": {source.source_id: source.locator for source in load_sources(corpus_root)},
        "baseline_observations": {key: {"scope": value["scope"], "units": value["units"]}
                                  for key, value in sync.get("baseline_observations", {}).items()},
        "observations": {key: {"scope": value["scope"], "units": value["units"]}
                         for key, value in sync.get("observations", {}).items()},
        "report": file_content_digest(report) if report is not None and report.is_file() else None,
    })


def check_impact_review(root: Path, corpus_root: Path, operations: dict[str, Any],
                        index_sync: dict[str, Any] | None,
                        statement_baseline: dict[str, dict[str, Any]] | None = None) -> str:
    findings = load_impact_findings(root, operations)
    validate_impact_findings(
        root, corpus_root, operations, findings, index_sync, statement_baseline=statement_baseline
    )
    return impact_review_digest(root, corpus_root, operations, index_sync)


def normalize_impact_finding(finding: dict[str, Any]) -> dict[str, Any]:
    status = finding.get("status")
    if status not in {"apply_now", "owner_decision", "no_change"}:
        raise OperationsError(f"Отчёт влияния содержит неизвестный статус находки: {status!r}.")
    source = finding.get("source") or finding.get("source_id")
    basis = finding.get("basis") or finding.get("evidence")
    surfaces = finding.get("affected_surfaces", finding.get("surfaces", []))
    if isinstance(surfaces, str):
        surfaces = [surfaces]
    if not isinstance(surfaces, list) or not all(isinstance(surface, str) and surface for surface in surfaces):
        raise OperationsError("Каждая находка влияния должна задавать список affected_surfaces.")
    unknown_surfaces = set(surfaces) - ALLOWED_IMPACT_SURFACES
    if unknown_surfaces:
        raise OperationsError(
            "Отчёт влияния содержит неизвестные поверхности: " + ", ".join(sorted(unknown_surfaces))
        )
    normalized = {
        "id": finding.get("id", finding.get("finding_id", "")),
        "status": status,
        "basis": basis,
        "source": source,
        "affected_surfaces": surfaces,
        "expected_result": finding.get("expected_result", ""),
        "recommended_change": finding.get("recommended_change", finding.get("recommendation", "")),
        "decision_required": finding.get("decision_required", finding.get("question", "")),
        "no_change_reason": finding.get("no_change_reason", finding.get("reason", "")),
        "statements": finding.get("statements", []),
        "source_delta": finding.get("source_delta"),
        "target_paths": finding.get("target_paths", finding.get("expected_paths", [])),
        "target_surfaces": finding.get("target_surfaces"),
        "expected_hashes": finding.get("expected_hashes", {}),
        "change_set": finding.get("change_set"),
    }
    if not all(
        isinstance(normalized[field], str) and normalized[field].strip()
        for field in ("basis", "source")
    ):
        raise OperationsError("Каждая находка должна содержать отдельные source и basis.")
    if not isinstance(normalized["statements"], list) or not all(
        isinstance(statement_id, str) and statement_id.strip() for statement_id in normalized["statements"]
    ):
        raise OperationsError("Поле statements находки должно быть списком идентификаторов утверждений.")
    if status == "apply_now" and not all(
        isinstance(normalized[field], str) and normalized[field].strip()
        for field in ("expected_result", "recommended_change")
    ):
        raise OperationsError("Находка apply_now должна содержать expected_result и recommended_change.")
    if status == "owner_decision" and not (
        isinstance(normalized["decision_required"], str) and normalized["decision_required"].strip()
    ):
        raise OperationsError("Находка owner_decision должна содержать decision_required или question.")
    if status == "no_change":
        if not all(
            isinstance(normalized[field], str) and normalized[field].strip()
            for field in ("no_change_reason",)
        ):
            raise OperationsError(
                "Находка no_change должна содержать конкретную причину отсутствия изменения."
            )
        if not surfaces:
            raise OperationsError("Находка no_change должна содержать затронутую поверхность.")
    delta = normalized["source_delta"]
    if status in {"apply_now", "owner_decision", "no_change"}:
        if (
            not isinstance(delta, dict)
            or not isinstance(delta.get("source_id"), str)
            or not isinstance(delta.get("categories"), list)
            or not delta["categories"]
            or not isinstance(delta.get("unit_ids"), list)
            or not delta["unit_ids"]
            or not all(isinstance(item, str) and item for item in delta["unit_ids"])
        ):
            raise OperationsError(
                "Каждая находка должна связать source_delta с устойчивыми unit_ids текущей дельты."
            )
    if status == "apply_now":
        targets = normalized["target_paths"]
        hashes = normalized["expected_hashes"]
        if (
            not isinstance(delta, dict)
            or not isinstance(delta.get("source_id"), str)
            or not isinstance(delta.get("categories"), list)
            or not delta["categories"]
            or not isinstance(delta.get("unit_ids"), list)
            or not delta["unit_ids"]
            or not all(isinstance(item, str) and item for item in delta["unit_ids"])
            or not isinstance(targets, list)
            or not targets
            or not all(isinstance(path, str) and path for path in targets)
            or not isinstance(hashes, dict)
            or not all(isinstance(path, str) and isinstance(value, str) and value for path, value in hashes.items())
        ):
            raise OperationsError(
                "Находка apply_now должна связать source_delta с unit_ids и target_paths; "
                "expected_hashes нужны для идемпотентного результата."
            )
    if not isinstance(normalized["id"], str) or not normalized["id"]:
        raise OperationsError("Каждая находка влияния должна содержать непустой id.")
    return normalized


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def controlled_path_parts(raw_path: str, label: str) -> tuple[str, ...]:
    """Validate a path before any filesystem call can resolve a link."""
    path = relative_path(raw_path, label)
    if not path.parts or path.parts == (".",):
        raise OperationsError(f"{label} не должен указывать на корень проекта.")
    return path.parts


def safe_parent_fd(root: Path, raw_path: str, label: str) -> tuple[int, str]:
    """Open the parent through directory descriptors without following links."""
    parts = controlled_path_parts(raw_path, label)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(root, flags)
    except OSError as exc:
        raise OperationsError(f"Невозможно безопасно открыть корень проекта: {exc}") from exc
    try:
        for component in parts[:-1]:
            try:
                child = os.open(component, flags, dir_fd=descriptor)
            except OSError as exc:
                raise OperationsError(
                    f"{label} содержит отсутствующий или символьный компонент пути: {raw_path}"
                ) from exc
            os.close(descriptor)
            descriptor = child
        return descriptor, parts[-1]
    except Exception:
        os.close(descriptor)
        raise


def safe_file_bytes(root: Path, raw_path: str, label: str) -> bytes | None:
    parent_fd, leaf = safe_parent_fd(root, raw_path, label)
    try:
        try:
            descriptor = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise OperationsError(f"{label} нельзя безопасно прочитать: {raw_path}") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise OperationsError(f"{label} не является отдельным обычным файлом: {raw_path}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def safe_replace_bytes(root: Path, raw_path: str, data: bytes, label: str) -> None:
    """Atomically replace one regular file, never dereferencing a symlink."""
    parent_fd, leaf = safe_parent_fd(root, raw_path, label)
    temporary = f".kc-apply-{uuid.uuid4().hex}.tmp"
    try:
        existing = safe_file_bytes(root, raw_path, label)
        # ``safe_file_bytes`` has checked a pre-existing final entry.  The
        # descriptor walk above is repeated for the write so a temporary link
        # replacement cannot redirect the actual output.
        _ = existing
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        try:
            offset = 0
            while offset < len(data):
                offset += os.write(descriptor, data[offset:])
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    except Exception:
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(parent_fd)


def safe_delete_file(root: Path, raw_path: str, label: str) -> None:
    if safe_file_bytes(root, raw_path, label) is None:
        raise OperationsError(f"{label} не найден для удаления: {raw_path}")
    parent_fd, leaf = safe_parent_fd(root, raw_path, label)
    try:
        os.unlink(leaf, dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def normalize_change_set(finding: dict[str, Any]) -> list[dict[str, Any]]:
    change_set = finding.get("change_set")
    if not isinstance(change_set, list) or not change_set:
        raise OperationsError(
            f"Находка {finding['id']} должна содержать непустой декларативный change_set; "
            "командный исполнитель apply_now небезопасен."
        )
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, operation in enumerate(change_set, start=1):
        if not isinstance(operation, dict):
            raise OperationsError(f"change_set находки {finding['id']} содержит несловари.")
        kind = operation.get("op")
        path = operation.get("path")
        before_hash = operation.get("before_sha256")
        after_hash = operation.get("after_sha256")
        if kind not in {"create", "update", "delete"} or not isinstance(path, str):
            raise OperationsError(f"change_set #{position} находки {finding['id']} имеет неверную операцию или путь.")
        controlled_path_parts(path, f"change_set #{position}")
        if path in seen or path not in finding["target_paths"]:
            raise OperationsError(f"change_set находки {finding['id']} содержит неразрешённый или повторный путь: {path}")
        seen.add(path)
        if not isinstance(before_hash, str) or not before_hash:
            raise OperationsError(f"change_set #{position} должен задавать before_sha256.")
        content: bytes | None = None
        if kind == "delete":
            if after_hash != "absent" or "content_base64" in operation:
                raise OperationsError(f"delete в change_set #{position} должен задавать after_sha256: absent.")
        else:
            encoded = operation.get("content_base64")
            if not isinstance(encoded, str) or not isinstance(after_hash, str) or not after_hash:
                raise OperationsError(f"change_set #{position} должен задавать content_base64 и after_sha256.")
            try:
                content = base64.b64decode(encoded.encode("ascii"), validate=True)
            except (UnicodeEncodeError, ValueError) as exc:
                raise OperationsError(f"change_set #{position} содержит недопустимый content_base64.") from exc
            if sha256_bytes(content) != after_hash:
                raise OperationsError(f"change_set #{position} не совпадает с after_sha256.")
        if kind == "create" and before_hash != "absent":
            raise OperationsError(f"create в change_set #{position} должен ожидать отсутствующий файл.")
        if kind in {"update", "delete"} and before_hash == "absent":
            raise OperationsError(f"{kind} в change_set #{position} не может ожидать отсутствующий файл.")
        normalized.append({"op": kind, "path": path, "before_sha256": before_hash, "after_sha256": after_hash, "content": content})
    if seen != set(finding["target_paths"]):
        raise OperationsError(f"change_set находки {finding['id']} обязан покрывать каждый target_path ровно один раз.")
    return normalized


def apply_controlled_change_sets(root: Path, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply checked bytes transactionally; shell commands never enter this path."""
    operations = [
        (finding, operation)
        for finding in findings if finding["status"] == "apply_now"
        for operation in normalize_change_set(finding)
    ]
    before_files = git_file_fingerprints(root)
    backups: list[tuple[str, bytes | None]] = []
    try:
        for finding, operation in operations:
            actual = safe_file_bytes(root, operation["path"], f"change_set находки {finding['id']}")
            actual_hash = "absent" if actual is None else sha256_bytes(actual)
            if actual_hash != operation["before_sha256"]:
                raise OperationsError(f"change_set находки {finding['id']} не совпал с before_sha256: {operation['path']}")
            backups.append((operation["path"], actual))
        for finding, operation in operations:
            if operation["op"] == "delete":
                safe_delete_file(root, operation["path"], f"change_set находки {finding['id']}")
            else:
                safe_replace_bytes(root, operation["path"], operation["content"], f"change_set находки {finding['id']}")
            actual = safe_file_bytes(root, operation["path"], f"change_set находки {finding['id']}")
            actual_hash = "absent" if actual is None else sha256_bytes(actual)
            if actual_hash != operation["after_sha256"]:
                raise OperationsError(f"change_set находки {finding['id']} не совпал с after_sha256: {operation['path']}")
        after_files = git_file_fingerprints(root)
        declared = {operation["path"] for _, operation in operations}
        unexpected = changed_fingerprint_paths(before_files, after_files) - declared
        if unexpected:
            raise OperationsError("Контролируемый apply изменил файлы вне change_set: " + ", ".join(sorted(unexpected)))
    except Exception:
        for path, original in reversed(backups):
            try:
                if original is None:
                    if safe_file_bytes(root, path, "rollback") is not None:
                        safe_delete_file(root, path, "rollback")
                else:
                    safe_replace_bytes(root, path, original, "rollback")
            except Exception:
                # The original exception remains the primary diagnostic.  A
                # second inability to restore is still surfaced by the caller
                # through the preserved failing run state.
                pass
        raise
    evidence: list[dict[str, Any]] = []
    for finding in findings:
        if finding["status"] == "apply_now":
            evidence.append({
                "finding_id": finding["id"],
                "source_delta": finding["source_delta"],
                "target_paths": list(finding["target_paths"]),
                "path_surfaces": finding["path_surfaces"],
                "changed_paths": list(finding["target_paths"]),
                "executor": "controlled_change_set",
            })
    return evidence


def load_impact_findings(root: Path, operations: dict[str, Any], *, required: bool = False) -> list[dict[str, Any]]:
    path = impact_report_path(root, operations)
    if path is None:
        if required:
            raise OperationsError("Для режима propose_only нужен impact_report.path в локальном слое.")
        return []
    if not path.is_file():
        if required:
            raise OperationsError(f"Отчёт влияния не найден: {repo_relative(root, path)}")
        return []
    data = load_yaml(path)
    findings = data.get("findings") if isinstance(data, dict) else data
    if not isinstance(findings, list) or not all(isinstance(finding, dict) for finding in findings):
        raise OperationsError("Отчёт влияния должен содержать список findings.")
    normalized = [normalize_impact_finding(finding) for finding in findings]
    ids = [finding["id"] for finding in normalized]
    if len(ids) != len(set(ids)):
        raise OperationsError("Отчёт влияния содержит дублирующиеся id находок.")
    return normalized


def validate_apply_findings(
    root: Path,
    corpus_root: Path,
    findings: list[dict[str, Any]],
    index_sync: dict[str, Any] | None,
    before: dict[str, str],
    after: dict[str, str],
    command_results: list[CommandResult],
    operations: dict[str, Any],
) -> list[dict[str, Any]]:
    # Re-check after the command: an executor must not turn its own basis into
    # rejected/irrelevant state between the proposal and the product diff.
    for finding in findings:
        validate_finding_source_units(corpus_root, finding, index_sync)
    changed_paths = {
        path
        for result in command_results
        for path in result.changed_paths
    }
    deltas = (index_sync or {}).get("delta", {}).get("sources", [])
    delta_by_source = {
        entry.get("source_id"): entry
        for entry in deltas
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
    }
    evidence: list[dict[str, Any]] = []
    declared_paths = {
        path for finding in findings if finding["status"] == "apply_now"
        for path in finding["target_paths"]
    }
    actual_paths = changed_fingerprint_paths(before, after)
    if not actual_paths <= declared_paths:
        unexpected = ", ".join(sorted(actual_paths - declared_paths))
        raise OperationsError(f"apply_now изменил незаявленные файлы: {unexpected}")
    for finding in findings:
        if finding["status"] != "apply_now":
            continue
        delta = finding["source_delta"]
        source_delta = delta_by_source.get(delta["source_id"])
        if source_delta is None:
            raise OperationsError(f"Находка {finding['id']} не связана с дельтой источника.")
        category_ids = {
            item_id
            for category in delta["categories"]
            for item_id in source_delta.get(category, [])
        }
        if not set(delta["unit_ids"]) <= category_ids:
            raise OperationsError(f"Находка {finding['id']} ссылается на единицы вне текущей дельты источника.")
        path_surfaces = finding_path_surfaces(finding, operations)
        changed: list[str] = []
        preexisting: list[str] = []
        for raw_path in finding["target_paths"]:
            target = resolve_inside(root, raw_path, f"target_paths находки {finding['id']}")
            relative = repo_relative(root, target)
            if relative in changed_paths and target.is_file():
                changed.append(relative)
                continue
            expected_hash = finding["expected_hashes"].get(raw_path)
            if expected_hash and target.is_file() and file_content_digest(target) == expected_hash:
                preexisting.append(relative)
                continue
            raise OperationsError(
                f"Находка {finding['id']} не получила требуемый результат: {raw_path} "
                "не изменён и не подтверждён существовавшим состоянием."
            )
        evidence.append(
            {
                "finding_id": finding["id"],
                "source_delta": delta,
                "target_paths": list(finding["target_paths"]),
                "path_surfaces": path_surfaces,
                "changed_paths": changed,
                "preexisting_paths": preexisting,
            }
        )
    return evidence


def owner_unit_entries(index_sync: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Enumerate exactly the unit memberships from which summary counters derive."""
    entries: list[dict[str, Any]] = []
    sync = index_sync or {}
    before = sync.get("baseline", {}) if isinstance(sync.get("baseline"), dict) else {}
    after = sync.get("after", {}) if isinstance(sync.get("after"), dict) else {}
    for delta in sync.get("delta", {}).get("sources", []):
        if not isinstance(delta, dict) or not isinstance(delta.get("source_id"), str):
            continue
        source_id = delta["source_id"]
        for category in ("added", "changed", "removed", "unchanged", "technical_only", "rejected"):
            for unit_id in delta.get(category, []):
                record = (after.get(source_id, {}).get(unit_id)
                          or sync.get("observations", {}).get(source_id, {}).get("units", {}).get(unit_id)
                          or before.get(source_id, {}).get(unit_id)
                          or sync.get("baseline_observations", {}).get(source_id, {}).get("units", {}).get(unit_id) or {})
                eligible, classification = unit_eligibility(record)
                entries.append(
                    {
                        "id": unit_id,
                        "title": str(record.get("title", "")),
                        "source_id": source_id,
                        "category": category,
                        "classification": classification if not eligible else "eligible",
                    }
                )
    return entries


def build_owner_summary(
    root: Path,
    corpus_root: Path,
    result: PipelineResult,
    index_sync: dict[str, Any] | None,
    statement_counts: dict[str, Any],
    statement_snapshot_after: dict[str, dict[str, Any]],
    operations: dict[str, Any],
    transfer_policy: str,
    operational_check: OperationalCheckResult | None,
    source_quality: dict[str, Any],
    statement_baseline: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    findings = []
    if "impact_audit" in result.completed_global_stages:
        findings = load_impact_findings(root, operations, required=False)
        validate_impact_findings(
            root, corpus_root, operations, findings, index_sync,
            statement_baseline=statement_baseline,
        )
    if result.status in {"completed", "environment_limited"} and index_sync is not None:
        if index_sync.get("impact_review_hash") != impact_review_digest(root, corpus_root, operations, index_sync):
            raise OperationsError("Основания или отчёт анализа влияния изменились после проверки.")
    unit_entries = owner_unit_entries(index_sync)
    index_counts = {
        category: sum(entry["category"] == category for entry in unit_entries)
        for category in ("added", "changed", "removed", "unchanged", "technical_only", "rejected")
    }
    significant = [
        finding for finding in findings if finding["status"] in {"apply_now", "owner_decision"}
    ]
    proposed = [finding for finding in findings if finding["status"] == "apply_now"] if transfer_policy == "propose_only" else []
    applied_ids = {
        evidence.get("finding_id")
        for evidence in result.transfer_evidence
        if isinstance(evidence, dict)
    }
    applied = [
        finding
        for finding in findings
        if transfer_policy == "apply_now"
        and finding["status"] == "apply_now"
        and finding["id"] in applied_ids
    ]
    no_change = [
        {
            "id": finding["id"],
            "source": finding["source"],
            "basis": finding["basis"],
            "affected_surfaces": finding["affected_surfaces"],
            "reason": finding["no_change_reason"],
            "statements": finding["statements"],
        }
        for finding in findings
        if finding["status"] == "no_change"
    ]
    owner_decisions = [
        {
            "id": finding["id"],
            "decision": finding["decision_required"],
            "basis": finding["basis"],
            "source": finding["source"],
            "affected_surfaces": finding["affected_surfaces"],
        }
        for finding in findings
        if finding["status"] == "owner_decision"
    ]
    surfaces = sorted({surface for finding in significant for surface in finding["affected_surfaces"]})
    blockers: list[dict[str, Any]] = []
    if operational_check is not None:
        blockers.extend(operational_check.blockers)
        blockers.extend({"kind": "contract_error", "message": error} for error in operational_check.contract_errors)
    blockers.extend(
        {"kind": "queue", "queue": entry.get("queue"), "reason": entry.get("reason")}
        for entry in result.resource_waiting
    )
    if result.status == "failed" and result.reason_code == "execution_contract_error":
        blockers.append({"kind": "execution_contract", "message": result.message})
    limitations: list[dict[str, Any]] = []
    unchecked_sources: list[dict[str, Any]] = []
    if isinstance(index_sync, dict) and index_sync.get("status") != "completed":
        last_checked = {
            source.source_id: (load_index_baseline(source) or {}).get("checked_at")
            for source in load_sources(corpus_root)
        }
        for entry in index_sync.get("incomplete_sources", []):
            if not isinstance(entry, dict):
                continue
            limitation = {
                "kind": "index_refresh",
                "source_id": entry.get("source_id"),
                "reason": entry.get("reason"),
                "limitation_kind": entry.get("kind"),
                "last_checked_at": last_checked.get(entry.get("source_id")),
            }
            limitations.append(limitation)
            unchecked_sources.append(limitation)
    available_tail = available_task_count(result.queues)
    if available_tail:
        limitations.append(
            {
                "kind": "available_queue",
                "count": available_tail,
                "reason": "Доступный хвост сохранён в очередях прохода.",
            }
        )
    if result.status != "completed" and not limitations:
        limitations.append({"kind": "run_state", "reason": result.message})
    notable_statement_ids = set(statement_counts.get("added", [])) | set(statement_counts.get("changed", []))
    statement_entries = [
        {
            "id": statement_id,
            "text": str(statement_snapshot_after[statement_id].get("text", "")),
            "source_id": statement_snapshot_after[statement_id].get("source_id"),
            "item_id": statement_snapshot_after[statement_id].get("item_id"),
            "artifact": statement_snapshot_after[statement_id].get("artifact"),
        }
        for statement_id in sorted(notable_statement_ids)
        if statement_id in statement_snapshot_after
    ]
    summary = {
        "run_id": None,
        "status": result.status,
        "reason_code": result.reason_code,
        "transfer_policy": transfer_policy,
        "sources_checked": int((index_sync or {}).get("sources_checked", 0)),
        "sources_total": int((index_sync or {}).get("sources_total", 0)),
        "source_count_approximate": False,
        "unit_counts_are_unique_ids": False,
        "primary_unit_categories": ["added", "changed", "removed", "unchanged"],
        "additional_unit_dimensions": {
            "rejected": int(index_counts.get("rejected", 0)),
            "technical_only": int(index_counts.get("technical_only", 0)),
        },
        "technical_only_is_subset_of_changed": True,
        "units": {
            name: int(index_counts.get(name, 0))
            for name in ("added", "changed", "removed", "unchanged")
        },
        "technical_only_units": int(index_counts.get("technical_only", 0)),
        "unit_entries": unit_entries,
        "no_change_findings": no_change,
        "statements": statement_counts,
        "statement_entries": statement_entries,
        "significant_changes": significant,
        "affected_surfaces": surfaces,
        "applied_changes": applied,
        "unapplied_changes": [
            finding
            for finding in findings
            if transfer_policy == "apply_now"
            and finding["status"] == "apply_now"
            and finding["id"] not in applied_ids
        ],
        "proposed_changes": proposed,
        "owner_decisions": owner_decisions,
        "transfer_evidence": list(result.transfer_evidence),
        "executors": sorted({entry.executor for entry in result.command_results}),
        "source_quality": source_quality,
        "blockers": blockers,
        "limitations": limitations,
        "unchecked_sources": unchecked_sources,
        "unchecked_sources_rule": (
            "Для непроверенного источника нет вывода ни об изменении, ни об отсутствии изменений; "
            "его прежние утверждения остаются в силе."
        ),
        "model_evals": {"status": "not_configured", "residual_risk": "Модельные evals не запускались без настроенных моделей."},
    }
    if result.status == "completed" and not proposed and not applied and not owner_decisions and not significant and not no_change:
        summary["no_change_reason"] = "В отчёте влияния нет находок; техническая дельта индекса не является рекомендацией."
    return summary


def source_quality_result(root: Path, operations: dict[str, Any]) -> dict[str, Any]:
    """Run consumer-owned quality policy once and preserve its exact result.

    This is deliberately an advisory gate: policy decides whether a degraded
    area blocks a consumer's completion, while the owner always sees the same
    structured matrix from which summary counts and recommendations are read.
    """
    config = operations.get("source_quality")
    if not isinstance(config, dict):
        return {
            "status": "not_configured",
            "recommendation": "Настройте source_quality.policy, sources и events в operations.yml.",
            "coverage": [], "events": [], "recommendations": [],
        }
    required = ("policy", "sources", "events")
    if not all(isinstance(config.get(key), str) and config[key] for key in required):
        return {
            "status": "not_configured",
            "recommendation": "Укажите source_quality.policy, sources и events в operations.yml.",
            "coverage": [], "events": [], "recommendations": [],
        }
    paths = {key: resolve_inside(root, config[key], f"source_quality.{key}") for key in required}
    missing = [key for key, path in paths.items() if not path.is_file()]
    if missing:
        return {
            "status": "missing", "missing_inputs": missing,
            "recommendation": "Добавьте отсутствующие входы source-quality policy.",
            "coverage": [], "events": [], "recommendations": [],
        }
    checker = Path(__file__).resolve().parents[2] / "kc-inventory" / "scripts" / "check-source-quality.py"
    command = [sys.executable, str(checker), "--policy", str(paths["policy"]), "--sources", str(paths["sources"]), "--events", str(paths["events"])]
    if isinstance(config.get("today"), str):
        command.extend(["--today", config["today"]])
    completed = subprocess.run(command, cwd=root, text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return {"status": "missing", "message": completed.stderr.strip() or "source-quality checker did not return JSON", "coverage": [], "events": [], "recommendations": []}
    if completed.returncode == 2:
        return {"status": "missing", "message": result.get("message", "invalid policy"), "coverage": [], "events": [], "recommendations": []}
    coverage = result.get("coverage", []) if isinstance(result.get("coverage"), list) else []
    problems = {problem for row in coverage if isinstance(row, dict) for problem in row.get("problems", []) if isinstance(problem, str)}
    status = "healthy" if result.get("healthy") else ("stale" if "stale_source" in problems else "degraded")
    return {**result, "status": status}


def index_rebuild_transaction_path(root: Path) -> Path:
    return root / ".local" / "state" / "index-rebuild.json"


def write_json_atomically(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temporary_path = Path(stream.name)
    try:
        os.replace(temporary_path, path)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


def recover_index_rebuild(root: Path) -> None:
    transaction_path = index_rebuild_transaction_path(root)
    if not transaction_path.is_file():
        return
    try:
        transaction = json.loads(transaction_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperationsError(f"Не удалось прочитать транзакцию пересборки индекса: {exc}") from exc
    if not isinstance(transaction, dict) or transaction.get("contract_version") != 1:
        raise OperationsError("Транзакция пересборки индекса имеет неподдерживаемый договор.")
    entries = transaction.get("entries")
    if not isinstance(entries, list) or not entries:
        raise OperationsError("Транзакция пересборки индекса не содержит производных файлов.")
    for entry in entries:
        if not isinstance(entry, dict) or not all(isinstance(entry.get(key), str) for key in ("target", "temporary", "sha256")):
            raise OperationsError("Транзакция пересборки индекса содержит неполную запись.")
        target = resolve_inside(root, entry["target"], "Целевой путь транзакции индекса")
        temporary = resolve_inside(root, entry["temporary"], "Временный путь транзакции индекса")
        expected = entry["sha256"]
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
            temporary.unlink(missing_ok=True)
            continue
        if not temporary.is_file():
            raise OperationsError(
                f"Нельзя восстановить пересборку индекса: отсутствуют {entry['target']} и временный результат."
            )
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != expected:
            raise OperationsError(f"Временный результат пересборки индекса повреждён: {entry['temporary']}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temporary, target)
    transaction_path.unlink(missing_ok=True)


def rebuild_indexes(corpus_root: Path, root: Path) -> tuple[int, int]:
    """Rebuild both derived indexes through a recoverable commit transaction."""
    recover_index_rebuild(root)
    item_rows: list[dict[str, Any]] = []
    statement_rows: list[dict[str, Any]] = []
    seen_item_ids: set[str] = set()
    seen_statement_ids: set[str] = set()
    for item in load_items(corpus_root):
        item_id = item.index_item.get("id")
        if not isinstance(item_id, str):
            raise OperationsError("В индексе источника найдена единица без строкового id.")
        if item_id in seen_item_ids:
            raise OperationsError(f"Повторяющийся id единицы: {item_id}")
        seen_item_ids.add(item_id)
        path = repo_relative(corpus_root, item.item_dir) if item.item_dir else None
        item_rows.append(
            {
                "id": item_id,
                "source_id": item.source_id,
                "path": path,
                "title": item.index_item.get("title"),
                "date_published": item.index_item.get("date_published"),
                "workflow_stage": item.index_item.get("workflow_stage"),
                "access": item.index_item.get("access"),
            }
        )
        if item_is_negatively_selected(item) or not item.item_dir or not (item.item_dir / "statements.yml").is_file():
            continue
        data = load_yaml(item.item_dir / "statements.yml")
        statements = data.get("statements") if isinstance(data, dict) else None
        if not isinstance(statements, list):
            raise OperationsError(f"statements.yml должен содержать список statements: {item.item_id}")
        for statement in statements:
            if not isinstance(statement, dict) or not isinstance(statement.get("id"), str):
                raise OperationsError(f"В statements.yml найдена запись без строкового id: {item.item_id}")
            statement_id = statement["id"]
            if statement_id in seen_statement_ids:
                raise OperationsError(f"Повторяющийся id утверждения: {statement_id}")
            seen_statement_ids.add(statement_id)
            statement_rows.append(
                {
                    "id": statement_id,
                    "source_id": statement.get("source_id", item.source_id),
                    "item_id": statement.get("item_id", item.item_id),
                    "path": repo_relative(root, item.item_dir / "statements.yml"),
                    "status": statement.get("status"),
                    "kind": statement.get("kind"),
                    "text": statement.get("text"),
                    "artifact": statement.get("artifact"),
                    "checked_at": statement.get("checked_at"),
                    "processing_status": statement.get("processing_status"),
                    "source_role": statement.get("source_role"),
                    "evidence_strength": statement.get("evidence_strength"),
                    "confidence": statement.get("confidence"),
                    "temporal_status": statement.get("temporal_status"),
                    "corroboration": statement.get("corroboration"),
                    "limitations": statement.get("limitations"),
                }
            )
    items_path, statements_path = index_paths(corpus_root)
    payloads = (
        (items_path, {"items": item_rows}),
        (statements_path, {"statements": statement_rows}),
    )
    transaction_path = index_rebuild_transaction_path(root)
    transaction_id = uuid.uuid4().hex
    entries: list[dict[str, str]] = []
    for target, payload in payloads:
        rendered = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).encode("utf-8")
        temporary = transaction_path.parent / f"index-rebuild-{transaction_id}-{target.name}.tmp"
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(rendered)
        entries.append(
            {
                "target": repo_relative(root, target),
                "temporary": repo_relative(root, temporary),
                "sha256": hashlib.sha256(rendered).hexdigest(),
            }
        )
    write_json_atomically(
        transaction_path,
        {"contract_version": 1, "transaction_id": transaction_id, "status": "staged", "entries": entries},
    )
    try:
        recover_index_rebuild(root)
    except BaseException:
        # The transaction record and any uncommitted temporary remain for the next pass.
        raise
    return len(item_rows), len(statement_rows)


def git_file_paths(root: Path, *arguments: str) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", *arguments],
        cwd=root,
        capture_output=True,
        text=False,
    )
    if result.returncode != 0:
        raise OperationsError("Для --run-commands проект должен быть рабочей областью Git.")
    paths: list[str] = []
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        relative = raw_path.decode("utf-8", errors="strict")
        relative_path(relative, "Путь файла Git")
        paths.append(relative)
    return paths


def git_file_fingerprints(root: Path) -> dict[str, str]:
    visible_paths = git_file_paths(root, "--cached", "--others", "--exclude-standard")
    ignored_paths = set(git_file_paths(root, "--others", "--ignored", "--exclude-standard"))
    fingerprints: dict[str, str] = {}
    for relative in visible_paths + sorted(ignored_paths):
        if relative == ".local" or relative.startswith(".local/"):
            continue
        path = root / relative
        try:
            path.parent.resolve().relative_to(root)
        except ValueError as exc:
            raise OperationsError(f"Родительский путь файла Git выходит из проекта: {relative}") from exc
        try:
            metadata = path.lstat()
            if path.is_symlink():
                payload = os.readlink(path).encode("utf-8", errors="surrogateescape")
                kind = b"symlink\0"
            elif path.is_file():
                if relative in ignored_paths:
                    payload = "\0".join(
                        str(value)
                        for value in (
                            metadata.st_dev,
                            metadata.st_ino,
                            metadata.st_nlink,
                            metadata.st_size,
                            metadata.st_mtime_ns,
                            metadata.st_ctime_ns,
                            getattr(metadata, "st_blocks", 0),
                        )
                    ).encode("ascii")
                    kind = b"ignored-file-metadata\0"
                else:
                    payload = path.read_bytes()
                    kind = b"file\0"
            else:
                continue
        except OSError as exc:
            raise OperationsError(f"Не удалось получить снимок файла {relative}: {exc}") from exc
        mode = str(metadata.st_mode).encode("ascii")
        fingerprints[relative] = hashlib.sha256(kind + mode + b"\0" + payload).hexdigest()
    return fingerprints


def changed_fingerprint_paths(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {
        path
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
    }


def configured_commands(operations: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    stages = operations.get("stages")
    if not isinstance(stages, dict):
        return []
    stage_data = stages.get(stage)
    if not isinstance(stage_data, dict):
        return []
    commands = stage_data.get("commands", [])
    if not isinstance(commands, list):
        raise OperationsError(f"stages.{stage}.commands должен быть списком.")
    return [command for command in commands if isinstance(command, dict)]


def stage_is_unit_scoped(operations: dict[str, Any], stage: str) -> bool:
    return any(command.get("scope") == "unit" for command in configured_commands(operations, stage))


def format_unit_argv(argv: list[str], task: dict[str, str], root: Path, command_id: str) -> list[str]:
    """Substitute only validated identifiers of the unit, never its content (ADR-0015)."""
    values = {"unit_id": task.get("id", ""), "source_id": task.get("source_id", ""), "unit_path": task.get("path", "")}
    for name in ("unit_id", "source_id"):
        if not UNIT_PARAMETER_PATTERN.fullmatch(values[name]):
            raise OperationsError(f"Команда {command_id}: недопустимое значение {name} задачи: {values[name]!r}")
    if values["unit_path"]:
        resolve_inside(root, values["unit_path"], f"unit_path команды {command_id}")
    try:
        return [part.format(**values) for part in argv]
    except (KeyError, IndexError, ValueError) as exc:
        raise OperationsError(f"В argv команды {command_id} используется неизвестный параметр: {exc}") from exc


def stage_resource_reason(root: Path, operations: dict[str, Any], stage: str) -> str | None:
    stages = operations.get("stages")
    stage_data = stages.get(stage) if isinstance(stages, dict) else None
    resources = stage_data.get("resources") if isinstance(stage_data, dict) else None
    if resources is None:
        return None
    if not isinstance(resources, dict):
        raise OperationsError(f"stages.{stage}.resources должен быть словарём.")
    values: dict[str, int] = {}
    for name in ("min_free_disk_bytes", "estimated_peak_disk_bytes"):
        value = resources.get(name, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise OperationsError(f"stages.{stage}.resources.{name} должен быть целым числом байтов.")
        values[name] = value
    required = values["min_free_disk_bytes"] + values["estimated_peak_disk_bytes"]
    available = shutil.disk_usage(root).free
    if available < required:
        return f"disk_bytes_required={required}, disk_bytes_available={available}"
    return None


def runnable_queue(
    root: Path,
    operations: dict[str, Any],
    queues: dict[str, list[dict[str, str]]],
    transfer_policy: str = "apply_now",
) -> tuple[str | None, tuple[dict[str, str], ...]]:
    pending_primary = [name for name in PRIMARY_QUEUES if queues[name]]
    candidates = pending_primary
    if not candidates:
        candidates = [name for name in GLOBAL_STAGES if queues[name]][:1]
    waiting: list[dict[str, str]] = []
    for stage in candidates:
        if stage == "apply_changes":
            # Product writes are never delegated to a project shell command.
            # The pipeline either records a proposal or applies its checked
            # declarative change set itself.
            return stage, tuple(waiting)
        if not configured_commands(operations, stage):
            waiting.append({"queue": stage, "reason": "executor_not_configured"})
            continue
        reason = stage_resource_reason(root, operations, stage)
        if reason is not None:
            waiting.append({"queue": stage, "reason": reason})
            continue
        return stage, tuple(waiting)
    return None, tuple(waiting)


def build_agent_task_packet(
    root: Path,
    corpus_root: Path,
    run_id: str,
    queue: str,
    entries: list[dict[str, str]],
) -> dict[str, Any]:
    """Create a bounded hand-off for the agent that owns semantic work."""
    units = [entry["id"] for entry in entries if entry.get("id")]
    inputs = sorted({entry.get("path", "") for entry in entries if entry.get("path")})
    payload = {
        "contract_version": 1,
        "run_id": run_id,
        "queue": queue,
        "unit_ids": units,
        "inputs": inputs,
        "provenance": {"corpus_root": repo_relative(root, corpus_root)},
        "write_scope": [repo_relative(root, corpus_root), ".local"],
        "allowed_outputs": ["item.yml", "normalized.md", "statements.yml", "verification.yml", "impact-findings.yml"],
        "completion_criteria": [
            "Предметный артефакт записан в declared write_scope.",
            "Свидетельство связывает артефакт с unit_ids и SHA-256.",
            "Очередь повторно построена контроллером.",
        ],
    }
    payload["packet_id"] = hashlib.sha256(
        json.dumps(canonical_data(payload), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return payload


def accept_agent_task_evidence(root: Path, packet: dict[str, Any], evidence_path: Path) -> dict[str, Any]:
    """Accept only a packet-bound manifest of real output bytes."""
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperationsError(f"Не удалось прочитать evidence агентной задачи: {exc}") from exc
    if not isinstance(evidence, dict) or evidence.get("packet_id") != packet.get("packet_id"):
        raise OperationsError("Evidence не связано с выданным task packet.")
    outputs = evidence.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        raise OperationsError("Evidence агентной задачи должно содержать outputs.")
    scopes = packet.get("write_scope", [])
    checked: list[dict[str, str]] = []
    for output in outputs:
        if not isinstance(output, dict) or not isinstance(output.get("path"), str) or not isinstance(output.get("sha256"), str):
            raise OperationsError("Каждый output evidence должен задавать path и sha256.")
        path = output["path"]
        if not command_paths_allowed({path}, scopes):
            raise OperationsError("Evidence агентной задачи указывает путь вне write_scope.")
        data = safe_file_bytes(root, path, "output evidence")
        if data is None or sha256_bytes(data) != output["sha256"]:
            raise OperationsError("Evidence агентной задачи не совпадает с существующим артефактом.")
        checked.append({"path": path, "sha256": output["sha256"]})
    return {"packet_id": packet["packet_id"], "outputs": checked, "unit_ids": packet["unit_ids"]}


def command_paths_allowed(paths: set[str], allowed_prefixes: list[str]) -> bool:
    return all(
        any(
            prefix in {"", "."}
            or path == prefix.rstrip("/")
            or path.startswith(f"{prefix.rstrip('/')}/")
            for prefix in allowed_prefixes
        )
        for path in paths
    )


def run_commands(
    root: Path,
    operations: dict[str, Any],
    stage: str,
    activity_callback: Callable[[dict[str, Any] | None], None] | None = None,
    *,
    transfer_policy: str = "apply_now",
    corpus_root: Path | None = None,
    task: dict[str, str] | None = None,
) -> list[CommandResult]:
    if stage == "apply_changes":
        raise OperationsError(
            "unsafe_executor: apply_changes допускает только декларативный controlled change_set; "
            "произвольная команда не имеет проверенной файловой песочницы."
        )
    results: list[CommandResult] = []
    for position, command in enumerate(configured_commands(operations, stage), start=1):
        command_id = command.get("id")
        argv = command.get("argv")
        write_paths = command.get("write_paths")
        cwd = command.get("working_directory", ".")
        if not isinstance(command_id, str) or not command_id:
            raise OperationsError(f"Команда #{position} должна иметь непустой id.")
        if not isinstance(argv, list) or not argv or not all(isinstance(part, str) and part for part in argv):
            raise OperationsError(f"Команда {command_id} должна задавать непустой argv.")
        if not isinstance(write_paths, list) or not write_paths or not all(isinstance(path, str) and path for path in write_paths):
            raise OperationsError(f"Команда {command_id} должна задавать write_paths.")
        if not isinstance(cwd, str):
            raise OperationsError(f"Команда {command_id} должна задавать working_directory строкой.")
        for path in write_paths:
            resolve_inside(root, path, f"write_paths команды {command_id}")
        command_cwd = resolve_inside(root, cwd, f"working_directory команды {command_id}")
        if command.get("scope") == "unit":
            if task is None:
                raise OperationsError(f"Команде {command_id} со scope unit не передана единица.")
            argv = format_unit_argv(argv, task, root, command_id)
        before = git_file_fingerprints(root)
        started_at = datetime.now(UTC).isoformat()
        if activity_callback is not None:
            activity_callback(
                {
                    "pid": None,
                    "command_id": command_id,
                    "started_at": started_at,
                    "heartbeat_at": started_at,
                    "launch_state": "starting",
                }
            )
        with (
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout_stream,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr_stream,
        ):
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=command_cwd,
                    stdout=stdout_stream,
                    stderr=stderr_stream,
                    text=True, encoding="utf-8",
                )
            except OSError as exc:
                if activity_callback is not None:
                    activity_callback(None)
                raise CommandLaunchError(f"Не удалось запустить команду {command_id}: {exc}") from exc
            identity = {
                "pid": process.pid,
                "command_id": command_id,
                "started_at": started_at,
                "heartbeat_at": started_at,
                "process_started_ticks": process_started_ticks(process.pid),
            }
            if activity_callback is not None:
                activity_callback(identity)
            while process.poll() is None:
                if activity_callback is not None:
                    activity_callback({**identity, "heartbeat_at": datetime.now(UTC).isoformat()})
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    continue
            stdout_stream.seek(0)
            stderr_stream.seek(0)
            stdout = stdout_stream.read()
            stderr = stderr_stream.read()
            if activity_callback is not None:
                activity_callback(None)
        after = git_file_fingerprints(root)
        changed = changed_fingerprint_paths(before, after)
        if not command_paths_allowed(changed, write_paths):
            paths = ", ".join(sorted(changed)) or "нет"
            raise OperationsError(f"Команда {command_id} изменила файлы вне write_paths: {paths}")
        if transfer_policy == "propose_only" and corpus_root is not None:
            corpus_prefix = repo_relative(root, corpus_root)
            outside_product = {
                path
                for path in changed
                if not (
                    path == corpus_prefix
                    or path.startswith(f"{corpus_prefix}/")
                    or path == ".local"
                    or path.startswith(".local/")
                )
            }
            if outside_product:
                paths = ", ".join(sorted(outside_product))
                raise OperationsError(
                    "propose_only запрещает изменения производных файлов продукта: " + paths
                )
        output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
        results.append(CommandResult(command_id, process.returncode, tuple(sorted(changed)), output))
        if process.returncode != 0 and command.get("required", True):
            break
    return results


def adapter_definitions(operations: dict[str, Any]) -> dict[str, dict[str, Any]]:
    adapters = operations.get("adapters", {})
    if not isinstance(adapters, dict):
        raise OperationsError("adapters должен быть словарём определений адаптеров.")
    definitions: dict[str, dict[str, Any]] = {}
    for name, definition in adapters.items():
        if not isinstance(name, str) or not name or not isinstance(definition, dict):
            raise OperationsError("Каждый адаптер должен иметь строковое имя и словарь настроек.")
        definitions[name] = definition
    return definitions


def format_adapter_argv(argv: list[str], source: CorpusSource, root: Path) -> list[str]:
    values = {
        "source_id": source.source_id,
        "source_dir": repo_relative(root, source.source_dir),
        "locator": source.locator,
        "profile_name": source.profile_name,
    }
    try:
        return [part.format(**values) for part in argv]
    except KeyError as exc:
        raise OperationsError(f"В argv адаптера используется неизвестный параметр: {exc.args[0]}") from exc


def adapter_contract_version(definition: dict[str, Any]) -> int:
    version = definition.get("contract_version", 1)
    if version not in {1, 2}:
        raise OperationsError(f"Неподдерживаемая версия договора адаптера: {version}.")
    return version


def adapter_operation_definition(
    definition: dict[str, Any], operation: str
) -> dict[str, Any] | None:
    version = adapter_contract_version(definition)
    if version == 1:
        # Version 1 has no index operation. The caller may use its fetch
        # operation as a compatibility fallback only for sources that allow a
        # local/full retrieval strategy.
        return definition if operation == "fetch" else None
    operations = definition.get("operations")
    if not isinstance(operations, dict):
        raise OperationsError("Адаптер версии 2 должен задавать словарь operations.")
    value = operations.get(operation)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OperationsError(f"Операция адаптера {operation} должна быть словарём.")
    return value


def safe_adapter_message(value: str) -> str:
    sanitized = SENSITIVE_OUTPUT_PATTERN.sub(lambda match: f"{match.group(1)}=[скрыто]", value)
    sanitized = re.sub(r"(?i)([?&](?:token|key|secret|session)=)[^\s&]+", r"\1[скрыто]", sanitized)
    return sanitized


def verification_fingerprints(corpus_root: Path) -> dict[str, str]:
    return {
        path.relative_to(corpus_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in corpus_root.glob("data/*/*/*/verification.yml")
        if path.is_file()
    }


def validate_adapter_result(
    data: Any,
    source: CorpusSource,
    changed_paths: set[str],
    *,
    contract_version: int,
    operation: str,
) -> AdapterResult:
    if not isinstance(data, dict):
        raise OperationsError(f"Адаптер {source.adapter} источника {source.source_id} должен вернуть JSON-объект.")
    if data.get("contract_version") != contract_version:
        raise OperationsError(f"Адаптер {source.adapter} источника {source.source_id} вернул неподдерживаемую версию договора.")
    if data.get("source_id") != source.source_id or data.get("adapter") != source.adapter:
        raise OperationsError(f"Адаптер {source.adapter} вернул результат для другого источника.")
    if contract_version == 2 and data.get("operation") != operation:
        raise OperationsError(f"Адаптер {source.adapter} вернул результат другой операции.")
    status = data.get("status")
    message = data.get("message")
    allowed_statuses = ADAPTER_STATUSES
    if contract_version == 2 and operation == "probe":
        allowed_statuses = ADAPTER_PROBE_STATUSES
    elif contract_version == 2 and operation == "verify":
        allowed_statuses = ADAPTER_VERIFY_STATUSES
    elif contract_version == 2 and operation == "authorize":
        allowed_statuses = ADAPTER_AUTHORIZE_STATUSES
    if status not in allowed_statuses or not isinstance(message, str) or not message:
        raise OperationsError(f"Адаптер {source.adapter} источника {source.source_id} вернул неполный статус.")
    artifacts = data.get("artifacts", [])
    if not isinstance(artifacts, list) or not all(isinstance(path, str) for path in artifacts):
        raise OperationsError(f"Адаптер {source.adapter} источника {source.source_id} вернул неверный список artifacts.")
    reject_sensitive_settings(data)
    return AdapterResult(
        source.source_id,
        source.adapter,
        operation,
        status,
        safe_adapter_message(message),
        tuple(sorted(changed_paths)),
        data.get("observation"),
    )


def run_adapter_operation(
    root: Path,
    corpus_root: Path,
    source: CorpusSource,
    definition: dict[str, Any],
    operation: str,
) -> AdapterResult:
    version = adapter_contract_version(definition)
    operation_definition = adapter_operation_definition(definition, operation)
    if operation_definition is None:
        return AdapterResult(
            source.source_id,
            source.adapter,
            operation,
            "unsupported-adapter",
            f"Адаптер не объявляет операцию {operation}.",
            (),
        )
    argv = operation_definition.get("argv")
    write_paths = operation_definition.get("write_paths", [])
    cwd = operation_definition.get("working_directory", ".")
    if not isinstance(argv, list) or not argv or not all(
        isinstance(part, str) and part for part in argv
    ):
        raise OperationsError(f"Адаптер {source.adapter} должен задавать непустой argv.")
    if not isinstance(write_paths, list) or not all(
        isinstance(path, str) and path for path in write_paths
    ):
        raise OperationsError(f"Адаптер {source.adapter} должен задавать write_paths списком.")
    if operation != "probe" and not write_paths and operation != "authorize":
        raise OperationsError(f"Операция {operation} адаптера {source.adapter} должна задавать write_paths.")
    if not isinstance(cwd, str):
        raise OperationsError(f"Адаптер {source.adapter} должен задавать working_directory строкой.")
    for path in write_paths:
        resolve_inside(root, path, f"write_paths адаптера {source.adapter}")
    command_cwd = resolve_inside(root, cwd, f"working_directory адаптера {source.adapter}")
    before = git_file_fingerprints(root)
    before_verification = verification_fingerprints(corpus_root)
    try:
        process = subprocess.run(
            format_adapter_argv(argv, source, root),
            cwd=command_cwd,
            capture_output=True,
            text=True, encoding="utf-8",
        )
    except OSError as exc:
        raise OperationsError(
            f"Не удалось запустить адаптер {source.adapter} источника {source.source_id}: {exc}"
        ) from exc
    after = git_file_fingerprints(root)
    after_verification = verification_fingerprints(corpus_root)
    changed = changed_fingerprint_paths(before, after)
    if operation == "probe" and changed:
        paths = ", ".join(sorted(changed))
        raise OperationsError(f"probe адаптера {source.adapter} изменил корпус или Git: {paths}")
    if not command_paths_allowed(changed, write_paths):
        paths = ", ".join(sorted(changed)) or "нет"
        raise OperationsError(f"Адаптер {source.adapter} изменил файлы вне write_paths: {paths}")
    if process.returncode != 0:
        if before_verification != after_verification:
            raise OperationsError(
                f"Неудачная операция {operation} адаптера {source.adapter} изменила verification.yml."
            )
        raw_message = process.stderr.strip() or process.stdout.strip()
        message = safe_adapter_message(raw_message or f"Команда завершилась с кодом {process.returncode}.")
        return AdapterResult(
            source.source_id,
            source.adapter,
            operation,
            "fetch-error" if operation != "probe" else "technical-unavailable",
            message,
            tuple(sorted(changed)),
        )
    try:
        result_data = json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        raise OperationsError(
            f"Адаптер {source.adapter} источника {source.source_id} вернул не JSON: {exc.msg}"
        ) from exc
    result = validate_adapter_result(
        result_data,
        source,
        changed,
        contract_version=version,
        operation=operation,
    )
    if result.status not in ADAPTER_SUCCESS_STATUSES[operation] and before_verification != after_verification:
        raise OperationsError(
            f"Неуспешная операция {operation} адаптера {source.adapter} изменила verification.yml."
        )
    return result


def run_adapters(
    root: Path,
    corpus_root: Path,
    operations: dict[str, Any],
    selected_ids: set[str],
    operation: str,
) -> list[AdapterResult]:
    definitions = adapter_definitions(operations)
    sources = load_sources(corpus_root)
    known_ids = {source.source_id for source in sources}
    unknown_ids = selected_ids - known_ids
    if unknown_ids:
        raise OperationsError(f"Не найден источник для --source: {', '.join(sorted(unknown_ids))}")
    results: list[AdapterResult] = []
    for source in sources:
        if selected_ids and source.source_id not in selected_ids:
            continue
        definition = definitions.get(source.adapter)
        if definition is None:
            results.append(
                AdapterResult(
                    source.source_id,
                    source.adapter,
                    operation,
                    "unsupported-adapter",
                    "Адаптер не зарегистрирован в настройках операций.",
                    (),
                )
            )
            continue
        version = adapter_contract_version(definition)
        if version == 1:
            if operation != "fetch":
                results.append(
                    AdapterResult(
                        source.source_id,
                        source.adapter,
                        operation,
                        "unsupported-adapter",
                        "Адаптер версии 1 поддерживает только получение.",
                        (),
                    )
                )
                continue
            results.append(run_adapter_operation(root, corpus_root, source, definition, "fetch"))
            continue
        if operation in {"index", "fetch", "verify"}:
            probe = run_adapter_operation(root, corpus_root, source, definition, "probe")
            results.append(probe)
            if probe.status != "ready":
                continue
        results.append(run_adapter_operation(root, corpus_root, source, definition, operation))
    return results


def valid_agent_write_scope(root: Path, source: CorpusSource, value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    source_prefix = repo_relative(root, source.source_dir)
    result: list[str] = []
    for raw_path in value:
        if not isinstance(raw_path, str) or not raw_path or raw_path in {".", "/"}:
            return None
        try:
            relative_path(raw_path, "agent_route.write_scope")
        except OperationsError:
            return None
        path = raw_path.rstrip("/")
        if path != source_prefix and not path.startswith(f"{source_prefix}/"):
            return None
        result.append(path)
    return result


def valid_agent_route(root: Path, source: CorpusSource) -> bool:
    route = source.agent_route
    if not isinstance(route, dict) or route.get("mode") != "agent":
        return False
    instructions = route.get("instructions")
    allowed_operations = route.get("allowed_operations")
    write_scope = valid_agent_write_scope(root, source, route.get("write_scope"))
    return (
        isinstance(instructions, str)
        and bool(instructions.strip())
        and isinstance(allowed_operations, list)
        and all(isinstance(operation, str) and operation in {"index", "fetch", "verify"} for operation in allowed_operations)
        and "index" in allowed_operations
        and write_scope is not None
    )


def snapshot_digest(snapshot: Any) -> str:
    payload = json.dumps(canonical_data(snapshot), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def content_file_digest(root: Path, relative: str) -> str:
    path = resolve_inside(root, relative, "Путь в свидетельстве агентного индекса")
    if not path.is_file():
        raise OperationsError(f"Путь из свидетельства агентного индекса не является файлом: {relative}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_content_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scoped_file_manifest(root: Path, scopes: list[str]) -> dict[str, str]:
    """Build the complete map promised by an agent index witness.

    The portable baseline belongs to the controller, not to the agent route,
    so it stays outside the witnessed map.
    """
    manifest: dict[str, str] = {}
    for raw_scope in scopes:
        scope = resolve_inside(root, raw_scope, "agent_route.write_scope")
        if scope != root / raw_scope:
            raise OperationsError("agent_route.write_scope не должен проходить через симлинки.")
        if not scope.exists():
            continue
        if scope.is_file():
            paths = (scope,)
        elif scope.is_dir():
            paths = scope.rglob("*")
        else:
            raise OperationsError("agent_route.write_scope должен указывать на обычный файл или каталог внутри проекта.")
        for path in paths:
            if path.is_symlink():
                try:
                    path.resolve().relative_to(root)
                except ValueError as exc:
                    raise OperationsError("Симлинк в agent_route.write_scope выходит из проекта.") from exc
            elif path.is_file() and path.name != INDEX_BASELINE_FILE:
                manifest[repo_relative(root, path)] = file_content_digest(path)
    return dict(sorted(manifest.items()))


def validate_source_observation(value: Any) -> dict[str, Any]:
    """Validate upstream navigation evidence, independently of local write paths."""
    if not isinstance(value, dict) or not isinstance(value.get("complete"), bool):
        raise OperationsError(
            "Наблюдение источника отсутствует или не указывает охват: требуется observation.complete: true или false."
        )
    if set(value) != {"scope", "complete", "evidence", "units"}:
        raise OperationsError("Наблюдение источника содержит только scope, complete, evidence и units.")
    if not isinstance(value.get("scope"), str) or not value["scope"].strip():
        raise OperationsError("Наблюдение источника должно задавать scope обследования.")
    evidence = value.get("evidence")
    if not isinstance(evidence, list) or not evidence or not all(isinstance(item, str) and item.strip() for item in evidence):
        raise OperationsError("Наблюдение источника должно содержать evidence получения состава и отпечатков.")
    units = value.get("units")
    if not isinstance(units, dict):
        raise OperationsError("Наблюдение источника должно содержать словарь units, включая пустой для пустого источника.")
    for unit_id, unit in units.items():
        if (not isinstance(unit_id, str) or not unit_id.strip() or not isinstance(unit, dict)
                or not isinstance(unit.get("locator"), str) or not unit["locator"].strip()
                or not isinstance(unit.get("fingerprint"), str)
                or re.fullmatch(r"[0-9a-f]{64}", unit["fingerprint"]) is None):
            raise OperationsError("Каждая единица observation.units требует устойчивый id, locator и fingerprint SHA-256.")
        if set(unit) != {"locator", "fingerprint"}:
            raise OperationsError("observation.units хранит только locator и fingerprint, без копии содержания или состояния обработки.")
    return canonical_data(value)


def requires_source_observation(source: CorpusSource, strategy: Any) -> bool:
    return strategy == "external_reference" or (strategy == "index_only" and source.adapter == AGENT_ADAPTER)


def agent_index_content_digest(snapshot: dict[str, Any]) -> str:
    # These fields belong to downstream processing, not to the observed source.
    return snapshot_digest({
        unit_id: {
            key: value
            for key, value in flatten_values(record).items()
            if key.removeprefix("_item_card.") not in AGENT_INDEX_PROCESSING_FIELDS
        }
        for unit_id, record in snapshot.items()
    })


def agent_index_checkpoint_matches(
    root: Path,
    source: CorpusSource,
    snapshot: dict[str, Any],
    changed_paths: set[str],
    checkpoint: dict[str, Any],
    previous_observation: dict[str, Any] | None,
    normalized_names: tuple[str, ...],
) -> bool:
    if (
        checkpoint["index_hash"] != agent_index_content_digest(snapshot)
        or checkpoint["baseline_observation_hash"] != snapshot_digest(previous_observation)
    ):
        return False
    processing_paths = {repo_relative(root, source.source_dir / "items.yml")}
    artifact_names = (*INDEX_GUARD_UNIT_FILES, *(name for name in normalized_names if PurePosixPath(name).name == name))
    for record in snapshot.values():
        unit_path = record.get("path")
        if isinstance(unit_path, str):
            unit_dir = source.source_dir / relative_path(unit_path, "path единицы")
            for name in artifact_names:
                processing_paths.add(repo_relative(root, unit_dir / name))
    return changed_paths <= processing_paths


def validate_agent_index_evidence(
    root: Path,
    source: CorpusSource,
    data: Any,
    evidence_path: str,
    run_id: str,
    before: dict[str, Any],
    after: dict[str, Any],
    previous_observation: dict[str, Any] | None = None,
    comparison_base: dict[str, Any] | None = None,
    *,
    captured_before: dict[str, Any] | None = None,
    current_manifest: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("contract_version") not in {1, 2}:
        raise OperationsError(f"Свидетельство агентного индекса {evidence_path} имеет неподдерживаемый договор.")
    if data.get("run_id") != run_id or data.get("source_id") != source.source_id:
        raise OperationsError("Свидетельство агентного индекса не связано с текущим проходом и источником.")
    if data.get("source_locator") != source.locator or data.get("operation") != "index":
        raise OperationsError("Свидетельство агентного индекса не связано с конкретной операцией источника.")
    route = source.agent_route or {}
    allowed_scope = valid_agent_write_scope(root, source, route.get("write_scope"))
    if allowed_scope is None:
        raise OperationsError("agent_route.write_scope отсутствует, выходит за источник или чрезмерно широк.")
    if data.get("allowed_write_scope") != allowed_scope:
        raise OperationsError("Свидетельство агентного индекса не подтверждает разрешённую область записи.")
    checked = data.get("checked_paths")
    changed = data.get("changed_paths")
    if (
        not isinstance(checked, list)
        or not all(isinstance(path, str) and path for path in checked)
        or not isinstance(changed, list)
        or not all(isinstance(path, str) and path for path in changed)
        or len(checked) != len(set(checked))
        or len(changed) != len(set(changed))
    ):
        raise OperationsError("Свидетельство агентного индекса должно содержать проверенные и изменённые пути.")
    other_paths = (set(checked) | set(changed)).difference(allowed_scope)
    # Отсутствующий путь мог быть каталогом, удалённым в ходе проверки.
    directory_scopes = [path for path in allowed_scope if not (root / path).is_file()]
    if not command_paths_allowed(other_paths, directory_scopes):
        raise OperationsError("Свидетельство агентного индекса содержит путь вне разрешённой области записи.")
    before_data = data.get("before")
    after_data = data.get("after")
    if not isinstance(before_data, dict) or not isinstance(after_data, dict):
        raise OperationsError("Свидетельство агентного индекса должно содержать снимки before и after.")
    if captured_before is not None:
        accepted_before = {captured_before["snapshot_hash"]}
    else:
        # Ранее начатый проход мог использовать локальный индекс или переносимую базу.
        accepted_before = {snapshot_digest(before)}
        if comparison_base is not None:
            accepted_before.add(snapshot_digest(comparison_base))
    if before_data.get("snapshot_hash") not in accepted_before:
        raise OperationsError("Хэш before в свидетельстве агентного индекса не совпадает с исходным снимком.")
    after_hash = snapshot_digest(after)
    if after_data.get("snapshot_hash") != after_hash:
        raise OperationsError("Хэш after в свидетельстве агентного индекса не совпадает с текущим индексом источника.")
    before_paths = before_data.get("paths")
    after_paths = after_data.get("paths")
    if not isinstance(before_paths, dict) or not isinstance(after_paths, dict):
        raise OperationsError("Снимки агентного индекса должны содержать хэши проверенных путей.")
    actual_manifest = scoped_file_manifest(root, allowed_scope) if current_manifest is None else current_manifest
    if after_paths != actual_manifest or set(checked) != set(actual_manifest):
        raise OperationsError("after-карта агентного индекса не является полной проверяемой картой write_scope.")
    if not all(value is None or isinstance(value, str) for value in before_paths.values()):
        raise OperationsError("before-карта агентного индекса содержит некорректные хэши.")
    if captured_before is not None and before_paths != captured_before["paths"]:
        raise OperationsError("before-карта агентного индекса не совпадает с картой начала прохода.")
    actual_changed = changed_fingerprint_paths(before_paths, after_paths)
    if set(changed) != actual_changed:
        raise OperationsError("changed_paths агентного индекса не совпадает с различиями before/after.")
    status = data.get("result")
    if status not in {"changed", "no_change", "unavailable"}:
        raise OperationsError(
            "Свидетельство агентного индекса должно иметь результат changed, no_change или unavailable."
        )
    snapshots_differ = before != after if captured_before is None else captured_before["snapshot_hash"] != after_hash
    if status == "unavailable":
        # Unavailability describes this environment, not the source: it needs
        # repeated attempts and must leave the index untouched.
        attempts = data.get("attempts")
        validate_access_escalation("source_unavailable", attempts, "Свидетельство недоступности агентного индекса")
        if snapshots_differ or changed:
            raise OperationsError("unavailable не допускает изменения индекса источника.")
        return {
            "path": evidence_path,
            "source_id": source.source_id,
            "run_id": run_id,
            "result": status,
            "checked_paths": checked,
            "changed_paths": [],
            "allowed_write_scope": allowed_scope,
            "before_hash": before_data["snapshot_hash"],
            "after_hash": after_data["snapshot_hash"],
            "observation": None,
            "attempt_count": len({attempt.strip() for attempt in attempts}),
        }
    observation = None
    if data.get("contract_version") == 2:
        observation = validate_source_observation(data.get("observation"))
        if previous_observation and previous_observation["scope"] != observation["scope"]:
            raise OperationsError("Область observation.scope изменилась. Для сопоставления сохраните прежнюю область наблюдения, изменение договора выполните через kc-setup.")
        previous_units = (previous_observation or {}).get("units", {})
        if observation["complete"]:
            observation_changed = observation["units"] != previous_units
        else:
            observation_changed = any(previous_units.get(unit_id) != unit for unit_id, unit in observation["units"].items())
        snapshots_differ = snapshots_differ or observation_changed
    if status == "changed" and (not snapshots_differ or (observation is None and not changed)):
        raise OperationsError("changed требует различающиеся снимки и непустой changed_paths.")
    if status == "no_change" and (snapshots_differ or changed):
        raise OperationsError("no_change требует эквивалентные снимки и пустой changed_paths.")
    return {
        "path": evidence_path,
        "source_id": source.source_id,
        "run_id": run_id,
        "result": status,
        "checked_paths": checked,
        "changed_paths": changed,
        "allowed_write_scope": allowed_scope,
        "before_hash": before_data["snapshot_hash"],
        "after_hash": after_data["snapshot_hash"],
        "observation": observation,
    }


def recount_delta(delta: dict[str, Any]) -> dict[str, Any]:
    delta["counts"] = {
        name: len(delta.get(name, []))
        for name in ("added", "changed", "removed", "unchanged", "technical_only", "rejected")
    }
    return delta


def unchecked_index_entry(source_id: str, status: str, message: str, kind: str | None = None) -> dict[str, Any]:
    """Describe why a source stays unchecked in this environment, kept in the local state only."""
    if kind is None:
        kind = "configuration" if status in CONFIGURATION_INDEX_STATUSES else "environment"
    return {"source_id": source_id, "status": status, "kind": kind, "reason": message}


INDEX_GUARD_UNIT_FILES = ("item.yml", "statements.yml", "verification.yml")


@dataclass(frozen=True)
class SourceMetadataGuard:
    """Copy of a source's index metadata taken before an adapter index operation (ADR-0016)."""

    saved: dict[Path, tuple[bytes, int]]
    files: frozenset[Path]


def capture_source_metadata(source: CorpusSource) -> SourceMetadataGuard:
    files = frozenset(path for path in source.source_dir.rglob("*") if path.is_file() and not path.is_symlink())
    saved = {
        path: (path.read_bytes(), path.stat().st_mode & 0o777)
        for path in files
        if path == source.source_dir / "items.yml" or path.name in INDEX_GUARD_UNIT_FILES
    }
    return SourceMetadataGuard(saved, files)


def restore_metadata_file(root: Path, path: Path, data: bytes, mode: int) -> None:
    relative = repo_relative(root, path)
    resolve_inside(root, relative, "Восстанавливаемый файл").parent.mkdir(parents=True, exist_ok=True)
    safe_replace_bytes(root, relative, data, "Восстанавливаемый файл")
    os.chmod(path, mode)


def restore_source_metadata(
    root: Path,
    source: CorpusSource,
    guard: SourceMetadataGuard,
    *,
    partial: bool,
) -> dict[str, list[str]]:
    """Return what an unsuccessful or partial index operation took away.

    After an unsuccessful operation every saved file that changed or vanished is
    restored byte for byte. After a partial one observed changes stay: only
    vanished unit metadata files and index rows of units missing from
    ``items.yml`` come back. Other deleted files are only reported.
    """
    items_path = source.source_dir / "items.yml"
    restored: list[str] = []
    for path, (data, mode) in sorted(guard.saved.items()):
        if partial and path == items_path:
            continue
        current = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        if current is None or (not partial and current != data):
            restore_metadata_file(root, path, data, mode)
            restored.append(repo_relative(root, path))
    restored_units: list[str] = []
    if partial and items_path in guard.saved:
        try:
            before = yaml.safe_load(guard.saved[items_path][0].decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            before = None
        before_rows = before.get("items") if isinstance(before, dict) else None
        try:
            current_data = load_yaml(items_path) if items_path.is_file() else None
        except OperationsError:
            current_data = None
        if not isinstance(current_data, dict) or not isinstance(current_data.get("items"), list):
            restore_metadata_file(root, items_path, *guard.saved[items_path])
            restored.append(repo_relative(root, items_path))
        elif isinstance(before_rows, list):
            present = {row.get("id") for row in current_data["items"] if isinstance(row, dict)}
            lost = [
                row for row in before_rows
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] not in present
            ]
            if lost:
                current_data["items"].extend(lost)
                rendered = yaml.safe_dump(current_data, allow_unicode=True, sort_keys=False).encode("utf-8")
                restore_metadata_file(root, items_path, rendered, guard.saved[items_path][1])
                restored.append(repo_relative(root, items_path))
                restored_units = [row["id"] for row in lost]
    deleted = sorted(
        repo_relative(root, path)
        for path in guard.files
        if path not in guard.saved and not path.exists()
    )
    return {"restored_paths": sorted(set(restored)), "restored_units": restored_units, "deleted_paths": deleted}


def apply_metadata_restoration(entry: dict[str, Any], restoration: dict[str, list[str]]) -> None:
    if restoration["restored_paths"]:
        entry["restored_paths"] = restoration["restored_paths"]
        entry["reason"] += (
            " Операция изменила метаданные источника; контроллер восстановил их из копии до операции: "
            + ", ".join(restoration["restored_paths"])
            + "."
        )
    if restoration["restored_units"]:
        entry["restored_units"] = restoration["restored_units"]
    if restoration["deleted_paths"]:
        entry["kind"] = "failure"
        entry["deleted_paths"] = restoration["deleted_paths"]
        entry["reason"] += (
            " Операция удалила файлы источника, которые контроллер не восстанавливает; верните их по Git "
            "или из резервной копии: " + ", ".join(restoration["deleted_paths"]) + "."
        )


def index_refresh_sources(corpus_root: Path) -> list[CorpusSource]:
    return [
        source for source in load_sources(corpus_root)
        if (source.source_dir / "items.yml").is_file()
        and source.card.get("refresh_policy", "manual") != "none"
        and source.card.get("stability", "mutable") != "stable"
    ]


def capture_agent_index_start(
    root: Path, corpus_root: Path, destination_state: Path,
) -> dict[str, Any]:
    sources: dict[str, Any] = {}
    for source in index_refresh_sources(corpus_root):
        if source.adapter != AGENT_ADAPTER or not valid_agent_route(root, source):
            continue
        scope = valid_agent_write_scope(root, source, source.agent_route["write_scope"])
        try:
            if any(destination_state.is_relative_to(root / path) for path in scope):
                raise OperationsError("Файл состояния прохода находится в write_scope источника.")
            manifest = scoped_file_manifest(root, scope)
            observed = source_index_snapshot(corpus_root, source.source_id).get(source.source_id, {})
        except (OperationsError, OSError) as exc:
            sources[source.source_id] = {"capture_error": safe_adapter_message(str(exc))}
            continue
        sources[source.source_id] = {
            "source_locator": source.locator, "allowed_write_scope": scope,
            "before": {"snapshot_hash": snapshot_digest(observed), "paths": manifest},
        }
    return {"corpus": repo_relative(root, corpus_root), "sources": sources}


def run_index_refresh(
    root: Path,
    corpus_root: Path,
    operations: dict[str, Any],
    baseline: dict[str, dict[str, dict[str, Any]]],
    agent_index_confirmed: set[str] | None = None,
    agent_index_evidence: dict[str, Path] | None = None,
    run_id: str = "",
    baseline_observations: dict[str, Any] | None = None,
    pre_refresh: dict[str, dict[str, dict[str, Any]]] | None = None,
    *,
    agent_index_start: dict[str, Any] | None = None,
    stored_evidence_path: str = "состояние прохода",
) -> tuple[list[AdapterResult], dict[str, Any]]:
    """Refresh provider indexes per source before queues are built and persist their delta.

    A source that cannot be checked in this environment keeps its previous
    index as the base and drops out of this delta only; the others continue.
    ``pre_refresh`` is the local index before refresh that agent evidence
    describes, while ``baseline`` is the base of comparison for the delta.
    """
    definitions = adapter_definitions(operations)
    confirmed = agent_index_confirmed or set()
    evidence_paths = agent_index_evidence or {}
    source_starts = (agent_index_start or {}).get("sources", {})
    pre_refresh = baseline if pre_refresh is None else pre_refresh
    results: list[AdapterResult] = []
    deltas: list[dict[str, Any]] = []
    unchecked: list[dict[str, Any]] = []
    partial_sources: list[dict[str, Any]] = []
    checked_sources: list[str] = []
    agent_pending: list[str] = []
    failed_attempts: list[dict[str, Any]] = []
    evidence_records: list[dict[str, Any]] = []
    confirmed_after = canonical_data(baseline)
    previous_observations = baseline_observations or {}
    observations = canonical_data(previous_observations)
    checked_at = datetime.now(UTC).isoformat()
    refreshable = index_refresh_sources(corpus_root)
    normalized_names = normalized_artifacts(operations)
    for source in refreshable:
        previous = baseline.get(source.source_id, {})
        local_before = source_index_snapshot(corpus_root, source.source_id).get(source.source_id, {})
        # Агент меняет файлы до запуска контроллера, поэтому копия есть только у адаптера.
        guard = (
            None if source.adapter in {AGENT_ADAPTER, LEGACY_MANUAL_ADAPTER}
            else capture_source_metadata(source)
        )
        source_start = source_starts.get(source.source_id, {})
        explicit_evidence = evidence_paths.get(source.source_id)
        stored_evidence = source_start.get("evidence") if explicit_evidence is None else None
        try:
            evidence_record: dict[str, Any] | None = None
            if source.adapter in {AGENT_ADAPTER, LEGACY_MANUAL_ADAPTER}:
                message = (
                    "Устаревшее adapter: manual: способ получения не зарегистрирован; "
                    "перенесите карточку на adapter: agent с agent_route или зарегистрированный адаптер."
                    if source.adapter == LEGACY_MANUAL_ADAPTER
                    else "Индекс должен обновить агент по agent_route."
                )
                if not valid_agent_route(root, source):
                    result = AdapterResult(source.source_id, source.adapter, "index", "invalid-registry", message, ())
                elif capture_error := source_start.get("capture_error"):
                    raise OperationsError(f"Не удалось сохранить исходную карту: {capture_error}")
                elif explicit_evidence is None and stored_evidence is None:
                    results.append(
                        AdapterResult(
                            source.source_id,
                            source.adapter,
                            "index",
                            "manual-required",
                            message + " Запишите свидетельство через --record-agent-index-evidence.",
                            (),
                        )
                    )
                    agent_pending.append(source.source_id)
                    continue
                else:
                    evidence_data = load_yaml(explicit_evidence) if explicit_evidence is not None else stored_evidence
                    if source_start and (
                        source_start["source_locator"] != source.locator
                        or source_start["allowed_write_scope"] != valid_agent_write_scope(
                            root, source, source.agent_route["write_scope"]
                        )
                    ):
                        raise OperationsError("Локатор или write_scope источника изменился с начала прохода.")
                    previous_observation = previous_observations.get(source.source_id)
                    checkpoint = source_start.get("verified") if stored_evidence is not None else None
                    if checkpoint:
                        manifest = scoped_file_manifest(root, stored_evidence["allowed_write_scope"])
                        changed_paths = changed_fingerprint_paths(stored_evidence["after"]["paths"], manifest)
                        if not agent_index_checkpoint_matches(
                            root, source, local_before, changed_paths, checkpoint,
                            previous_observation, normalized_names,
                        ):
                            # Open a new observed index operation, without moving the base of the pass delta.
                            source_start["before"] = {"snapshot_hash": snapshot_digest(local_before), "paths": manifest}
                            del source_start["verified"]
                            del source_start["evidence"]
                            raise OperationsError("После записи свидетельства изменились входы обновления индекса.")
                        evidence_record = checkpoint["record"]
                    else:
                        evidence_record = validate_agent_index_evidence(
                            root,
                            source,
                            evidence_data,
                            repo_relative(root, explicit_evidence) if explicit_evidence is not None else stored_evidence_path,
                            run_id,
                            pre_refresh.get(source.source_id, {}),
                            local_before,
                            previous_observation,
                            previous,
                            captured_before=source_start.get("before"),
                        )
                    if evidence_record["result"] == "unavailable":
                        evidence_records.append(evidence_record)
                        result = AdapterResult(
                            source.source_id,
                            source.adapter,
                            "index",
                            "access-limited",
                            message + " Агент подтвердил недоступность источника в этой среде.",
                            (),
                        )
                    else:
                        result = AdapterResult(
                            source.source_id,
                            source.adapter,
                            "index",
                            evidence_record["result"],
                            message + " Свидетельство проверено контроллером.",
                            tuple(evidence_record["changed_paths"]),
                            evidence_record["observation"],
                        )
            else:
                definition = definitions.get(source.adapter)
                if definition is None:
                    result = AdapterResult(
                        source.source_id,
                        source.adapter,
                        "index",
                        "unsupported-adapter",
                        "Адаптер не зарегистрирован в настройках операций.",
                        (),
                    )
                else:
                    version = adapter_contract_version(definition)
                    if version == 1:
                        if source.card.get("storage_strategy") in {"index_only", "external_reference"}:
                            result = AdapterResult(
                                source.source_id,
                                source.adapter,
                                "index",
                                "unsupported-adapter",
                                "Адаптер версии 1 не объявляет безопасную операцию index для index_only/external_reference.",
                                (),
                            )
                        else:
                            legacy = run_adapter_operation(root, corpus_root, source, definition, "fetch")
                            result = AdapterResult(
                                legacy.source_id,
                                legacy.adapter,
                                "index",
                                legacy.status,
                                "Совместимость: операция index выполнена через legacy fetch. " + legacy.message,
                                legacy.changed_paths,
                            )
                    else:
                        probe = run_adapter_operation(root, corpus_root, source, definition, "probe")
                        if probe.status != "ready":
                            result = probe
                        else:
                            result = run_adapter_operation(root, corpus_root, source, definition, "index")
            if result.status in ADAPTER_SUCCESS_STATUSES["index"]:
                after_source = source_index_snapshot(corpus_root, source.source_id).get(source.source_id, {})
                strategy = source.card.get("storage_strategy")
                requires_observation = requires_source_observation(source, strategy)
                partial = result.status == "partial"
                if requires_observation and result.observation is None:
                    raise OperationsError(
                        f"Для стратегии {strategy} нужно наблюдение observation: свидетельство агента версии 2 "
                        "или результат index адаптера с этим блоком. Формат описан в договоре операций "
                        "kc-pipeline, раздел «Наблюдение внешнего источника»."
                    )
                if requires_observation or result.observation is not None:
                    observation = validate_source_observation(result.observation)
                    old_observation = previous_observations.get(source.source_id, {})
                    if old_observation and old_observation["scope"] != observation["scope"]:
                        raise OperationsError("Область observation.scope изменилась. Для сопоставления сохраните прежнюю область наблюдения, изменение договора выполните через kc-setup.")
                    old_units = old_observation.get("units", {})
                    observed_units = observation["units"]
                    if observation["complete"]:
                        merged_units = observed_units
                        delta = source_index_delta(source, old_units, observed_units)
                    else:
                        # Unobserved units are not evidence of removal: they keep the previous base.
                        partial = True
                        merged_units = {**old_units, **observed_units}
                        delta = source_index_delta(
                            source,
                            {unit_id: unit for unit_id, unit in old_units.items() if unit_id in observed_units},
                            observed_units,
                        )
                        delta["unobserved"] = sorted(set(old_units) - set(observed_units))
                    observations[source.source_id] = {**observation, "units": merged_units}
                    delta["rejected"] = sorted(
                        unit_id for unit_id in set(observed_units) | set(delta["removed"])
                        if not unit_eligibility(after_source.get(unit_id, previous.get(unit_id, {})))[0]
                    )
                    recount_delta(delta)
                else:
                    delta = source_index_delta(source, previous, after_source)
                    if partial:
                        # A partial answer proves removal only by an explicit publication sign.
                        missing = [unit_id for unit_id in delta["removed"] if unit_id not in after_source]
                        delta["removed"] = [unit_id for unit_id in delta["removed"] if unit_id in after_source]
                        delta["rejected"] = [
                            unit_id for unit_id in delta["rejected"]
                            if unit_id not in missing
                        ]
                        delta["unobserved"] = missing
                        after_source = {**{unit_id: previous[unit_id] for unit_id in missing}, **after_source}
                        recount_delta(delta)
                confirmed_after[source.source_id] = after_source
                deltas.append(delta)
                if partial:
                    partial_entry: dict[str, Any] = {
                        "source_id": source.source_id,
                        "kind": "environment",
                        "unobserved": list(delta.get("unobserved", [])),
                        "reason": "Источник обследован частично; необследованные единицы не проверены и сохраняют прежнюю базу.",
                    }
                    if guard is not None:
                        apply_metadata_restoration(
                            partial_entry, restore_source_metadata(root, source, guard, partial=True)
                        )
                    local_after = source_index_snapshot(corpus_root, source.source_id).get(source.source_id, {})
                    lost = [
                        unit_id for unit_id in delta.get("unobserved", [])
                        if unit_id in local_before and unit_id not in local_after
                    ]
                    if lost:
                        partial_entry["reason"] += (
                            " Частичный ответ убрал из локального индекса единицы "
                            + ", ".join(lost)
                            + "; они не считаются исчезнувшими, восстановите их по Git."
                        )
                        partial_entry["index_modified"] = True
                    partial_sources.append(partial_entry)
                else:
                    checked_sources.append(source.source_id)
                if evidence_record is not None:
                    evidence_records.append(evidence_record)
            else:
                entry = unchecked_index_entry(source.source_id, result.status, result.message)
                if guard is not None:
                    apply_metadata_restoration(entry, restore_source_metadata(root, source, guard, partial=False))
                if source_index_snapshot(corpus_root, source.source_id).get(source.source_id, {}) != local_before:
                    entry["reason"] += (
                        " Неуспешная операция изменила локальный индекс источника; изменения не учтены "
                        "в дельте и не сдвигают базу, проверьте их по Git."
                    )
                    entry["index_modified"] = True
                unchecked.append(entry)
            results.append(result)
        except OperationsError as exc:
            message = safe_adapter_message(str(exc))
            if stored_evidence is not None:
                agent_pending.append(source.source_id)
                message += " Агенту нужно перепроверить источник и снова записать свидетельство."
            result = AdapterResult(source.source_id, source.adapter, "index", "fetch-error", message, ())
            results.append(result)
            failed_attempts.append({"source_id": source.source_id, "operation": "index", "error": message})
            entry = unchecked_index_entry(source.source_id, "fetch-error", message, "failure")
            if guard is not None:
                apply_metadata_restoration(entry, restore_source_metadata(root, source, guard, partial=False))
            unchecked.append(entry)
    try:
        observed_after = source_index_snapshot(corpus_root)
    except OperationsError as exc:
        observed_after = confirmed_after
        failed_attempts.append({"source_id": "__pipeline__", "operation": "snapshot", "error": safe_adapter_message(str(exc))})
    delta = aggregate_index_delta(deltas)
    complete = not unchecked and not partial_sources and not agent_pending
    index_sync = {
        "status": "completed" if complete else "incomplete",
        "sources_checked": len(deltas),
        "sources_total": len(refreshable),
        "checked_at": checked_at,
        "checked_sources": checked_sources,
        "partial_sources": partial_sources,
        "unchecked_sources": unchecked,
        "agent_pending": agent_pending,
        "incomplete_sources": [
            *unchecked,
            *partial_sources,
            *(
                {
                    "source_id": source_id,
                    "status": "manual-required",
                    "kind": "agent_evidence",
                    "reason": "Индекс должен обновить агент по agent_route и предъявить свидетельство.",
                }
                for source_id in agent_pending
            ),
        ],
        "delta": delta,
        "baseline": baseline,
        "after": confirmed_after,
        "last_successful_after": confirmed_after,
        "observed_after": observed_after,
        "baseline_observations": previous_observations,
        "observations": observations,
        "adapter_results": [
            {
                "source_id": result.source_id,
                "adapter": result.adapter,
                "operation": result.operation,
                "status": result.status,
                "message": result.message,
                "changed_paths": list(result.changed_paths),
            }
            for result in results
        ],
        "failed_attempts": failed_attempts,
        "agent_evidence": evidence_records,
    }
    return results, index_sync


def run_operational_check(
    root: Path, corpus_root: Path, policy: Path | None
) -> OperationalCheckResult:
    validator = Path(__file__).resolve().parents[2] / "kc-inventory" / "scripts" / "validate-corpus-layout.py"
    argv = [sys.executable, str(validator), str(corpus_root), "--operational", "--output", "json"]
    if policy is not None:
        argv.extend(["--operational-policy", repo_relative(corpus_root, policy)])
    process = subprocess.run(argv, cwd=root, capture_output=True, text=True, encoding="utf-8")
    try:
        data = json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        raise OperationsError(f"Операционная проверка корпуса не вернула JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise OperationsError("Операционная проверка корпуса вернула неверный JSON.")
    def findings(name: str) -> tuple[dict[str, Any], ...]:
        value = data.get(name, [])
        if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
            raise OperationsError(f"Операционная проверка вернула неверное поле {name}.")
        return tuple(value)
    errors = data.get("contract_errors", [])
    if not isinstance(errors, list) or not all(isinstance(entry, str) for entry in errors):
        raise OperationsError("Операционная проверка вернула неверные ошибки договора.")
    blockers = findings("blockers")
    if any(finding.get("blocker_code") not in BLOCKER_CODES for finding in blockers):
        raise OperationsError("Операционная проверка вернула блокер вне закрытого перечня.")
    return OperationalCheckResult(process.returncode, tuple(errors), blockers, findings("quality_warnings"), findings("suppressed"))


EXECUTOR_NOT_CONFIGURED_HINT = (
    "закрыть вручную после содержательной работы можно через --complete-global-stage"
)


def format_completed_global_stages(run_state: dict[str, Any]) -> str:
    completed = run_state.get("completed_global_stages", [])
    if not completed:
        return "нет"
    completions = run_state.get("global_stage_completions", {})
    if not isinstance(completions, dict):
        completions = {}
    parts = []
    for stage in completed:
        manual = completions.get(stage)
        if isinstance(manual, dict) and manual.get("evidence"):
            evidence = ", ".join(manual["evidence"])
            parts.append(f"{stage} (вручную: {evidence})")
        else:
            parts.append(stage)
    return ", ".join(parts)


def format_command_failure_lines(run_state: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for entry in run_state.get("environment_deferred", []):
        if not isinstance(entry, dict) or entry.get("reason") not in COMMAND_FAILURE_REASONS:
            continue
        line = (
            f"  - {entry.get('queue')}: {entry.get('id')} ({entry.get('reason')}, {entry.get('kind')}); "
            f"{entry.get('detail')}"
        )
        if entry.get("repeated"):
            line += f" Сбой повторяется подряд: {entry.get('consecutive_failures')}."
        if entry.get("scope") == "queue":
            line += " Команда без scope: unit отложила очередь целиком; переведите её на запуск по единице."
        lines.append(line)
    return lines


def format_resource_waiting_lines(run_state: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for entry in run_state.get("resource_waiting", []):
        if not isinstance(entry, dict):
            continue
        hint = f"; {EXECUTOR_NOT_CONFIGURED_HINT}" if entry.get("reason") == "executor_not_configured" else ""
        lines.append(f"  - {entry.get('queue')}: {entry.get('reason')}{hint}")
    return lines


def render_report(
    corpus_root: Path,
    queues: dict[str, list[dict[str, str]]],
    command_results: list[CommandResult],
    index_counts: tuple[int, int] | None,
    adapter_results: list[AdapterResult] | None = None,
    operational_check: OperationalCheckResult | None = None,
    run_state: dict[str, Any] | None = None,
) -> str:
    lines = [
        "# Операционный отчёт корпуса",
        "",
        f"Создан: {datetime.now(UTC).isoformat()}",
        f"Корень корпуса: {corpus_root}",
        "",
        "## Очереди",
        "",
    ]
    if run_state is not None:
        lines[5:5] = [
            "## Состояние прохода",
            "",
            f"- run_id: {run_state['run_id']}",
            f"- status: {run_state['status']}",
            f"- reason_code: {run_state['reason_code']}",
            f"- доступных задач: {run_state['available_task_count']}",
            f"- задач с внешним блокером: {run_state['blocked_task_count']}",
            f"- коды внешних блокеров: {', '.join(run_state.get('blocker_codes', [])) or 'нет'}",
            (
                "- активных групп решений: "
                f"{len(run_state.get('human_decision_groups', []))} "
                f"из {run_state.get('human_decision_group_count', 0)}"
            ),
            (
                "- групп за пределами бюджета внимания: "
                f"{run_state.get('human_decision_group_overflow', 0)}"
            ),
            (
                "- задач, отложенных до среды с доступом к источнику: "
                f"{sum(entry.get('reason') not in COMMAND_FAILURE_REASONS for entry in run_state.get('environment_deferred', []))}"
            ),
            (
                "- задач, отложенных после сбоя команды проекта: "
                f"{sum(entry.get('reason') in COMMAND_FAILURE_REASONS for entry in run_state.get('environment_deferred', []))}"
            ),
            *format_command_failure_lines(run_state),
            (
                "- очередей в ожидании ресурсов: "
                f"{len(run_state.get('resource_waiting', []))}"
            ),
            *format_resource_waiting_lines(run_state),
            f"- завершённые глобальные стадии: {format_completed_global_stages(run_state)}",
            (
                "- активный исполнитель: "
                + (
                    f"{run_state['active_executor'].get('queue', 'неизвестная очередь')} "
                    f"({run_state['active_executor'].get('command_id', 'неизвестная команда')}, "
                    f"PID {run_state['active_executor'].get('pid', 'неизвестен')}, "
                    f"heartbeat {run_state['active_executor'].get('heartbeat_at', 'неизвестен')})"
                    if isinstance(run_state.get('active_executor'), dict)
                    else "нет"
                )
            ),
            "",
        ]
        summary = run_state.get("owner_summary")
        if isinstance(summary, dict):
            units = summary.get("units", {})
            statements = summary.get("statements", {}).get("counts", {}) if isinstance(summary.get("statements"), dict) else {}
            lines[5:5] = [
                "## Итоговая сводка для владельца",
                "",
                f"- run_id: {summary.get('run_id', run_state.get('run_id'))}",
                f"- конечное состояние: {summary.get('status', run_state.get('status'))} ({summary.get('reason_code', '')})",
                f"- политика переноса: {summary.get('transfer_policy', 'apply_now')}",
                f"- источников проверено: {summary.get('sources_checked', 0)} из {summary.get('sources_total', summary.get('sources_checked', 0))}",
                (
                    "- единицы: "
                    f"добавлено {units.get('added', 0)}, изменено {units.get('changed', 0)}, "
                    f"исчезло {units.get('removed', 0)}, неизменно {units.get('unchanged', 0)}; "
                    f"дополнительные измерения: нерелевантные {summary.get('additional_unit_dimensions', {}).get('rejected', 0)}, "
                    f"только технические {summary.get('additional_unit_dimensions', {}).get('technical_only', 0)}"
                ),
                f"- только технических изменений: {summary.get('technical_only_units', 0)} (подмножество изменённых)",
                (
                    "- утверждения: "
                    f"добавлено {statements.get('added', 0)}, изменено {statements.get('changed', 0)}, "
                    f"устарело {statements.get('obsolete', 0)}, непроверено {statements.get('unverified', 0)}"
                ),
                f"- существенные сведения: {len(summary.get('significant_changes', []))}",
                f"- затронутые поверхности: {', '.join(summary.get('affected_surfaces', [])) or 'нет'}",
                f"- применено изменений: {len(summary.get('applied_changes', []))}",
                f"- предложено изменений: {len(summary.get('proposed_changes', []))}",
                f"- решений владельца требуется: {len(summary.get('owner_decisions', []))}",
                f"- без изменений (no_change): {len(summary.get('no_change_findings', []))}",
                f"- блокеров и ограничений: {len(summary.get('blockers', [])) + len(summary.get('limitations', []))}",
            ]
            for blocker in summary.get("blockers", []):
                if isinstance(blocker, dict):
                    lines.append(
                        "  - блокер: "
                        + "; ".join(f"{key}={value}" for key, value in blocker.items())
                    )
            for limitation in summary.get("limitations", []):
                if isinstance(limitation, dict):
                    lines.append(
                        "  - ограничение: "
                        + "; ".join(f"{key}={value}" for key, value in limitation.items())
                    )
            if summary.get("no_change_reason"):
                lines.append(f"- почему нет существенных предложений: {summary['no_change_reason']}")
            for unit in summary.get("unit_entries", []):
                lines.append(
                    "  - единица "
                    f"{unit.get('id')}: {unit.get('title') or 'без названия'}; "
                    f"source_id={unit.get('source_id')}; категория={unit.get('category')}; "
                    f"классификация={unit.get('classification')}"
                )
            for statement in summary.get("statement_entries", []):
                lines.append(
                    "  - утверждение "
                    f"{statement.get('id')}: {statement.get('text')}; "
                    f"provenance={statement.get('source_id')}/{statement.get('item_id')}; "
                    f"артефакт={statement.get('artifact')}"
                )
            for finding in summary.get("no_change_findings", []):
                lines.append(
                    f"  - no_change {finding.get('id')}: причина={finding.get('reason')}; "
                    f"утверждения={', '.join(finding.get('statements', [])) or 'нет'}; "
                    f"основание={finding.get('basis')}; источник={finding.get('source')}; "
                    f"поверхности={', '.join(finding.get('affected_surfaces', []))}"
                )
            for finding in summary.get("applied_changes", []):
                evidence = next((entry for entry in summary.get("transfer_evidence", []) if entry.get("finding_id") == finding.get("id")), {})
                lines.append(
                    "  - применено "
                    f"{finding.get('id')}: основание={finding.get('basis')}; "
                    f"единицы={finding.get('source_delta', {}).get('unit_ids', [])}; "
                    f"поверхности={', '.join(finding.get('affected_surfaces', []))}; "
                    f"результат={finding.get('expected_result')}; правка={finding.get('recommended_change')}; "
                    f"фактические пути={evidence.get('changed_paths', []) + evidence.get('preexisting_paths', [])}"
                )
            for finding in summary.get("proposed_changes", []):
                lines.append(
                    "  - предложение "
                    f"{finding.get('id')}: основание={finding.get('basis')}; "
                    f"источник={finding.get('source')}; поверхности={', '.join(finding.get('affected_surfaces', []))}; "
                    f"единицы={finding.get('source_delta', {}).get('unit_ids', [])}; "
                    f"результат={finding.get('expected_result')}; правка={finding.get('recommended_change')}; "
                    f"готовность применения={finding.get('apply_status', 'ready')}"
                )
                if finding.get("configuration_gap"):
                    lines.append(f"    - требуется настройка: {finding['configuration_gap']}")
            for decision in summary.get("owner_decisions", []):
                lines.append(
                    f"  - решение владельца {decision.get('id')}: {decision.get('decision')}; "
                    f"основание={decision.get('basis')}; источник={decision.get('source')}; "
                    f"поверхности={', '.join(decision.get('affected_surfaces', []))}"
                )
            model_evals = summary.get("model_evals")
            if isinstance(model_evals, dict):
                lines.append(f"- модельные evals: {model_evals.get('status')}; {model_evals.get('residual_risk')}")
            lines.append("")
    for name in QUEUE_ORDER:
        entries = queues[name]
        lines.append(f"- {name}: {len(entries)}")
        for entry in entries:
            location = f" ({entry['path']})" if entry["path"] else ""
            blocker = (
                f", blocker_code={entry['blocker_code']}"
                if entry.get("blocker_code")
                else ""
            )
            lines.append(f"  - {entry['id']}{location}: {entry['reason']}{blocker}")
    if command_results:
        lines.extend(["", "## Команды", ""])
        for result in command_results:
            changed = ", ".join(result.changed_paths) or "нет"
            lines.append(f"- {result.command_id}: код {result.returncode}; изменено: {changed}")
    if adapter_results:
        lines.extend(["", "## Адаптеры", ""])
        for result in adapter_results:
            changed = ", ".join(result.changed_paths) or "нет"
            operation = "" if result.operation == "fetch" else f", {result.operation}"
            lines.append(
                f"- {result.source_id} ({result.adapter}{operation}): "
                f"{result.status}; {result.message}; изменено: {changed}"
            )
    if index_counts is not None:
        lines.extend(["", "## Индексы", "", f"- единиц: {index_counts[0]}", f"- утверждений: {index_counts[1]}"])
    if run_state is not None and isinstance(run_state.get("index_sync"), dict):
        index_sync = run_state["index_sync"]
        delta_counts = index_sync.get("delta", {}).get("counts", {})
        lines.extend(
            [
                "",
                "## Дельта индексов источников",
                "",
                f"- состояние обновления: {index_sync.get('status')}",
                f"- источников проверено: {index_sync.get('sources_checked', 0)} из {index_sync.get('sources_total', 0)}",
                (
                    "- единицы: "
                    f"добавлено {delta_counts.get('added', 0)}, изменено {delta_counts.get('changed', 0)}, "
                    f"исчезло {delta_counts.get('removed', 0)}, неизменно {delta_counts.get('unchanged', 0)}, "
                    f"только технически {delta_counts.get('technical_only', 0)}, "
                    f"дополнительное измерение rejected {delta_counts.get('rejected', 0)}"
                ),
            ]
        )
        for entry in index_sync.get("incomplete_sources", []):
            kind = f" [{entry.get('kind')}]" if entry.get("kind") else ""
            lines.append(f"  - источник {entry.get('source_id')}{kind}: {entry.get('reason')}")
        reviewed = index_sync.get("reviewed_baselines")
        if reviewed:
            lines.append(f"- база сравнения сдвинута после анализа влияния: {', '.join(reviewed)}")
    if operational_check is not None:
        lines.extend(
            [
                "",
                "## Операционная проверка текущего состояния",
                "",
                f"- ошибки договора: {len(operational_check.contract_errors)}",
                f"- блокеры доступа: {len(operational_check.blockers)}",
                f"- предупреждения качества: {len(operational_check.quality_warnings)}",
                f"- подавлено правилом или метаданными: {len(operational_check.suppressed)}",
            ]
        )
        for finding in (*operational_check.blockers, *operational_check.quality_warnings)[:10]:
            blocker = (
                f", blocker_code={finding.get('blocker_code')}"
                if finding.get("blocker_code")
                else ""
            )
            lines.append(
                f"  - {finding.get('path')}:{finding.get('line')}: "
                f"{finding.get('kind')}{blocker}"
            )
        for error in operational_check.contract_errors:
            lines.append(f"  - ошибка договора: {error}")
    lines.extend(["", "## Продолжение", "", "Следующий запуск начинает с указанных очередей. Необработанная единица остаётся в своей стадии, пока проектная команда или человек не изменят её состояние.", ""])
    return "\n".join(lines)


def report_path(root: Path, operations: dict[str, Any], explicit: Path | None) -> Path | None:
    if explicit is not None:
        return resolve_inside(root, str(explicit), "Путь отчёта")
    report = operations.get("report")
    if not isinstance(report, dict) or not isinstance(report.get("path"), str):
        return None
    return resolve_inside(root, report["path"], "report.path")


def state_path(root: Path, operations: dict[str, Any], explicit: Path | None) -> Path:
    if explicit is not None:
        return resolve_inside(root, str(explicit), "Путь состояния прохода")
    run_state = operations.get("run_state")
    if isinstance(run_state, dict) and isinstance(run_state.get("path"), str):
        return resolve_inside(root, run_state["path"], "run_state.path")
    return resolve_inside(root, ".local/state/corpus-pipeline.json", "Путь состояния прохода")


def read_run_state(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperationsError(f"Не удалось прочитать состояние прохода {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("contract_version") != 1:
        raise OperationsError(f"Состояние прохода {path} имеет неподдерживаемый договор.")
    if data.get("status") not in RUN_STATUSES:
        raise OperationsError(f"Состояние прохода {path} содержит неизвестный status.")
    if not isinstance(data.get("run_id"), str) or not data["run_id"]:
        raise OperationsError(f"Состояние прохода {path} не содержит строковый run_id.")
    if not isinstance(data.get("attempts"), int) or not isinstance(data.get("steps"), int):
        raise OperationsError(f"Состояние прохода {path} содержит неверные счётчики.")
    if data.get("transfer_policy") is not None and data.get("transfer_policy") not in TRANSFER_POLICIES:
        raise OperationsError(f"Состояние прохода {path} содержит неизвестную transfer_policy.")
    if data.get("index_sync") is not None and not isinstance(data.get("index_sync"), dict):
        raise OperationsError(f"Состояние прохода {path} содержит неверную index_sync.")
    agent_index = data.get("agent_index")
    if agent_index is not None and (
        not isinstance(agent_index, dict)
        or not isinstance(agent_index.get("corpus"), str)
        or not isinstance(agent_index.get("sources"), dict)
    ):
        raise OperationsError(f"Состояние прохода {path} содержит неверную agent_index.")
    sync = data.get("index_sync") or {}
    for field in ("observations", "baseline_observations"):
        if field in sync:
            if not isinstance(sync[field], dict) or not all(isinstance(key, str) and key for key in sync[field]):
                raise OperationsError(f"Состояние прохода {path} содержит неверный {field}.")
            for observation in sync[field].values():
                validate_source_observation(observation)
    if "impact_review_hash" in sync and (
        not isinstance(sync["impact_review_hash"], str)
        or re.fullmatch(r"[0-9a-f]{64}", sync["impact_review_hash"]) is None
    ):
        raise OperationsError(f"Состояние прохода {path} содержит неверный impact_review_hash.")
    queues = data.get("queues")
    if isinstance(queues, dict):
        for stage in QUEUE_ORDER:
            queues.setdefault(stage, [])
    if not isinstance(queues, dict) or any(
        not isinstance(queues.get(name), list)
        or any(not isinstance(entry, dict) for entry in queues[name])
        for name in QUEUE_ORDER
    ):
        raise OperationsError(f"Состояние прохода {path} содержит неполные очереди.")
    completed_global_stages = data.get("completed_global_stages", [])
    if (
        not isinstance(completed_global_stages, list)
        or not all(stage in GLOBAL_STAGES for stage in completed_global_stages)
        or len(set(completed_global_stages)) != len(completed_global_stages)
    ):
        raise OperationsError(
            f"Состояние прохода {path} содержит неверные глобальные стадии."
        )
    global_stage_completions = data.get("global_stage_completions")
    if global_stage_completions is not None:
        if not isinstance(global_stage_completions, dict):
            raise OperationsError(
                f"Состояние прохода {path} содержит неверный global_stage_completions."
            )
        for stage, completion in global_stage_completions.items():
            if stage not in GLOBAL_STAGES or stage not in completed_global_stages:
                raise OperationsError(
                    f"Состояние прохода {path} содержит запись global_stage_completions "
                    f"для стадии вне completed_global_stages: {stage}."
                )
            if not isinstance(completion, dict):
                raise OperationsError(
                    f"Состояние прохода {path} содержит неверную запись global_stage_completions "
                    f"для стадии {stage}."
                )
            completed_by = completion.get("completed_by")
            completed_at = completion.get("completed_at")
            evidence = completion.get("evidence")
            note = completion.get("note")
            if (
                not isinstance(completed_by, str)
                or not completed_by
                or not isinstance(completed_at, str)
                or not completed_at
                or not isinstance(evidence, list)
                or not evidence
                or not all(isinstance(item, str) and item for item in evidence)
                or (note is not None and not isinstance(note, str))
            ):
                raise OperationsError(
                    f"Состояние прохода {path} содержит неполную запись global_stage_completions "
                    f"для стадии {stage}."
                )
    return data


def reconcile_interrupted_run_state(
    path: Path,
    previous: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Turn an orphaned running state into a resumable pause before a new run."""
    if previous is None or previous.get("status") != "running":
        return previous
    active = previous.get("active_executor")
    if isinstance(active, dict) and active_process_matches(active):
        raise OperationsError(
            "В сохранённом состоянии указан живой исполнитель. Дождитесь его завершения, "
            "чтобы не создать дублирующий запуск."
        )
    reason_code = "executor_interrupted"
    message = (
        "Предыдущий исполнитель исчез без итоговой записи. Проход поставлен на "
        "возобновляемую паузу, очередь сохранена без заявления о работе."
    )
    if isinstance(active, dict) and (
        not isinstance(active.get("pid"), int)
        or (
            process_is_alive(active["pid"])
            and (
                not isinstance(active.get("process_started_ticks"), str)
                or process_started_ticks(active["pid"]) is None
            )
        )
    ):
        reason_code = "executor_identity_unknown"
        message = (
            "Контроллер был прерван в момент запуска команды, до фиксации PID. "
            "Автоматическое продолжение запрещено, чтобы не создать дублирующий запуск."
        )
    recovered = {
        **previous,
        "status": "failed" if reason_code == "executor_identity_unknown" else "paused_limit",
        "reason_code": reason_code,
        "updated_at": datetime.now(UTC).isoformat(),
        "active_executor": None,
        "message": message,
    }
    write_run_state(path, recovered)
    return recovered


def write_run_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temporary_path = Path(stream.name)
    try:
        os.replace(temporary_path, path)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


@contextmanager
def run_state_lock(path: Path) -> Any:
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        raise OperationsError(f"Не удалось открыть блокировку прохода {lock_path}: {exc}") from exc
    try:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperationsError(
                f"Проход с состоянием {path} уже выполняется другим процессом."
            ) from exc
        yield
    finally:
        stream.close()


def record_agent_index_evidence(
    root: Path,
    corpus_root: Path,
    destination_state: Path,
    source_id: str,
    result: str,
    note: str,
    observation_path: Path | None,
    attempts: list[str],
) -> int:
    if result not in {"changed", "no_change", "unavailable"}:
        raise OperationsError("Укажите результат changed, no_change или unavailable.")
    if (observation_path is not None and result == "unavailable") or (attempts and result != "unavailable"):
        raise OperationsError("--observation применяется для changed или no_change, --access-attempt — для unavailable.")
    with run_state_lock(destination_state):
        state = read_run_state(destination_state)
        if state is None or state["status"] == "completed":
            raise OperationsError("Нет незавершённого прохода. Запустите --run-pipeline до обновления индекса.")
        if state["status"] == "running" or state.get("reason_code") == "executor_identity_unknown":
            raise OperationsError("Нельзя записать свидетельство при незаконченной попытке. Проверьте --reconcile-state.")
        agent_index = state.get("agent_index")
        if agent_index is None:
            raise OperationsError("У прохода нет исходной карты. Завершите его через --agent-index-evidence либо начните новый проход с отдельным --state до правки индекса.")
        if agent_index["corpus"] != repo_relative(root, corpus_root):
            raise OperationsError("Сохранённое состояние агентного индекса относится к другому корпусу.")
        source = next((entry for entry in index_refresh_sources(corpus_root) if entry.source_id == source_id), None)
        if source is None or source.adapter != AGENT_ADAPTER or not valid_agent_route(root, source):
            raise OperationsError(f"У источника {source_id} нет действующего маршрута adapter: agent для операции index.")
        source_start = agent_index["sources"].get(source_id)
        if source_start is None:
            raise OperationsError(f"Для источника {source_id} не сохранена карта до обновления индекса.")
        if capture_error := source_start.get("capture_error"):
            raise OperationsError(f"Не удалось сохранить исходную карту источника {source_id}: {capture_error}")
        scope = valid_agent_write_scope(root, source, source.agent_route["write_scope"])
        if source_start["source_locator"] != source.locator or source_start["allowed_write_scope"] != scope:
            raise OperationsError(f"Локатор или write_scope источника {source_id} изменился с начала прохода.")
        observation = None
        if observation_path is not None:
            path = resolve_inside(root, str(observation_path), "Файл наблюдения источника")
            observation = validate_source_observation(load_yaml(path))
        strategy = source.card.get("storage_strategy", "snapshot_and_items")
        if result != "unavailable" and observation is None and requires_source_observation(source, strategy):
            raise OperationsError("Для этого источника нужен --observation. См. раздел «Наблюдение внешнего источника».")
        before = source_start["before"]
        after = source_index_snapshot(corpus_root, source_id).get(source_id, {})
        manifest = scoped_file_manifest(root, scope)
        evidence = {
            "contract_version": 1 if observation is None else 2,
            "run_id": state["run_id"],
            "source_id": source_id,
            "source_locator": source.locator,
            "operation": "index",
            "allowed_write_scope": scope,
            "checked_paths": list(manifest),
            "changed_paths": sorted(changed_fingerprint_paths(before["paths"], manifest)),
            "before": before,
            "after": {"snapshot_hash": snapshot_digest(after), "paths": manifest},
            "result": result,
            "note": note.strip(),
        }
        if observation is not None:
            evidence["observation"] = observation
        if attempts:
            evidence["attempts"] = attempts
        baseline_observations = (state.get("index_sync") or {}).get("baseline_observations", {})
        previous_observation = baseline_observations.get(source_id)
        record = validate_agent_index_evidence(
            root, source, evidence, repo_relative(root, destination_state), state["run_id"],
            {}, after, previous_observation,
            captured_before=before, current_manifest=manifest,
        )
        source_start["evidence"] = evidence
        source_start.pop("verified", None)
        if result != "unavailable" and (observation is None or observation["complete"]):
            source_start["verified"] = {
                "index_hash": agent_index_content_digest(after),
                "baseline_observation_hash": snapshot_digest(previous_observation),
                "record": record,
            }
        state["updated_at"] = datetime.now(UTC).isoformat()
        write_run_state(destination_state, state)
    print(f"Свидетельство для {source_id} записано в состояние прохода: {repo_relative(root, destination_state)}.")
    return 0


def blocker_codes(queues: dict[str, list[dict[str, str]]]) -> list[str]:
    return sorted(
        {
            entry["blocker_code"]
            for entry in queues["human_decision"]
            if entry.get("blocker_code") in BLOCKER_CODES
        }
    )


def max_active_decision_groups(operations: dict[str, Any]) -> int:
    settings = operations.get("human_attention")
    if settings is None:
        return DEFAULT_MAX_ACTIVE_DECISION_GROUPS
    if not isinstance(settings, dict):
        raise OperationsError("human_attention должен быть словарём.")
    value = settings.get("max_active_groups", DEFAULT_MAX_ACTIVE_DECISION_GROUPS)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise OperationsError("human_attention.max_active_groups должен быть целым числом от 1 до 100.")
    return value


def decision_groups(
    queues: dict[str, list[dict[str, str]]],
    operations: dict[str, Any],
) -> tuple[list[dict[str, Any]], int, int]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in queues["human_decision"]:
        blocker_code = entry.get("blocker_code", "owner_decision_required")
        reason = entry.get("reason", "")
        action_required = entry.get("action_required")
        if not isinstance(action_required, str) or not action_required:
            action_required = BLOCKER_ACTIONS.get(
                blocker_code, "Принять решение, недоступное автоматическому исполнителю."
            )
        decision_material = f"{action_required}\n{reason}"
        key = (blocker_code, decision_material)
        group = grouped.setdefault(
            key,
            {
                "decision_key": (
                    f"{blocker_code}:"
                    f"{hashlib.sha256(decision_material.encode('utf-8')).hexdigest()[:12]}"
                ),
                "blocker_code": blocker_code,
                "action_required": action_required,
                "reason": reason,
                "affected_count": 0,
                "automatic_attempts": [],
                "examples": [],
            },
        )
        group["affected_count"] += 1
        attempts = entry.get("automatic_attempts")
        if isinstance(attempts, list):
            for attempt in attempts:
                if (
                    isinstance(attempt, str)
                    and attempt
                    and attempt not in group["automatic_attempts"]
                ):
                    group["automatic_attempts"].append(attempt)
        if len(group["examples"]) < 3:
            group["examples"].append(
                {
                    "id": entry.get("id", ""),
                    "path": entry.get("path", ""),
                }
            )
    groups = [grouped[key] for key in sorted(grouped)]
    maximum = max_active_decision_groups(operations)
    return groups[:maximum], len(groups), max(0, len(groups) - maximum)


def start_run_state(
    previous: dict[str, Any] | None,
    queues: dict[str, list[dict[str, str]]],
    attempt_started_at: str,
    operations: dict[str, Any],
) -> dict[str, Any]:
    resumable = previous is not None and previous.get("status") != "completed"
    completed_global_stages = (
        list(previous.get("completed_global_stages", [])) if resumable else []
    )
    global_stage_completions = (
        dict(previous.get("global_stage_completions", {})) if resumable else {}
    )
    active_groups, group_count, overflow = decision_groups(queues, operations)
    return {
        "contract_version": 1,
        "run_id": previous["run_id"] if resumable else str(uuid.uuid4()),
        "status": "running",
        "reason_code": "attempt_started",
        "started_at": previous.get("started_at", attempt_started_at) if resumable else attempt_started_at,
        "updated_at": attempt_started_at,
        "completed_at": None,
        "attempts": int(previous.get("attempts", 0)) + 1 if resumable else 1,
        "steps": int(previous.get("steps", 0)) if resumable else 0,
        "available_task_count": available_task_count(queues),
        "blocked_task_count": len(queues["human_decision"]),
        "blocker_codes": blocker_codes(queues),
        "human_decision_groups": active_groups,
        "human_decision_group_count": group_count,
        "human_decision_group_overflow": overflow,
        "completed_global_stages": completed_global_stages,
        "global_stage_completions": global_stage_completions,
        "resource_waiting": [],
        "active_executor": None,
        "queues": queues,
        "transfer_policy": effective_transfer_policy(operations),
        "index_sync": previous.get("index_sync") if resumable else None,
        "owner_summary": previous.get("owner_summary") if resumable else None,
        "message": "Попытка автономного прохода начата.",
    }


def finish_run_state(
    running: dict[str, Any],
    result: PipelineResult,
    operations: dict[str, Any],
) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    active_groups, group_count, overflow = decision_groups(result.queues, operations)
    return {
        **running,
        "status": result.status,
        "reason_code": result.reason_code,
        "updated_at": now,
        "completed_at": now if result.status == "completed" else None,
        "steps": int(running.get("steps", 0)) + result.steps,
        "available_task_count": available_task_count(result.queues),
        "blocked_task_count": len(result.queues["human_decision"]),
        "blocker_codes": blocker_codes(result.queues),
        "human_decision_groups": active_groups,
        "human_decision_group_count": group_count,
        "human_decision_group_overflow": overflow,
        "completed_global_stages": list(result.completed_global_stages),
        "resource_waiting": list(result.resource_waiting),
        "environment_deferred": list(running.get("environment_deferred", [])),
        "active_executor": None,
        "queues": result.queues,
        "message": result.message,
    }


def complete_global_stage(
    root: Path,
    corpus_root: Path,
    operations: dict[str, Any],
    destination_state: Path,
    stage: str,
    evidence_args: list[str],
    note: str | None,
) -> int:
    """Manually mark a global stage as done when no project command is configured for it.

    This is the only sanctioned way to close ``concepts``, ``impact_audit``,
    ``apply_changes`` or ``corpus_validation`` when the stage has no registered
    executor: see ADR-0008. It never runs a command and never touches the
    corpus; it only records who closed the stage and which artefact proves it.
    """
    if configured_commands(operations, stage):
        raise OperationsError(
            f"Для стадии {stage} зарегистрирован исполнитель; ручное закрытие запрещено. "
            "Исправьте команду или явно снимите её из настроек операций через kc-setup."
        )
    with run_state_lock(destination_state):
        previous_state = read_run_state(destination_state)
        if previous_state is None:
            raise OperationsError(
                f"Состояние прохода {destination_state} не найдено; закрывать глобальную стадию нечем."
            )
        previous_state = reconcile_interrupted_run_state(destination_state, previous_state)
        if previous_state.get("reason_code") == "executor_identity_unknown":
            raise OperationsError(
                "Нельзя закрыть глобальную стадию без надёжной идентичности предыдущего "
                "исполнителя. Сначала подтвердите отсутствие его последствий."
            )
        if previous_state.get("status") == "completed":
            raise OperationsError(
                "Проход уже в статусе completed; закрывать отдельную глобальную стадию не требуется."
            )
        completed_global_stages = list(previous_state.get("completed_global_stages", []))
        if stage in completed_global_stages:
            print(f"Глобальная стадия {stage} уже закрыта; изменений не потребовалось.")
            return 0
        if not evidence_args:
            raise OperationsError(
                "--complete-global-stage требует минимум один --evidence с существующим артефактом."
            )
        evidence_paths: list[str] = []
        for raw_path in evidence_args:
            resolved = resolve_inside(root, raw_path, "Путь --evidence")
            if not resolved.exists():
                raise OperationsError(f"Путь --evidence не существует: {raw_path}")
            evidence_paths.append(raw_path)
        normalized_names = normalized_artifacts(operations)
        # Работа, отложенная до другой среды или после сбоя команды, не задерживает глобальные стадии.
        unchecked_sources = unchecked_source_ids(previous_state.get("index_sync"))
        failed_entries = [
            entry for entry in previous_state.get("environment_deferred", [])
            if isinstance(entry, dict) and entry.get("reason") in COMMAND_FAILURE_REASONS
        ]
        failed_keys = {(entry.get("queue"), entry.get("id")) for entry in failed_entries}

        def deferrable_queues(stages: set[str]) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, Any]]]:
            rebuilt, deferred = defer_unchecked_source_tasks(
                build_run_queues(corpus_root, normalized_names, root, stages), unchecked_sources
            )
            for name in PRIMARY_QUEUES:
                rebuilt[name] = [task for task in rebuilt[name] if (name, task.get("id")) not in failed_keys]
            return rebuilt, [*deferred, *failed_entries]

        queues_before, _ = deferrable_queues(set(completed_global_stages))
        pending_primary = [name for name in PRIMARY_QUEUES if queues_before[name]]
        if pending_primary:
            raise OperationsError(
                "Первичный контур очередей не пуст: "
                f"{', '.join(pending_primary)}. Ручное закрытие глобальной стадии допустимо "
                "только когда в первичном контуре нет работы, выполнимой в текущей среде."
            )
        pending_global = [name for name in GLOBAL_STAGES if queues_before[name]]
        if not pending_global or pending_global[0] != stage:
            expected = pending_global[0] if pending_global else "ни одной (все стадии уже закрыты)"
            raise OperationsError(
                f"Нарушен порядок глобальных стадий: следующая незакрытая стадия — {expected}, "
                f"а не {stage}."
            )
        if stage in {"impact_audit", "apply_changes"}:
            sync = previous_state.get("index_sync")
            if (
                not isinstance(sync, dict)
                or sync.get("agent_pending")
                or sync.get("index_refresh_error")
                or sync.get("index_rebuild_error")
            ):
                raise OperationsError(
                    "Ручное закрытие анализа требует выполненного обновления индексов: без ожидающих "
                    "свидетельств агента и ошибок обновления."
                )
            digest = check_impact_review(
                root, corpus_root, operations, sync, run_statement_baseline(previous_state)
            )
            if stage == "apply_changes" and sync.get("impact_review_hash") != digest:
                raise OperationsError("Основания или отчёт анализа влияния изменились: повторите полный проход для пересмотра impact_audit.")
            sync["impact_review_hash"] = digest
        completed_at = datetime.now(UTC).isoformat()
        completed_global_stages.append(stage)
        completions = dict(previous_state.get("global_stage_completions", {}))
        completions[stage] = {
            "completed_by": "manual",
            "completed_at": completed_at,
            "evidence": evidence_paths,
            "note": note,
        }
        new_queues, environment_deferred = deferrable_queues(set(completed_global_stages))
        active_groups, group_count, overflow = decision_groups(new_queues, operations)
        resource_waiting = [
            entry
            for entry in previous_state.get("resource_waiting", [])
            if isinstance(entry, dict) and new_queues.get(entry.get("queue"))
        ]
        updated_state = {
            **previous_state,
            "completed_global_stages": completed_global_stages,
            "global_stage_completions": completions,
            "queues": new_queues,
            "available_task_count": available_task_count(new_queues),
            "blocked_task_count": len(new_queues["human_decision"]),
            "blocker_codes": blocker_codes(new_queues),
            "human_decision_groups": active_groups,
            "human_decision_group_count": group_count,
            "human_decision_group_overflow": overflow,
            "resource_waiting": resource_waiting,
            "environment_deferred": environment_deferred,
            "updated_at": completed_at,
            "message": (
                f"Глобальная стадия {stage} закрыта вручную (evidence: "
                f"{', '.join(evidence_paths)})."
            ),
        }
        summary = previous_state.get("owner_summary")
        if (
            "impact_audit" not in previous_state.get("completed_global_stages", [])
            and isinstance(summary, dict)
            and summary.get("reason_code") == "impact_report_invalid"
            and previous_state.get("reason_code") != "impact_report_invalid"
        ):
            # Older versions could save a false failure before impact review.
            updated_state["owner_summary"] = None
        write_run_state(destination_state, updated_state)
    print(f"Глобальная стадия {stage} закрыта вручную.")
    print(render_report(corpus_root, updated_state["queues"], [], None, [], None, updated_state))
    print(f"Состояние прохода записано: {repo_relative(root, destination_state)}")
    return 0


def run_pipeline(
    root: Path,
    corpus_root: Path,
    operations: dict[str, Any],
    max_steps: int | None,
    completed_global_stages: set[str],
    activity_callback: Callable[[dict[str, Any] | None, dict[str, list[dict[str, str]]]], None] | None = None,
    *,
    transfer_policy: str = "apply_now",
    index_sync: dict[str, Any] | None = None,
    statement_baseline: dict[str, dict[str, Any]] | None = None,
    unchecked_sources: set[str] | frozenset[str] = frozenset(),
    index_incomplete: bool = False,
    previous_failures: dict[str, int] | None = None,
    command_failures: list[dict[str, Any]] | None = None,
) -> PipelineResult:
    normalized_names = normalized_artifacts(operations)
    environment_deferred: list[dict[str, Any]] = []
    # Задачи первичного контура, отложенные до следующей попытки после сбоя команды (ADR-0015).
    failed_tasks: dict[tuple[str, str], dict[str, Any]] = {}
    previous_failures = previous_failures or {}

    def rebuild_queues() -> dict[str, list[dict[str, str]]]:
        rebuilt, deferred = defer_unchecked_source_tasks(
            build_run_queues(corpus_root, normalized_names, root, completed_global_stages),
            unchecked_sources,
        )
        for name in PRIMARY_QUEUES:
            rebuilt[name] = [task for task in rebuilt[name] if (name, task.get("id", "")) not in failed_tasks]
        environment_deferred[:] = [*deferred, *failed_tasks.values()]
        if command_failures is not None:
            command_failures[:] = list(failed_tasks.values())
        return rebuilt

    def defer_failed(
        name: str,
        tasks: list[dict[str, str]],
        reason: str,
        kind: str,
        detail: str,
        unit_scoped: bool,
    ) -> None:
        for task in tasks:
            key = f"{name}:{task.get('id', '')}"
            count = previous_failures.get(key, 0) + 1
            failed_tasks[(name, task.get("id", ""))] = {
                **task,
                "queue": name,
                "reason": reason,
                "kind": kind,
                "detail": detail,
                "scope": "unit" if unit_scoped else "queue",
                "consecutive_failures": count,
                "repeated": count >= 2,
            }

    queues = rebuild_queues()
    results: list[CommandResult] = []
    steps = 0
    resource_waiting: dict[str, str] = {}
    transfer_evidence: list[dict[str, Any]] = []

    def completed_stages() -> tuple[str, ...]:
        return tuple(stage for stage in GLOBAL_STAGES if stage in completed_global_stages)

    while True:
        if (
            max_steps is not None
            and steps >= max_steps
            and any(queues[name] for name in AUTOMATED_QUEUES)
        ):
            return PipelineResult(
                "paused_limit",
                "step_limit_reached",
                queues,
                tuple(results),
                steps,
                "Лимит попытки исчерпан. Проход не завершён и будет продолжен из сохранённой очереди.",
                completed_stages(),
                tuple(
                    {"queue": name, "reason": reason}
                    for name, reason in sorted(resource_waiting.items())
                    if queues[name]
                ),
            )
        queue, waiting = runnable_queue(root, operations, queues, transfer_policy)
        resource_waiting.update(
            {entry["queue"]: entry["reason"] for entry in waiting}
        )
        if queue is not None:
            resource_waiting.pop(queue, None)
        if queue is None:
            automatic_tail = any(queues[name] for name in AUTOMATED_QUEUES)
            if automatic_tail:
                waiting_entries = tuple(
                    {"queue": name, "reason": reason}
                    for name, reason in sorted(resource_waiting.items())
                    if queues[name]
                )
                if waiting_entries and all(entry["reason"] == "executor_not_configured" for entry in waiting_entries):
                    return PipelineResult(
                        "awaiting_agent_task",
                        "agent_task_required",
                        queues,
                        tuple(results),
                        steps,
                        "Содержательная очередь ожидает ограниченный task packet штатного агента.",
                        completed_stages(),
                        waiting_entries,
                    )
                return PipelineResult(
                    "paused_resources",
                    "no_runnable_automatic_task",
                    queues,
                    tuple(results),
                    steps,
                    "Автоматический хвост остался, но ни одна готовая очередь сейчас не исполнима.",
                    completed_stages(),
                    waiting_entries,
                )
            if index_incomplete or unchecked_sources or environment_deferred:
                return PipelineResult(
                    "environment_limited",
                    "environment_limited",
                    queues,
                    tuple(results),
                    steps,
                    "Доступная в этой среде работа выполнена. Непроверенные источники и отложенные "
                    "задачи ждут повторного запуска там, где источник доступен.",
                    completed_stages(),
                    (),
                    transfer_evidence=tuple(transfer_evidence),
                )
            if queues["human_decision"]:
                return PipelineResult(
                    "waiting_external",
                    "external_blockers_remaining",
                    queues,
                    tuple(results),
                    steps,
                    "Доступная работа исчерпана. Проход ждёт перечисленных внешних решений.",
                    completed_stages(),
                    tuple(
                        {"queue": name, "reason": reason}
                        for name, reason in sorted(resource_waiting.items())
                        if queues[name]
                    ),
                )
            return PipelineResult(
                "completed",
                "all_queues_empty",
                queues,
                tuple(results),
                steps,
                "Все очереди прохода пусты.",
                completed_stages(),
                (),
                transfer_evidence=tuple(transfer_evidence),
            )
        before = stage_fingerprint(queues, queue)
        apply_findings: list[dict[str, Any]] = []
        apply_before: dict[str, str] = {}
        if queue == "apply_changes":
            try:
                apply_findings = load_impact_findings(
                    root,
                    operations,
                    required=transfer_policy == "propose_only",
                )
                validate_impact_findings(
                    root, corpus_root, operations, apply_findings, index_sync,
                    statement_baseline=statement_baseline,
                )
                if index_sync is not None and index_sync.get("impact_review_hash") != impact_review_digest(root, corpus_root, operations, index_sync):
                    raise OperationsError("Основания или отчёт анализа влияния изменились до переноса.")
            except OperationsError as exc:
                return PipelineResult(
                    "failed",
                    "proposal_report_missing",
                    queues,
                    tuple(results),
                    steps,
                    f"Стадия apply_changes не может использовать отчёт влияния: {exc}",
                    completed_stages(),
                )
            if transfer_policy == "apply_now":
                apply_before = git_file_fingerprints(root)
        if queue == "apply_changes" and transfer_policy == "propose_only":
            proposal_count = sum(finding["status"] == "apply_now" for finding in apply_findings)
            results.append(
                CommandResult(
                    "apply_changes:propose_only",
                    0,
                    (),
                    f"Изменения продукта не применялись; предложений: {proposal_count}.",
                )
            )
            completed_global_stages.add(queue)
            steps += 1
            queues = rebuild_queues()
            if activity_callback is not None:
                activity_callback(None, queues)
            continue
        if queue == "apply_changes" and transfer_policy == "apply_now":
            try:
                transfer_evidence.extend(apply_controlled_change_sets(root, apply_findings))
            except OperationsError as exc:
                queues = rebuild_queues()
                return PipelineResult(
                    "failed",
                    "apply_evidence_missing",
                    queues,
                    tuple(results),
                    steps,
                    f"Стадия apply_changes не подтверждена: {exc}",
                    completed_stages(),
                    transfer_evidence=tuple(transfer_evidence),
                )
            results.append(
                CommandResult(
                    "apply_changes:controlled_change_set",
                    0,
                    tuple(sorted(path for evidence in transfer_evidence for path in evidence["target_paths"])),
                    "Декларативные изменения проверены и применены контроллером.",
                )
            )
            steps += 1
            completed_global_stages.add(queue)
            queues = rebuild_queues()
            if activity_callback is not None:
                activity_callback(None, queues)
            continue
        isolated = queue in PRIMARY_QUEUES
        unit_scoped = isolated and stage_is_unit_scoped(operations, queue)
        task = queues[queue][0] if unit_scoped else None
        attempted = [task] if task is not None else list(queues[queue])
        try:
            stage_results = run_commands(
                root,
                operations,
                queue,
                (
                    lambda activity: activity_callback(
                        {**activity, "queue": queue} if activity is not None else None,
                        queues,
                    )
                    if activity_callback is not None
                    else None
                ),
                transfer_policy=transfer_policy,
                corpus_root=corpus_root,
                task=task,
            )
        except CommandLaunchError as exc:
            if not isolated:
                queues = rebuild_queues()
                return PipelineResult(
                    "failed",
                    "execution_contract_error",
                    queues,
                    tuple(results),
                    steps,
                    f"Исполнитель очереди {queue} нарушил договор операций: {exc}",
                    completed_stages(),
                )
            # Отсутствующий инструмент — ограничение среды, а не ошибка договора (ФТ-015).
            defer_failed(queue, attempted, "command_unavailable", "environment", str(exc), unit_scoped)
            steps += 1
            queues = rebuild_queues()
            if activity_callback is not None:
                activity_callback(None, queues)
            continue
        except OperationsError as exc:
            queues = rebuild_queues()
            return PipelineResult(
                "failed",
                "execution_contract_error",
                queues,
                tuple(results),
                steps,
                f"Исполнитель очереди {queue} нарушил договор операций: {exc}",
                completed_stages(),
            )
        results.extend(stage_results)
        steps += 1
        failed_result = next((result for result in stage_results if result.returncode != 0), None)
        if failed_result is not None and isolated:
            defer_failed(
                queue,
                attempted,
                "command_failed",
                "failure",
                f"Команда {failed_result.command_id} завершилась с кодом {failed_result.returncode}.",
                unit_scoped,
            )
            queues = rebuild_queues()
            if activity_callback is not None:
                activity_callback(None, queues)
            continue
        if failed_result is not None:
            queues = rebuild_queues()
            return PipelineResult(
                "failed",
                "stage_command_failed",
                queues,
                tuple(results),
                steps,
                f"Исполнитель очереди {queue} завершился с ошибкой.",
                completed_stages(),
            )
        if queue == "apply_changes" and transfer_policy == "apply_now":
            try:
                transfer_evidence.extend(
                    validate_apply_findings(
                        root,
                        corpus_root,
                        apply_findings,
                        index_sync,
                        apply_before,
                        git_file_fingerprints(root),
                        stage_results,
                        operations,
                    )
                )
            except OperationsError as exc:
                queues = rebuild_queues()
                return PipelineResult(
                    "failed",
                    "apply_evidence_missing",
                    queues,
                    tuple(results),
                    steps,
                    f"Стадия apply_changes не подтверждена: {exc}",
                    completed_stages(),
                    transfer_evidence=tuple(transfer_evidence),
                )
        if queue in GLOBAL_STAGES:
            if queue == "impact_audit":
                digest = check_impact_review(root, corpus_root, operations, index_sync, statement_baseline)
                if index_sync is not None:
                    index_sync["impact_review_hash"] = digest
            completed_global_stages.add(queue)
        queues = rebuild_queues()
        if activity_callback is not None:
            activity_callback(None, queues)
        stalled = (
            task in queues[queue] if unit_scoped else stage_fingerprint(queues, queue) == before
        )
        if stalled and isolated:
            defer_failed(
                queue,
                attempted,
                "command_no_progress",
                "failure",
                f"Исполнитель очереди {queue} не изменил машиночитаемую очередь.",
                unit_scoped,
            )
            queues = rebuild_queues()
            if activity_callback is not None:
                activity_callback(None, queues)
            continue
        if stalled:
            return PipelineResult(
                "failed",
                "no_progress",
                queues,
                tuple(results),
                steps,
                f"Исполнитель очереди {queue} не изменил машиночитаемую очередь.",
                completed_stages(),
                transfer_evidence=tuple(transfer_evidence),
            )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Спланировать или выполнить операции переносимого корпуса знаний.")
    parser.add_argument("corpus", type=Path, help="Корень корпуса с corpus.yml.")
    parser.add_argument("--operations", type=Path, help="Необязательный файл настроек операций.")
    parser.add_argument(
        "--transfer-policy",
        choices=sorted(TRANSFER_POLICIES),
        help="Политика переноса результатов: применить безопасные изменения или только предложить их.",
    )
    parser.add_argument(
        "--agent-index-refreshed",
        action="append",
        default=[],
        metavar="SOURCE_ID",
        help="Устаревшая отметка агента; сама по себе никогда не подтверждает обновление.",
    )
    parser.add_argument(
        "--agent-index-evidence",
        action="append",
        nargs=2,
        default=[],
        metavar=("SOURCE_ID", "PATH"),
        help="Проверяемое свидетельство обновления индекса: источник и локальный YAML-путь.",
    )
    parser.add_argument(
        "--record-agent-index-evidence", nargs=2, metavar=("SOURCE_ID", "RESULT"),
        help="Записать свидетельство обновления индекса в состояние текущего прохода. Требует --note.",
    )
    parser.add_argument("--observation", type=Path, help="YAML-файл с наблюдением для --record-agent-index-evidence.")
    parser.add_argument("--access-attempt", action="append", default=[], help="Описание неудачной попытки доступа для результата unavailable. Можно повторять.")
    parser.add_argument("--stage", default="source_sync", help="Стадия проектных команд для --run-commands.")
    parser.add_argument("--run-commands", action="store_true", help="Явно выполнить команды указанной стадии.")
    parser.add_argument("--run-adapters", action="store_true", help="Явно выполнить зарегистрированные адаптеры источников.")
    parser.add_argument(
        "--adapter-operation",
        choices=sorted(ADAPTER_OPERATIONS),
        default="fetch",
        help=(
            "Операция адаптера для --run-adapters. fetch и verify сначала выполняют probe; "
            "authorize запускается только при явном выборе."
        ),
    )
    parser.add_argument("--source", action="append", default=[], help="Идентификатор источника для --run-adapters; можно повторять.")
    parser.add_argument("--rebuild-indexes", action="store_true", help="Атомарно пересобрать производные индексы.")
    parser.add_argument(
        "--run-pipeline",
        action="store_true",
        help="Продолжать автономный проход по очередям до терминального состояния.",
    )
    parser.add_argument(
        "--reconcile-state",
        action="store_true",
        help="Сверить сохранённое running-состояние с живым исполнителем без запуска очереди.",
    )
    parser.add_argument(
        "--complete-global-stage",
        choices=GLOBAL_STAGES,
        help=(
            "Пометить глобальную стадию без зарегистрированного исполнителя закрытой вручную, "
            "не выполняя команд и не меняя корпус. Требует --evidence."
        ),
    )
    parser.add_argument(
        "--evidence",
        action="append",
        default=[],
        dest="evidence",
        help=(
            "Репо-относительный путь к оставленному артефакту ручной работы для "
            "--complete-global-stage; можно повторять."
        ),
    )
    parser.add_argument(
        "--note",
        help="Пояснение к ручному закрытию стадии или обязательное пояснение к записи свидетельства агентного индекса.",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        help="Ограничить число стадий в одной попытке, сохранив проход незавершённым.",
    )
    parser.add_argument("--state", type=Path, help="Репо-относительный путь состояния прохода.")
    parser.add_argument(
        "--agent-task-evidence", type=Path,
        help="Репо-относительный JSON evidence для ранее выданного task packet; продолжает тот же run.",
    )
    parser.add_argument(
        "--operational-check",
        action="store_true",
        help="Запустить переносимую проверку tracked-слоя и добавить безопасную сводку в отчёт.",
    )
    parser.add_argument(
        "--operational-policy",
        type=Path,
        help="Переопределить operational_check.policy для --operational-check или --run-pipeline.",
    )
    parser.add_argument("--report", type=Path, help="Репо-относительный путь локального отчёта.")
    parser.add_argument(
        "--write-report",
        action="store_true",
        help="Записать отчёт по пути report.path из настроек операций.",
    )
    return parser.parse_args()


def check_source_admission(root: Path, corpus_root: Path) -> None:
    """Проверить принятый договор до исполнения и изменения данных корпуса."""
    contract = load_yaml(corpus_root / "corpus.yml")
    if not isinstance(contract, dict) or "source_admission" not in contract:
        return  # Старые корпуса сохраняют прежний порядок исполнения.
    validator = Path(__file__).resolve().parents[2] / "kc-inventory/scripts/validate-corpus-layout.py"
    result = subprocess.run(
        [sys.executable, str(validator), str(corpus_root), "--admission-only",
         "--project-root", str(root), "--output", "json"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if result.returncode:
        raise OperationsError(
            "Допуск источников не подтверждён. Запустите validate-corpus-layout.py "
            "с --strict-admission и --project-root для отчёта. "
            "Контроллер не запускал исполнителей и не записывал состояние."
        )


def main() -> int:
    args = parse_args()
    root = Path.cwd().resolve()
    corpus_root = resolve_inside(root, str(args.corpus), "Корень корпуса")
    corpus_paths(corpus_root)
    operations_path = resolve_inside(root, str(args.operations), "Файл настроек операций") if args.operations else None
    operations = load_operations(operations_path)
    transfer_policy = effective_transfer_policy(operations, args.transfer_policy)
    agent_index_evidence_args = getattr(args, "agent_index_evidence", [])
    items: list[CorpusItem] = []
    queues = empty_queues()
    command_results: list[CommandResult] = []
    adapter_results: list[AdapterResult] = []
    operational_check: OperationalCheckResult | None = None
    if args.max_steps is not None and args.max_steps < 1:
        raise OperationsError("--max-steps должен быть положительным числом.")
    if args.max_steps is not None and not args.run_pipeline:
        raise OperationsError("--max-steps требует --run-pipeline.")
    if args.transfer_policy is not None and not args.run_pipeline:
        raise OperationsError("--transfer-policy требует --run-pipeline.")
    if args.agent_index_refreshed and not args.run_pipeline:
        raise OperationsError("--agent-index-refreshed требует --run-pipeline.")
    if agent_index_evidence_args and not args.run_pipeline:
        raise OperationsError("--agent-index-evidence требует --run-pipeline.")
    if args.operational_policy and not (args.operational_check or args.run_pipeline):
        raise OperationsError("--operational-policy требует --operational-check или --run-pipeline.")
    if args.record_agent_index_evidence is None and (args.observation is not None or args.access_attempt):
        raise OperationsError("--observation и --access-attempt требуют --record-agent-index-evidence.")
    if args.record_agent_index_evidence is not None:
        if any((args.run_pipeline, args.run_commands, args.run_adapters, args.rebuild_indexes,
                args.reconcile_state, args.complete_global_stage, args.operational_check)):
            raise OperationsError("--record-agent-index-evidence нельзя совмещать с другими операциями прохода.")
        if operations_path is None or not args.note or not args.note.strip():
            raise OperationsError("--record-agent-index-evidence требует --operations и непустой --note.")
        source_id, result = args.record_agent_index_evidence
        check_source_admission(root, corpus_root)
        return record_agent_index_evidence(
            root, corpus_root, state_path(root, operations, args.state), source_id, result,
            args.note, args.observation, args.access_attempt,
        )
    if args.agent_task_evidence and not args.run_pipeline:
        raise OperationsError("--agent-task-evidence требует --run-pipeline.")
    if args.run_pipeline and (args.run_commands or args.run_adapters):
        raise OperationsError("--run-pipeline нельзя совмещать с запуском одной стадии или адаптеров.")
    if args.reconcile_state and (args.run_pipeline or args.run_commands or args.run_adapters):
        raise OperationsError("--reconcile-state нельзя совмещать с запуском операций.")
    policy = None
    if args.operational_check or args.run_pipeline:
        configured_policy = (operations.get("operational_check") or {}).get("policy")
        raw_policy = str(args.operational_policy) if args.operational_policy else configured_policy
        if raw_policy is not None:
            policy = resolve_inside(root, raw_policy, "Файл правил операционной проверки")
    if args.complete_global_stage and (
        args.run_pipeline
        or args.run_commands
        or args.run_adapters
        or args.reconcile_state
        or args.rebuild_indexes
    ):
        raise OperationsError(
            "--complete-global-stage нельзя совмещать с --run-pipeline, --run-commands, "
            "--run-adapters, --reconcile-state или --rebuild-indexes."
        )
    if args.complete_global_stage and not operations_path:
        raise OperationsError("Для --complete-global-stage нужен параметр --operations.")
    if any((args.run_pipeline, args.run_commands, args.run_adapters,
            args.rebuild_indexes, args.reconcile_state, args.complete_global_stage)):
        check_source_admission(root, corpus_root)
    if args.complete_global_stage:
        destination_state = state_path(root, operations, args.state)
        return complete_global_stage(
            root,
            corpus_root,
            operations,
            destination_state,
            args.complete_global_stage,
            args.evidence,
            args.note,
        )
    if not args.run_pipeline:
        items = load_items(corpus_root)
        queues = build_run_queues(
            corpus_root,
            normalized_artifacts(operations),
            root,
            set(),
        )
    if args.operational_check and not args.run_pipeline:
        operational_check = run_operational_check(root, corpus_root, policy)
        if operational_check.returncode:
            report = render_report(corpus_root, queues, command_results, None, adapter_results, operational_check)
            destination = report_path(root, operations, args.report) if args.write_report or args.report else None
            if destination:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(report, encoding="utf-8")
                print(f"Отчёт записан: {repo_relative(root, destination)}")
            else:
                print(report)
            return 1
    if args.run_pipeline:
        if not operations_path:
            raise OperationsError("Для --run-pipeline нужен параметр --operations.")
        destination_state = state_path(root, operations, args.state)
        with run_state_lock(destination_state):
            attempt_started_at = datetime.now(UTC).isoformat()
            previous_state = read_run_state(destination_state)
            previous_state = reconcile_interrupted_run_state(destination_state, previous_state)
            if (
                previous_state is not None
                and previous_state.get("reason_code") == "executor_identity_unknown"
            ):
                raise OperationsError(
                    "Нельзя автоматически продолжить проход без надёжной идентичности "
                    "предыдущего исполнителя. Сначала подтвердите отсутствие его последствий."
                )
            resumable = previous_state is not None and previous_state.get("status") != "completed"
            completed_global_stages = set(
                previous_state.get("completed_global_stages", []) if resumable else []
            )
            initial_queues = (
                previous_state["queues"] if previous_state is not None else empty_queues()
            )
            running_state = start_run_state(
                previous_state, initial_queues, attempt_started_at, operations
            )
            running_state["transfer_policy"] = transfer_policy
            if not resumable or ("agent_index" not in previous_state and not agent_index_evidence_args):
                running_state["agent_index"] = None
            elif "agent_index" in previous_state:
                agent_index = previous_state["agent_index"]
                if agent_index is not None and agent_index["corpus"] != repo_relative(root, corpus_root):
                    raise OperationsError("Сохранённое состояние агентного индекса относится к другому корпусу.")
                running_state["agent_index"] = agent_index
            if args.agent_task_evidence:
                packet = previous_state.get("agent_task_packet") if isinstance(previous_state, dict) else None
                if not isinstance(packet, dict):
                    raise OperationsError("Нет ожидающего agent_task_packet для предъявленного evidence.")
                evidence_path = resolve_inside(root, str(args.agent_task_evidence), "Путь evidence агентной задачи")
                if not evidence_path.is_file():
                    raise OperationsError("Evidence агентной задачи не найден.")
                running_state["accepted_agent_task_evidence"] = accept_agent_task_evidence(root, packet, evidence_path)
            write_run_state(destination_state, running_state)
            try:
                operational_check = run_operational_check(root, corpus_root, policy)
            except OperationsError as exc:
                operational_check = OperationalCheckResult(
                    1,
                    (f"Не удалось выполнить предзапусковую проверку: {exc}",),
                    (),
                    (),
                    (),
                )
            index_sync: dict[str, Any] | None = None
            index_counts: tuple[int, int] | None = None
            unchecked_sources: set[str] = set()
            command_failures: list[dict[str, Any]] = []
            previous_failures = (
                previous_state.get("command_failures", {})
                if resumable and isinstance(previous_state.get("command_failures"), dict)
                else {}
            )
            previous_index_sync = previous_state.get("index_sync") if isinstance(previous_state, dict) else None
            previous_statement_snapshot = previous_state.get("statement_snapshot") if isinstance(previous_state, dict) else None
            if not isinstance(previous_statement_snapshot, dict):
                previous_statement_snapshot = statement_snapshot(corpus_root)
            # До завершения прохода база утверждений не сдвигается, как и база индекса.
            statement_baseline = run_statement_baseline(previous_state) if resumable else None
            if statement_baseline is None:
                statement_baseline = previous_statement_snapshot
            running_state["statement_baseline"] = statement_baseline
            if not operational_check.contract_errors:
                baseline: dict[str, dict[str, dict[str, Any]]] = {}
                agent_evidence: dict[str, Path] = {}
                for raw_source_id, raw_path in agent_index_evidence_args:
                    if raw_source_id in agent_evidence:
                        raise OperationsError(f"Для источника {raw_source_id} передано несколько свидетельств агентного индекса.")
                    evidence_path = resolve_inside(root, raw_path, "Путь свидетельства агентного индекса")
                    if not evidence_path.is_file():
                        raise OperationsError(f"Свидетельство агентного индекса не найдено: {raw_path}")
                    agent_evidence[raw_source_id] = evidence_path
                try:
                    if "agent_index" in running_state and running_state["agent_index"] is None:
                        running_state["agent_index"] = capture_agent_index_start(root, corpus_root, destination_state)
                        # Сохранить исходные карты до первой записи исполнителей, в том числе при прерывании.
                        write_run_state(destination_state, running_state)
                    if (
                        isinstance(previous_index_sync, dict)
                        and isinstance(
                            previous_index_sync.get("last_successful_after", previous_index_sync.get("after")),
                            dict,
                        )
                    ):
                        baseline = (previous_index_sync.get("baseline", {}) if resumable else
                                    previous_index_sync.get("last_successful_after", previous_index_sync.get("after", {})))
                    else:
                        baseline = source_index_snapshot(corpus_root)
                    pre_refresh = baseline
                    baseline_observations = (previous_index_sync or {}).get(
                        "baseline_observations" if resumable else "observations", {}
                    )
                    if not resumable:
                        # Новый проход сравнивает источник с последним рассмотренным
                        # состоянием из отслеживаемого слоя, общего для всех сред.
                        baseline, baseline_observations = apply_portable_baselines(
                            corpus_root, baseline, baseline_observations
                        )
                    adapter_results, index_sync = run_index_refresh(
                        root,
                        corpus_root,
                        operations,
                        baseline,
                        set(args.agent_index_refreshed),
                        agent_evidence,
                        running_state["run_id"],
                        baseline_observations,
                        pre_refresh=pre_refresh,
                        agent_index_start=running_state.get("agent_index"),
                        stored_evidence_path=repo_relative(root, destination_state),
                    )
                    record_index_check(corpus_root, set(index_sync["checked_sources"]), index_sync["checked_at"])
                    if resumable and "impact_audit" in completed_global_stages:
                        old_digest = (previous_index_sync or {}).get("impact_review_hash")
                        if old_digest and old_digest == impact_review_digest(root, corpus_root, operations, index_sync):
                            index_sync["impact_review_hash"] = old_digest
                        else:
                            completed_global_stages.difference_update({"impact_audit", "apply_changes", "corpus_validation"})
                            completions = running_state.get("global_stage_completions", {})
                            for stage in ("impact_audit", "apply_changes", "corpus_validation"):
                                completions.pop(stage, None)
                            running_state["completed_global_stages"] = [stage for stage in GLOBAL_STAGES if stage in completed_global_stages]
                    if not index_sync["agent_pending"]:
                        try:
                            index_counts = rebuild_indexes(corpus_root, root)
                        except OperationsError as exc:
                            index_sync["status"] = "incomplete"
                            index_sync.setdefault("incomplete_sources", []).append(
                                {"source_id": "__index__", "reason": str(exc)}
                            )
                            index_sync["index_rebuild_error"] = str(exc)
                except OperationsError as exc:
                    adapter_results = adapter_results or []
                    index_sync = {
                        "index_refresh_error": str(exc),
                        "unchecked_sources": [],
                        "agent_pending": [],
                        "status": "incomplete",
                        "sources_checked": 0,
                        "sources_total": 0,
                        "incomplete_sources": [{"source_id": "__pipeline__", "reason": str(exc)}],
                        "delta": aggregate_index_delta([]),
                        "baseline": baseline,
                        "after": canonical_data(baseline),
                        "last_successful_after": canonical_data(baseline),
                        "failed_attempts": [{"source_id": "__pipeline__", "operation": "index", "error": str(exc)}],
                    }
                unchecked_sources = unchecked_source_ids(index_sync)
                initial_queues, _ = defer_unchecked_source_tasks(
                    build_run_queues(
                        corpus_root,
                        normalized_artifacts(operations),
                        root,
                        completed_global_stages,
                    ),
                    unchecked_sources,
                )
                running_state = {
                    **running_state,
                    "available_task_count": available_task_count(initial_queues),
                    "blocked_task_count": len(initial_queues["human_decision"]),
                    "blocker_codes": blocker_codes(initial_queues),
                    "queues": initial_queues,
                    "index_sync": index_sync,
                    "statement_snapshot": previous_statement_snapshot,
                }
                write_run_state(destination_state, running_state)
            if operational_check.returncode:
                pipeline_result = PipelineResult(
                    "failed",
                    "preflight_failed",
                    initial_queues,
                    (),
                    0,
                    "Предзапусковая проверка обнаружила ошибки договора или блокеры публикации.",
                    tuple(
                        stage
                        for stage in GLOBAL_STAGES
                        if stage in completed_global_stages
                    ),
                )
            elif index_sync is not None and (
                index_sync.get("index_refresh_error") or index_sync.get("index_rebuild_error")
            ):
                pipeline_result = PipelineResult(
                    "failed",
                    "index_refresh_failed",
                    initial_queues,
                    (),
                    0,
                    "Обновление или пересборка индексов источников завершились ошибкой: "
                    + str(index_sync.get("index_refresh_error") or index_sync.get("index_rebuild_error")),
                    tuple(
                        stage
                        for stage in GLOBAL_STAGES
                        if stage in completed_global_stages
                    ),
                )
            elif index_sync is not None and index_sync.get("agent_pending"):
                pipeline_result = PipelineResult(
                    "awaiting_agent_task",
                    "agent_index_evidence_required",
                    initial_queues,
                    (),
                    0,
                    "Агент должен обновить индексы источников по agent_route и предъявить свидетельства: "
                    + ", ".join(index_sync["agent_pending"])
                    + ". Если источник недоступен в этой среде, свидетельство фиксирует результат unavailable.",
                    tuple(
                        stage
                        for stage in GLOBAL_STAGES
                        if stage in completed_global_stages
                    ),
                )
            else:
                try:
                    def persist_activity(
                        activity: dict[str, Any] | None,
                        current_queues: dict[str, list[dict[str, str]]],
                    ) -> None:
                        running_state["active_executor"] = activity
                        running_state["queues"] = current_queues
                        running_state["available_task_count"] = available_task_count(current_queues)
                        running_state["blocked_task_count"] = len(current_queues["human_decision"])
                        running_state["blocker_codes"] = blocker_codes(current_queues)
                        running_state["updated_at"] = datetime.now(UTC).isoformat()
                        write_run_state(destination_state, running_state)

                    pipeline_result = run_pipeline(
                        root,
                        corpus_root,
                        operations,
                        args.max_steps,
                        completed_global_stages,
                        persist_activity,
                        transfer_policy=transfer_policy,
                        index_sync=index_sync,
                        statement_baseline=statement_baseline,
                        unchecked_sources=frozenset(unchecked_sources),
                        index_incomplete=index_sync is not None and index_sync.get("status") != "completed",
                        previous_failures=previous_failures,
                        command_failures=command_failures,
                    )
                except OperationsError as exc:
                    current_queues = build_run_queues(
                        corpus_root,
                        normalized_artifacts(operations),
                        root,
                        completed_global_stages,
                    )
                    pipeline_result = PipelineResult(
                        "failed",
                        "execution_contract_error",
                        current_queues,
                        (),
                        0,
                        f"Исполнитель нарушил договор операций: {exc}",
                        tuple(
                            stage
                            for stage in GLOBAL_STAGES
                            if stage in completed_global_stages
                        ),
                    )
                if pipeline_result.status in {"completed", "environment_limited"}:
                    try:
                        postflight = run_operational_check(root, corpus_root, policy)
                    except OperationsError as exc:
                        postflight = OperationalCheckResult(
                            1,
                            (f"Не удалось выполнить итоговую проверку: {exc}",),
                            (),
                            (),
                            (),
                        )
                    operational_check = postflight
                    if postflight.returncode:
                        pipeline_result = PipelineResult(
                            "failed",
                            "postflight_failed",
                            pipeline_result.queues,
                            pipeline_result.command_results,
                            pipeline_result.steps,
                            "Итоговая проверка обнаружила ошибки договора или блокеры публикации.",
                            pipeline_result.completed_global_stages,
                        )
            if index_sync is not None and not (
                index_sync.get("agent_pending")
                or index_sync.get("index_refresh_error")
                or index_sync.get("index_rebuild_error")
            ):
                try:
                    index_counts = rebuild_indexes(corpus_root, root)
                except OperationsError as exc:
                    pipeline_result = PipelineResult(
                        "failed",
                        "index_rebuild_failed",
                        pipeline_result.queues,
                        pipeline_result.command_results,
                        pipeline_result.steps,
                        f"Индексы не удалось пересобрать после прохода: {exc}",
                        pipeline_result.completed_global_stages,
                    )
            current_statement_snapshot = statement_snapshot(corpus_root)
            statement_counts = statement_delta(statement_baseline, current_statement_snapshot)
            source_quality = source_quality_result(root, operations)
            try:
                owner_summary = build_owner_summary(
                    root,
                    corpus_root,
                    pipeline_result,
                    index_sync,
                    statement_counts,
                    current_statement_snapshot,
                    operations,
                    transfer_policy,
                    operational_check,
                    source_quality,
                    statement_baseline,
                )
            except OperationsError as exc:
                owner_summary = {
                    "status": "failed",
                    "reason_code": "impact_report_invalid",
                    "transfer_policy": transfer_policy,
                    "blockers": [{"kind": "impact_report", "message": str(exc)}],
                    "limitations": [],
                    "units": {},
                    "statements": statement_counts,
                    "significant_changes": [],
                    "affected_surfaces": [],
                    "applied_changes": [],
                    "proposed_changes": [],
                    "owner_decisions": [],
                    "source_quality": source_quality,
                }
                if pipeline_result.status in {"completed", "environment_limited"}:
                    pipeline_result = PipelineResult(
                        "failed",
                        "impact_report_invalid",
                        pipeline_result.queues,
                        pipeline_result.command_results,
                        pipeline_result.steps,
                        f"Итоговая сводка не может подтвердить отчёт влияния: {exc}",
                        pipeline_result.completed_global_stages,
                    )
            owner_summary["run_id"] = running_state["run_id"]
            if (
                index_sync is not None
                and pipeline_result.status in {"completed", "environment_limited"}
                and "impact_audit" in pipeline_result.completed_global_stages
            ):
                # База источника сдвигается только после рассмотрения его дельты.
                index_sync["reviewed_baselines"] = commit_reviewed_baselines(
                    corpus_root, index_sync, datetime.now(UTC).isoformat()
                )
            if index_sync is not None:
                running_state["environment_deferred"] = [
                    *defer_unchecked_source_tasks(
                        build_run_queues(
                            corpus_root,
                            normalized_artifacts(operations),
                            root,
                            set(pipeline_result.completed_global_stages),
                        ),
                        unchecked_source_ids(index_sync),
                    )[1],
                    *command_failures,
                ]
            running_state["command_failures"] = {
                f"{entry['queue']}:{entry.get('id', '')}": entry["consecutive_failures"]
                for entry in command_failures
            }
            owner_summary["deferred_units"] = list(running_state.get("environment_deferred", []))
            running_state["index_sync"] = index_sync
            running_state["statement_snapshot"] = current_statement_snapshot
            running_state["source_quality"] = source_quality
            running_state["owner_summary"] = owner_summary
            run_state = finish_run_state(running_state, pipeline_result, operations)
            if pipeline_result.status == "awaiting_agent_task":
                queue = next((entry["queue"] for entry in pipeline_result.resource_waiting if entry.get("queue")), None)
                if isinstance(queue, str):
                    run_state["agent_task_packet"] = build_agent_task_packet(
                        root, corpus_root, running_state["run_id"], queue, pipeline_result.queues[queue]
                    )
            run_state["owner_summary"] = owner_summary
            run_state["index_sync"] = index_sync
            run_state["statement_snapshot"] = current_statement_snapshot
            run_state["source_quality"] = source_quality
            write_run_state(destination_state, run_state)
        report = render_report(
            corpus_root,
            pipeline_result.queues,
            list(pipeline_result.command_results),
            index_counts,
            adapter_results,
            operational_check,
            run_state,
        )
        destination = report_path(root, operations, args.report) if args.write_report or args.report else None
        if destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(report, encoding="utf-8")
            print(f"Отчёт записан: {repo_relative(root, destination)}")
        else:
            print(report)
        print(f"Состояние прохода записано: {repo_relative(root, destination_state)}")
        return RUN_EXIT_CODES[pipeline_result.status]
    if args.reconcile_state:
        if not operations_path:
            raise OperationsError("Для --reconcile-state нужен параметр --operations.")
        destination_state = state_path(root, operations, args.state)
        with run_state_lock(destination_state):
            state = reconcile_interrupted_run_state(destination_state, read_run_state(destination_state))
        if state is None:
            print("Состояние прохода ещё не создавалось.")
            return 0
        print(render_report(corpus_root, state["queues"], [], None, [], None, state))
        print(f"Состояние прохода записано: {repo_relative(root, destination_state)}")
        return RUN_EXIT_CODES[state["status"]]
    if args.run_commands:
        if not operations_path:
            raise OperationsError("Для --run-commands нужен параметр --operations.")
        command_results = run_commands(root, operations, args.stage)
        if any(result.returncode != 0 for result in command_results):
            print(render_report(corpus_root, queues, command_results, None, adapter_results))
            return 1
        items = load_items(corpus_root)
        queues = build_run_queues(
            corpus_root,
            normalized_artifacts(operations),
            root,
            set(),
        )
    if args.run_adapters:
        if not operations_path:
            raise OperationsError("Для --run-adapters нужен параметр --operations.")
        adapter_results = run_adapters(
            root,
            corpus_root,
            operations,
            set(args.source),
            args.adapter_operation,
        )
        items = load_items(corpus_root)
        queues = build_run_queues(
            corpus_root,
            normalized_artifacts(operations),
            root,
            set(),
        )
    index_counts = rebuild_indexes(corpus_root, root) if args.rebuild_indexes else None
    report = render_report(corpus_root, queues, command_results, index_counts, adapter_results, operational_check)
    destination = report_path(root, operations, args.report) if args.write_report or args.report else None
    if destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(report, encoding="utf-8")
        print(f"Отчёт записан: {repo_relative(root, destination)}")
    else:
        print(report)
    return 1 if operational_check is not None and operational_check.returncode else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except OperationsError as exc:
        print(f"Ошибка операций корпуса: {exc}", file=sys.stderr)
        raise SystemExit(2)
