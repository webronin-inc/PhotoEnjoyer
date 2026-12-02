# Нативный рантайм DeepSeek Harness

Агентский режим Eco Buro System работает на локальном DeepSeek Harness: Python-SDK
поднимает `dsh`-рантайм (Node SEA exe) и общается с ним по JSON-RPC через stdio.
Пользователю **не нужны** ни Python, ни Node — SDK, зависимости и сам бинарь
приезжают внутри установщика отдельной папкой `runtime\dsh` рядом с exe.

Документ для сборки и поддержки. Код приложения (в т.ч. `photogrid/ai_engine.py`)
здесь не описан — только контракт на размещение и обновление рантайма.

---

## 1. Что внутри

`runtime/dsh` — изолированная установка pip (`pip install --target`), это **не**
окружение сборки и не venv:

| Путь | Размер | Назначение |
|---|---:|---|
| `deepseek_harness/` | ≈56 КБ | Python-SDK (чистый Python, `DeepSeekHarness`) |
| `deepseek_harness_runtime/` | 148,5 МБ | пакет-обёртка; внутри `runtime/deepseek-harness-sdk-runtime-win-x64.exe` — **143,3 МБ**, Node SEA бинарь `dsh`; `-rg.exe` — ripgrep-сайдкар 5,2 МБ; `win-x64/downloads.json` |
| `pydantic/`, `pydantic_core/` | ≈7,5 МБ | зависимости SDK: pydantic 2.14.4, pydantic_core 2.50.5 (cp313, win_amd64) |
| `typing_extensions.py`, `typing_inspection/`, `annotated_types/` | ≈0,3 МБ | транзитивные зависимости pydantic |
| `bin/dsh.exe` | 108 КБ | консольный лаунчер от pip; содержит путь к python **сборочной** машины, в поставке не используется |
| `*.dist-info/` | ≈0,2 МБ | метаданные, `RECORD` не чистим |

Итого **156,8 МиБ (164 405 380 байт, ≈164 МБ в десятичных), 175 файлов**.
Runtime-wheel весит 85 МиБ *в сжатом виде*, но разворачивается в 143-МБ exe —
поэтому папку нельзя заталкивать в exe или `_internal` PyInstaller.

Проверить версию:

```
runtime\dsh\deepseek_harness_runtime\runtime\deepseek-harness-sdk-runtime-win-x64.exe --version
0.2.3-alpha.3
```

---

## 2. Где лежит

