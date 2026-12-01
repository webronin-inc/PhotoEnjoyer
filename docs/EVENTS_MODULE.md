# Подключение раздела «Мероприятия»

Панель «Мероприятия» с карточкой «Новый год» уже готова и протестирована.
Осталось добавить модуль в реестр меню и научить `HubScreen` открывать панель.
`hub.py` и `registry.py` в этой задаче намеренно **не редактировались** —
они правятся параллельно, поэтому ниже только готовые фрагменты для вставки.

## Что уже лежит в репозитории

| Файл | Назначение |
| --- | --- |
| `photogrid/launcher/events_panel.py` | `EventsPanel(parent, p, on_back)` — тёмная панель, карточка «Новый год», кнопки «Открыть» и «Назад в меню», константа `SANTA_URL` |
| `tests/test_events_panel.py` | 7 тестов: импорт без Tk-окна, адрес, тексты карточки, успешное открытие, исключение браузера, `False` от браузера, возврат в меню |

Панель открывает `https://santa-bureau.layero.app/` (основной сайт на Layero,
открывается без VPN). Запуск браузера идёт в фоновом потоке, поэтому меню не
замирает; при ошибке в панели появляется сообщение и адрес для ручного перехода.

## Шаг 1. `photogrid/launcher/registry.py`

Добавьте запись **последней**, после `word`. Порядок важен: `test_launcher.py`
обращается к `cards[1]` как к карточке Word, а карточки строятся по порядку
`MODULES`.

Текущий `MODULES` станет таким:

```python
MODULES = (
    Module("photo", "Фото", "Коллажи из фотографий: шаблоны, редактор, подписи, библиотека",
           "collage", "violet"),
    Module("word", "Word", "Проверка и установка Microsoft Word 2021, затем запуск",
           "word", "blue", windows_only=True),
    Module("events", "Мероприятия", "Новый год и другие события бюро",
           "megaphone", "pink"),
)
```

`icon="megaphone"` и `hue="pink"` — существующие ключи (`icons.ICONS`,
`icons.NEON`), новые иконки и цвета не нужны.

### Про `available`

В текущем `registry.py` `available` — это **свойство**, а не поле датакласса:

```python
@property
def available(self):
    return (sys.platform == "win32") or not self.windows_only
```

Поэтому `Module(..., available=True)` вызовет `TypeError`. Для мероприятий
`available` и так равна `True`, потому что `windows_only=False` по умолчанию.
Если параллельная правка добавила в датакласс обычное поле `available`, можно
использовать именованный вариант:

```python
    Module(id="events", title="Мероприятия",
           subtitle="Новый год и другие события бюро",
           icon="megaphone", hue="pink", available=True),
```

### Обновите строгий тест реестра

`tests/test_launcher.py`, строка 66, сейчас проверяет точный список:

```python
assert [m.id for m in registry.MODULES] == ["photo", "word"]
```

После добавления модуля замените на:

```python
assert [m.id for m in registry.MODULES] == ["photo", "word", "events"]
```

Иначе упадёт `test_registry_has_photo_and_word` — это единственное место,
которое ожидает ровно два модуля.

## Шаг 2. `photogrid/launcher/hub.py`

### 2.1. Импорт

После `from .word_panel import WordPanel` добавьте:

```python
from .events_panel import EventsPanel
```

### 2.2. Ветка в `_open`

`_open` сейчас обрабатывает только Word. Добавьте ветку рядом, до строк
`self.result = module.id`:

```python
    def _open(self, module):
        self._track("module_open", id=module.id)
        if module.id == "word":
            self._show_word()
            return
        if module.id == "events":
            self._show_events()
            return
        self.result = module.id
        self._finish()
```

### 2.3. Показ панели

Рядом с `_show_word` (после него) добавьте метод по тому же образцу:

```python
    def _show_events(self):
        for c in self.cards:
            self.cv.itemconfigure(c.tag, state="hidden")
        self.cv.itemconfigure("hub", state="hidden")
        self._panel = EventsPanel(self.frame, self.p, self._back_from_events)
        self.cv.create_window(self.W // 2, self.H // 2 + int(8 * self.s),
                              window=self._panel, tags="panel")
        self._panel.start()
```

Важно: после переработки `hub.py` актуальны `self.W`, `self.H` и `self.s`
(масштаб интерфейса), а не модульные `W`/`H` — они оставлены только для
совместимости. Центрируйте панель через атрибуты экземпляра, как в
`_show_word`, иначе на масштабе 125–150 % она съедет.

### 2.4. Возврат в меню

`_back_from_word` уже делает ровно нужное: уничтожает панель, убирает окно с
холста и возвращает карточки. Чтобы не дублировать код, добавьте короткий
метод рядом с ним:

```python
    def _back_from_events(self):
        self._back_from_word()
```

Либо переименуйте `_back_from_word` в `_back_to_menu` и передавайте его в обе
панели — тогда `_back_from_events` не нужен.

### 2.5. Что менять не нужно

* `_escape` уже написан как `not self._panel._running`; `EventsPanel` выставляет
  `_running = True` на время запуска браузера, так что Escape не закроет панель
  посреди открытия.
* `_finish` уже уничтожает `self._panel` при закрытии окна.
* `_show_word` не трогаем.

## Проверка после вставки

```bash
python -m pytest tests/test_events_panel.py -q
python -m pytest tests -q
```

Ожидается: `tests/test_events_panel.py` — 7 passed; в полном наборе новых
падений нет (на момент проверки — 323 passed, 1 skipped, 2 failed). Два
падения — только `tests/test_hotkeys.py`
(`test_cyrillic_ctrl_triggers_existing_latin_binding` и
`test_ctrl_v_in_entry_works_on_russian_layout`), они были красными и до
добавления раздела.

Ручная проверка: меню → карточка «Мероприятия» → «Новый год» → «Открыть».
Должен открыться браузер с `https://santa-bureau.layero.app/`, а подпись под
кнопкой должна сообщить об успехе. После «Назад в меню» карточки меню снова
видны и кликабельны.

## Как устроено открытие

1. `open()` ставит `_running = True`, пишет «Открываем сайт в браузере…» и
   запускает поток `events-open`.
2. Поток вызывает `webbrowser.open(SANTA_URL)`; результат (исключение,
   `False` или успех) кладётся в `queue.Queue`.
3. Главный поток Tk раз в 60 мс забирает результат через `after` и обновляет
   подпись — виджеты из чужого потока не трогаются.
4. `outcome` принимает значения `"opened"` или `"failed"`; при ошибке в
   подписи есть адрес `SANTA_URL`, чтобы открыть сайт вручную.

## Примечания

* `SANTA_URL` — единственное место с адресом; при смене площадки правится
  только константа в `events_panel.py`.
* Layero Free засыпает без запросов: первый переход может занять до минуты.
  Браузер откроется сразу, но страница появится не мгновенно — это нормально
  и не требует отдельной обработки в приложении.
* Резервный Netlify-деплой остаётся в коде проекта Санты, но точный адрес в
  репозитории не зафиксирован, поэтому в `events_panel.py` используется только
  проверенный Layero-адрес.

## Откат

Удалите запись `Module("events", ...)` из `registry.py`, ветку `if module.id ==
"events"` и методы `_show_events` / `_back_from_events` из `hub.py`, импорт
`EventsPanel`. Файлы `events_panel.py` и `tests/test_events_panel.py` можно
оставить — они ни на что не влияют, пока модуль не подключён.
