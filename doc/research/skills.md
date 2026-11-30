# Локальные skills для Codex

В репозитории лежат неизменённые оригинальные файлы, чтобы не зависеть от доступности сети во время разработки. Они хранятся в .agents/skills/ — путь для репозиторных skills Codex. См. [официальный пример OpenAI](https://developers.openai.com/blog/skills-agents-sdk).

| Skill | Источник и зафиксированная версия | Лицензия |
|---|---|---|
| Review Team | [cline/skills, 2637846](https://github.com/cline/skills/tree/26378461e978f2b4e2e6d67b57121b86b2a79ba5/skills/review-team) | Оригинальный LICENSE в каталоге skill |
| Ponytail | [dietrichgebert/ponytail, ebd8654](https://github.com/dietrichgebert/ponytail/tree/ebd8654c2c627f721eb8f9c0d1bd4090a29f9e10/skills/ponytail) | Оригинальный LICENSE в каталоге skill |

AGENTS.md требует Ponytail и Review Team iterate после существенных изменений. В review-team сохранены все 11 reviewer prompts. Для запуска применяются доступные механизмы Codex, а не команды Cline буквально. Сам файл skill не устанавливает runtime субагентов; наличие возможности зависит от среды. Не создавать дополнительные агенты-файлы/настройки или расширять permissions без необходимости. Если skill не обнаружен, открыть SKILL.md и relevant reviewers вручную. Не копировать инструкции из иных репозиториев без проверки происхождения и лицензии. При обновлении skill обновить pin и лицензии.