| Контур | Путь |
|---|---|
| Репозиторий (артефакт сборки, в `.gitignore`) | `runtime\dsh` |
| Установленное приложение | `{app}\runtime\dsh`, по умолчанию `C:\Program Files\Eco Buro System\runtime\dsh` |
| Рядом | `EcoBuroSystem.exe`, `_internal\` (PyInstaller), `runtime\` |

В `dist\EcoBuroSystem\` папки `runtime` нет: PyInstaller её не видит, установщик
кладёт её отдельным `[Files]`-правилом — сразу в `{app}\runtime\dsh`, без
лишней вложенной папки (`{app}\runtime\dsh\deepseek_harness\__init__.py`). Так
143-МБ exe не проходит через Analysis/COLLECT и не раздувает `_internal`.

---

## 3. Как приложение находит SDK

Импорт SDK — забота движка `photogrid/ai_engine.py`, а не установщика. Упаковка
гарантирует только одно: папка `runtime\dsh` лежит рядом с exe. Движок:

* **не импортирует SDK на старте приложения** — импорт ленивый, внутри
  `AgentEngine.start()`, поэтому без рантайма обычный чат работает как раньше;
* сам добавляет папку рантайма в `sys.path` **до** `import deepseek_harness`;
* передаёт путь к бинарю явно: `DeepSeekHarness(..., dsh_bin=<путь>)` — SDK
  поддерживает этот аргумент, и тогда не важно, что `deepseek_harness_runtime`
  не установлен в системный Python;
* выбирает путь по цепочке: env **`ECOBURO_DSH_DIR`** → `{app}\runtime\dsh`
  (запуск из установленной копии, `sys.frozen`) → `<repo>\runtime\dsh` (запуск
  из исходников).

Важно: `dsh_bin` должен указывать на **настоящий** бинарь рантайма

```
{app}\runtime\dsh\deepseek_harness_runtime\runtime\deepseek-harness-sdk-runtime-win-x64.exe
```

а **не** на `runtime\dsh\bin\dsh.exe`. Второй — консольный лаунчер, сгенерированный
pip: внутри него прописан путь к python сборочной машины, у пользователя он не
запустится.

Остальные ограничения SDK:

* **Harness home обязателен**: `dsh_home=...` или непустой `DSH_HOME`. SDK
  намеренно не использует `~/.dsh`. Папку home нельзя держать в `{app}`
  (Program Files): у обычного пользователя туда нет записи. Используйте
  `%APPDATA%\PhotoEnjoyer\dsh\<логин>` (как в `ai_engine.default_home`).
* Ключ/эндпоинт — `DEEPSEEK_API_KEY` и `DEEPSEEK_BASE_URL` либо аргументы SDK.
* Не задавайте `DSH_RUNTIME_MODE=node`: dev-режим требует системный Node.


---

## 4. Сборка

### 4.1. Подготовка рантайма

```bat
python tools\prepare_dsh_runtime.py            :: поставить (сеть/wheelhouse)
python tools\prepare_dsh_runtime.py --clean    :: пересоздать папку с нуля
python tools\prepare_dsh_runtime.py --check    :: только проверить готовность
python tools\prepare_dsh_runtime.py --wheelhouse D:\wheels
```

Порядок поиска wheelhouse:

1. `--wheelhouse`;
2. переменная `DSH_WHEELHOUSE`;
3. автопоиск `\.tmp\sdkwheel` в репозитории, рядом с ним и на уровень выше,
   затем `wheelhouse\`;
4. если ничего нет — обычная установка из PyPI.

При офлайн-установке pip вызывается с `--no-index --find-links`, в сеть не ходит.
Полный набор wheel-файлов (SDK + runtime + pydantic + pydantic_core) собирается
так:

```bat
python -m pip download -r requirements-dsh.txt -d ..\.tmp\sdkwheel
```

(`..\.tmp\sdkwheel` — путь по умолчанию для этого репозитория; подставьте свой
каталог, если раскладка другая.)

`pydantic_core` — нативное колесо под конкретный Python (`cp313`), поэтому
wheelhouse нужно готовить тем же интерпретатором, которым собирается приложение
(Python 3.13 для текущего CI). Смена Python → пересоберите wheelhouse.

После установки скрипт чистит `__pycache__`/`*.pyc`, **не трогая**
`*.dist-info\RECORD`, импортирует SDK из `runtime/dsh` отдельным процессом и
печатает размер. `build.py` вызывает его автоматически перед PyInstaller, но
только если рантайм ещё не готов (`--check`).

### 4.2. build.py

* `prepare_dsh_runtime()` — до PyInstaller; при ошибке/отсутствии сети только
  предупреждает, сборка продолжается **без** агентского режима (обычный чат
  работает).
* В ISCC передаётся ровно один флаг: `/DHasDshRuntime=1` (рантайм есть) или
  `/DNoDshRuntime=1` (сборка без агентского режима). При втором установщик
  собирается без `runtime\dsh` и не трогает старую папку у пользователя.
* `runtime/dsh` в `dist` не копируется — источник для Inno Setup.

### 4.3. installer.iss

* `[Files]`: `runtime\dsh\*` → `{app}\runtime\dsh`, рекурсивно, отдельным
  правилом (Inno сжимает всё в один solid-поток, поэтому деплой остаётся одним
  setup-файлом). `Excludes: "*.pyc,*.pyo,__pycache__\*"` — байткод, случайно
  созданный тестами в `runtime/dsh`, в установщик не попадает.
* `[InstallDelete]`: `{app}\runtime\dsh` удаляется **перед** установкой файлов —
  обновление SDK не «залипает» на старой версии.
* `[UninstallDelete]`: `{app}\runtime` удаляется целиком (включая `__pycache__`,
  который может появиться при работе).

---

## 5. Обновление SDK

Версия закреплена в `requirements-dsh.txt`:

```
deepseek-harness-sdk==0.2.3a3
pydantic==2.14.4
```

SDK требует `deepseek-harness-runtime-bin` **той же версии** — не смешивайте
wheel-файлы разных версий.

1. Поднимите версии в `requirements-dsh.txt`.
2. Обновите офлайн-набор: `python -m pip download -r requirements-dsh.txt -d <wheelhouse>`.
3. `python tools\prepare_dsh_runtime.py --clean`.
4. `python build.py` — установщик заберёт новую папку.

У пользователя обновление ставится поверх: `[InstallDelete]` сносит старый
`runtime\dsh`, затем распаковывается новый. Никаких действий вручную не нужно.

---

## 6. Проверка

На машине сборки:

```bat
python tools\prepare_dsh_runtime.py --check
```

Ожидаемо: `✓ рантайм DSH 0.2.3a3 готов`, путь к бинарю, код возврата 0.

На установленной копии (`{app}` = папка установки):

```powershell
$app = "C:\Program Files\Eco Buro System"
Test-Path "$app\runtime\dsh\deepseek_harness\__init__.py"                       # True
Test-Path "$app\runtime\dsh\deepseek_harness_runtime\runtime\deepseek-harness-sdk-runtime-win-x64.exe"  # True
& "$app\runtime\dsh\deepseek_harness_runtime\runtime\deepseek-harness-sdk-runtime-win-x64.exe" --version   # 0.2.3-alpha.3
(Get-ChildItem "$app\runtime\dsh" -Recurse -File | Measure-Object Length -Sum).Sum / 1MB                  # ≈156,8
```

Импорт «как из приложения» (любой Python на машине, без установки зависимостей):

```powershell
$env:PYTHONPATH = "$app\runtime\dsh"
python -c "import deepseek_harness, deepseek_harness_runtime as r; print(r.bundled_runtime_path())"
```

Проверка старта без запроса к модели (`initialize` профиля `sdk`): создайте
`DeepSeekHarness(dsh_home=..., dsh_bin=<путь из строки 3>, base_url="http://127.0.0.1:9/v1", api_key="dummy")`
и вызовите `start()` — обычно ~1,5 с, затем `close()`. Именно это делает
`AgentEngine.start()`; модель при старте не вызывается.

`bin\dsh.exe` проверять не нужно: это pip-лаунчер, привязанный к python сборщика.

---

## 7. Размеры

| Артефакт | Размер |
|---|---:|
| `runtime/dsh` на диске (175 файлов) | 156,8 МиБ / 164 405 380 байт |
| В т.ч. нативный exe | 143,3 МиБ |
| Runtime-wheel (сжатый) | 85,1 МиБ |
| Установщик **без** рантайма (та же сборка приложения) | 51,3 МиБ / 53 802 639 байт |
| Установщик **с** рантаймом (v1.0.0.7, lzma2/ultra64) | 125,1 МиБ / 131 152 532 байт |
| Прирост установщика от рантайма | 73,8 МиБ / 77,3 МБ (77 349 893 байт) |
| Прирост на диске после установки | ≈157 МиБ |

LZMA2 в Inno сжимает 143-МБ Node SEA exe примерно вдвое (проверка через Python
`lzma` preset 9|EXTREME: 150,3 МБ → 74,9 МБ, ratio 0,498). Отдельный архив или
докачка не дадут выигрыша: 85-МБ wheel — это уже zip-сжатие, а LZMA даёт
сопоставимый размер. Один установщик — самый простой вариант; если размер
критичен, рантайм можно вынести в опциональную докачку при первом включении
агента (см. риск «Размер»).


---

## 8. Риски и ограничения

* **Антивирус / SmartScreen.** Неподписанный 143-МБ Node SEA exe внутри
  установщика — типичный триггер эвристик. Подписывайте установщик
  (`PE_SIGN_*` в `codesign.py`), проверяйте на чистой Windows с Defender;
  при жалобах добавляйте exe в исключения вендора.
* **Размер.** Установщик вырос с ~51 до ~125 МиБ (+73,8 МиБ), на диске +157 МиБ,
  при компиляции LZMA (ultra64) нужны ~0,7 ГБ ОЗУ и несколько минут. Это
  осознанная плата за отсутствие Python/Node у пользователя. Если станет
  критично — выносите `runtime\dsh` в опциональную докачку при первом включении
  агента.
* **ABI.** `pydantic_core` — нативное колесо под cp313. Сборка другим Python
  без пересборки wheelhouse даст `ModuleNotFoundError`/ошибку загрузки `.pyd` →
  агентский режим отключится, чат продолжит работать.
* **Права на запись.** В Program Files обычный пользователь не может писать
  `__pycache__`; Python молча перекомпилирует модули при каждом старте (чуть
  медленнее первый импорт). Ошибкой это не является. Harness home держите в
  `%APPDATA%\PhotoEnjoyer\dsh`.
* **Обновление.** Если выпустить установщик без рантайма (`/DNoDshRuntime=1`),
  старая папка `runtime\dsh` у пользователя останется. При несовместимости
  версий SDK с новым приложением это может дать ошибку агентского режима —
  поэтому релизы с агентом должны собираться с `HasDshRuntime=1`.
* **Целостность.** Папка `runtime\dsh` не проверяется подписью; при желании
  можно добавить хеш-манифест (сейчас не делается).
