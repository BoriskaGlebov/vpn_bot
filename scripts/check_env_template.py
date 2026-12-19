"""Проверка, что `.env.example` не разошёлся с реально используемыми переменными.

Сами `.env*` в git не лежат (см. `.gitignore`), поэтому «эталоном» служит
`.env.example`, а сверять его можно только с тем, что видно в репозитории:
с переменными, которые CI пишет в `.env`/`.env.dev` при деплое и передаёт
тестовым джобам. Расхождение означает, что разработчик, собравший `.env`
по шаблону, получит окружение, непохожее на боевое.

Запуск:
    python scripts/check_env_template.py            # как в CI
    python scripts/check_env_template.py --local    # + локальные .env*
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATE = BASE_DIR / ".env.example"
WORKFLOW = BASE_DIR / ".github" / "workflows" / "ci.yml"
LOCAL_ENV_FILES = (".env", ".env.dev", ".env.local", ".env.test")

# Имена, которые в шаблоне быть не должны: это не настройки приложения.
NOT_SETTINGS = frozenset(
    {
        "ENV_FILE",  # указывает pydantic-settings, какой файл читать
        "SSH_AUTH_SOCK",  # путь к сокету агента, вычисляется на хосте
    }
)

# Ключи шаблона, которые CI осознанно не пишет в боевой `.env`.
TEMPLATE_ONLY = {
    "TELEMT_SECRET_HELLO": "нужен контейнеру telemt на хосте, приложение его не читает",
    "YANDEX_FOLDER_ID": "только для локальной разработки ai_service (сервис отключён)",
}

KEY_RE = re.compile(r"^\s*(?P<key>[A-Z][A-Z0-9_]*)\s*=")
# `cat <<'ENV_EOF' > .env` ... `ENV_EOF` внутри шага деплоя.
HEREDOC_RE = re.compile(
    r"cat\s*<<\s*'(?P<tag>\w+)'\s*>\s*(?P<file>\S+)(?P<body>.*?)^\s*(?P=tag)\s*$",
    re.DOTALL | re.MULTILINE,
)


def keys_from_env_text(text: str) -> set[str]:
    """Достаёт имена переменных из текста в формате dotenv.

    Args:
        text (str): Содержимое `.env`-подобного файла или heredoc-блока.

    Returns
        set[str]: Имена переменных (строки вида `KEY=...`, без комментариев).

    """
    return {m.group("key") for line in text.splitlines() if (m := KEY_RE.match(line))}


def collect_from_workflow(path: Path) -> dict[str, set[str]]:
    """Собирает переменные, которые CI задаёт сам, с указанием источника.

    Args:
        path (Path): Путь к файлу workflow.

    Returns
        dict[str, set[str]]: Отображение «человекочитаемый источник -> имена переменных».

    """
    workflow: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    found: dict[str, set[str]] = {}

    for job_name, job in (workflow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if env := step.get("env"):
                found.setdefault(
                    f"{job_name}: env шага «{step.get('name', '?')}»", set()
                ).update(env)

            for match in HEREDOC_RE.finditer(step.get("run") or ""):
                source = f"{job_name}: записывается в {match.group('file')}"
                found.setdefault(source, set()).update(
                    keys_from_env_text(match.group("body"))
                )

    return {
        source: keys - NOT_SETTINGS
        for source, keys in found.items()
        if keys - NOT_SETTINGS
    }


def collect_from_local(base_dir: Path) -> dict[str, set[str]]:
    """Собирает переменные из локальных `.env*`, если они есть.

    Args:
        base_dir (Path): Корень проекта.

    Returns
        dict[str, set[str]]: Отображение «имя файла -> имена переменных».

    """
    found = {}
    for name in LOCAL_ENV_FILES:
        path = base_dir / name
        if path.exists():
            keys = keys_from_env_text(path.read_text(encoding="utf-8")) - NOT_SETTINGS
            if keys:
                found[f"локальный {name}"] = keys
    return found


def main() -> int:
    """Сверяет `.env.example` с переменными из CI (и опционально локальных `.env*`).

    Returns
        int: 0 — расхождений нет, 1 — найдены расхождения.

    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local",
        action="store_true",
        help="дополнительно сверить локальные .env* (в CI их нет)",
    )
    args = parser.parse_args()

    template = keys_from_env_text(TEMPLATE.read_text(encoding="utf-8"))
    sources = collect_from_workflow(WORKFLOW)
    if args.local:
        sources |= collect_from_local(BASE_DIR)

    problems: list[str] = []

    missing: dict[str, list[str]] = {}
    for source, keys in sources.items():
        for key in sorted(keys - template):
            missing.setdefault(key, []).append(source)
    if missing:
        problems.append("Переменные задаются, но не описаны в .env.example:")
        problems += [
            f"  - {key}  ({'; '.join(where)})" for key, where in sorted(missing.items())
        ]

    used = set().union(*sources.values()) if sources else set()
    if unused := sorted(template - used - TEMPLATE_ONLY.keys()):
        problems.append("Переменные есть в .env.example, но нигде не задаются:")
        problems += [f"  - {key}" for key in unused]

    if stale := sorted(TEMPLATE_ONLY.keys() - template):
        problems.append(
            "Исключения в TEMPLATE_ONLY указывают на отсутствующие в шаблоне ключи:"
        )
        problems += [f"  - {key}  ({TEMPLATE_ONLY[key]})" for key in stale]

    if problems:
        print("❌ .env.example разошёлся с окружением:\n")
        print("\n".join(problems))
        print(
            "\nПочини одно из двух: добавь/убери ключ в .env.example либо,"
            "\nесли ключ там нужен намеренно, опиши его в TEMPLATE_ONLY"
            f"\nв {Path(__file__).relative_to(BASE_DIR)}."
        )
        return 1

    print(
        f"✅ .env.example согласован: {len(template)} переменных, источников — {len(sources)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
