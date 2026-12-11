# Алгоритм MCD: admission и dispatch сегментов

Повреждённая SQLite state DB проверяется три раза перед запуском scheduler.
При подтверждённом CORRUPT/NOTADB исходные DB/WAL/SHM уходят в quarantine с SHA,
чистая штатная схема публикуется атомарно. Старые task rows, очереди, claims,
cursors и replay intents не восстанавливаются. Только текущий inventory и MCC
desired state заполняют missing/invalid runtime keys без замены валидных локальных
настроек. Уже живые Mautic-процессы заново наблюдаются по PID/command/root до новых
admission; для import используется тот же adoption/watchdog путь. При невозможном
reset или MCC sync daemon ждёт внутри процесса, не создавая restart-loop.
Контракт и фазы описаны в docs/mcd-state-db-recovery.md.

При построении ordinary dependency chain карта important/remaining вычисляется
один раз для выбранного cycle snapshot. Проверки каждого кандидата используют
эту карту без повторной нормализации всех baseline. Карта не кешируется между
вызовами: изменение cycle/claim/guard читается штатным путём, порядок цепочек
и добавление необходимых pending ancestors сохраняются.

При maintenance новые admission-проходы не строятся. Persisted refill всегда
доходит до Event.wait, включая pause/backup/route guards. Lifecycle и control
продолжают работать независимо. Wall-clock во время maintenance сохраняет
очередь без повторных deferred receipts; отказ admission вне паузы повторяется
не чаще чем через 5 секунд с исходными due/anchor и durable admission_retry_at. Основной
paused dispatcher ждёт событие либо таймер не менее 5 секунд и затем снова
проверяет паузу; снятие maintenance возвращает обычную обработку очередей.

Время изменения настройки фиксируется по событию редактирования, а не по
попытке доставки. Повтор неизменённого pending, в том числе после перезапуска,
не обновляет timestamps и revisions полей. Если оператор изменил ещё одно
поле, новое время получают только эти новые изменения; остальные pending
поля сохраняют прежнее время и участвуют в сравнении с MCC без омоложения.

Принятая MCC в очередь отправка настроек ещё не считается применённой.
MCD периодически запрашивает результат той же отправки с исходным ключом
идемпотентности и исходными данными; перезапуск не прекращает наблюдение.
При повторном ответе используется фактический статус сохранённого intent:
queued продолжает ожидание, applied/merged принимает проверенный полный
канонический ответ, conflict сохраняет явный конфликт для разрешения.
Отсутствующий результат или неполный ответ не очищает pending и не заменяет
настройки пустыми значениями.

Когда MCD переносит найденные legacy cron-настройки message queue или операций
плагинов в MCC, он сначала читает свежую каноническую revision настроек хоста и
отправляет изменение именно на её основе. При одновременной правке он один раз
повторно читает актуальное состояние и повторяет merge; он не продолжает каждую
минуту слать заведомо устаревшую или безревизионную запись. Пока MCC не принял
изменение, уже обнаруженное локальное поведение сохраняется без смены профиля,
удаления настройки или остановки остальных задач.

Установка или обновление плагина допускается только для той проекции пакета,
которая объявлена совместимой с фактической версией Mautic. Ограничение по
minor проверяется только по статическим metadata самой установки; устаревший
кеш или отсутствие точной версии не дают разрешения на изменение файлов.
Несовместимый пакет нельзя выбрать через standalone CLI или MCC-команду, но
уже установленный пакет можно штатно удалить. Поэтому один и тот же manifest
даёт одинаковое решение и на зарегистрированном, и на автономном хосте.

Длительное обновление системных APT-пакетов запускается как отдельная
host-level задача MCD и не требует выбирать Mautic-инстанс. MCD сначала
сохраняет operation ID и запрос в устойчивой очереди, затем возвращает MCC
принятие задачи. Один operation ID с теми же данными повторно возвращает ту же
задачу; изменить смысл уже принятого ID нельзя. На хосте одновременно работает
не более одной такой APT-задачи, а занятый slot или update fence оставляет
следующий запрос в очереди, не превращая его в ошибку.

APT-задача живёт независимо от SSH-сессии и переживает обновление или рестарт
самого MCD: запущенный процесс не уничтожается, после старта daemon принимает
его из TaskStore и продолжает наблюдение. Общий scheduler не обрывает APT по
возрасту и не повторяет частично выполненный upgrade автоматически. Результат
заканчивается неизменяемым `mcd-apt-operation-result-v1`, доступен через
`apt-job status` и публикуется в обычном MCC heartbeat. Конкретные команды,
репозитории и distro-правила остаются во внешнем APT-компоненте; ядро MCD
владеет только очередью, запуском, наблюдением и receipt lifecycle.

Служебные чистки выполняются отдельным host-wide кольцом с одним worker-ом;
оно не уменьшает бюджеты сегментов, импортов, кампаний или
сверхприоритета. В первом кольце находятся только включённая очистка пустых
контактов и orphan page hits. Для каждого инстанса сначала выполняется один
ограниченный batch очистки контактов, затем orphan page hits, после чего
кольцо переходит к следующему инстансу. Выключенная или не попавшая в своё
временное окно операция просто пропускается.

После непустого batch задача возвращается в хвост кольца без искусственной
паузы; поэтому один инстанс не захватывает кольцо, а следующий получает свой
batch сразу после завершения текущей служебной операции. Нулевой batch задаёт
durable `next_due = finished_at + 86400` только для точной пары
`(instance, cleanup task)`: `empty_leads_cleanup` и
`page_hits_orphan_cleanup` откладываются независимо, а остальные due-item
продолжают круг сразу. Когда due-item не осталось, worker ждёт ближайший
durable due или изменение настроек без cleanup SQL и без log spin. Нагрузка, swap,
занятые scheduler slots и длительные сегментные/кампанийные сессии не
отменяют настроенную чистку. Запущенные рабочие задачи не прерываются.
При первом admission включённого page-hits cleanup MCD проверяет exact managed
index `idx_mcd_ph_lead_date (lead_id, date_hit, id)` и при отсутствии создаёт
его online через `ALGORITHM=INPLACE, LOCK=NONE`, затем повторно проверяет shape
до cleanup SQL. Ошибка создания или shape verification сохраняется typed
receipt и откладывает только этот item на 24 часа: оператор видит одну ошибку
в сутки, loop не возникает, остальные due-item продолжают круг.

Очистка пустых контактов не удерживает root-фенсы сегментов или кампаний.
Она держит только короткий per-database advisory lock на один SQL batch.
Занятый lock, ошибка или перезапуск сохраняют durable pending/receipt, и
worker повторяет задачу после следующего допустимого прохода. Это сохраняет
безопасную взаимоисключаемость, batch/resume и идемпотентность.

Пер-инстанс настройка `required_empty_fields` добавляет к выбранному `mode`
список полей контакта, которые должны быть пусты одновременно (AND).
`both_null`, `email_null`, `mobile_null` сохраняют свои условия; явный
`mode = ""` или `"none"` выбирает только переданные поля и никогда не
подменяется `both_null`. Без mode-условия и без полей очистка запрещена.
Отсутствующий список сохраняет прежнее поведение. Явный NULL, неверный тип,
более 32 имён, небезопасное имя или отсутствующая колонка останавливают
batch до удаления. Имена длиной до 64 символов сверяются со схемой `leads`,
повторы без учёта регистра удаляются. Для дополнительных полей пустота —
NULL или нулевая длина значения в байтах; число 0, false и пробелы не
считаются пустотой. Receipt сохраняет выбранные условия и нормализованные
имена полей. Короткий advisory lock, возраст, точный ID-set транзакции,
rollback при underfill и независимые сутки после нуля сохраняются.
Ошибка selector получает отдельный failed receipt и повтор через сутки;
настройки оператора автоматически не исправляются.

Перед каждой выборкой MCD вычисляет UTC cutoff как `now - N days` и фиксирует
его в receipt. При `N > 0` в batch попадают только контакты с пустыми полями
выбранного mode и `date_added < cutoff` строго; свежие контакты не выбираются.
При `N = 0` возрастное условие вообще не добавляется в SQL: оператор явно
разрешил очистку независимо от возраста контакта. `N` задаётся для каждого
инстанса параметром `min_contact_age_days`, по умолчанию 7, и не заменяется
MCD после получения из MCC.
Старые записи настроек без этого ключа получают 7 без изменения остальных
полей; receipt сохраняет применённый cutoff.

Очистка контактов и orphan page-hits работает в отдельном host-wide service
ring с числом воркеров из `maintenance_cleanup_workers` (на текущем этапе 1).
У ring есть собственный host-wide worker и wakeup-цикл: он не исполняется
внутри ordinary planner pass и не ждёт segment/campaign/import dispatch,
Mautic patch scan, их budgets или завершения чужой задачи. Пока в durable
кольце есть подходящий элемент, worker сразу выбирает следующий элемент;
искусственная минутная пауза или ожидание следующего scheduler tick не
вставляются. Один зависший/долгий внешний проход поэтому не останавливает
движение служебного кольца.
На каждом admission ring читает текущий список discovered instances и их tile
настройки напрямую, не ожидая segment/campaign planner, ordinary budget,
priority/super-priority ring или lifecycle gate. Включённые due-задачи всех
инстансов добавляются в общий FIFO-круг; после завершения batch следующий
элемент запускается сразу, а повтор текущего инстанса ставится в хвост круга.
Очередь и receipts durable, поэтому runtime sync и restart не сбрасывают уже
принятые элементы. Receipt содержит instance root, schedule occurrence,
previous/started/next timestamps, ring position, effective settings и cutoff.

Способ обновления установки не определяется наличием Composer-файлов,
config/local.php или каталогов docroot/public: они встречаются и в ZIP/source.
Без явного runtime descriptor или признака recommended-project выбирается ZIP.
Descriptor задаёт способ установки явно; два конкурирующих recommended-project
для одного web root дают unknown и требуют уточнения до обновления.

При обновлении сначала проверяется точная версия исходного приложения.
Неполная версия ветки в Composer lock не подменяет эту проверку. Для обычной
Composer-установки MCD редактирует `composer.json` в maintenance-окне и
выполняет один `composer update --with-dependencies`; отдельное полное временное
дерево, второй Composer-проход и сравнение хэшей всего live-дерева не нужны.
После обновления зависимостей MCD очищает production-cache, выполняет нужные
patch-фазы и штатные команды Mautic, затем проверяет версию, миграции, HTTP и
неизменяемый MCC evidence. ZIP и явно переданный prepared-target сохраняют
свою отдельную проверку подготовленного целевого дерева.

Для внешнего редактируемого сценария Composer используется отдельный
типизированный executor `mcd-mautic-composer-executor-v1`. Сценарий передаёт
только immutable JSON-план и SHA файла; shell, argv, sudo, произвольный SQL,
секреты и `instance@host` запрещены. MCD одним процессом удерживает
эксклюзивный dispatch fence на весь план, ставит scheduler на паузу, дренирует
задачи и выполняет только фиксированные примитивы: правка `composer.json`, один
Composer update, patch-фазы, cache clear, `mautic:update:apply --finish`,
Doctrine migration/reconciliation и минимальные проверки. System cron этим
маршрутом не управляется.

До первой мутации MCD создаёт собственный immutable backup. При ошибке MCD
восстанавливает его и пишет terminal receipt со статусом rollback; при успехе
сначала наблюдает восстановление scheduler и только затем пишет success receipt.
Повторный `run_id` возвращает тот же terminal receipt без повторного запуска.
Контракт опубликован в `mcd_agent/contracts/mautic-composer-executor-v1.json`.

Этот документ является рабочим каноном для MCD scheduler. Он описывает
фактическую схему после исправления admission и должен обновляться вместе с
кодом, тестами и runtime receipt. Документ не является разрешением на

Для Mautic patch lifecycle канонический порядок фаз внутри upgrade barrier:
`before_campaign_trigger` -> `before_campaign_execution` ->
`before_background_imports`. `before_campaign_trigger` является отдельной
first-class фазой для patch records, которые должны завершиться до передачи
управления trigger-consumer; она не подменяется более широкой фазой
`before_campaign_execution`. Контракт, runtime executor, fixture и receipt
должны рекламировать и проверять один и тот же порядок.

Каждый Mautic patch-plan v3 upgrade завершает lifecycle ровно одним
plan-bound evidence receipt: `success`, `noop` или `error`. При ошибке
target-stage, source/apply check или fixed-gate MCD сохраняет фактически
наблюдённые gates и уже завершённые records, затем отправляет этот receipt в
MCC через существующий `record_mautic_patch_evidence`; stdout marker является
только диагностическим fallback. Для inline-плана MCD по исходному `run_id`
читает уже выданный MCC envelope, проверяет canonical `plan_sha256` и точное
соответствие плана, но никогда не выбирает второй catalog plan и не объявляет
успех без фактической проверки. Повторный запуск использует тот же immutable
plan и остаётся идемпотентным.

Для v3 fixed-gate проверка после `git apply` сохраняет fail-closed правило
для смешанного или неполного состояния. Узкое исключение допускается только
для `exact_count` vulnerable-needle, который остаётся в результате потому,
что тот же текст добавлен строкой `+` в объявленном wrapper-патче: все fixed
gates должны совпасть, каждый оставшийся vulnerable needle должен быть
подтверждён added-line payload, а `path_state`/`sha256` и произвольные mixed
состояния не получают такого обхода. Gate rows сохраняют literal `needle`,
`expected` и `actual`; при отказе receipt содержит эти наблюдения, completed
records и canonical plan binding, чтобы evidence-проверка могла отличить
допустимое перекрытие от `patch_fixed_gate_failed`.

Для Mautic-upgrade terminal evidence является отдельным неизменяемым
сообщением, а не побочным выводом команды обновления. MCD сначала сохраняет
точный запрос evidence в локальной FIFO-очереди с ключом
`instance_uid + run_id + plan_sha256`, затем отправляет его в MCC. Временная
ошибка транспорта или отложенный ACK оставляет тот же запрос в очереди и
повторяется heartbeat-циклом; новый upgrade и новый plan при этом не
создаются. Несовпадение identity, версии или SHA immutable plan блокирует
запись без повтора.

Перед terminal `success` MCD завершает обновление maintenance guard и только
после фактического восстановления scheduler добавляет в receipt
`source_version`, `target_version`, `run_id`, `plan_sha256`, полную v3
`evidence_identity` и флаги `maintenance_guard`. В Composer-маршруте system
cron не является механизмом MCD и остаётся без изменений: admission и drain
выполняются MCD dispatch fence и scheduler pause. Terminal `success` и
`rc=0` разрешены только после ответа MCC `status=accepted`; stdout-marker
является диагностическим представлением того же receipt и не заменяет ACK.

Разрешение Mautic application root для Composer split-layout проверяет сначала
project root с `composer.json` и `bin/console`, затем `docroot/` или `public/` с
валидированными `app/` и `plugins/`. Если в project root остался только
`app/upgrade` и пустой `plugins/`, это известный wrapper residue и он не создаёт
вторую кандидатуру: выбирается полный `docroot/` или `public/`. Настоящие две
полные application-структуры остаются неоднозначными и блокируются; обычные
root-only, docroot-only и symlink layouts сохраняют fail-closed semantics.

### Stable instance UID and MCC wire identity

Локальный inventory сохраняет свой стабильный native `instance_uid` без переименования.
Этот UID остаётся единственным публичным ключом в state/inventory payload, runtime poll,
настройках и ACK независимо от текущего хоста. Исторический `instance_uid@host_name`
принимается только как входной alias текущего хоста, сразу приводится к стабильному UID
и наружу больше не передаётся; qualified UID другого хоста отклоняется fail-closed.
Patch context, migration selectors и state sync используют одну и ту же проверку.

### MCC-owned instance identity and installation readback

Для нового инстанса MCC передаёт MCD один сквозной bare `instance_uid` и
канонический пятисимвольный код Crockford Base32 в нижнем регистре. MCD не
генерирует эти значения и не использует `instance_uid@host` в интерфейсе или
в высокоуровневых операциях. Локальный marker и inventory сохраняют именно
полученные значения, поэтому rescan, перенос ZIP в Composer и миграция между
хостами не создают новую сущность. Старые инсталляции без marker не
переименовываются и продолжают работать по legacy-пути.

Для нового image/migration-пути код задаёт только имена, переданные MCC:
`/var/www/<domain>_<code>/public_html`, `db_<code>` и `usr_<code>`. При
завершении MCD возвращает фактический `identity`/`actual_state` с root,
UID/code и DB names; MCC принимает этот readback как результат операции.
Внутренняя реализация не дублирует MCC authority и не добавляет worker/task.

Обычный state polling не создаёт audit event. MCD хранит последнее
подтверждённое чтение версии Mautic. Известная операция MCD/MCC сначала
фиксирует свой `actor/source`, поэтому следующий polling не дублирует событие;
если версия изменилась без известной операции, MCD добавляет в существующий
`mcd-state-v1` один durable `mcd-instance-change-event-v1` с `before`, `after`,
`actor`, `source` и UTC timestamp. После успешной доставки событие закрывается;
при ошибке остаётся в очереди до следующего обычного state push.

Plugin replacement is resolved from the selected package's valid `replaces`
bundle list and the factual plugin inventory on the target instance. A
predecessor does not need to remain in the MCC catalog, and its installed
version is not compared for replacement admission. When a listed predecessor
is present, MCD first uses the ordinary remove contract (registration rows are
journaled while plugin-owned settings remain intact), then materializes the
successor. A failed predecessor removal stops the transaction before successor
installation and produces one terminal failure receipt. An absent predecessor
causes no filesystem removal; unrelated inventory entries are never touched.

The `passive` profile disables scheduled segment, campaign and import dispatch;
it does not reject an explicit durable `plugins_apply` request. Such a request
continues through the same local FIFO, supervisor, replacement transaction and
terminal receipt path.

Durable plugin requests are admitted immediately for every bare instance UID,
but execution is serialized by the MCD host queue: while one `plugins_apply`
transaction is running, a request for another instance root on the same host
remains queued and is never converted to `skipped` merely because the host is
busy. After the running transaction reaches its terminal receipt, the next
queued instance is admitted. Each instance keeps its own operation ID, output
receipt and status record. Different hosts have independent MCD daemons and
may execute their local plugin queues concurrently. A single request carrying
several plugin selections still uses the existing ordered MCD transaction.

The plugin queue has its own one-second durable dispatch worker. It reads the
oldest pending `plugins_apply` request for the host and uses the same admission
fence, supervisor and terminal-result path as the ordinary dispatcher. It does
not depend on a segment, campaign or import ring being non-empty, so an idle
instance cannot leave a valid plugin request queued indefinitely. The worker
resolves the bare instance UID against the current local inventory; if the
instance root moved while the request was still pending, only the pending row's
root association is rebound before dispatch. Launched and terminal rows are
never rewritten, cancelled or replayed. Scheduler maintenance and backup
pauses still prevent a new plugin launch, while the durable request remains
queued for the next tick.

Для внешнего запуска установки существует один машинный путь MCD. Вызывающая
система передаёт только bare `instance_uid`, стабильный логический `plugin_uid`,
при необходимости конкретный `package_uid`, действие и свой `operation_id`.
MCD на выбранном хосте сам разрешает UID в локальный root,
получает и проверяет manifest/package, выполняет файловую транзакцию через
внешний handler, запускает native Mautic registration/reload, очищает и
после native registration ещё раз очищает сгенерированный Symfony/Mautic
production-container, прогревает cache и подтверждает его bootstrap, проверяет
точную версию в inventory и при ошибке выполняет
собственное восстановление. Внешняя система не повторяет эти этапы и не
вычисляет успех по промежуточному состоянию файлов.

После успешной установки или обновления bundle очистка после native reload
выполняется всегда, даже если DB-регистрация уже была полной и не требовала
восстановления. Затем `cache:warmup` является обязательной проверкой
сгенерированного container: ошибка компиляции или несовместимая сигнатура
конструктора (например, старый `UserSubscriber` wiring с семью аргументами
для класса, которому нужно восемь) делает операцию неуспешной. До такой
проверки MCD не выдаёт terminal success и не отправляет положительный
inventory/management result. В cluster-режиме тот же post-install clear
проходит через все узлы, а bootstrap-проверка завершается на reference node
только после подтверждения очистки узлов.

Канонический машинный вызов:

```text
mcd-cli plugins --machine-result \
  --instance-uid <bare-instance-uid> \
  --plugin-uid <plugin-uid> \
  --package-uid <package-uid> \
  --action <auto|install|update|reinstall|remove|purge> \
  --operation-id <caller-operation-id>
```

В этом пути `--root` и `instance_uid@host` запрещены. Квалифицированная форма
может сохраняться только как вход старого совместимого transport-пути и никогда
не попадает в новый request/result, интерфейс или identity операции. После
фильтрации по major-версии Mautic один `plugin_uid` может иметь несколько
взаимоисключающих проекций с разными версиями пакета. Это нормальное состояние,
а не конфликт. `package_uid` стабильно обозначает одну проекцию и не меняется
вместе с version/archive; при неоднозначности он обязателен. MCD проверяет его
принадлежность логическому плагину и выбирает ровно один пакет. Нулевая, чужая
или неоднозначная проекция останавливает операцию до файловых изменений.
После
окончания MCD выдаёт ровно один `mcd-plugin-operation-result-v2`: terminal
success только после native registration, cache warmup и точного inventory;
terminal failure — после завершения локального error/rollback пути. Receipt не
содержит host или root, включает bare UID, plugin UID, package UID, caller
operation ID, package/inventory evidence и SHA-256 канонического результата. Старые
`mcd-plugin-apply-result-v1` progress-записи остаются compatibility-механикой
внутри обычного CLI и не являются MCC workflow.

Для удалённого запуска MCC передаёт intent короткой командой в durable-очередь
самого MCD и получает local job ID. MCC не держит SSH-процесс до завершения и
не заводит вторую очередь, PID-watchdog или execution timeout. MCD сохраняет
задание до запуска, оставляет следующие задания в очереди, если слот занят,
supervises процесс и сохраняет terminal receipt. Повтор с тем же operation ID и
тем же intent возвращает существующую работу; другой intent с тем же ID
отклоняется. Status читается отдельным коротким запросом в любой момент, в том
числе после переподключения. Отменить можно только ожидающее задание; запущенная
операция доводится локальным supervisor до terminal состояния.

MCD читает готовый plugin catalog по настроенным `repo_base_url` и manifest
path самостоятельно. Регистрация в MCC для чтения публичного каталога и
локальной установки не нужна. Digest фактически прочитанного каталога входит в
результат. Локальный execution result и доставка уведомления/инвентаря в MCC —
разные состояния: недоступный management transport не отменяет успешно
завершённую установку и не запускает её повторно.

Для зарегистрированного агента последние bounded status receipts входят в
обычный host state snapshot. Это только наблюдение той же локальной durable
очереди: MCC не создаёт вторую очередь, не повторяет execution и не вычисляет
terminal status самостоятельно. Standalone status читается из того же record.
Повторная отмена уже отменённой pending-работы идемпотентна; running/terminal
работа отменой не прерывается.

Точный `plugin_uid`/`package_uid` не заменяет существующие правила совместимости
плагинов. Оператор может выбрать несколько обязательных плагинов; MCD применяет
весь переданный набор, а не только первый элемент. Для одной логической ветки
разрешена ровно одна package-проекция. Конкурирующие runtime-варианты нельзя
выбрать вместе, тогда как отдельный companion-плагин остаётся самостоятельным
выбором. Если варианты используют общий каталог установки, сохранённая MCD
метаинформация определяет, какая ветка действительно установлена; один каталог
не означает, что установлены все его варианты. Пункт `Do not change` не создаёт
операцию, а запрет автоматического обновления исключает пакет только из
автоматической remediation — ручная операция остаётся отдельным явным действием.
Применимость Mautic 4, 5, 6, 7.1 и 7.2 определяется соответствующим manifest и
не объединяется между несовместимыми линиями.

Запрет автоматического обновления — единая двунаправленная настройка для
прямого MCD, MCC CLI и интерфейса MCC. Она относится к точной тройке: стабильный
UID инстанса без `@host`, логический `plugin_uid` и конкретная package-проекция
`package_uid`. Поэтому разные версии или варианты одного плагина, даже
установленные в общий каталог, не смешиваются. Включение и выключение запрета не
устанавливает, не удаляет и не меняет версию плагина; явное ручное обновление
остаётся разрешённым. Снятие запрета сохраняется явно, чтобы старое значение не
восстановилось при двунаправленной синхронизации после перезапуска. Повтор той же
операции безопасен и не создаёт новую мутацию. Интерфейс и CLI MCC используют
один серверный путь к тому же MCD-исполнителю и получают один итоговый receipt.
При изменении на хосте MCD отправляет MCC подтверждённое локальное состояние как
наблюдаемый факт, а не как новую серверную команду. Такая доставка обновляет
зеркало MCC и не меняет серверное желаемое состояние или его ревизию. Если
доставка не подтверждена, receipt сохраняет фактическое локальное значение и
сообщает об ошибке синхронизации; локальная операция не повторяется автоматически.

Upgrade maintenance fencing is a cross-process admission barrier, not only a
marker file. The upgrade owner acquires the exclusive
`maintenance.dispatch.fence.lock` beside `scheduler.pause` before publishing
the pause flag and holds it through the complete drain and upgrade. Every
scheduler submit, running-row reconciliation, and external-console adoption
must acquire the same fence in shared non-blocking mode and skip admission
when the exclusive owner is present. This closes the check-then-spawn and
restart/adoption race after pause publication.

The maintenance drain repeatedly observes tracked and external tasks, stops
newly appearing work, releases dead tracked rows as `lost` with a bounded
maintenance note, and requires three consecutive empty snapshots before
entering the upgrade. A bounded typed
`mcd-maintenance-guard-evidence-v1` is emitted on every task-quiescence
failure with task identities, stable-snapshot counts, timeout state, and
truthful cron/pause cleanup. Patch evidence is not emitted when the guard
fails before the source/package stage, and no patch rollback is attempted.

Каталоговая преднастройка перед native plugin reload остаётся fail-closed:
до запуска `mautic:plugin:install` MCD запрашивает обычный Assets-план фазы
`before_plugin_reload`. Если опубликованный record применим, его проверенные
изменения выполняются до нативной мутации; уже исправленная сигнатура даёт
безопасный skip, а неизвестная или непроверяемая сигнатура останавливает
операцию без записи. Первый упавший native reload не используется как способ
обнаружить обязательную профилактику. Тот же pre-reload caller универсален для
версий и типов установки: ID патча, версии Mautic и пути приходят только из
подписанного Assets-плана. Профилактический вызов использует обычный lifecycle
`daemon_reconcile`; существующие реактивные records после точной ошибки reload
сохраняют `plugin_reload_failure` и не заменяются отдельным runner.

Этот pre-reload путь не зависит от регистрации агента в MCC. Manifest
настроенного plugin repository может содержать один digest-bound reference на
готовую публичную проекцию того же Assets registry. MCD выбирает подходящую
проекцию по major, точному owner version range, install type, trigger и phase,
привязывает локальный UID/root и запускает существующие v3 validators, source
gates и executor. Неизвестная версия при обязательной проекции блокируется до
native reload; версия вне опубликованного диапазона даёт безопасный no-op.
Отсутствующий
необязательный source означает обычный no-op; недоступный или неоднозначный
обязательный source блокирует native reload. Выполнение сначала сохраняет
локальный receipt. Если management-канал настроен, evidence отправляется затем
как отдельное уведомление; его недоступность не отменяет уже выполненный patch,
не превращает успешную установку в ошибку и не вызывает повторную мутацию.

MCD не применяет план при `agent_patch_contract_mismatch`,
`agent_patch_contract_fields_mismatch` или `agent_version_below_minimum` и не
подменяет строгую проверку MCC. Такой отказ совместимости не отменяет уже
успешно применённые файлы и сброс кеша: MCD фиксирует предупреждение и
продолжает штатный `mautic:plugin:install`, после чего обычный reload ACK и
post-step могут завершиться. Следующая совместимая reconciliation повторяет
только незавершённую каталоговую remediation; native plugin operation не
переисполняется из-за этого отказа.
ручной `segments:update`, изменение профиля, capacity или данных на хосте.
Актуальная dev-редакция этого канона — MCD 1.6.0 (продолжение текущей MCD-линии,
prepared-target lineage). MCD 1.5.268 сохраняется только как историческая точка
rollback/audit, а не как альтернативная реализация; follow-up после immutable
1.5.88. В этой редакции startup/profile rebase не считается локальной
операторской правкой без durable provenance, а runtime ACK ограничен
запрошенными per-key наблюдениями. Host ACK строится только по ключам
canonical desired envelope; expanded effective snapshot не добавляет ключи в
chunk. Recurring super-priority admission сохраняет резерв для уже admitted
ordinary cycle. Active dedicated super-priority work не вычитается из ordinary
shared capacity: постоянный super-ring не может голодать обычный tail; обычная
priority остаётся частью shared regular accounting.

Plugin inventory is an observed, durable per-instance state, not a destructive
filesystem listing. A complete scan canonically replaces the stored
last-known inventory and records `mcd-plugin-inventory-observation-v1`. A scan
error retains the last-known rows, marks the observation `complete=false` and
`last_known=true`, and carries a typed `scan_error`; MCC must not prune from
that observation. After a successful install, update, remove, purge, or reload,
MCD persists the observation and a single deduplicated pending item before
emitting the terminal receipt. It attempts an immediate normal state push; the
receipt reports `inventory_sync_status=ok`, `pending`, or `error`, with the
inventory digest and observation time. A failed push remains in the durable
`plugin_inventory_sync_pending` runtime key and is retried by the ordinary
state-push loop after errors and restarts. HTTP success ACKs only the exact
instance/digest/observation tuple sent, so a newer local change cannot be
cleared by an older response. The wire envelope is
`mcd-plugin-inventory-sync-v1`; it is additive to `mcd-state-v1` and does not
require Docker or alter native runtime execution.

Commercial scenario failures are terminally observable: after a validated job
has an execution error, MCD creates a bounded, secret-free
`mcd-self-hosted-terminal-receipt-v2` with `status=failed` and explicit
`rollback` before advancing the Portal cursor. If Portal receipt delivery
fails, the exact unsigned receipt payload is stored in the ordered durable
pending queue and retried after restart; exception text,
subprocess output, SSH credentials and DNS credentials are never copied into
the receipt. This is only transport/execution/retry behavior; external Portal
artifacts remain the sole owner of bootstrap, OS, Mautic and scenario policy.

Super-priority ticks are a dedicated recurring lane: each tick advances its
own static round-robin cycle and is not gated by completion, refill, or fair
turn state of the ordinary lane. Ordinary shared round-robin has the opposite
rule for a locally blocked persisted root: when the shared/instance capacity
snapshot is free but dependency, claim, or closure guards leave no launchable
item, that root completes its ordinary fair turn without a launch; the next
ready root may use the slot. A full-capacity observation is not a skip and
preserves the root-local retry priority. Neither rule bypasses admission,
dependency, claim, closure, or update barriers.

Каждый новый Mautic 7 super-priority tick обязан нативно перестроить каждый
внутренний parent отдельной первой командой; terminal leaves получают
`--exclude` только для parent-ов, уже перестроенных в этом же native
projection. Исторический `successful_coverage` разрешает безопасный handoff
priority только через доказанно непересекающийся native projection и никогда
не подавляет parent свежего super-tick.

При materialization instance rows bare modern empty `segments: []` не очищает
непустой legacy whitelist: IDs переносятся в canonical priority lane. Очистка
допускается только с явным `tombstone: true`.
ACK evidence для modern priority и legacy whitelist использует один
canonical `segments` codec; статус не подменяется при несовпадении desired и
effective.
Priority and super-priority IDs are deduplicated stably; execution order is
semantic and is never normalized by sorting or set comparison.
`pending_full_scan` reconciles before `segment_cycle_sync`, поэтому persisted
ordinary IDs are present in `cycle.items` before claim validation and survive
restart without starvation. Persisted full-scan items bypass only stale
per-entity repeat cadence; capacity, running, dependency, and durable claim
guards remain enforced.

Static dependency ownership is strongest-lane first. A weaker priority lane
waits while an overlapping super-priority closure is pending/running, passes
repeated native `--exclude=<id>` options only for IDs with a durable successful
stronger-lane receipt, and terminalizes its own overlapping item with a
dependency error when the stronger owner exhausts its bounded attempts. A red
stronger owner is never presented as successful native coverage and never
causes an unbounded parent rebuild in the weaker lane.
Qualified instance ACK scopes resolve base-UID effective projections before
canonical lane encoding; missing data is not confused with a populated lane.
Legacy alias ACK reads its stable legacy projection; modern priority ACK reads
the merged canonical priority projection.
restart without starvation.

### Durable stale-task reconciliation

Каждый scheduler tick и команда `scheduler status` являются lifecycle
boundary: MCD читает `TaskStore.running` и проверяет PID existence и полное
command identity. Возраст задачи используется только как evidence в receipt и
alert; сам по себе возраст никогда не является причиной остановки живого
worker. Для segment runtime дополнительно сохраняется PID start identity и
независимый runtime evidence.

Если PID отсутствует, command identity не совпадает, а независимый segment
evidence не подтверждает работу, MCD атомарно переводит только эту durable
строку в `lost`, пишет `mcd-scheduler-reconciliation-receipt-v1` с root,
task key, PID, возрастом и причиной, и удаляет только matching owner из
in-memory registry. Stale admission не удерживается наличием lock-файла:
execution lock проверяется через `flock`, а смерть владельца освобождает
kernel lock; чужой живой lock не удаляется. Удаление одного stale owner не
останавливает другие segment или campaign rings.

После reconciliation dead/stale row не считается capacity, а новый
campaign rebuild/trigger может быть admitted при свободном campaign/host
slot, пока независимый segment worker продолжает работу. Live long-running
worker остаётся running независимо от возраста и переживает daemon restart
через adoption из durable row.

Внешняя Mautic console-задача (например, запущенная cron или другим
процессом) наблюдается тем же lifecycle monitor и не получает обычный
таймаут только из-за длительности. Для состояния ядра `D` MCD требует сразу
три подтверждения: задача старше `runtime.external_task_stale_after_sec`,
CPU/IO/DB-признаки не меняются в течение этого окна, а PID start-time, PGID,
SID и command identity всё ещё совпадают с первоначальным наблюдением. После
короткой повторной проверки MCD посылает SIGTERM/SIGKILL только исходной
группе PGID. Если группа исчезла, освобождаются её registry/claim/lock и
пишется reconciliation receipt; если ядро ещё удерживает D-state, claim
остаётся fenced как `termination_pending`, поэтому новый duplicate не
запускается. PID reuse, изменившийся PGID/SID или неподтверждённая identity
никогда не сигнализируются — задача только помечается stale с точной причиной.
Если identity подтвердить нельзя или сигнал группе завершился ошибкой, claim
остаётся fenced с причиной `external_task_termination_blocked`; registry не
освобождается до безопасной reconciliation, чтобы не допустить дубль.
Последний receipt и причина доступны через `mcd-cli scheduler status
--verbose --json`.

Для instance-scoped desired state локальный inventory UID является стабильной
основой, но transport запрашивает также динамически полученный
`<uid>@<mcc-host>` alias. Если MCC вернул legacy/base и immutable qualified
строки одной instance, MCD выбирает qualified текущую revision, применяет
нормализацию special rings и ack-ит ровно эту строку; host/domain в коде не
зашиваются.

Локальный desired push сначала читает свежий MCC snapshot и сохраняет все
instance-rows, которых нет в локальном delta. Сравнение выполняется по полям
относительно persisted local baseline: отсутствие ключа в baseline не является
командой удаления, а исчезновение ключа, который был в baseline, очищает только
этот ключ. Поэтому restart/trigger не стирает удалённое кольцо, а прямое
локальное добавление и явное удаление проходят одним и тем же безопасным
rebased payload.

Синхронизация двусторонняя и использует durable metadata
`mcd-runtime-sync-metadata-v1`: для каждого host-поля и каждого поля
instance-row сохраняются `updated_at`, logical `revision`, `source`,
`event_id` и `tombstone`. При конфликте побеждает более новый сохранённый
event: сначала сравнивается `updated_at`, при отсутствии timestamp —
`revision`; точная ничья разрешается детерминированно в пользу MCC, затем по
`event_id`. Эти значения живут в state backend и не вычисляются из mtime
файла, поэтому offline-изменения переживают restart. MCD CLI/локальный config
пушит выигравшее локальное поле в MCC, а более новое поле из MCC materialize-ся
в config MCD. Отсутствие поля в старом/неполном snapshot не удаляет значение;
удаление действительно только при явном более новом tombstone. Accepted merge
сохраняет metadata и следующий poll не создаёт ping-pong или duplicate push.

При startup/restart MCD сначала сохраняет исходную durable metadata и только
потом нормализует новый локальный snapshot. Разница, возникшая из-за profile
rebase, восстановления config или применения MCC desired state, не получает
новый `source=mcd` event и не становится local-wins push. Такой snapshot
становится baseline без новой revision. Local push разрешён только для
реального изменения с сохранённым non-bootstrap MCD event; повторный natural
poll после этого не создаёт второй push.

Перед отправкой `desired` envelope MCD проецирует host- и instance-runtime
только через canonical authority contract `runtime_remote_allowed_keys()`.
Local-only/bootstrap значения и будущие неизвестные ключи не записываются в
MCC desired state; observed telemetry envelope остаётся отдельным потоком.
Это contract-level правило, а не список исключений по именам ключей.

Bootstrap после approved update сначала восстанавливает отсутствующие
instance-rows из durable baseline, затем создаёт ровно один pending delta до
первого accepted desired revision; remote apply до этого момента запрещён.
При restart первым read-only шагом выполняется свежий canonical MCC fetch со
стабильными instance UID и field metadata. Если MCC ещё возвращает единственный
same-host legacy alias, MCD связывает его со стабильным UID до локальной deletion
classification; принятый instance row не очищается неполным host snapshot.

После startup/poll persistence строится также из canonical MCC
`instance_desired_states`, а не только из profile-shaped effective config.
Priority/super-priority lane maps materialize-ся под стабильным UID в локальном
runtime, затем именно этот snapshot становится baseline; restart не создаёт
ложную local deletion и не отправляет пустой instance-row обратно в MCC.

Если локальный runtime include потерян или обнулён, любой remote winner вне
stable-проекции переводит startup или обычный poll в full-snapshot режим: в
config materialize-ся весь `runtime_remote_allowed_keys()` MCC snapshot,
включая `false`, `0`, пустые структуры и явные tombstone. Такое
materialize-ние не создаёт локальную revision и не отправляет потерю обратно в
MCC. После MCD update этот режим включается всегда: reset локального файла не
считается изменением настроек, а источником истины остаётся полный
сохранённый snapshot MCC. Поэтому восстановление после потери не ограничено
стабильной частью runtime и одинаково работает до и после перезапуска.

Пустое значение обязательной числовой, логической настройки или списка/карты
не считается ни нулём, ни выключением, ни удалением настройки. Новая такая
правка отклоняется до сохранения с указанием полей. Если пустое значение уже
оказалось в локальном файле, MCD сообщает о нём, сохраняет действующие значения
из остальных файлов и продолжает штатное восстановление из MCC. Само повреждение
не отправляется в MCC как операторская правка. Явные `0`, `false`, пустые списки
и карты, а также очистка действительно необязательных полей сохраняют свой смысл.
Отдельный случай — явный JSON `null` в canonical MCC desired state для
обязательного host-поля: это transport-сигнал «очистить override и наследовать»,
а не значение TOML. Он участвует в обычном сравнении времени/revision как
tombstone; если он новее локальной правки, MCD удаляет только соответствующую
строку из mutable runtime include и использует значение профиля или default.
Пустая строка `""` этим сигналом не является и никогда не записывается вместо
`null`.
Ошибочное поле отклоняется отдельно: оно не отменяет применение и сохранение
остальных корректных настроек из того же snapshot.

Если настройка изменилась одновременно на MCD и MCC, MCD сначала запрашивает
актуальное состояние MCC. Для каждого затронутого поля сравниваются время и
номер изменения; используется более новое значение. Если новее изменение на
MCC, MCD применяет его на хосте и больше не отправляет устаревшее локальное
значение. Если новее изменение на MCD, MCD повторяет отправку только этого
изменения и не затрагивает остальные настройки. Пока результат не принят,
изменение считается незавершённым; сбой связи или неполный ответ не могут
выдать его за успешно синхронизированное.

Обычная доставка такого pending выполняется не полным runtime snapshot, а
sparse delta. Каждая ячейка имеет адрес `(host, parameter_path)` либо
`(host, instance_uid, parameter_path)`; для одной отправки допускается несколько
независимых instance-ячеек. В payload попадают только изменённые значения и
адресные tombstone для удалённых ячеек, а `runtime_change_metadata` содержит их
собственные revision/time/event stamps. Неподготовленная полная выборка не
перезаписывается: MCC сливает delta с текущим состоянием по этим ячейкам.
Повтор той же delta с тем же event/idempotency receipt безопасен, а пустая
delta не вызывает ни сетевого чтения, ни записи. Полный snapshot разрешён
только для начальной регистрации или подтверждённого recovery/rescan; rescan
ограничен одним хостом и также разрешает значения соседних ячеек по их
собственным stamps.

После принятого local runtime push MCD не выполняет remote poll в том же
main-loop tick. Принятый ответ уже является canonical результатом записи;
немедленный poll может вернуть lagging/неполный snapshot, снова положить
`previous` в baseline и превратить один delta в бесконечный повторный push.
Startup-флаг и ручной poll-trigger сбрасываются, а следующий poll назначается
по обычному `mcc_push_interval_sec` (с теми же границами 15--300 секунд).
Таким образом, durable pending сохраняется при реальном втором локальном
изменении, а независимые изменения MCC будут приняты следующим штатным poll.

Явный `runtime-overrides trigger` обслуживается отдельным control worker и не
ждёт окончания большого ordinary scheduler pass на farm-host. Worker применяет
тот же canonical MCC snapshot, field-level LWW, полное сохранение разрешённых
настроек и scope ACK, затем сразу обновляет выделенные campaign/segment workers.
Он не создаёт второй механизм настроек и не редактирует config в обход общего
runtime-overrides пути; при временном конфликте или сетевой ошибке trigger
остаётся pending и повторяется штатно.

`local_runtime_push_pending` является field-scoped очередью, а не глобальным
барьером для MCC. Если её push временно завершается ошибкой, следующий poll
всё равно читает canonical desired state MCC и применяет remote winners по
независимым host/instance-полям; локальные winners остаются в durable
`previous/current` и продолжают собственный retry/rebase/ACK-путь. Baseline для
такого pending продвигается по remote winners, поэтому уже применённые MCC
значения не классифицируются повторно как локальная правка. ACK отправляется
по каждому scope отдельно: успешное подтверждение electronic instance не
блокируется несвязанным host push.

Пустая или типологически недопустимая заглушка обязательной настройки не
считается изменением оператора ни на MCC, ни на MCD. Она игнорируется только
для этого поля: остальные корректные настройки из того же ответа продолжают
обычное сравнение, применяются и подтверждаются независимо.

## 1. Область и границы

Планирование выполняется по каждому instance root, но capacity и защита
запуска учитывают общий host. Нельзя бесконечно обслуживать один host или
instance: dispatch использует ротацию instance и общие host slots.

Обычный segment cycle — persisted состояние в `TaskStore.runtime_sync`.
Он переживает restart и содержит уникальный ordered набор элементов,
`claimed`, `running`, `done`, `errors`, bounded `active_meta`, статус цикла и
время admission.
Источником кандидатов остаётся read-only DB planning; production data,
profile/config и manual `segments:update` для admission не меняются.

## 2. Три execution-lane и две статические MCC-линии

В MCD ровно три execution-lane:

1. `ordinary` — автоматический persisted cycle;
2. `priority` — статический MCC список, историческое имя которого
   `segment_whitelist` является только migration alias;
3. `super-priority` — второй статический MCC список с максимальной частотой
   admission.

Настраиваемых списков ровно два: `priority` и `super-priority`. Нельзя
создавать третью whitelist/dynamic-priority сущность. Membership взаимоисключающая:
`super-priority → priority → ordinary`. Любой опубликованный segment/closure
принадлежит только одной линии; статические линии полностью исключены из
ordinary snapshot. `priority` сохраняет persisted static queue, а
`super-priority` хранит отдельный minute-cycle receipt и замороженный список
текущего круга; следующий круг перечитывает актуальную настройку.

`super-priority` для каждой включённой instance — отдельное dedicated worker/ring
вне общего regular host/instance budget. Поэтому при общей capacity `8+3` и
четырёх super-instance общий regular budget остаётся `8+3`, а не уменьшается до
`8+3−4`. Ровно один последовательный super-worker каждой instance начинает
новый круг на каждом minute tick независимо от обычной очереди. Если текущий
круг не завершился к следующему тику, он продолжается до конца без второго
параллельного круга; после завершения следующий круг начинается на первой
следующей минутной границе. Super-процесс не вычитает и не добавляет regular/priority capacity, не
участвует ни в их host/instance budget, ни в reservation/accounting; его
запущенные процессы не учитываются в обычных counters. Exact-task lock,
TaskStore receipt и duplicate-защиты сохраняются и для
dedicated lane. Обычная `priority`-работа остаётся в shared regular accounting.

Внутри super-круга MCD не рассчитывает веса и не использует ordinary
dependency/priority planner: он последовательно запускает штатную
`mautic:segments:update` для каждого настроенного ID. ID super-priority не
может одновременно попасть в ordinary или priority. Удаление ID из настройки
не прерывает уже запущенную команду, но исключает его из следующего круга;
после удаления ID снова становится доступен обычному planner.

`super-priority` проверяется чаще `priority`; частота не меняет precedence и
не убивает running job. Если ordinary worker свободен, независимая работа
super-priority может продолжаться параллельно; active super-priority не
уменьшает ordinary capacity, а dependency overlap и execution lock остаются
обязательными.

Ordinary native coverage никогда не подавляет новый super-minute tick.
Завершение или ожидание persisted `priority` lane также не может задержать
следующий super-круг: это независимые workers и receipts. Старое durable
super-state от версии до 1.6.74 закрывается фактическим terminal receipt
первого запуска dedicated worker и больше не используется для admission.

### Канонический runtime envelope

MCC может передать per-instance envelope `segment_special_rings_v1` с двумя
линями `priority` и `super_priority`. MCD не создаёт отдельную третью
конфигурацию: envelope нормализуется в поддерживаемые
`segment_priority_instance_settings` и
`segment_super_priority_instance_settings` по immutable `instance_uid`.
Старый флаг `disable_whitelist` отключает только legacy whitelist-алиас и не
отключает отдельные priority/super-priority кольца. Их явные настройки остаются
действующими независимо от режима старого whitelist.
После изменения runtime-настроек MCD немедленно передаёт новый snapshot
выделенным segment/campaign super-priority workers. Обновление не ждёт окончания
текущего ordinary-цикла всей фермы, поэтому длинная общая очередь не задерживает
первый минутный тик отдельного кольца.
Положительные segment IDs дедуплицируются, `slots_override` проверяется и
применяется к соответствующей static lane. Невалидная форма или неизвестное
runtime key остаётся rejected и не получает applied revision; `applied`
acknowledgement отправляется только для принятого effective payload и содержит
его digest/снимок.

Профиль является отдельной canonical authority. При каждом runtime poll или
trigger MCD сначала сохраняет выбранный MCC profile, затем rebases свежий
config на его profile baseline и только после этого применяет runtime tunables.
Устаревший observed `passive` не может сбросить выбранный active/farm profile;
явный desired profile, включая `passive`, имеет приоритет.

## 3. Построение ordinary cycle и порядок

Каждый Mautic instance владеет собственной durable generation ordinary cycle.
На минутном системном тике terminal instance получает актуальный список,
исключает весь свой `super-priority` набор и распределяет оставшиеся задачи по
существующим ordinary и priority/business классам. Эти per-instance наборы
пополняют общие очереди соответствующего класса, которые потребляются общими
воркерами строго в существующих profile budget/slot limits. Идентичность одной
работы внутри generation — `instance + task type + entity ID + cycle_id`.

Цикл instance считается terminal только после terminal receipt всех
распределённых им ordinary/priority задач; отдельный super-priority worker в
этот barrier не входит. Пока generation active, частый runtime refresh только
наблюдает и продолжает её: он не перечитывает её как новый набор, не создаёт
новые очереди/потоки и не дублирует работу. После terminal instance ждёт
ближайшую следующую границу системной минуты и только на ней допускает новую
generation. Начало и завершение каждой generation сохраняются per instance в
durable cycle state (`cycle_id`, `admitted_at`, `updated_at`, `status` и
terminal receipts), поэтому restart не превращает текущий цикл в новый.
Если на одной минутной границе eligible несколько instances, один общий
host-level planner формирует их DB snapshots строго последовательно в
стабильном порядке: завершает первый root и сразу начинает следующий, не ждёт
ещё одного тика и не выполняет параллельные planning reads. Это ограничение
касается только формирования очередей; уже admitted работа продолжает
исполняться параллельно в существующих profile slots.
Набор претендентов фиксируется на самой минутной границе. Instance, чей
предыдущий cycle стал terminal уже после неё, не вклинивается в текущую
последовательность и ждёт следующего тика. Если serial planning batch прошлого
тика ещё не завершён на новой границе, новый batch на этой границе не
открывается; после завершения старого следующие претенденты ждут очередной
минутной границы.

Control plane не масштабирует число Linux threads по числу instances. Lifecycle
monitor использует bounded shared lane только для roots с реально running или
durable задачами; minute observer и dependency recovery используют отдельную
bounded shared I/O lane. Добавление/удаление root не создаёт и не удерживает
персональный executor. При завершении daemon обе lane закрываются, queued
control futures отменяются.

Запись локального inventory не является доказательством существования host
instance. Перед admission MCD проверяет фактические root и Mautic console; если
они исчезли после миграции или удаления, этот instance исключается из всех
scheduler lane, его durable ring не считается выполненным, а остальные roots
продолжают работу. Исчезновение между проверкой и построением команды также
завершается локальным skip, а не падением daemon. Полный inventory rescan
сохраняет manual instance только при наличии его root и console. После rescan
полный state snapshot больше не содержит stale UID, поэтому MCC удаляет только
его host-cache row; это не запускает instance-delete и не изменяет файлы, БД,
vhost, DNS или глобальную identity instance.

Late-discovery observer читает roots только на минутной границе. Dependency
context перечитывается только когда текущая generation не имеет подтверждённого
snapshot, cycle/context generation расходятся либо отсутствует обязательная
capability. Возраст корректного snapshot сам по себе не запускает rehydrate.
Один root не имеет больше одного незавершённого refresh; неудача или
generation-race получает backoff не менее минуты. Результат старой generation
атомарно отбрасывается и никогда не перезаписывает новый context.

Каждая команда, запущенная MCD, наследует ownership marker с task key, root,
типом, entity ID и timeout. После restart MCD сопоставляет marker с фактической
Mautic-командой и execution lock, восстанавливает durable running receipt и
продолжает наблюдение без повторного запуска. Процесс без marker считается
внешним/ручным: он учитывается для защиты от overlap, но MCD не присваивает
себе владение и не завершает его как собственный.

1. По умолчанию (`segment_lazy_update_enabled = false`) планировщик получает
   bounded full snapshot опубликованных сегментов; он удаляет union статических
   `priority`/`super-priority` IDs и строит полный текущий ordinary cycle.
   Канонический per-instance map
   `segment_lazy_update_instance_settings` переопределяет host default по
   immutable instance UID и его допустимым root/name/domain или
   `<uid>@<mcc-host>` alias; при отсутствии строки действует host default.
   Частичная UID-запись мержится транзакционно; пропуск UID или поля не
   означает clear. При удалении последнего локального поля MCD обязан
   отправить явную пустую `instance_desired_states[uid]` с текущей revision,
   и верхнеуровневую `segment_lazy_update_instance_settings={}` при очистке
   последней записи. При удалении только A полная sparse map для остальных
   UID, например B с более новой revision, сохраняется без A; отдельная
   операция очистки всей map всегда выражается явным `{}`.
   Поэтому один host может одновременно иметь `lazy=true`, `false`, `true`
   для трёх разных roots. Явный lazy-флаг instance `true` переключает только
   новый план этого root на due-only SQL и исключает fresh/current remaining
   IDs из этого нового admission. IDs, выбранные due-only SQL из-за изменений
   контактов, membership, audit или DNC, являются authoritative due-set и не
   отбрасываются повторно по timestamps строки определения сегмента. Пустой
   lazy-plan является штатным результатом и не имеет
   fallback на fresh/current tail. Full mode, напротив, имеет fail-safe fallback:
   если observed published IDs есть, а вторичное snapshot/definition чтение
   вернуло пустой список, observed IDs всё равно материализуются в durable plan,
   чтобы запаздывающее dependency-чтение не стёрло полный цикл. Ни один режим
   не удаляет и не пересобирает уже сохранённые
   `cycle.items`, `follow_up`, claims или running state в TaskStore.
   В mixed host important work всех roots получает precedence до full-mode
   `remaining`; lazy root не получает fresh `remaining`, но его уже assigned
   important работа и frozen active cycle не пересобираются при toggle. Новый
   cycle root-а вычисляет только его новое effective значение и не переносит
   policy на другой root.
   Effective `lazy/full` mode is persisted with the admitted cycle. A UID
   toggle while that cycle is active does not append fresh rows to its
   `follow_up`: the dispatcher continues the already-admitted TaskStore
   cursor, and only the next terminal cycle is admitted under the new mode.
2. Read-only definitions добавляют опубликованные never-built IDs, которых не
   было в due query. Ordinary snapshot строится строго по категориям:
   `never-built → changed → stale`, где stale threshold берётся из выбранного
   host profile (`segment_stale_after_sec`). В full snapshot fresh/current
   published rows не теряются: после трёх due-категорий они дописываются в
   стабильном observed order и становятся частью полного ordinary cycle. В
   lazy snapshot они остаются discovery-only и не становятся новым admission.
   После первого полностью завершённого цикла due-классификация определяется
   относительно persisted bounded source fingerprint предыдущего terminal
   ordinary cycle, а не только относительно `last_built_date` текущей строки.
   Если built segment отсутствует в этом baseline либо baseline пустой/
   повреждён, действует fail-open bootstrap: такой segment считается `changed`
   и попадает во вторую категорию (после never-built) в ближайшее новое
   ordinary ring, не ожидая stale threshold, кроме static lanes.
   Внутри durable cycle сохраняются две явные группы: `important` (never-built,
   changed/unknown, retry и stale) и `remaining` (только fresh/current tail
   full-mode). Lazy mode исключает `remaining`. Dispatch сначала назначает
   готовую неназначенную `important`-работу всех ready roots; уже claimed или
   running important не образует host-wide барьер. Remaining может начаться,
   когда вся ready important уже назначена, даже если часть important ещё
   выполняется. Это не terminal barrier и не сброс cycle.
   Важной считается только admission-ready работа: pending important root с
   заполненным instance cap или временно не принадлежащий его RR admission
   не удерживает свободный slot другого root; после освобождения capacity
   precedence этого root восстанавливается.
   Внутри каждой категории сохраняется FIFO стабильного observed order. Weight,
   recent activity, numeric ID, stale promotion и threshold не могут
   переставлять ordinary.
3. IDs и dependency edges дедуплицируются. На Mautic ≤6 closure превращается в
   одну topological последовательность на один worker/slot: родители
   выполняются перед детьми внутри одного chain command, а все IDs closure
   одновременно имеют durable `claimed/running` state и один TaskStore
   running row/PID. Поэтому fork/diamond с общим родителем не порождает
   отдельные процессы на каждый `-i`; независимые connected closures получают
   отдельные workers. Если parent уже terminal/running в предыдущей admission,
   child остаётся отдельным pending item и запускается после dependency guard.
   На Mautic 7 MCD даёт connected overlapping roots одну durable closure
   ownership с одним TaskStore running row/PID до terminal всех IDs, но не
   считает leaf-only native cascade доказательством rebuild родителей:
   ordinary projection запускает каждый internal parent и native leaf ровно
   один раз в topological order, а последующие команды получают повторяемый
   `--exclude=<already-executed-parent>` (не CSV). Independent connected
   closures получают отдельные workers; successful coverage содержит только
   реально запущенные command IDs. Capability
   `mautic:segments:update --format=json --no-interaction` читается read-only и
   должна подтвердить `--exclude` с `is_multiple=true`. Уже покрытый root
   закрывается terminal receipt без нового процесса, а failed/timeout root не
   добавляет coverage. Если capability явно не подтверждена, пересечение
   fail-closed ждёт свежего read-only probe, а не повторяет parent молча.
   `mcd-segment-dispatch-context-v1` хранит признак authoritative dependency
   snapshot и generation. После restart/update active cycle со старым или
   пустым context не трактует graph как пустой: root-local refill перечитывает
   опубликованные definitions того же Mautic-root и capability, сохраняет
   новый context только после успешного read-only чтения и не меняет
   `cycle.items`, cursor, claims, running или terminal receipts.
   Все медленные DB/help/capability reads завершаются до финального merge:
   перед записью MCD под существующим `TaskStore` lock ещё раз читает текущие
   cycle/context, сравнивает generation и мержит только graph/capability
   metadata. Новая policy (pause, priority, throttle, slot limit и lane
   state) не восстанавливается из старого snapshot; при смене generation
   refresh отбрасывается и ставится bounded retry.
   Planner сохраняет graph и provenance read как один snapshot: ветка без
   успешного same-root definition read переиспользует graph и timestamp/count
   предыдущего того же cycle, а успешный read с нулём edges может честно
   записать пустой graph для независимого root.
   `dependency_snapshot_verified` отличает такой подтверждённый empty snapshot
   от legacy empty graph (включая `preserved_previous`, записанный старой
   версией): legacy-вариант один раз перечитывается root-local до refill, после
   успешного read не запускает бесконечный rehydrate.
   Недоступный/неполный graph удерживает только этот root до retry; другие
   ready roots продолжают dispatch в своих profile slots.
4. Новый/never-built ID не ждёт нового frozen snapshot. Если он найден
   уже после admission active ordinary cycle, `cycle.items` и его cursor не
   меняются: ID атомарно добавляется в durable FIFO `follow_up`. Follow-up
   конкурирует за следующий свободный ordinary worker и выбирается раньше
   следующего pending ID frozen cycle; он не создаёт duplicate и не меняет
   порядок исходного `cycle.items`. Позднее изменение уже существующего
   built-сегмента в active cycle не добавляется в этот FIFO: оно попадёт в
   следующий terminal snapshot, иначе один редактируемый сегмент мог бы
   бесконечно переставлять/расширять текущую очередь. Уже claimed/running и
   terminal элементы не двигаются. Follow-up state переживает restart, а
   terminal success/error, retry и dead-letter остаются привязаны к его
   текущему generation.
   После `segment_cycle_sync` dispatch строит projection из durable
   `follow_up` FIFO, затем pending `cycle.items`, исключая
   `done/errors/claimed/running`, static и SQL-managed IDs. Наблюдённый, но
   удержанный campaign/admission pressure кандидат не попадает в follow-up и
   claim path до атомарной записи; он остаётся кандидатом следующего
   планирования, а не orphan ring entry. После restart порядок обеих очередей
   сохраняется.
5. Эвристика `segment_filter_safety` (например, `today -1` или `now -N`)
   является только diagnostic hint: она не исключает segment из ordinary
   ring, не ставит его terminal до запуска и не подменяет фактический rc
   profile-bound Mautic-команды. Обычный отказ Mautic проходит честный
   `TaskStore` start/retry и красный terminal receipt, после чего healthy tail
   продолжает цикл. Исключение только для доказуемо небезопасной topology:
   `dependency_cycle`/`self_reference` и их опубликованные descendants уже
   после durable admission получают явный terminal error с note
   `data_error:<code>`, поэтому root не остаётся навечно `blocked/pending`;
   это data-error задачи, а не MCD self-update blocker. Failure cooldown и
   DB/backup/scheduler pause являются временными admission gates и не должны
   пересортировать или потерять persisted cycle.
   Campaign pressure может удержать только новую admission; уже pending
   durable cycle продолжает dispatch при доступном slot. Global scheduler/
   backup pause, cluster cron-route mismatch и root-local DB circuit-breaker
   являются отдельными явными stop-gates и должны иметь reason в runtime
   receipt; они не должны маскироваться пустым ordinary ring.
6. Release packaging and self-update use a detached runtime payload. The
   production archive contains the installed `mcd_agent` runtime package,
   resources, requirements, wheel and `mcd-runtime-manifest.json`, but no
   checkout docs/tests/build files or `.git` data. Development checkouts stay
   only in development worktrees. Production uses the installed wheel and the
   verified `/opt/mcd/runtime` artifact cache; `/opt/mcd/src` is never an
   install, import, version, staging or rollback source. The manifest binds
   payload hashes while an external receipt binds archive/source/wheel
   identity, avoiding self-referential provenance. See
   `docs/mcd-update-invariants-v1.md` for the release evidence contract. A
   A host transitions through the separately transported
   `tools/mcd_runtime_bootstrap.py` installer and its read-only
   `tools/mcd_profile_authority_probe.py` sidecar: the installer verifies the
   exact archive/manifest, uses the same update lease and scheduler barrier,
   installs and imports the wheel before the atomic runtime switch, retains
   only the previous runtime artifact as bounded rollback material, and records
   a bootstrap receipt. A pre-existing `/opt/mcd/src` is not read and is
   removed only after package/import/service verification succeeds.
   The bridge is delivered as the detached HTTPS artifact
   `mcd-runtime-<version>.bridge[-rN].py`; `mcd-runtime-bridge-package-v1` binds
   its SHA-256, source commit, runtime archive SHA, runtime manifest SHA, and
   bridge-QA sidecar SHA. The host accepts it only after exact SHA checks and
   runs the bridge locally; the runtime archive remains unchanged.
   The installer admits only a ready runtime archive. An existing runtime-only
   host receives a normal pinned forward update without a source-tree fallback
   or symlink; a failed activation restores only the previous runtime artifact
   and installed package state.
   The sidecar must accept the complete valid split TOML graph, including
   array-of-table sections, while never writing configuration.
   The MCD runtime always supplies an MCD-owned default
   `runtime.result_signing_key_path` (`/opt/mcd/var/keys/result-signing.key`)
   when the operator has not overridden it. The first state push creates the
   Ed25519 key with mode `0600`; MCC must acknowledge the public key before
   any signed control terminal receipt can execute.
   The `mcd-state-v1` payload also always carries a typed, non-empty
   `agent_id`: an explicit `[mcc].agent_id` is authoritative; otherwise MCD
   derives a stable `mcd-agent-<sha256>` identity from the canonical MCC host
   name (or local hostname in standalone mode). The value is stable across
   restart and is sent together with the host fingerprint and result key.
   Every normal state callback, runtime-overrides poll/push and self-update
   check also sends the running package identity in `agent_version`,
   `agent_running_version`, and `agent_installed_version`; MCC derives its
   host projection only from that callback/cache and never performs a direct
   host read for version, health, profile, config or instances. A first
   callback after self-update is not suppressed by stale local projection
   state.
   MCD unwraps the MCC state response before processing its control envelope
   and persists a matching key ACK even when the response carries no control
   commands; command-envelope validation remains independent and invalid
   commands are never executed because an ACK was received.
  A valid command received in a successful state response is ingested and
  executed in the same state-push cycle after the response is parsed; the
  resulting signed terminal receipt is marked for the next state push instead
  of waiting for the normal 300-second heartbeat. This preserves the
  accepted-to-terminal lifecycle without shortening command TTLs or creating
  duplicate jobs.
  Docker preflight failures are typed at the identity and fixed argv
  boundaries: a missing or malformed `runtime_image_digest` (including an
  MCC `image_digest` artifact/files digest) is rejected before Docker with a
  bounded `error_code`, `stage=identity`, empty `argv` and redacted `detail`;
  image availability, Docker access, timeout, PHP CLI/FPM observation, exit
  code, bounded redacted stderr, argv, stage and cleanup state are retained in
  the terminal receipt. PHP-FPM observation tries only a fixed allowlist of
  unversioned and versioned `/usr/sbin`/`/usr/bin` binaries, so images exposing
  `/usr/sbin/php-fpm8.4` are supported without shell, `find` or arbitrary argv;
  stale `Created` containers matching the MCD preflight name prefix are
  reconciled with fixed `docker ps`/`docker rm` argv before a new probe, and
  the finally path marks transient-container cleanup `clean` or `failed` in
  the receipt. An exhausted allowlist is the typed
  `docker_preflight_php_fpm_binary_not_found` result. A missing digest image is
  therefore an actionable
  `docker_preflight_image_unavailable` evidence result, not an opaque
  `RuntimeError` or `ValueError`; no pull, arbitrary command or host mutation
  is attempted.
  The normal `mcd-state-v1` payload also exposes a signed generic
  `mcd-docker-runtime-image-inventory-v1`: each local image carries its
  repository tag, fixed `image_ref@runtime_image_digest`, Docker `image_id`,
  actual RepoDigests, bounded semantic labels and normalized `files_sha256`,
  bound to `agent_id` and `host_fingerprint`. The inventory is read-only and
  never pulls or stages images. `docker_runtime_preflight_v1` accepts only
  this explicit `runtime_image_digest`; an MCC artifact-pair/files digest is
  not a runtime image identity.
  Consumers validate the observed timestamp/freshness window, signature,
  agent/host binding, inventory hash and `fixed_runtime_ref`↔digest equality;
  ambiguous or tampered rows are rejected before any runtime decision.
  If MCC rejects a previously terminal local control receipt with the exact
  immutable-terminal 409, MCD records a local
  `mcd-control-conflict-reconciliation-v1` audit containing the original
  receipt, its SHA-256 and the bounded conflict reason/remote-response hash.
  That one `conflict_acknowledged` row is omitted from subsequent outbound
  `control_receipts`; no SQLite row is deleted, no MCC row is changed, and
  other jobs remain eligible. Reconciliation requires a machine-readable MCC
  envelope with `code=immutable_terminal_conflict` and an exact `job_id`
  (including MCC's canonical nested `detail` object); a missing or mismatched
  identifier remains untouched. An unrelated 409 is never treated as this
  reconciliation. A reconciled local receipt is terminal audit state and is
  excluded from execution even if MCC replays the same immutable command
  envelope.
  The safe semantic label set preserves the `com.sales-snap.mauticrfp.*`
  image selector/runtime metadata and OCI labels while excluding
  secret-shaped keys.
   Self-update сначала публикует persisted `scheduler.pause` под общим
   межпроцессным `scheduler.pause.lock`. Каждый новый запуск, включая
   ordinary, priority, super-priority, manual, import и retry, перед
   фактическим `spawn` получает тот же lock и повторно проверяет barrier.
   Поэтому после момента публикации barrier новые MCD-managed процессы не
   появляются; уже запущенные обычные Mautic/PHP процессы продолжают работу
   независимо от update и не являются условием его завершения. Supervisor
   restart сохраняет их через `KillMode=process`, а startup re-adopts их из
   TaskStore. Update повторяет попытку только для явных MCD-owned barriers
   (backup/source/update/migration), а не ждёт завершения app process. Barrier
   переживает scheduler tick и restart. Новый update barrier обязан сохранять
   operation/PID/PID-start identity; после успешного или неуспешного terminal
   apply он снимается штатной cleanup-операцией. После crash legacy или
   orphaned `mcd-update-admission` flag снимается только если owner не жив и
   source/update lease свободен; `paused` и прочие manual/maintenance flags
   не трогаются recovery-кодом.
   MCC plugin/job admission must not strand a stale MCD runtime. When the
   signed standard MCD plan carries the explicit
   `mcc_update_admission_disabled` reason, the agent may apply that MCD plan
   first (only with auto-update enabled and a complete package URL/target),
   after which normal downstream admission can resume. The production unit
   is required to be both `enabled` and `active`; repair verifies and restores
   enablement before restart and records that state for reboot-persistence
   evidence. No `/opt/mcd/src` checkout is created or used.
7. Обязательная и неотменяемая граница self-update: живой обычный PHP/Mautic console process
   (`segments`, `campaigns`, `import` и любой другой application command) не
   является blocker-ом. Он должен пережить restart/reinstall MCD, сохранить
   PID/start identity, а после старта supervisor быть переусыновлён из
   durable TaskStore без duplicate spawn. Все durable очереди и оперативное
   состояние (`TaskStore`, `runtime_sync`, ordinary/static/import queues,
   claims, running/follow-up, retry и monitor projections) должны сохраниться
   без сброса и быть подхвачены после обновления. Нельзя превращать список
   process names или длительность Mautic-задачи в update gate.
8. Blocker-ами являются только MCD-owned critical operations: active backup
   lock, source/update lease для deployment/self-update и MCD-owned migration,
   а также любой новый critical operation только после явного добавления его
   lock/barrier в этот контракт. Внутренние locks должны fail-closed и иметь
   durable retry/status reason; отсутствие такого lock — дефект реализации,
   а не повод останавливать обычные Mautic PID. Список не ограничен тремя
   примерами, но расширяется только через explicit MCD lock/barrier.
   Это правило проверяется source, behavioral-тестами, runtime-артефактом и
   target receipt; любое расхождение блокирует acceptance.
9. `runtime.mcd_update_defer_during_campaigns` сохраняется только для
   backward-compatible чтения конфигурации и не меняет admission. Это правило
   проверяется одновременно source, tests, systemd unit и runtime receipt.
10. После полного terminal ordinary cycle следующий snapshot создаёт новый
   cycle только для этого root. Пока цикл не terminal, его порядок не
   пересобирается; unfinished cycle одного root не задерживает следующий
   terminal/nearest-tick cycle другого root. Pending `remaining`, claims,
   running и retry сохраняются durable до следующего свободного slot.
11. Cycle хранит отдельно `observed_snapshot`/generation и применённый
   `baseline`/generation. Наблюдения во время active cycle не продвигают
   baseline; он фиксируется только при переходе в terminal. Успешные элементы
   продвигают свои fingerprints, а terminal-error элементы сохраняют старый
   fingerprint (или отсутствие записи) и retry-ятся в следующем cycle, даже
   если их source timestamp не изменился. Partial/error до terminal не могут
   создать новый completed-cycle baseline; state переживает restart.
12. Тяжёлый full inventory/DB/filter planner не имеет права удерживать
   dispatch для root, пока у этого root существует durable ordinary cycle с
   `pending`, `claimed` или `running` работой. Для него dispatcher продолжает
   брать уже admitted IDs из `TaskStore.runtime_sync`, а root-local full plan
   откладывается до terminal cycle; другие roots продолжают независимое
   планирование. Ограниченный due-only discovery (не более bounded batch)
   может добавить поздние IDs в durable `follow_up`, но не сбрасывает cursor,
   claims или FIFO. Каждый такой проход записывает
   `mcd-segment-pending-guard-v1` с `eligible_pending_count`,
   `projected_pending_count`, blocked IDs/reason, SQL/static exclusions,
   DB/pause reasons, absolute limit, free launch budget и фактическим
   `launched` count. Этот receipt является обязательным доказательством
   того, почему pending был запущен или удержан, и должен обновляться после
   restart/update вместе с остальным runtime state. Для исполнения worker
   читает отдельный полный `mcd-segment-dispatch-context-v1`: display-receipt
   guard может ограничивать списки до 100 элементов, authoritative context —
   нет. Непрерывный persisted refill worker обслуживает каждый root
   независимо, использует тот же monitor/claim/spawn/terminal lifecycle и
   не уступает main dispatcher: пока он планирует тот же root, уже admitted
   pending item может быть запущен тем же canonical claim/submit lifecycle;
   slow root не останавливает другие roots, а global all-roots barrier
   запрещён. Main
   dispatcher помечает busy только текущий root через
   `_iter_instances_with_root_dispatch_gate`; canonical lifecycle monitor и
   persisted refill запускаются root-local slices через отдельные executors,
   а `_SCHEDULER_RUNTIME_LOCK`/`_SchedulerRuntimeRegistry` сериализуют только
   claim-to-spawn и общий running registry, не planning/DB работу. Refill не
   превращает `main_dispatch_busy_roots` или `lifecycle_monitor_busy_roots` в
   root-wide запрет исполнения: он продолжает admitted queue через общий
   claim/submit boundary. Capacity перед claim сверяется с live TaskStore
   rows и PID/process identity; live durable row учитывается даже после
   restart без in-memory registry, а dead/stale row не занимает реальный
   slot. Это read-only reconciliation и не освобождает claim самовольно —
   terminal transition остаётся обязанностью canonical monitor. Terminal
   callback немедленно будит refill и ставит только освободивший root в
   одноразовый fair hand-off; rotating cursor отдаёт следующий slot другому
   root после этого хода, поэтому повторные terminal events одного root не
   создают hot-root loop/starvation. Slow probe одного root не может
   удерживать terminal/adoption/refill другого. Если успешный Mautic 7 worker
   уже записал native-coverage receipt текущего cycle, но его cycle terminal
   transition был потерян между supervisor receipt и durable cursor, следующий
   reconcile закрывает только покрытые unfinished IDs как `done`. Receipt
   другого generation и failed/timeout work для этого не используются, поэтому
   восстановление не повторяет успешную команду и не превращает ошибку в успех.
   Если static dependency graph
   конкретного root недоступен, сохраняются его static queues/claims, но
   static admission этого root получает `0` launch; ordinary work этого root
   и независимые roots продолжают dispatch.

Статические queues строятся отдельно: общие dependencies двух линий принадлежат
линии с более высоким precedence и выполняются ровно один раз. Например,
`super-priority 58` и `priority 59` с общим parent 57 дают единый plan `57,
58` в super и `59` в priority на Mautic ≤6. Для Mautic 7 persisted static
ownership также содержит полный ancestor closure: при `super=[58,59]` parent
57 исключается из ordinary/priority, но command plan остаётся `[58,59]` как
native leaf roots. Parent 57 не создаётся отдельным MCD process/TaskStore
worker; его terminal coverage фиксируется только фактическим результатом
super closure. Если parent был уже frozen/pending в ordinary cycle до
обновления графа, static terminal callback reconciles эту durable assignment
по фактическому success/error receipt — без synthetic-done и без вечного
pending исключённого ID. Source/CLI и TaskStore receipt обязаны фиксировать
deduplicated root plan, union ownership closure и native command roots.
Пересекающиеся native closures (например sibling `58`/`59` через parent `57`)
получают одну execution ownership/slot на всю closure и выполняются
последовательными native commands с deduplicated parent coverage; независимые
closures сохраняют параллелизм.
Это же правило действует для третьей линии: ordinary является слабее обеих
static lanes. Ordinary item, зависящий от pending/running higher owner, ждёт
только эту зависимость, а независимый ordinary item продолжает dispatch.
Successful `super-priority`/`priority` receipts входят в ordinary native
coverage только своими фактически запущенными command IDs и передаются как
`--exclude=<parent>`; bounded higher error
terminalizes пересекающийся ordinary item с `static_dependency_failed`, не
создавая четвёртый parent start и не оставляя current cycle pending.

Static closure attempts используют ту же effective inclusive
`segment_retry_count` policy профиля: `3` означает максимум три реальных
Mautic starts для текущей closure assignment. `flock` rc=75 не является
Mautic start и не расходует попытку; он только освобождает claim. Ненулевой
Mautic result до exhaustion освобождает claim для следующего запуска, а
переход в `errors`/красный terminal receipt происходит только на последней
попытке. Успешный closure callback закрывает только те IDs, которые были
фактически assigned в захваченном ordinary cycle generation; static-only
members и новый cycle старым callback не переписываются.

### Reconcile persisted static claims after restart/update

Каждый startup и scheduler tick перед dispatch сверяет `claimed`/`running`
элементы статической линии с независимыми признаками исполнения: активной
задачей соответствующего `priority_executor`, non-terminal строкой TaskStore
и read-only process/DB evidence сегментного runtime. Доказанная живая работа
adopt-ится и остаётся в своей lane; marker-only snapshot не считается живым.

Для каждого активного элемента сохраняется `active_meta` с `claimed_at`,
`running_at`, последним независимо подтверждённым heartbeat и
`orphan_since`. Если evidence исчезло, claim не сбрасывается мгновенно:
сохраняется bounded orphan grace (60 секунд по умолчанию), anchored к
последнему независимому marker/start. Повторное чтение persisted marker или
его `heartbeat_at` не продлевает grace. По истечении grace scheduler под
static-lane lock атомарно удаляет ID только из `claimed`/`running`, оставляя
текущий порядок `items`, `done`, `errors` и lane closure без cycle reset,
reorder или повторного выполнения. Следующий dispatch в том же tick может
сразу claim/start возвращённый pending item; до expiry claim блокирует
duplicate.

## 3.1 Кампании: rebuild и trigger

Кампания планируется отдельно для каждого Mautic-root. Для `campaign_trigger`
и `campaign_rebuild` существуют независимые пары колец
`campaign_trigger_prio_rings`/`campaign_trigger_reg_rings` и
`campaign_rebuild_prio_rings`/`campaign_rebuild_reg_rings`. Они
reconcile-ятся без потери стабильного порядка через
`_reconcile_campaign_rings`; `campaign_update` является синонимом
`campaign_rebuild` и не получает отдельный третий проход. В `ring_mode =
"single"` обе пары сворачиваются в один regular ring.

`campaign_super_priority` — отдельная настройка для каждого instance. Она не
связана с настройками сегментов и не использует обычный список приоритетных
или регулярных кампаний. Кампания из этого списка запускается только в
сверхприоритетном круге, а обычная очередь её не запускает. Сверхприоритетные
кампании не занимают и не уменьшают обычные слоты; круги разных instances
работают независимо.

Для каждого instance со списком сверхприоритетных кампаний свой круг начинает
проверку каждую минуту. В начале круга запоминается текущий список кампаний и
каждая из них по очереди выполняет сначала перестроение, затем запуск. Даже
если кампания ничего не нашла для обработки, сама попытка считается выполненной.
После завершения круга система ждёт следующей минуты. Если круг ещё идёт,
новая минута его не прерывает и не запускает его повторно. После завершения
длинного круга следующий круг начинается с ближайшей следующей минуты и уже с
обновлённым списком.

Сверхприоритет предназначен для коротких почти мгновенных кампаний. Ошибочно
добавленная длинная кампания задерживает только круг своего instance и не
останавливает обычные кампании или круги других instances. Само по себе долгое
выполнение не считается зависанием: остановка допускается только при явном
подтверждении блокировки. При явной ошибке или после трёх последовательных
остановок одной кампании она пропускается до конца текущего круга, причина
фиксируется, а владельцу отправляется уведомление, если у него указан email.
В следующем круге счётчик остановок начинается заново.

Отдельная плитка MCC передаёт этот список для конкретного instance. Добавление
кампании начинает действовать с нового круга. Удаление не прерывает уже
начатую попытку, но после её завершения кампания исчезает из следующих
кругов. Это изменение не удаляет и не меняет соседние настройки instance.

Разделение на priority и regular строится из weight cache, campaign
whitelist (`campaign_whitelist` и
`campaign_whitelist_instance_settings`), `campaign_priority_size` и
`campaign_latest_priority_count`. Due-trigger IDs принудительно поднимаются
в начало priority через `_force_due_campaigns_to_priority`; периодический
audit добавляет опубликованные кампании обратно в trigger plan, чтобы узкий
due SQL не терял новый контакт. Поэтому rebuild и trigger имеют собственные
FIFO/round-robin кольца, но для одной campaign их порядок не произволен:
trigger ждёт running или ещё не завершённый после планирования rebuild, а
rebuild ждёт active trigger той же campaign. Успешный rebuild оставляет
`_CAMPAIGN_REBUILD_FINISHED_AT`, после чего соответствующий trigger может
пройти; завершённый trigger очищает этот маркер.

Профиль задаёт отдельные limits: `campaign_trigger_priority_parallel`,
`campaign_trigger_regular_parallel`, `campaign_rebuild_priority_parallel`,
`campaign_rebuild_regular_parallel`, а для синонима update —
`campaign_update_priority_parallel` и `campaign_update_regular_parallel`.
Базовая campaign lane использует `campaign_priority_parallel` и
`campaign_regular_parallel`.
На каждом tick `_campaign_lane_limits`
ограничивает priority/regular и общий лимит текущей lane. Если задан
`campaign_total_parallel`, он дополнительно ограничивает суммарную
campaign-ёмкость root; иначе effective campaign cap вычисляется как максимум
из сумм priority/regular для базовой campaign lane, trigger, rebuild и
update. Rebuild-liveness сканирует due с
`campaign_rebuild_poll_interval_sec`, ограниченным реализацией диапазоном
30--300 секунд, и применяет `campaign_rebuild_min_repeat_sec`. Trigger
использует максимальный из `campaign_trigger_min_repeat_sec` и
`campaign_trigger_audit_interval_sec`; при активном профиле и наличии trigger
slots audit policy нормализуется к 60 секундам.
`campaign_trigger_due_guard_enabled` проверяет фактический DB
progress/future wake, а `campaign_trigger_progress_watchdog_enabled` с
`campaign_trigger_progress_watchdog_grace_sec`,
`campaign_trigger_progress_watchdog_interval_sec` и
`campaign_trigger_progress_watchdog_stable_checks` ограничивает зависший
trigger по независимому progress evidence.

Обычный rebuild-liveness для каждого instance формирует один снимок
фактически требующих rebuild кампаний и проходит его по ID от большего к
меньшему. Этот снимок не заменяется новым, пока все его кампании не получили
результат. Новые или повторно ставшие due кампании попадут в следующий проход
после завершения текущего. Состояние прохода сохраняется, поэтому рестарт MCD
не начинает очередь заново и не теряет оставшиеся элементы. Временно занятая
кампания остаётся частью текущего прохода, но при наличии других свободных
слотов не блокирует запуск следующих кампаний; rebuild и trigger одного ID
по-прежнему не выполняются одновременно.

Именованный профиль задаёт исходную ёмкость. Отдельное более новое изменение
оператора может переопределить её и сохраняется как обычная настройка. Если
такого изменения больше нет в согласованном снимке настроек, старое значение
не должно продолжать молча перекрывать профиль: MCD удаляет устаревший
override и снова использует значения выбранного профиля.

Координация с сегментами выполняется через root-local dispatch guard и общий
submit/admission boundary: `_iter_instances_with_root_dispatch_gate` помечает
busy только текущий root, `_SCHEDULER_RUNTIME_LOCK` сериализует claim-to-spawn,
а `_submit_if_slot`/`_PriorityTaskExecutor.launch` повторно проверяют
`running`, durable TaskStore rows, host/instance slots, repeat guards,
`scheduler_admission_lock` и update barrier. Для exact campaign task
`_task_execution_lock_key` использует общий ключ `root|campaign|id`, а
`_campaign_dispatch_begin/end` не допускает пересечения exact campaign worker
с native fallback. Priority/liveness campaign task освобождён от ordinary
segment RR-turn (`_SCHEDULER_SEGMENT_RR_CAMPAIGN_EXEMPT_TASK_TYPES`), но не от
host/instance/campaign capacity, duplicate и execution locks.

Это не жёсткий безусловный root lock. Guard управляет числом доступных
«касс» по profile limits, `campaign_total_parallel`,
`scheduler_host_max_parallel`, `scheduler_instance_max_parallel` и текущей
live/durable занятости. Зависший или занятый trigger может занять только свою
разрешённую campaign-ёмкость; он не должен обнулять свободный segment budget
и не должен останавливать всю root queue. Уже admitted durable segment cycle
продолжает dispatch при доступном segment slot; новая campaign admission может
быть отложена, но это не является global stop для безопасных сегментов.

Для segment topology правило узкое: только уже admitted pending items с
явным unsafe-topology note передаются в `_terminalize_segment_data_errors`;
они получают terminal note вида `data_error:<code>` (например,
`data_error:logical_issue`). Это не общий root-stop и не MCD update blocker:
безопасные eligible items должны продолжить очередь, а
dependency/data-error terminalization не должна останавливать остальные
элементы.

**Наблюдение acceptance, отдельное от нормативного алгоритма.** Было
зафиксировано расхождение: общий guard фактически остановил segments при
зависшем trigger; затем после запуска одного segment оставшиеся 31 элемента
получили `data_error`/unsafe-topology, и очередь снова не продолжилась. Это
evidence дефекта относительно правил выше, а не разрешение исправлять его в
рамках этой документальной правки.

## 4. Claim, worker и slots

### Явные capacity caps и fairness

`scheduler_host_max_parallel > 0` — жёсткий shared regular host-wide ceiling.
В его фактическую занятость входят ordinary, обычная priority, import,
campaign и SQL, включая implicit baseline; `super-priority` в этот shared
счётчик не входит, потому что имеет dedicated budget. Поэтому baseline и
super-ring не превращают regular host limit в сумму per-root лимитов.
`scheduler_instance_max_parallel > 0` аналогично является hard shared regular
ceiling конкретного root; dedicated super-instance worker учитывается только в
своём super lane limit. Значение `0` означает отсутствие именно этого явного
cap; только в этом режиме действует implicit baseline lane профиля.

Shared regular admission скользит по ready roots, а не заполняет один root до
его локального лимита: при 40 ready roots и 12 workers первые 12 назначений
получают 12 разных roots, затем освободившийся slot идёт следующему root в
durable round-robin. Если ready roots меньше workers, несколько независимых
workers одного root разрешены в пределах shared instance/profile cap. Long-live
root не задерживает другие roots; root с завершённым cycle строит только свой
следующий cycle на ближайшем tick. Fairness rotation никогда не создаёт слот
сверх hard cap. Профильный fairness-watchdog является только recovery-сигналом
(включая исторический 300-секундный default), а не обычным порядком выдачи:
ready persisted root должен получить следующий свободный slot через
canonical served-root round даже до watchdog. Неудачный/full-cap проход не
считает root обслуженным, если не было фактического claim/submit. Это
проверяется unit-сценарием 40/12, сценарием roots<workers,
super `4 outside 11`, closure overlap и disposable M6/M7 receipt.

`important` имеет precedence только там, где его root реально может получить
admission. Если у root A уже занят explicit instance cap (или текущий
round-robin ownership не даёт ему admission), его pending important не
превращается в глобальный barrier для fresh `remaining` root B: свободный
host-slot может обслужить B. Когда slot A освобождается, его important снова
становится первой eligible работой. Это не tier bypass: dependency/claim,
host/instance cap, fairness, pause и MCD critical locks по-прежнему проверяются
на фактическом submit.

Для admission используется единый `_scheduler_actual_work_items`: он
канонизирует capacity key по `root/lane/entity`, объединяет обычные rows,
adopted/static/native priority workers и SQL workers, а wrapper/повторную
проекцию одной логической работы дедуплицирует. Для внешних Mautic console
процессов canonical key равен `root/task_type/entity_id`, без PID; PID только
наблюдаемая runtime identity, поэтому смена `flock/sudo/php` wrapper не создаёт
второй slot. Если одновременно видны несколько процессов одного logical key,
в receipt сохраняется самый старший по elapsed time представитель, без
возрастного kill легитимной долгой работы. Dedicated super workers
учитываются отдельным lane counter и не вычитаются из shared regular cap.
Остальные priority reservations записываются под тем же
`_SCHEDULER_RUNTIME_LOCK`, что и обычный submit, поэтому concurrent ordinary и
priority launch не могут вместе пересечь explicit cap; независимые lane
budgets при этом не сливаются. Когда regular ring содержит eligible pending
work, ordinary dispatch резервирует её профильное число slots и ограничивает
priority lane остатком instance/host budget; если regular ring пуст, priority
может временно занять неиспользованную regular capacity. Это не меняет
whitelist policy и не отменяет priority precedence на реально eligible работе.

Adopted external segment worker проходит тот же safe liveness contract: MCD
проверяет PID, process-group, command identity, read-only SQL query fingerprint
и независимые CLI CPU/IO counters. `segment_sql_orphan_after_sec` задаёт
подтверждённое окно отсутствия progress; после него выполняется recheck grace,
и только при сохранении matching process-group без progress выполняется group
kill. Долгий rebuild с меняющимся SQL/CLI evidence сохраняется. Stale release
пишет reconciliation receipt, освобождает logical admission slot и не отмечает
segment `done`; поэтому следующий scheduler tick может безопасно re-admit item.

### Жизненный цикл import и владение сегментами

Владение импортом определяется признаками жизненного цикла, а не только
числовым status. Для Mautic 4–7 непустой `date_ended` — terminal evidence,
который перекрывает устаревший `queued` или `running` status. Failed, paused,
cancelled и completed imports остаются видимыми в lane `done`, но их target
segments не попадают в `active_import_target_ids` и не блокируют ordinary
segment или import follow-up. Monitor по-прежнему считает непустой
`date_ended` terminal evidence, но admission не может использовать этот
признак как единственный критерий: Mautic выставляет `date_ended` и на
partial batch с незавершённой позицией. Configured pending SQL требует
launchable status и `line < line_count`, а строки с `date_ended IS NULL` либо
с `date_ended >= import_pending_cutoff_utc` допускаются к pending count. Cutoff
один раз сохраняется per-root в `runtime_sync` под schema
`mcd-import-pending-baseline-v1`; поэтому старый pre-upgrade partial не
переигрывается после установки, а новый partial после baseline не теряется.
Если профильный configured count положителен, временно пустой status
cross-check не имеет права обнулить durable pending/follow-up состояние — он
остаётся диагностическим сигналом до следующего monitor pass.
Сам pending count запускает только import worker и не доказывает, что segment
DB уже изменилась; segment full-scan разрешён только для подтверждённого
successful terminal completion follow-up.

Только импорт со статусом `queued` или `running` с незавершённой position может
зарезервировать явно указанные в `defaults.list` segment targets. Непустой
`date_ended` сам по себе не отменяет admission post-baseline partial batch;
terminal monitor evidence и admission count остаются разными проекциями. Это
сохраняет FIFO среди eligible imports и позволяет исторической строке,
например со status `1`, освободить свой singleton после terminal outcome. Retry
и recovery остаются в существующем import recovery path и используют
независимые признаки живого процесса.

### Runtime override ACK truthfulness

Runtime ACK — это наблюдение по каждому ключу, а не эхо запрошенного payload.
Каждый ключ сообщает `status` (`applied`, `rejected` или `unchanged`),
`desired`, `effective`, `source`, `revision` и явную причину.
ACK содержит только запрошенные keys; `effective_runtime` присутствует
только как per-key readback с теми же keys и не является whole-host snapshot,
поэтому размер остаётся в пределах лимита MCC. Пустой instance desired state
получает `unverified` ACK без runtime dump.
Профиль оборудования задаёт исходные значения и рекомендацию, но не является
жёстким запретом. Если оператор или MCC явно выбрали другое значение,
MCD применяет именно его. Если после применения фактическое значение ещё
отличается, ACK честно остаётся `rejected` и показывает обе величины; MCD не
подменяет результат словом «profile locked».
Для обмена MCD использует имя хоста из канонической записи MCC, а не случайное
локальное имя машины. Если во время записи MCC сообщает о конфликте, MCD
сначала перечитывает актуальные настройки MCC, оставляет только более новое
локальное изменение и повторяет запись уже от нового состояния.
Для host ACK MCD берёт запрошенные значения из canonical
`desired_state.runtime_overrides`, если этот envelope присутствует в ответе
MCC; top-level `runtime_overrides` не является заменой desired map, потому что
может содержать уже materialized effective values. Поэтому, например,
`desired.plugin_operations = {}` остаётся `{}` в evidence, даже если live
effective `plugin_operations` содержит большой structured payload; digest/bytes
вычисляются отдельно для каждого из этих двух значений.
Для настроек операций плагинов MCD учитывает, что строка уже относится к
конкретному instance: вложенные ключи вроде `ohip_sync` — это названия
операций, а не новые UID инстансов. Поэтому такая операция сравнивается
целиком с фактической настройкой и не превращается ошибочно в пустое `{}`.
При частичном или instance-scoped runtime response пустой
`plugin_operations` не считается командой удалить catalog: MCD сохраняет
последний принятый непустой catalog, иначе сохранённые per-instance настройки
(`enabled` и `interval_sec`) молча перестанут планироваться. Очистить catalog
может только явно authoritative full snapshot или host tombstone; после
восстановления catalog scheduler снова применяет обычные
bundle-registration, slot и resource guards.
Явно переданный MCC непустой catalog — это декларация доступных операций, а
не пользовательская настройка. Он целиком заменяет старую локально
закешированную декларацию, даже если у кеша остался более новый технический
timestamp; при этом пользовательские значения операций (`enabled`, interval
и остальные объявленные поля) продолжают синхронизироваться независимо по
обычному правилу более свежего изменения.
MCC может передать обычные пользовательские настройки в canonical
`desired_state`, а собранный из фактически установленных плагинов catalog — в
materialized/effective runtime того же ответа. MCD совмещает эти два слоя:
все обычные настройки принимает из `desired_state`, но непустую декларацию
`plugin_operations` принимает из materialized/effective runtime. Поэтому
установка нового плагина сразу добавляет его операции в планировщик, не
подменяя и не сбрасывая независимые значения `enabled`, interval и другие
пользовательские настройки операций.
CLI-операция перед lookup декларации выполняет обычное authenticated runtime
read через MCD→MCC и применяет полученный effective runtime в памяти. Это
устраняет окно между публикацией materialized catalog и очередным daemon poll:
dry-run и execute видят одну декларацию. Durable запись и LWW reconciliation
по-прежнему выполняет daemon, а standalone без MCC продолжает использовать
локальный catalog без внешней зависимости.
После смены версии/источника MCD первый запуск помечается как post-update
recovery. Пропавший или обнулённый mutable runtime include в этом запуске и
при обычном восстановлении после сброса не является изменением оператора: MCD
восстанавливает полный durable runtime snapshot и свежий MCC snapshot,
причём восстанавливаются все MCC-allowed host- и instance-runtime keys, а не
только scheduler/plugin subset; false/zero остаются валидными значениями,
пустой контейнер считается потерянной projection-частью, если нет явного
локального tombstone. Явный MCC tombstone имеет приоритет. Этот полный snapshot
материализуется обратно в mutable include до перезагрузки конфига и старта
scheduler, поэтому потеря части файла не может выглядеть как намеренное
удаление настроек.
Этот режим включается до первого MCC poll: сброшенный локальный projection не
может получить свежий `mcd` timestamp и победить canonical MCC snapshot.
Реальное локальное изменение MCD по-прежнему фиксируется своим
timestamp/event и проходит через тот же LWW: более новый источник становится
истиной и синхронизируется в обратную сторону.
Runtime-only release gate также проверяет обязательный import closure
(`daemon.py`, `state_push.py`, `mcd_control.py`); архив без любого из них не
может пройти bridge QA и не допускается до host switch.
Если MCC bootstrap после обновления временно отложен, MCD всё равно сначала
материализует полный durable snapshot, затем перечитывает include в память;
scheduler не стартует с пустой или частичной post-update projection.
Если отдельное `desired` или `effective` значение само превышает safety
budget, оно заменяется строго проверяемой ссылкой
`{encoding:"canonical-json-sha256",sha256,bytes}`; key не отбрасывается.
Профиль остаётся стартовым набором значений, но явно заданное MCC или оператором
значение имеет приоритет и проверяется по факту. `jobs_max_workers` и другие
hot-effective keys читаются из effective runtime map. Если scope содержит больше 128 запрошенных keys или
ограниченный ACK превысил бы лимит MCC по размеру, MCD выдаёт детерминированные
`mcd-runtime-key-observation-chunk-v1` parts со стабильным batch ID и после
restart продолжает только отсутствующие parts. Верхнеуровневый ACK получает
`applied` только когда effective стали все запрошенные keys; расхождение
profile или rejection остаётся видимым MCC.

Перед spawn worker атомарно claim-ит следующий eligible item из persisted
cycle или статической queue. Claim проверяет `done/errors/claimed/running`,
глобальную dependency closure, failure cooldown, host slots, instance lane
slots, import reservation и launch guard. `super-priority` выбирается раньше
`priority`, затем ordinary; приоритет не вытесняет уже running работу.
При отказе spawn claim освобождается.

После terminal одного item worker/dispatcher немедленно получает сигнал и
claim-ит следующий eligible item текущей очереди; ожидание минутного tick не
является частью алгоритма и tick не является per-item dispatcher.

TaskStore task key и OS execution lock остаются последней защитой от duplicate
claim, включая restart и concurrent workers.

Static-lane runtime marker пишется на actual spawn/terminal callback. Он
помогает привязать grace к независимому старту, но сам по себе не удерживает
claim. Поэтому restart с живым executor/process принимает существующую работу,
а restart с phantom `claimed/running` гарантированно возвращает item в тот же
pending ring после bounded grace.

Обычный cycle применяет ту же liveness-грань, но с обязательной identity
проверкой. Перед каждым pending projection MCD сверяет каждый persisted
`claimed/running` item с текущим TaskStore/executor/process evidence и с
`cycle_id`/`admitted_at` runtime marker-а. Для PID evidence дополнительно
сверяется сохранённый `/proc` start identity (`pid_start_time`); alive PID,
даже с совпавшей командой, но без совпавшего start identity не считается
independent proof. Marker-only запись не считается живым worker-ом. Terminal
marker другого поколения, либо marker, начавшийся до
admission текущего cycle, освобождает claim в месте, не переносит старый
`done` в новый cycle и не превращает старый terminal в успех текущего item.
При отсутствии evidence сохраняется bounded `active_meta.orphan_since`; окно
берётся из существующего profile-managed `segment_sql_orphan_after_sec` (с
безопасным fallback), а не из private host/instance настройки. После grace
item возвращается в тот же durable pending order. Следующий
current-generation worker проходит обычный `claim -> start -> terminal`, а
новый cycle создаётся только после честного terminal всего текущего cycle.
Для restart/reconciliation stale PID или mismatch не маскируются обычным
`done`: legacy `tasks.state` сохраняет совместимость (`lost`/`done`), но
`scheduler_reconciliation_last_receipt` обязан содержать explicit
`state=stale|recovered`, `reason`, `note`, `task_id`, age и независимое
`evidence`. Completion evidence получает `recovered_stale:*`, а отсутствие
процесса — `stale:pid_missing`; обе ветки атомарно освобождают только свой
root/task admission.
Для dependency closure live owner marker распространяется на все его covered
members: member не release-ится и не запускает duplicate, пока owner PID и
его start identity живы.
Последовательный batch dependency-closure может быть одной scheduler-задачей,
но его shell-parent не является доказательством здоровья каждого дочернего
Mautic command. Пока parent жив, MCD отдельно обнаруживает текущий descendant
`bin/console` по process tree, root, command и entity ID и ведёт для него
собственные PID/start-time/PGID/SID и CPU/IO/DB progress evidence. Дочерний
процесс не получает отдельный scheduler slot или TaskStore claim: это
наблюдаемая часть уже занятого batch. Долгая команда с независимым progress
остаётся до завершения, даже если работает часами. Если именно child проходит
полный stall/D-state grace без progress, MCD пишет отдельный stale receipt и
сигналит только подтверждённый PID child; общий process group не используется,
поскольку в нём находится живой shell-parent. Parent остаётся под наблюдением,
а его обычный `set -e`/terminal outcome доводит batch до конца или фиксирует
ошибку. При смене child на следующий command старое child-observation state
удаляется, parent claim и queue order сохраняются.
Ложный `cron_disallowed` при разрешённом route не допускается: receipt
различает `cron_disallowed`, `cycle_claim_or_terminal_reconcile` и
`no_projected_pending`. Это root-local reconciliation и не становится
host-wide barrier.

Для ordinary cycle есть два разных решения, которые нельзя смешивать:
`admission` фиксирует frozen `cycle.items` и отдельно добавляет поздние IDs в
durable `follow_up`, а `dispatch` запускает уже сохранённые pending IDs.
Follow-up FIFO получает следующий свободный ordinary worker раньше frozen
cursor; campaign/queue pressure блокирует только новую admission. При active
pressure каждый сохранённый pending cursor и follow-up продолжает dispatch.
Persisted ordinary work использует только effective regular worker budget;
ordinary priority участвует в shared regular accounting, а dedicated
super-priority capacity не потребляет и не расширяет этот budget. Если
throttled whitelist profile даёт regular budget `0`,
уже admitted cursor сохраняет ровно один shared slot.
Если обычный ring временно получил нулевой throttled limit, для такого cursor
сохраняется один shared slot при его фактической доступности.

Глобальный пятисекундный baseline cadence относится к новым baseline
admissions, но не к unfinished item текущего durable cycle: и newly planned,
и ранее сохранённый pending item атомарно проходит `claim -> start` на
следующем dispatch без ожидания чужого root/instance baseline. Этот запуск не
продвигает global baseline timestamp:
следующий новый admission не теряет свою собственную cadence. При этом
persisted cycle claim, dependency/conflict, host/instance capacity, TaskStore
duplicate, repeat interval и OS execution lock остаются обязательными.

Host fairness работает поверх этого правила: каждый root с persisted pending
работой получает свободный baseline/shared slot, а terminal callback закрывает
item до начала следующего cycle. Ни один active cycle с `pending > 0` и
`running = 0` не может оставаться только из-за порядка dispatch или pressure.

Import — отдельный singleton worker на каждый instance/root. На одном instance
одновременно допускается максимум один `task_type=import`; imports разных
instances могут идти параллельно в пределах общей host/profile capacity. Каждый
import занимает ровно один общий segment slot своего instance. Pending imports
одного instance наблюдаются в FIFO порядке: первый eligible получает первый
освободившийся slot, а другие instances используют свободную capacity. При
этом `scheduler_pause`, import route, DB capacity, duplicate/task lock и
instance guard остаются обязательными.

Этот singleton не превращает import в host-wide pause: остальные свободные
slots продолжают принимать segment/SQL/dependency closure work. Import не
подчиняется generic `command_timeout_sec` или `worker_watchdog_sec` и не имеет
hard total-duration cap: штатный импорт может работать часами. Его единственный
таймер — profile-managed `runtime.import_stall_timeout_sec` (по умолчанию
1800 секунд, с безопасным минимумом 60 секунд), который измеряет отсутствие
независимых признаков прогресса. Lease продлевают изменения Mautic import
status/counters или активный DB import query, движение upload/log file/offset,
либо изменение kernel CPU/IO counters процесса. Один только PID, живое дерево
процессов или persisted self-marker не являются heartbeat. После превышения
stall timeout MCD делает grace/recheck; только повторное отсутствие сигналов
позволяет kill/reap и terminalizes import как
`timeout/killed_by_import_stall_watchdog`. Terminal process/DB outcome,
failed, cancelled/stopped и lost-PID освобождают singleton slot немедленно;
failed/timeout не порождают stale follow-up или автоматический duplicate
retry. После terminal следующий FIFO import может быть admitted. Completed
import follow-up оставляет минимум один slot для unrelated ordinary/closure
work, когда такой work уже pending. Daemon restart сначала reconcile/adopt-ит
живой import; при adoption текущий независимый сигнал создаёт новый stall
lease, а lost PID закрывается как terminal/lost и не оставляет permanent slot,
lock или PID ownership.

`import_stall_timeout_sec` проходит через обычный runtime contract: он входит в
`AgentConfig`, `_RUNTIME_TO_ATTR`, profile-managed/locked runtime keys и
`PROFILE_MANAGED_RUNTIME_KEYS`. Поэтому profile → local runtime и MCC/local
last-writer-wins reconciliation используют один и тот же ключ; ручное значение
не может незаметно пережить profile authority.

Ручной MCC `segments:update -i <id>` не является четвёртой линией. До spawn
MCD фиксирует observed fingerprint/generation цели и dependency closure,
атомарно claim-ит существующий элемент ordinary/priority/super, если он есть,
и блокирует любое пересечение с другой линией, running task или execution
lock. Pending automatic item тем самым выполняется manual request-ом и не
запускается второй раз. При успехе terminal state помечает захваченные items
как done и согласует applied baseline; при ошибке сохраняет items/errors или
manual retry marker как due. `manual_request_id` сохраняется в TaskStore, а
persisted admission receipt переживает restart.

Hard ceiling относится только к штатным admissions. Ручной dispatch —
единственное исключение к обычному shared host/instance budget и round-robin
head: он добавляет максимум один extra manual slot на каждый запрошенный
instance, даже если root уже served или сейчас не его очередь. Например, при
normal host cap `11`, 11 обычных workers и по одному manual request на трёх
разных instances допустимы одновременно `14` workers; dedicated super lane в
этот regular budget не входит. Manual workers всё равно остаются в shared
occupancy, поэтому normal refill не выполняется при переходах `14→13→12→11` и
возвращается только при `10→11`. Manual override не меняет profile, config или
data и не отменяет same-entity, dependency/closure, import-singleton,
TaskStore duplicate, OS execution и self-update critical locks; он только
пропускает normal capacity/fairness gate.

## 5. Retry и terminal/error

`done` записывается только после успешного process exit. Для automatic segment
`runtime.segment_retry_count` — историческое имя внешней host-profile policy,
но значение является inclusive cap общего числа запусков одного item, а не
числом дополнительных повторов: `1` означает один запуск, `3` — ровно три
запуска (`attempts` 1..3). Значение `0` или отрицательное безопасно даёт один
эффективный запуск. Числовые значения существующих профилей не переписываются;
в текущем контракте к ним не применяется скрытое `+1`. До исчерпания bound
item остаётся claimed для respawn.

Код Mautic с `rc != 0` сам по себе не является ошибкой MCD. Если MCD честно
запустил process, выполнил bounded retries, записал terminal outcome текущего
cycle и немедленно продолжил следующий eligible item, алгоритм соблюдён.
Исчерпанный bounded retry — только terminal Mautic failure этого item, а не
scheduler error/FAIL и не permanent dead-letter: независимые items
продолжаются, item остаётся due для следующего cycle. Ошибка MCD — это падение
daemon, потеря/сброс persisted cycle, неверное число attempts, duplicate/
overlap, зависание или отсутствие следующего claim после terminal outcome.
После исчерпания retries segment получает terminal error текущего cycle с
`mautic_failed`, его applied baseline не продвигается и он остаётся due для
следующего cycle; terminal callback будит dispatcher без ожидания следующего
tick. Потеря PID/command ownership — отдельный scheduler error: перед
terminalization MCD удерживает claim только bounded grace window, измеренную от
последнего независимо подтверждённого process/DB heartbeat. Один лишь
persisted marker эту window не продлевает. Error не блокирует независимые
items, но учитывается failure cooldown и receipt.
Для Mautic 4–6 dependency guard вычисляется по полному pending projection
persisted cycle, даже когда volatile planner rings уже пусты. Если parent
находится в failure cooldown, его незавершённые descendants остаются blocked,
но другие независимые parents той же связной closure исключают blocked IDs при
выборе owner и продолжают `claim -> start -> terminal` в свободных slots.
Blocked parent не может монополизировать owner всей closure и остановить
независимую часть очереди.
Цикл terminal, когда каждый его item находится в `done` или terminal error и
нет running/claimed работы.

## 6. Наблюдаемость и acceptance

Каждый цикл виден в scheduler monitor receipt (`queued`, `running`, `done`,
`errors`, `total`, `cycle_id`, `updated_at`). Для acceptance нужны source,
test, package/install и TaskStore receipts. Natural acceptance на b2bss
проверяет, что новые сегменты 151/152 получают start и terminal в текущем
cycle без ручного `segments:update`, profile/capacity/data changes. Adonis
проверяет отсутствие regressions ordinary/dependency/parallel workers на
существующей естественной работе.

## 7. Трассировка правила к реализации

| Правило | Source | Проверка/receipt |
|---|---|---|
| две статические линии и исключение из ordinary | `mcd_agent/static_segment_lanes.py`, `daemon.py` | `tests/test_static_segment_lanes.py` |
| static claim liveness, orphan grace и restart adoption | `mcd_agent/static_segment_lanes.py`, `daemon.py` | `tests/test_static_segment_lanes.py`, `tests/test_segment_liveness.py` |
| unavailable static graph fails closed only for static admission, preserving durable static state and ordinary/independent roots | `mcd_agent/daemon.py` caller projection `static_pending` | `tests/test_dispatcher_production_sandbox.py` full production dispatcher receipt |
| ordinary категории, FIFO и mid-cycle admission | `mcd_agent/segment_admission.py`, `daemon.py` | `tests/test_segment_admission.py` |
| dedupe и сохранение порядка ring | `mcd_agent/ring_utils.py`, `daemon.py` | `tests/test_segment_ring_reconcile.py` |
| dependency closure и terminal plan | `mcd_agent/segment_dependencies.py`, `daemon.py` | `tests/test_segment_dependencies.py` |
| persisted cycle, never-built admission и atomic claim | `mcd_agent/segment_admission.py`, `daemon.py` | `tests/test_segment_admission.py` |
| host/instance slots и rotation | `mcd_agent/daemon.py` | `tests/test_campaign_ring_dispatch.py` |
| external Mautic logical-task dedupe by root/type/entity and regular-slot reservation | `mcd_agent/daemon.py:list_external_runtime_task_summaries`, `_effective_segment_priority_slot_limit`, ordinary segment dispatch | `tests/test_external_task_admission.py`, `tests/test_segment_liveness.py` |
| external console D-state watchdog, PID start-time/PGID/SID fencing and auditable stale reason | `mcd_agent/daemon.py:_pid_process_identity`, `_external_task_identity_evidence`, `_terminate_external_task_group`, `_external_d_state_watchdog` | `tests/test_external_task_admission.py` |
| sequential batch child progress is observed independently from its live parent and stale child termination is PID-scoped | `mcd_agent/daemon.py:list_batch_child_runtime_task_summaries`, `_monitor_sequential_batch_children` | `tests/test_external_task_admission.py` |
| normal hard caps, manual per-instance N+1 и dedicated super budget не смешиваются | `mcd_agent/daemon.py:_scheduler_host_slots_available`, `_scheduler_instance_slots_available`, `_submit_if_slot_uncoordinated` | `tests/test_campaign_ring_dispatch.py` hard-cap/3+ root rows; `tests/test_segment_admission.py` cap-4 и `11+3→14→...→10→11` receipts |
| важный root с заполненной capacity не ставит global remaining barrier | `mcd_agent/daemon.py:_scheduler_segment_entity_allowed`, `_scheduler_important_root_dispatchable` | `test_remaining_root_uses_free_host_slot_when_important_root_is_instance_full` |
| root-local continuous monitor/refill, live durable occupancy, eligibility-aware terminal hand-off/rotation and shared claim lifecycle | `mcd_agent/daemon.py:_iter_instances_with_root_dispatch_gate`, `_SchedulerRuntimeRegistry`, `_scheduler_store_running_rows`, `_scheduler_live_task_capacity_keys`, `_scheduler_notify_refill_priority`, `_ordinary_persisted_refill_worker` (`_refill_priority_root_ready`) | `tests/test_segment_liveness.py`; `tests/test_dispatcher_production_sandbox.py` full `run_loop` paths with unavailable static graph, dead TaskStore rows and terminal-root hand-off |
| host/instance lazy effective policy, mixed roots, toggle/restart/UID sync | `mcd_agent/config.py`, `mcd_agent/runtime_overrides.py`, `mcd_agent/daemon.py` ordinary planners/dispatch context | `tests/test_segment_liveness.py`, `tests/test_runtime_override_direction.py` mixed sandbox gate |
| lazy empty plan versus full-mode observed-ID fallback | `mcd_agent/daemon.py` ordinary snapshot planners | `tests/test_segment_liveness.py` lazy snapshot row; fresh M6/M7 full/lazy planning receipt |
| profile total-start budget (value `3` means exactly three starts) and bounded orphan expiry | `mcd_agent/config.py`, `mcd_agent/daemon.py` | `tests/test_segment_admission.py` |
| import admission baseline, partial-batch pending и terminal monitor distinction | `mcd_agent/config.py`, `mcd_agent/daemon.py` | `tests/test_campaign_due_sql.py`, `tests/test_campaign_ring_dispatch.py`, `tests/test_import_liveness.py` |
| monitor queued/running/done/error receipt | `mcd_agent/daemon.py` | `tests/test_scheduler_monitor_cycle.py`, `tests/test_signals_scheduler_history.py` |
| heavy-plan deferral and durable pending guard | `mcd_agent/daemon.py` | `tests/test_segment_liveness.py`, live M6/M7 acceptance receipt |
| self-update preserves ordinary application work and all durable queues | `mcd_agent/self_update.py`, `daemon.py`, systemd unit | `tests/test_self_update_version_reporting.py`, `tools/runtime_bridge_qa.py` (`mcd-runtime-bridge-qa-v1`) |
| runtime-only activation is authority-safe, removes a forbidden production checkout only after verified success, and accepts complete split TOML config | `tools/mcd_runtime_bootstrap.py`, `tools/mcd_profile_authority_probe.py` | `tests/test_profile_authority_probe.py`, `tests/test_runtime_bootstrap.py`, `tests/test_runtime_bootstrap_capture.py`, live `mcd-runtime-bootstrap-receipt-v1` |
| activation-derived Portal material is imported atomically without new auth/job issuance; commercial API-key transport, host binding and installation IDs are validated and persisted while legacy agent/Portal signing-key state is scrubbed | `mcd_agent/commercial_registration.py`, `mcd_agent/commercial_portal.py` | `tests/test_commercial_registration.py`, `tests/test_commercial_outbound_boundary.py`, redacted `mcd-portal-registration-receipt-v1` |
| host-first Portal registration binds an activated MCD host before any Mautic instance exists; request contains only local DNS identity/display name, and the response must create a passive host installation with an active empty-inventory connection | `mcd_agent/commercial_portal.py`, `mcd_agent/commercial_host_registration.py`, `mcd_agent/cli.py` | `tests/test_commercial_portal.py`, redacted `portal-mcd-host-register-response-v1` |
| self-hosted v2.1 jobs select exactly one ordered external stage through `stage_selection` plus matching `execution.stage`; MCD verifies dependencies and emits the existing typed stage/terminal receipts without adding a launcher or recipe layer | `mcd_agent/commercial_portal.py`, `mcd_agent/commercial_self_hosted.py`, `mcd_agent/scenario_launcher.py` | `tests/test_commercial_self_hosted_v2.py`, redacted stage/terminal receipts |
| manual existing commercial-key fallback keeps pending/active/disconnected state idempotently | `mcd_agent/commercial_manual_activation.py`, `mcd_agent/commercial_portal.py`, `mcd_agent/daemon.py` | `tests/test_commercial_manual_activation.py`, redacted `mcd-commercial-manual-activation-receipt-v1` |
| active Portal state is reconciled after daemon startup; incomplete construction and exited workers retry without duplicates | `mcd_agent/daemon.py:_reconcile_commercial_worker` | `tests/test_daemon_commercial_guard.py` activation-material retry; `tests/test_commercial_self_hosted_v2.py` activate -> poll -> terminal v2 |
| result-signing identity bootstraps from MCD-owned config and gates signed control execution on MCC ACK | `mcd_agent/config.py`, `mcd_agent/result_signing.py`, `mcd_agent/state_push.py`, `mcd_agent/mcd_control.py` | `tests/test_result_signing.py`, `tests/test_mcd_control.py`, live `mcd-state-v1` identity/key/ACK and terminal-receipt evidence |
| authority-safe desired runtime projection | `mcd_agent/config.py`, `mcd_agent/runtime_overrides.py` | `tests/test_runtime_override_direction.py`, `tests/test_runtime_stable_keys.py`, `tests/test_runtime_migration_adapter.py` |
| natural b2bss/Adonis evidence | runtime TaskStore/MCC receipts | rollout acceptance (после package/install) |

Любое расхождение между этой схемой, source, тестом и runtime receipt
блокирует acceptance; его нужно явно зафиксировать и исправить до handoff.

### Daily backup recovery

Daily instance backup scheduling is a durable scheduler concern. Before a scheduled `backup_run` the daemon persists one local-date claim and changes it to a `running`, `succeeded`, or `failed` receipt in `TaskStore`. The claim is reloaded after an MCD restart, so a restart cannot duplicate the same daily slot. A stale claim may be recovered only after its bounded grace expires and only when no independent backup lock is active. A missed slot is not launched outside the configured quiet window: it is caught up at the next eligible window, without stopping or replacing an already-running backup.

### Nginx deletion ownership and default stub

Instance deletion inventories exact requested-domain configs in sites-enabled,
sites-available and conf.d, including arbitrary enabled aliases and dangling
aliases to the exact target config. Parsed server names establish ownership;
shared files containing another server name are rejected. Root-path similarity
or a certificate reference never authorizes deleting another vhost.

Deletion snapshots only its owned configs, stages their removal, validates with
nginx -t, inspects the active nginx -T inventory and reloads only on success.
Failure restores only those owned configs, preserving recovery snapshots and
blocking certificate/database/files cleanup. Unknown active target configs
block cleanup. Certificates referenced by remaining vhosts or dynamic TLS
paths are preserved; references are checked again immediately before certbot.
An unchanged repeated deletion performs no unnecessary reload.

The default stub belongs exclusively to the nginx baseline generator. It has
server_name _, no instance domains, no certificate directives and no certificate
selection or generation. HTTPS uses ssl_reject_handshake on. A baseline apply
validates support through nginx -t and retains its existing rollback behavior.
Instance deletion never creates, repairs or rewrites this stub or another
vhost. A broken shared default therefore blocks deletion until its own normal
baseline operation repairs it; deletion must not hide that fault.

The supported narrow baseline-owner operation is
`mcd-cli nginx-baseline default-stub status|apply --json`. Status is read-only;
apply writes only the existing managed default stub (or creates a missing stub)
using its generator, validates nginx, then reloads. It never runs the full
baseline, apt postchecks, instance configuration or deletion. Unmanaged files
and symlinks are refused. Atomic replacement preserves file permissions/owner,
retains a backup, and restores only this file on validation/reload failure.
Concurrent edits are preserved rather than overwritten by rollback. An
unchanged repeat validates without reloading. The receipt distinguishes real
validation, reload, rollback and an inactive-service reload skip.
Evidence: `test_default_stub_operation` covers these boundaries, standalone CLI
routing, neighbors remaining byte/mtime-identical, and failures/replay.

Evidence: test_instance_delete_nginx_transaction covers aliases, quoted and
inline names, shared-config refusal, rollback, untouched defaults/other vhosts,
remaining certificate references and pre-mutation failure. Native Ubuntu nginx
QA additionally checks that the certificate-free stub validates, a broken
foreign default blocks deletion, and repeated scoped cleanup preserves the
default and neighboring vhost byte-for-byte.

### Fail2ban nginx 4xx safety

The path-agnostic `nginx-4xx-scan` jail is prohibited in production: ordinary
client 400/403/404/444 responses must not become bans. MCD writes the managed
disable override as `zzzz-mcd-nginx-4xx-safety.local`, lexically after
provider/site jail files, then reloads and verifies the effective jail state.
Auth/login and path-scoped PHP probe jails are not modified. The guard may
release only bans owned by the disabled 4xx jail and preserves overlapping
bans owned by other jails. This remains true after fail2ban reload/restart.

### Backup profile synchronization contract

Backup profile synchronization is a separate typed contract and is never
projected into generic runtime overrides. MCD advertises and consumes
`mcd-backup-profile-v1` version 1 envelopes containing a profile,
`profile_updated_at` epoch, and exact transport `profile_sha256`. The effective
V1 projection matches MCC `canonical_mcd_profile`: remove `settings`, map its
backup enabled/schedule values, and preserve all other requested fields,
including `remote_root_dir`, authentication and declared `source`. MCD verifies
known requested fields against actual candidate values without injecting
unrelated defaults or local-storage provenance. Schedule values affect the
candidate immediately; an older DB profile must not overwrite the new candidate
during verification. Unknown fields in an apply request remain a strict
unsupported-field error. For the outbound state callback, however, fields
owned by a newer MCC/runtime that this agent cannot materialize are preserved
verbatim, transported unchanged and never projected into local config or
compared against invented defaults; they must not crash or erase the callback.
Known fields whose actual values do not match still fail before profile
mutation.
After persistence, MCD rereads the stored effective values and returns
masked `effective_profile`, `effective_sha256`, the epoch and `status`.
The transport hash covers the original envelope profile; the effective hash
covers the canonical projection before credential masking. `ok` requires the
effective hash to match that projection, including for disabled profiles and
idempotent same-epoch replay. Subsequent host pushes retain that same stored
canonical shape, without injecting defaults/provenance as a false same-epoch
conflict. Invalid/nonfinite epochs are rejected. Evidence:
`test_backup_profile_v1_readback` includes the exact published MCC hash fixture,
real temporary DB/config/crypto round trips, schedule adoption, old-state races,
forward-compatible opaque-field preservation, state-push crash-loop protection,
and negative checks for unsupported or known-but-unverifiable values.
Schema, validation,
apply, or readback mismatch returns `unsynced` or `error` and does not claim a
successful sync. The legacy `backup_profile` telemetry field remains for older
MCC/MCD versions; it is not evidence of exact synchronization. Scheduler
semantics are unchanged.

### Bidirectional backup-profile synchronization

The backup-profile envelope is bidirectional. Both sides store the complete
profile, UTC `profile_updated_at`, and canonical `profile_sha256`. A newer
timestamp atomically replaces the older profile. Equal timestamp and equal
hash is a no-op; equal timestamp with a different hash returns `unsynced`
conflict without mutation. Every accepted apply and callback returns the full
masked effective profile, hash, and timestamp. No TOML file copying or rsync
utility participates.

### Split-config precedence

For split installations, the entrypoint config is the base and declared include
files are applied in order; the last existing local include is authoritative for
overrides such as `[backup]` and `[backup.schedule]`. Startup and reload must
therefore preserve `backup.enabled` and schedule enablement from the effective
local file when the entrypoint only supplies defaults or MCC bootstrap fields.
Packaged example/system includes may contain empty optional `[mcc] url` or
`token` placeholders; those empty values never erase a non-empty entrypoint
credential. A non-empty later include remains authoritative.

### Commercial Portal self-hosted scenario admission

Commercial MCD is an outbound-only Portal lane. A delivered
`portal-self-hosted-mcd-job-v2` is admitted only after exact account, commercial
key, agent, installation, host, scenario and applicability binding, local-facts
revalidation, expiry, nonce and idempotency checks. The commercial API key over
HTTPS is the only transport authentication; MCD does not require, persist or
validate a Portal/job signing key or `portal_signature`. The additive contract
version `2.1` is the registered-installation path: its
`execution.primitive` is `scenario.apply`, and `bootstrap_artifact` must be
absent. MCD accepts downloaded artifacts only when size and SHA-256 match the
immutable artifact pin/catalog entry. Portal sends the self-hosted job and
artifact pin without `portal_signature`, `signature`, public-key or trust-store
fields; MCD admission is based on the HTTPS API credential, exact binding,
expiry/idempotency, and the pinned size/SHA-256 values. MCD never imports MCC credentials or
scenario rules, and Portal remains only the connector/UI for this lane.

The commercial API credential and host binding described below apply only to
external OWH MCD hosts. The internal SalesSnap path is instance-bound; it does
not create a separate host/MCD key entity and does not introduce a replacement
token or signature identity.

The API-key-authenticated `portal-mcd-inventory-snapshot-v1` also carries the additive
`applicability_facts` coordinate (`mcd-portal-applicability-facts-v1`, contract
version `1.0`). Its `facts` mapping is the complete normalized value used by
the local execution guard: `os_id`, `os_version`, `architecture`,
`package_manager`, sorted unique `capabilities`, `target_kind`, and
`detector_schema`. It also carries MCD-owned `classification_reason` and
`classification_evidence` from the read-only
`mcd-host-classification-evidence-v1` probes. MCD defaults to
`existing_server`; it emits `new_server` only when no Mautic installation and
no installed or active web server, database, cache, or PHP runtime marker is
present. `mcd.service` is explicitly excluded. `facts_digest` hashes the same
mapping after removing only `detector_schema`. Inventory publication and
`scenario.apply` use the same reader and capability context, so the coordinate is stable across unchanged
polls, restart, replay, and Portal outage; its durable inventory hash and
revision include the field. Missing detector facts fail closed. Scenario
`required_capabilities` remain Portal-side applicability predicates and are
never synthesized into this facts mapping. Older Portal consumers may
ignore the additive field.
The producer reports truthful host/preflight capabilities such as
`package_manager:<name>`, `os_like:debian`, `dpkg`, `package:curl`,
`service_manager:systemd`, `root_sudo`, and the observed `network_egress`
capability; MCD feature labels are not substituted for these host facts.

The only MCD execution primitive is the contract's `scenario.apply` v1.0. MCD
passes the latest verified external scenario artifact to one allowlisted,
non-shell local runner process and owns no installer, OS, Mautic, scenario or
primitive recipe. Connection type (Portal self-host, Cloud, MCC direct or a
future integration) changes only delivery/authentication; it never selects a
different runner, frame, context or execution engine. No fixed onboarding
stage registry is constructed on this path. A legacy self-hosted artifact may
select `portal-self-hosted-executable-context-v1`; the frame validator accepts
both that schema and the current MCD context schema without changing the
primitive contract. Progress is checkpointed by
immutable `job_id`; replay of the same API-authenticated job returns the durable terminal
receipt without re-executing the runner only when the received command identity
is the same. A distinct Portal recovery command has its own command/cursor
execution identity and is executed exactly once, even though it retains the
same job idempotency key. The identity is derived again from the verified
`command_id` and `delivery_cursor` inside MCD, so a legacy caller cannot
silently downgrade a distinct recovery delivery to the old job-only key.
Recovery stage and terminal receipts continue from the prior durable terminal
sequence; they never restart at sequence 1 for a new command.

For the Mautic primitive context, the additive
`mcd-scenario-primitive-context-v1` contract is validated by the same launcher
(`mcd_agent/contracts/mcd-scenario-primitive-context-v1.json`). It binds the
job/request/command/idempotency tuple, scenario and artifact pins, host
fingerprint, and the normalized applicability facts digest. The application
coordinates are the already discovered absolute `root`, `console_path`,
`php_bin`, and `run_as_user`; MCD does not invent a path or default. Backup
evidence is the existing `mcd-mautic-patch-backup-attestation-v1` receipt over
the `mcc.backup.manifest.v1` marker. Migration policy carries only the existing
`list doctrine` discovery and the discovered migrate/up-to-date/version command
families with non-interactive apply; arbitrary SQL, down migrations, deletion
of migration history, and invented defaults are rejected. Rollback remains the
existing immutable patch-plan/backup restore path with drift-fail-closed
semantics and explicit `not_attempted|attempted|succeeded|failed|blocked`
state. The context validator checks binding and shape only; the launcher does
not execute PHP, choose versions, restore a backup, or synthesize a recipe.

Scenario delivery is a separate MCD-owned boundary described by
`mcd-scenario-artifact-delivery-v1` and implemented by
`mcd_agent/scenario_artifact_store.py`. On the trusted internal path MCD reads
active MCC catalog metadata first, downloads through the authenticated API into
an isolated staging file, verifies exact revision/media/size/SHA-256 and
catalog binding, fsyncs the object, atomically switches the active pointer,
and emits a verified delivery receipt before cleaning the previous local
object. This path has no artifact signer operation. A failed verification,
unknown/stale/mismatched catalog, partial download, disk-full condition,
outage, restart or concurrent delivery removes only the new staging material
and keeps the previous active pointer. Pending cleanup is replayed after the
durable receipt queue drains. The catalog is immutable and is never deleted by
MCD; rollback re-downloads a pinned old revision. No scenario runner starts
during this delivery sequence.

The executable scenario bridge follows the generic
`mcd-scenario-executable-context-v1` contract. The old
`portal-self-hosted-executable-context-v1` value is accepted only as a
compatibility data label and never creates a second execution path. The versioned
artifact must be `application/x-sh` or `application/x-elf`; the legacy
declarative JSON artifact remains audit-only and is never dispatched. MCD sends
the artifact and canonical context in the 88-byte `SSMCDX01` frame: exact
lengths, raw SHA-256 digests, and reserved flags are checked before execution.
The context contains only job/scenario identity, applicability digest, scalar
non-secret parameters, opaque secret references and the typed primitive
context; delivery account/provider identity remains outside the local frame
and receipt binding. It is exposed to the child only on inherited file
descriptor 3. The bundled `mcd-scenario-runner` uses a sterile environment,
fixed `--mcd-scenario-apply` argv, no shell/eval, and a bounded process group.
Child stdout is a length-prefixed canonical JSON stream with at most 256
progress frames and one terminal result; unknown fields, secret-shaped values,
non-contiguous progress, malformed frames, timeouts, signals, and oversized
output fail closed. MCD also captures only bounded stderr and persists a
redacted preview, output SHA-256 values, truncation flags, exit code/signal,
timeout state, admission stage, and any already-valid progress frames as typed
runner evidence. Raw stderr, artifact bytes, and executable context never enter
receipts or run state. MCC owns the executable artifact, active catalog
metadata and scenario policy; MCD owns authenticated download admission, local
staging/activation, execution admission, timeout, rollback state and durable
receipts. The legacy artifact-trust capability remains only for compatibility
and is not required by the trusted MCC SHA-only path.

If the bounded runner exits non-zero but emits a valid final result frame, MCD
decodes that frame before reducing the failure. The terminal receipt preserves
the artifact's typed `error_code`, `completed`, `total`, `rollback`, and bounded
runner result, so partial mutation and rollback evidence remain visible. Only a
missing or invalid final frame is reduced to the generic runner failure.

Stage receipts use `mcd-self-hosted-stage-receipt-v2` with only
`scenario_dispatch` and `execution`, statuses `queued|running|waiting|succeeded|failed`,
mandatory installation binding and unique idempotency keys. Terminal receipts
use `mcd-self-hosted-terminal-receipt-v2`, `succeeded|failed`, explicit
`rollback`, the same binding and a monotonic sequence. Failed terminals are
bounded and secret-free. Every unsent stage or terminal receipt is durable and
retried in order after Portal outage or MCD restart.

Any non-2xx response to a durable receipt, including the typed non-retryable
`receipt_sequence_regression`, is not an acknowledgement of that exact
idempotency key. MCD keeps the receipt and pending delivery cursor durable,
does not advance the cursor, and retries the same receipt in order after the
Portal-side state is reconciled. It never re-executes the runner or creates a
replacement job. Release publication is performed by the dedicated `Publish
MCD` process; MCC only registers/serves the catalog metadata used by MCD.

If a historical runtime already lost a pending receipt after a non-2xx
response, recovery may requeue only the exact terminal found in
`commercial_self_hosted_runs`. The worker requires the exact job id, command id,
delivery cursor, sequence, idempotency key, current installation binding and
canonical payload SHA-256; any mismatch is rejected. Recovery queues the saved
payload for normal worker delivery and never reconstructs it, starts the job, or
changes the host.

The commercial transport worker is a separate non-blocking Portal lane:
`pull_job` → exact v2 job admission → pinned artifact download(s) → local facts
guard → generic runner → ordered stage/terminal receipts. A 2.1 registered
scenario delivery has exactly one artifact download; only legacy 2.0 may have
the additional bootstrap download. Its cursor and pending receipt queue are
durable in the commercial state store. Network/Portal failure never pauses
corporate or standalone scheduler work. The commercial key is durable identity
metadata only; raw credentials and future quota, billing or tariff semantics
are not part of MCD.

Once Portal has leased and MCD has durably accepted a delivery, every local
outcome closes through a terminal receipt: expiry, malformed or failed
admission, revoked/disabled Portal state, artifact unavailability, and runner
exceptions are typed and bounded. A receipt that cannot be sent immediately is
queued durably before the delivery is considered complete; the runner is never
re-run just to deliver a receipt after restart. A poll/network failure before a
delivery exists remains a transport retry and has no command to acknowledge.
For Portal's same-job recovery command, the terminal continues at the next
monotonic sequence/idempotency key after any terminal from the first attempt.
A distinct recovery command executes once under its own command/cursor key;
retransmission of that same recovery command drains the durable terminal and
never re-runs the runner.

`daemon.run_loop` may start at most one Portal worker when the durable
Portal enrollment is valid: HTTPS Portal base, one existing commercial API
credential, commercial-key identity, host binding, and at least one
installation binding must all be present. No Portal job-signing keys are
required. Poll, adopt, inventory, settings, noop, receipt and job delivery use
only the existing commercial API key over HTTPS. Artifact acceptance is
SHA-256-only and does not load or require artifact signer keys; legacy signing
key values are ignored and scrubbed from local state.
Unknown/stale/mismatched SHA or an authenticated API failure rejects only that
operation with a durable failed terminal receipt. The live worker remains
available for later outbound polling; a restart reloads the same durable
catalog/receipt state.
The worker remains available for later outbound polling. The base
`passive`, `standalone`, or `corporate` profile is not an
eligibility switch; the Portal worker is an independent capability alongside
the existing scheduler. The corporate MCC URL/token and base profile are not
Portal eligibility switches. Missing or invalid Portal state, including an explicit
revoke/detach marker, fails closed. Single-cycle mode never starts the worker.
When activation changes durable state while the daemon is already running,
the same reconcile loop must start the worker without a daemon restart. A
transiently incomplete material set or an unexpectedly exited worker is
retryable with bounded backoff; it must not be hidden by a one-time
eligibility transition. Reconciliation starts at most one live worker and
stops only that worker on revoke/detach.
The worker owns only its Portal stop event and bounded thread; it does not
enter scheduler admission, locks, or task slots. On revoke, detach, or
shutdown MCD stops and joins only this worker, leaving corporate MCC and
standalone work running. A restart re-reads the same durable registration and
resumes without activation or token issuance; starting is idempotent and never
creates a duplicate Portal worker.

The existing activation-derived Portal credential is delivered through the
`mcd-portal-activation-material-v1` bootstrap envelope. MCD imports that
envelope locally and atomically into `CommercialState`; it never redeems the
activation code, creates an agent/key/job, or performs a second registration.
The importer validates the host fingerprint, commercial key and installation
IDs, and removes legacy agent/Portal signing-key material. It preserves the
cursor and pending receipts, and its redacted receipt contains no credential
or private key. A missing or mismatched binding fails closed before the
commercial worker can start.

#### Manual fallback for an existing commercial key

Fresh Portal bootstrap is an immutable external `mcd-bootstrap` component in
the shared scenario source. Its original exported bytes and existing live
bootstrap SHA remain unchanged; it is no longer an MCD tools recipe or config/
unit seed. The publisher copies only the approved external export after exact
SHA/size verification. Runtime archive and verified update bridge pins remain
separate and unchanged. Existing HTTPS/one-key transport, offline binding
import, exact completed-replay checks, passive/inactive state and receipts are
preserved by that external component. Its recipe tests/QA belong with the
external source. The runtime module entrypoint never installs dependencies;
missing modules fail normally and must be prepared by the verified external
bootstrap. MCD retains generic verified runtime activation/update plumbing.
See `docs/external-bootstrap-boundary.md` for the ownership and publication seam.

New one-key OWH enrollment uses `identity_kind="dns"` and plain `local_identity`
with server-issued agent/installation IDs. Material schema is
`mcd-portal-enrollment-material-v1`, contract 1.0. No hostname/DNS digest is
computed, stored or required for this branch; mixed DNS/fingerprint coordinates
are rejected. Import, eligibility, poll, inventory, connection/terminal receipts,
self-hosted jobs and executable context carry the same DNS coordinate. Existing
legacy/manual fingerprint data and routes retain their original behavior. The
new idempotency namespace is `:dns-enroll-v1` / `:dns-host-v1`, preserving history.
The executable context carries full DNS channel identity in top-level `binding`
and account_id in `job`; legacy job's four identifiers remain unchanged.
Evidence: tests/test_portal_dns_identity.py (host-hash function fails if called,
DNS import/replay, legacy preservation, poll/receipts, admitted/expired jobs,
primitive context); runtime 1.6.26 is required for the new material contract.

If the normal Own-host bootstrap is unavailable, the operator may use the
already-issued reusable commercial API key through the MCD-owned manual
fallback. One key may register unlimited independent external OWH MCD
connections; each registration has its own instance/activation state. The key
is entered through a hidden prompt, stdin, or an explicit
CLI argument for automation; it is never printed or included in receipts.
MCD stores it in the existing mode-0600 `CommercialState`, sends the existing
passive installation registration, and records
`commercial_portal_connection_state=pending_activation`. The Portal tile then
waits for explicit activation. Only an explicit `activate` changes the state
to `active`; only an explicit `disconnect` changes it to `detached`. Repeated
stage/activate/disconnect operations reuse the same key and registration
identity idempotently. This path has no SSH, DNS-token, global-settings-key,
or second authentication layer and does not create a job or activation code.
Subscription/entitlement expiry never changes this connection state; only the
explicit operator `disconnect` does so. Expiry may affect feature admission,
but it is not an implicit revoke or cancellation.

The Portal registration identity is durable installation metadata. During
inventory publication, the explicit registered `local_identity`,
`display_name`, and Mautic version take precedence over a locally derived
`instance_uid`, hostname, or cloned-host identity. The internal MCD
`instance_uid` is retained as `source_instance_id` and is not rewritten.
For a host with multiple Mautic instances, MCD does not guess which local row
the registration refers to; it keeps native per-instance identities until an
unambiguous binding is available. Restart, host rename, and template clone
therefore cannot silently change the Portal installation identity.

### Managed-cloud versus self-hosted commercial boundary

### Opt-in MCC desired-runtime sync v3

#### Полное восстановление runtime-настроек после потери

MCC хранит полный разрешённый runtime-снимок хоста и его версионные метаданные.
Если локальный runtime-файл после обновления, перезапуска или неудачной записи
стал пустым, неполным или содержит reset-проекцию, это не считается изменением
настроек MCD. MCD сначала читает канонический снимок MCC, восстанавливает весь
`runtime_remote_allowed_keys` (включая host-поля, структурированные каталоги и
все instance-строки), сохраняет его в локальный mutable include и только затем
перезагружает конфигурацию. Восстановление не ограничивается stable- или
instance-ключами; false/zero/empty значения восстанавливаются как валидные
значения, если они присутствуют в каноническом снимке. MCD отдельно
распознаёт потерю полного локального снимка по отсутствующим или сброшенным
полям/instance-строкам и в этом случае всегда материализует весь разрешённый
MCC-снимок, включая замену оставшихся непустых reset-default значений, даже
если текущий ответ содержит только stable-поля.

Для каждого host/instance-поля применяется LWW по сохранённому `updated_at`,
затем `revision`, с детерминированным MCC tie-break. Более новое изменение MCD
отправляется в MCC и не затирается устаревшим ответом; более новое изменение
MCC применяется на хосте. Отсутствие поля в частичном ответе не является
удалением. Удаление допускается только явным MCC tombstone либо подтверждённым
локальным tombstone с последующей синхронизацией. После восстановления MCD
обновляет baseline без повторной отправки того же состояния как новой локальной
правки.

При локальной правке MCD отправляет instance desired-state только для строк,
которые MCC вернул в свежем canonical `instance_desired_states`. Локальный
inventory может содержать уже созданный instance до регистрации его desired
row в MCC; такая строка не получает сохранённую старую revision и не включается
в retry payload. Она ожидает штатной регистрации, тогда как host-level
runtime/version/health callback продолжается независимо. Это предотвращает
`desired_state_not_found`/`stale_desired_revision` retry-loop и не удаляет
desired state или workload.

Если canonical `desired_state` не содержит собственного `updated_at`, MCD использует
его `modified_at`, затем transport-level `updated_at`/`runtime_overrides_updated_at`.
Это не позволяет старому локальному tombstone победить более новую запись MCC только
из-за отсутствующего времени внутри вложенного envelope.

Embedded Forms reconciles the effective `form_embed_instance_settings` after
runtime adoption, independently of desired-state ACK delivery. A changed policy
or inventory applies immediately; `runtime-overrides trigger` also reconciles
an unchanged policy. Startup uses the same path. Failed/blocked application or
observed-status delivery retries at the existing runtime poll cadence, while a
new policy or explicit trigger bypasses that retry delay. Standalone MCD applies
locally with MCC disabled. Successful unchanged policy/inventory is cached;
an empty inventory or blocked vhost is never treated as completed application.
The reconciler uses the existing nginx backup/test/reload/rollback mechanism;
MCC stores desired policy and observed receipts, without editing nginx.
Evidence: `test_runtime_ack_daemon_integration` covers actual daemon adoption
with a canonical instance row, `test_runtime_stable_keys` covers triggers,
retry, inventory changes and failed delivery, and `test_form_embed` checks
rendering and rollback on a failed nginx validation.

MCD may negotiate the opt-in `desired_state_sync_protocol=3` endpoint without
changing the legacy v2 transport. The producer keeps the complete acknowledged
MCC snapshot and its revision as the common base in `runtime_sync`; a local
change is sent as only the changed host keys plus a durable idempotency key and
externally declared `semantic_conflict_groups`. A missing v3 endpoint records
an explicit capability miss and falls back to v2; an existing endpoint never
silently downgrades a rejected, queued, or conflicting v3 intent.

The v3 consumer uses the canonical desired snapshot returned through the
existing runtime-overrides/readback path. `applied` and `merged` results are
materialized atomically through the existing runtime override primitives and
then acknowledged by the normal chunked ACK. A `conflict` stores base,
central, host, group metadata, and both values durably; non-ambiguous fields
may be projected, but ambiguous fields remain held and are never resolved by
last-writer-wins. Restart and Portal/MCC outage retry the same idempotency key.

Instance runtime polling always requests both the stable/base UID and the
exact host-qualified UID. If MCC returns a desired row under the base UID,
MCD may bind it to the one unambiguous requested qualified UID for that host;
apply and receipt ACK then use that exact qualified scope. This preserves
Super-priority/priority changes made through an older or base-UID MCC UI
without allowing a row from another host to be guessed or merged.

An operator resolution is accepted only after a newer canonical snapshot is
read back with `source=sync_v3_operator_resolution`; the conflict hold is then
cleared and the ordinary apply/ACK path verifies the actual local state. The
hold is not a host-wide write lock: a new local delta outside the held
conflict fields/groups uses the existing fresh field-scoped desired-state
rebase path and is delivered independently, while the old conflict remains
durable for explicit resolution. This preserves unrelated instance settings
without selecting a winner for the held conflict. The
legacy v2, corporate, and standalone paths remain unchanged when v3 is not
negotiated.

For managed-cloud installations under `name.sales-snap.com`, the single
corporate MCD remains connected only to MCC. Portal reaches MCC through the
MCC server-to-server projection/intents boundary; MCC continues to dispatch
work and receive receipts through the corporate MCD. A second Portal key or
control plane must not be added to that host.

The Portal↔commercial-MCD lane is reserved for self-hosted installations. It
uses the outbound Portal contract and a host-level commercial agent, separate
from the corporate MCD identity. Passive commercial acceptance is held until
Portal completes the approved “Установки” flow; this hold authorizes no host,
source, credential, or tenant mutation.

### Commercial Portal network boundary and durable outbound cycle

The commercial worker is an outbound-only transport. MCD is the sole
connection initiator: it uses HTTPS poll/long-poll to consume queued Portal
commands and settings/resolutions, and HTTPS POST to deliver signed ACKs,
receipts, local intents, inventory and state. Portal has no callback, webhook,
SSH, reverse connection, inbound listener, bind, or public host reachability
through this lane. The corporate MCC transport remains a separate path.

Every commercial Portal HTTP request carries the stable product User-Agent
`mcd-agent/<version> portal-commercial/1.0`, including activation, registration,
adoption, polling, inventory, receipt, state and artifact requests. This is a
product identity header for normal WAF classification; it is not an
authentication credential and must not contain activation codes or secrets.
Transport failures are surfaced as redacted typed diagnostics with `stage`,
safe `code`, optional `http_status` and `retryable`. Response bodies, URLs
with query data, credentials and activation material are never included in
diagnostics.

Before processing a delivery MCD durably records the delivery, its prior
cursor, next cursor and installation binding. Stage2 uses the exact
installation-scoped poll, adopt/inventory and adopt-receipts routes. The
complete inventory is sent over HTTPS on adoption and on subsequent changes. Every
returned command is retained in order; the cursor advances only after the
terminal receipt for each command and all earlier receipts are accepted by
Portal. A daemon restart therefore resumes the saved batch or the durable
receipt queue; replay uses command/job idempotency keys and never re-runs a
completed scenario. A Portal/network failure leaves commands queued at Portal
and records an exponential, durable retry deadline. The next outbound cycle
drains receipts first, then resumes the saved batch or polls with the last
cursor; no scheduler or standalone work is blocked. Backoff is applied only
to transport failures, not to local validation/applicability rejection.

Inventory publication has its own durable revision ledger per installation.
MCD canonicalizes the complete inventory and removes only transport-volatility
fields `request_id` and `observed_at`; every other durable
field (MCD version, profile, settings, instances, capabilities, binding and
revision) participates in the hash. A changed durable hash increments
`snapshot_revision` exactly once under the state-store transaction; unchanged
content reuses the same revision across restart, outage, replay and concurrent
workers. The state stores the durable snapshot/hash plus last published and
acknowledged pins. A missing hash at legacy revision `0` performs one safe
baseline migration; corrupted or regressive state fails closed. Portal acceptance
pins the same hash/revision, and a failed publication retries that revision
without creating a new one.

After local state loss, an authenticated installation-scoped HTTP 409 may
report `inventory_snapshot_revision_conflict` or
`inventory_snapshot_revision_stale` using `portal-error-v1` / contract `1.0`,
with top-level integer `latest_snapshot_revision` in 0..9007199254740990.
Only this typed hint authorizes recovery. Under a SQLite transaction MCD
compares the rejected revision AND durable hash with the current ledger, then
sets the same observed snapshot's revision to `max(local, server) + 1` and
clears its publication/acknowledgement pins. Facts, settings, other installations,
pending work and Portal history remain intact. A concurrent local change wins;
an old conflict cannot rebase it. The next normal retry uses the new derived
inventory request/idempotency identity; adoption already uses fresh outer IDs.
Missing, opaque, boolean, fractional, negative or out-of-range heads, other
errors and incompatible envelopes do not authorize recovery. Normal transport
backoff remains active; no rejected request is acknowledged. Counter overflow
fails closed. `test_commercial_inventory_recovery` verifies both adopt and
inventory paths, durable restart, stale in-flight responses, metadata bounds,
unchanged settings/facts, receipt pins and isolation from other installations.

Commercial inventory prefers the full Mautic version actually recorded in
`vendor/composer/installed.json` (Composer v1 or v2 package list), including
pre-release suffixes. It never executes PHP or changes application files to
observe it. Conflicting, unavailable or non-version installed metadata does
not invent a full version; existing registration/observed-major fallback remains.
Installed evidence takes precedence over registration hints and desired lock
versions. The recovery tests cover both metadata formats and conflicting evidence.

### APT service-profile plan

APT policy remains the externally fetched MCC service profile. Dry-run lists
declared packages and enables optional actions only under the same policy
flags/defaults used by native apply; disabled Composer, package-service,
Zabbix, directory or repository actions are not presented as enabled work.
The obsolete `ensure_nodejs20=true` switch fails closed before any probe,
repository write or package operation, including in dry-run. Absent/false
does not install Node or select another version. Node runtime selection is
external policy, not a host/version default hidden in MCD. Tests assert the
no-side-effect rejection and enabled/disabled package/service plans. Live
acceptance uses the unchanged service-profile CLI and scoped server profile.

### Corporate HTTP client identity

Corporate requests identify the actual client as
`mcd-agent/<installed-version> corporate-managed/1.0`; an explicitly supplied
User-Agent is preserved case-insensitively. The shared Request constructor
copies headers and does not change bearer credentials, URL, method, body,
TLS verification, routing or retry policy. This covers state/signals, service
profiles, config/runtime sync, authorization and artifact/download clients.
Portal keeps its existing independent transport. Tests exercise native JSON
callers and the actual state sender, proving payload/auth preservation. Live
acceptance requires standard unmodified CLI and genuine HTTPS heartbeat; a
diagnostic header probe alone is not an installed fix or registration receipt.

### OWH-AUTO и generic command broker Portal↔MCD

Автоматическая первая установка OWH является отдельным self-hosted потоком.
MCD принимает только `portal-owh-auto-install-request-v1`, проверяет совпадение
`target.dns_name` и `target.local_identity`, HTTPS-политику и единственный
commercial API key. `agent_id` и `portal_api_base` не добавляются в payload:
MCD получает их из уже установленной runtime-конфигурации и до любого запроса
останавливается с `owh_auto_worker_config_missing`, если они отсутствуют.
Ответ регистрации должен быть `activated` с активным automatic state; ручного
Activate для этого пути нет. Manual enrollment остаётся отдельным pending-путём
с `install_scenarios=false`.

После активации MCD последовательно обрабатывает ровно четыре внешние стадии:
`base_packages`, `database_cache`, `web_stack`, `mautic`. На каждой стадии он
формирует запрос latest-compatible из наблюдаемых фактов текущего хоста,
получает внешний artifact, принимает только HTTPS URI, положительный размер и
`sha256:<64 lowercase hex>`, скачивает содержимое и сверяет размер/хеш. MCD не
содержит команды установки, версий Ubuntu, hostname/IP или Mautic-правил:
исполнение делегируется внешнему сценарию через фиксированный generic executor.
После каждой стадии сохраняются stage receipts, затем terminal receipt; API key
не попадает ни в receipt, ни в журнал, ни в UI. При сбое стадия закрывается
failed receipt и terminal failure, недостающий artifact не считается успешным.

Для уже подключённого MCD generic broker использует существующий outbound
HTTPS poll. MCD публикует через
`POST .../agents/{agentId}/installations/{installationId}/capabilities` только
валидированный capability inventory с self-digest SHA-256. Portal job принимается
только при exact match с последним опубликованным inventory: capability, command,
version, `execution=generic_primitive` и `mutates_state` должны совпасть. Shell,
script, argv, executable, sudo, пароль, ключ, token и подпись отклоняются до
исполнения. Generic primitive вызывается тем же внедрённым MCD handler, который
использует локальные typed primitives; arbitrary shell route отсутствует.

Inventory содержит безопасные read-only-примитивы:
`read_host_facts`, `check_prerequisites`, `check_web_php`,
`check_mysql` и `check_redis` (каждый `version=1.0`,
`execution=generic_primitive`, `mutates_state=false`, с собственным
`input_schema_ref`). Вход этих примитивов обязан быть пустым объектом.
С MCD 1.6.32 дополнительно объявлен `capability_id=inventory`,
`command_id=rescan_inventory`, `version=1.0`, `execution=generic_primitive`,
`mutates_state=true`, `input_schema_ref=portal://mcd/input/inventory-rescan-v1`.
Вход — только `{}`: пути, argv и политика discovery не принимаются от Portal.
Handler загружает текущую локальную конфигурацию без восстановления из MCC,
вызывает штатный `InstanceInventory.rescan(..., preserve_manual=True)` и
закрывает локальное соединение. Результат содержит только status и
`discovered_count` (число обнаруженных записей, не общее число с manual).
Ошибка discovery возвращает фиксированный код без текста исключения.
После принятого terminal следующий обычный outbound цикл публикует настоящий
inventory с новым revision/ACK; команда не создаёт регистрацию, не меняет
профиль, периодический scan, vhost или данные Mautic. Portal обязан дождаться
этого inventory, а не подменять его успешным receipt. Команда проходит те же
advertisement, binding, TTL, lease, durable started/terminal и replay gates.
Тесты `test_commercial_primitives`, `test_daemon_commercial_guard` и
`test_commercial_generic` проверяют пустой input, сохранение manual-записи,
текущую локальную discovery-конфигурацию и доставку terminal после рестарта
без повторного rescan. Live evidence требует authentic command receipt,
новый inventory revision/ACK, фактический root/версию и ровно один экземпляр
под прежней DNS-карточкой.
Установка Mautic из архива пока не публикуется как generic capability: для неё
нужен отдельный artifact-bound typed contract; Portal не может прислать такой
шаг под видом произвольной generic-команды.

Перед admission generic job MCD проверяет TTL также для сохранённого poll delivery.
Просроченный job получает durable typed terminal receipt
`portal_mcd_generic_command_expired` без вызова capability handler; после доставки
receipt курсор продвигается. Это проверяется cached host_facts regression.
Terminal sequence вычисляется из сохранённого last_sequence; для состояния
старых версий started_sent означает уже занятый stage sequence 1. Отказ после
started получает следующий sequence, без повторного вызова capability handler.

Заблокированный generic terminal outbox сверяется через authenticated GET
`agents/{agentId}/installations/{installationId}/commands/{commandId}/state`.
Только точное совпадение binding, job, command и delivery cursor, статусы
cancelled/failed, аудит job_ttl_expired и сохранённые receipt hash metadata
разрешают supersede. Исходный receipt и полный ответ Portal сохраняются в
`commercial_generic_superseded_receipts_v1`, затем закрывается этот cursor.
Ошибка HTTP, несовпадение или отсутствие доказательства сохраняют outbox.
Ни HTTP 409, ни локальный TTL сами по себе отмену не доказывают.
Generic result допускает глубину 8 для classification evidence host_facts;
входные команды сохраняют лимит глубины 5 и запрет произвольных команд/секретов.
Ошибка формирования terminal превращается в durable sequence 2 failure
commercial_generic_terminal_construction_failed без включения сырого результата.

Host classification ищет console только в approved roots /var/www, /srv/www,
/opt/mautic: непосредственно, в одном дочернем каталоге и его project/public_html.
Симлинки root/каталогов/console не обходятся; максимум 128 дочерних каталогов.
PHP-FPM версии обнаруживаются read-only list-unit-files с фильтром имени
php[major.minor]-fpm.service (также php-fpm.service); каждый допустимый unit
проверяется is-active. Evidence содержит все реально активные версии, а не
версию PHP CLI; схема evidence сохраняется, digest новых фактов пересчитывается.

Для generic job MCD сначала durable фиксирует `started` receipt, затем вызывает
handler и durable фиксирует terminal result. Receipt sequence — монотонный,
Portal idempotency — `{job_id}:{sequence}`. При недоступном Portal receipt
остаётся в общей durable очереди; после рестарта worker сначала дренирует её,
восстанавливает сохранённый result и не запускает primitive повторно. Cursor
продвигается только после принятого terminal receipt. Этот канал не является
MCC-каналом: публикация MCD-кандидата и продвижение в `test`/`approved` всегда
передаются треду **Publish MCD**; MCC лишь регистрирует каталог.

### Declared database repository verification

Repository setup errors and unrepaired APT refresh errors terminate profile
apply before package installation, purge, or upgrade. A skipped DB repository
is recorded as unapplied. Apply-once success is reusable only for successful
statuses with the same policy hash and an actually present repository. Fresh
hosts requesting DB packages need an explicit supported repository target if
installed-stack detection cannot select one; detection does not authorize an
implicit major upgrade. Unsupported explicit targets fail closed.

For an explicit MariaDB target, repository setup version must agree with its
major/minor family. Before installation, each requested MariaDB server/client
APT candidate must match that family; after installation, dpkg versions must
match independently. Missing candidates and distro fallback are errors, even
when apt update or apt install returns zero. Tests in
`tests/test_apt_db_fail_closed.py` cover cache repair, absent repositories,
empty-host detection, candidate and installed mismatches, version conflicts,
and prevention of package operations after repository errors. Host evidence
must include actual installed versions and a fresh native full-state receipt;
profile metadata alone is not readiness evidence.

The installed wheel's supported native CLI is
`/opt/mcd/venv/bin/mcd-cli`; it does not require a global PATH wrapper.
For example, native IPv6 policy operations are
`/opt/mcd/venv/bin/mcd-cli env ipv6 disable --config /opt/mcd/etc/mcd.toml`
and `env ipv6 status` with the same config. Optional `/var/www` preparation
remains controlled by the fetched profile's `ensure_var_www` flag.

### Image installation runtime acceptance

Image installation removes imported var/cache and var/logs after patching local
configuration and importing the database. It must then run the selected PHP's
`cache:warmup --env=prod --no-debug --no-interaction` as www-data before writing
and publishing the nginx vhost. Symfony's nonoptional Doctrine proxy warmer
creates the proxies required when production automatic proxy generation is off.
A nonzero ownership/prod warmup result aborts installation. Optional mail
configuration may invalidate cache, so it is followed by another prod warmup.
There are no cache mutations after the final warmup and verification.

Before inventory rescan and status=ok, probe `https://<domain>/s/login` through
127.0.0.1 with the actual hostname/SNI, standard CA/hostname validation, and no
proxy/redirect/HTTP fallback. Require HTTP 200 and a password form; capture safe
`runtime_warmup` and `runtime_verification` fields in the result. Missing/bad
certificates, HTTP 500, redirects and generic 200 stubs fail the gate and enter
the existing rollback transaction for this newly created installation. Even
when certificate issuance is skipped, the HTTPS gate requires valid existing
TLS; `--no-certbot` does not bypass readiness verification.

For a new MCC image job, MCC supplies the stable bare `instance_uid` and the
five-character lower-case Crockford `instance_code` before MCD starts creating
resources. MCD validates and persists that pair; it never generates a second
identity. The legacy path without the pair remains only for existing standalone
or historical compatibility flows. A successful receipt includes the same pair
and the actual root, webroot, database name and database user.

An existing Certbot lineage is not an image-install preflight conflict. Root,
managed-vhost and MCC-allocated database ownership remain strict preflight
checks. After the new HTTP vhost and imported runtime are ready, MCD invokes
ordinary noninteractive Certbot for the exact requested domain and verifies its
normal receipt; rollback deletes only a lineage created by this operation, not
a lineage that predated it. Before creating the allocated database, MCD
inspects the downloaded logical dump and validates explicit engine-incompatible
DDL against the detected target engine. Mydumper restores always pass only the
allocated target DB to myloader and return the dump format, detected source
engine (or `unknown`), target engine and allocated DB in the terminal receipt.

The DNS-01 path has one ordered publication gate: after certbot succeeds, MCD
reads the issued `fullchain.pem`, verifies that it is current and covers the
requested FQDN, writes the combined HTTP/HTTPS vhost, runs `nginx -t`, checks
the reload exit status, and only then starts the local SNI acceptance probe.
The probe is bounded and retryable so a graceful nginx reload can finish before
the first connection; every attempt uses `curl --noproxy '*' --resolve
<domain>:443:127.0.0.1` with normal CA and hostname validation. MCD also reads
the peer certificate selected by that local SNI and requires its DNS identity
to match the requested FQDN. Thus a default-server certificate, duplicate
vhost, stale worker or certificate-readiness race is a failed deployment, not
a successful HTTP response.

On a failed image deployment, MCD writes a redacted
`mcd-image-install-failure-evidence-v1` record outside the disposable instance
root before rollback and updates it after cleanup. It contains the requested
server name, expected certificate path, curl code/status/stderr classification,
actual peer certificate identity when available, UID/code and rollback errors;
it never contains database passwords, MCC tokens or Cloudflare credentials.

The existing source-operation lease prevents concurrent MCD replacement during
the operation. Inventory rescan is observational; no new discovery or scheduler
marker layer is introduced. No concurrent cache invalidation was demonstrated
in the failing vanila7 evidence. Tests cover warmup/publication/verification
ordering, mail-triggered invalidation, failure rollback and inventory exclusion,
and TLS/status/login validation. The live scenario is verified with a fresh
explicitly authorized disposable install through the normal deployment path;
existing failed instances are preserved as evidence rather than manually warmed.

### External installation scenario boundary

All installation recipes, ordering, conditions and rollback belong to external
versioned scenario blocks and their external composition. MCD must not encode
OS, package/repository, service, database, web, PHP, mail or Mautic installation
steps, seed scripts or install-specific fallback branches. The legacy managed
image installer remains only during migration until its external replacement
has passed the normal-path scenario test; its removal is required to complete
the migration. Its previous release history is not rewritten.

Managed execution reuses `mcd-cli custom --config <path> --no-detach
--expected-sha256 <sha256> <immutable-key> -- <declared-script-arguments>`.
The existing custom manifest version 1 supplies key/file/sha256/run_mode and
interactive metadata. `run_mode=direct` and `--no-detach` preserve the command's
actual exit status and script progress/result stdout. An expected pin must be
64 hex characters and must equal both the selected manifest SHA and downloaded
bytes. Download into isolated staging and atomically publish only a verified,
content-addressed file; a failed fetch or integrity check cannot replace a
previous executable revision. CLI machine-output notices go to stderr.

Only nonsecret inputs and existing local configuration/secret references are
passed as arguments. External blocks own their progress/result JSON and
readiness/rollback semantics. MCC owns managed block artifacts, their immutable
manifest entries and dispatch; Operations executes/verifies the host task.
Portal owns its OWH external composition and existing framed FD3 protocol.
This does not add a DAG engine or convert custom stdout into the OWH protocol.
Both routes may consume shared external blocks through their declared inputs;
composition and protocol adaptation remain outside MCD installation code.

The existing approved external scenario folder architecture must be inspected
and reused for common/family reusable blocks plus external target descriptors.
Do not create per-distribution/version copies when only target names or package
and repository parameters differ. Overrides require demonstrated command or
behavior differences. No installation artifact tree, embedded script seed or
OS policy is added here.

### Workload and hardware profile independence

`[profile].name` is the MCD HOST workload choice; `[hardware].profile` and its
selection marker identify component/hardware settings. Hardware reconciliation
may update only the hardware coordinate and marker. It never clears workload
runtime overrides, sanitizes a workload profile, reconciles workload cron, or
emits a workload-profile change event. Startup and hardware-auto follow the
same boundary. Explicit workload selection does not write the hardware marker.
Hardware-auto seeds its marker from the current hardware coordinate, not from
the workload name. State pushes retain both existing independent fields.

This fix adds no hardware thresholds, provider rules, profile authority or
component matrix. One-time recommended HOST selection and external component
configuration must consume existing MCC data through the applicable approved
transport. Corporate managed hosts remain on their corporate lane; they are
not silently re-enrolled into the separate Portal OWH lane. Tests exercise real
runtime override preservation and CLI startup/auto/manual selection effects.


## Package lifecycle maintenance: ownership RECORD

During runtime wheel replacement, retain the installed MCD distribution RECORD
until pip performs its normal uninstall. Remove only stale metadata without a
RECORD before installation; after successful installation retain the exact
dist-info directory declared by the target wheel. Do not manually delete
package files or operator data. Package verification and existing rollback
remain mandatory.

The maintenance updater and independently transported installer accept only
verified detached runtime packages. Development checkout trees are not
production artifacts. A successful activation uses site-packages plus
`/opt/mcd/runtime` and removes an exact forbidden `/opt/mcd/src` path only
after the successor package, import path, runtime manifest and service contract
have been verified. Failure preserves that path for diagnosis but never reads,
installs or rolls back from it. The externalization candidate and its global
1.7 release hold are separate.

Validation: tests/test_runtime_distribution_lifecycle.py runs real pip for
clean install, upgrade/repeat, package rollback and verification-failure
recovery, preserving untracked package data and configuration. Synthetic
fixtures are not proof of the published-version channel transition.

The current updater activates successors in `/opt/mcd/runtime`; checkout
installation is rejected. Rollback restores the previous verified runtime
artifact and package, never a development tree. The package phase and full
HTTPS/restart acceptance are recorded separately.

## MCD 1.8 distribution contract

MCD 1.8 production distribution uses the native APT repository published at
`repo.sales-snap.com`. APT owns package retrieval, signature verification,
installation and package-version transitions; MCD runtime state and host
configuration remain outside package-owned mutable paths. Future supported
distributions use their native repository/package format from the same
`repo.sales-snap.com` host. This is one distribution authority with
distro-specific repository adapters, not parallel update engines. Until 1.8
is implemented and accepted, this section is a future contract and does not
change the current verified runtime-package release path.


### Migration target paths and Composer move

Новая операция миграции использует полный FQDN в target-пути:
`/var/www/<full-domain>/public_html`. Старые каталоги не переименовываются
задним числом. Остаток незавершённой MCD-операции определяется только по
ownership-маркеру этой операции, переносится в архив с UTC-префиксом и не
заменяет живой или чужой каталог без такого доказательства.

ZIP→Composer сначала собирается во временном target, затем проходит проверку
запуска Mautic и штатное переключение web-конфигурации. После успешного
переключения исходный ZIP-каталог помечается и переименовывается в UTC-архив,
а Composer остаётся на каноническом FQDN-пути. Host-specific workaround в этот
алгоритм не входит.

При успешном target-pull исходный каталог не удаляется и не архивируется:
операция записывает в нём локальный профиль
`.mcd/state/instance-state.json` с `profile: artifact`, переданным MCC UID/code
и подтверждением владения. После этого исходник остаётся физически доступен,
но в каждом следующем state snapshot публикуется только в отдельном списке
`artifacts` той же глобальной сущности, а не в active-списке `instances`.
Обычный selector MCD и все live-операции его не видят; для artifact-пути
доступна только точная операция Delete. Target получает обычный `active`-профиль
через свою инвентаризацию. Composer Move использует тот же профиль на исходном
каталоге до архивирования; старый marker сохраняется только для обратной
совместимости. Профиль меняет только классификацию и публикацию состояния — он
не удаляет файлы, не меняет DNS и не запускает операционную очистку.

При relay-переносе базы MCD передаёт dump потоком, а целевой MCD импортирует
его через общий безопасный SQL-фильтр. Если в описании таблицы есть generated
column, значение этой колонки удаляется из позиционного INSERT и INSERT
переписывается с явным списком обычных колонок; значение вычисляет целевая
СУБД. Правило применяется к любой таблице и любому числу generated columns,
а не к отдельному имени Mautic-таблицы. Тот же фильтр используется при
установке образа, поэтому relay и image import имеют одинаковое поведение.
Совместимость известных MySQL 8 выражений generated date сохраняется до
этого общего шага. Ошибка импорта не маскируется: при любой иной проблеме
команда завершается неуспешно и миграция остаётся без переключения DNS.

Source DB stream работает как backpressured relay: MCD одновременно читает
`mariadb-dump`/`mysqldump` и пишет gzip-поток в MCC relay. Ни source, ни target
не создают промежуточный `source-database.sql.gz` или другой SQL-архив на
диске. Размер буфера ограничен копированием чанками, поэтому скорость target
естественно ограничивает source; закрытие pipe, ошибка записи, отмена и
завершение dump всегда приводят к проверке соответствующего process rc.

Поток содержит связанные BEGIN/COMPLETE-маркеры; COMPLETE появляется только
после `dump rc=0`. Target сначала проверяет BEGIN, затем запускает локальный
`mysql` и передаёт SQL ему по мере получения relay-байтов. Последняя строка
COMPLETE удерживается до EOF и не отправляется в mysql; gzip integrity,
совпадение stream id и наличие COMPLETE проверяются до успешного receipt.
Если producer (`mariadb-dump`/`mysqldump`) завершается с ненулевым `rc`, source
MCD дописывает вместо COMPLETE терминальный ERROR-маркер с тем же stream id,
`rc` и безопасно сокращённым stderr. Target удерживает этот последний маркер
вне SQL и возвращает первичную ошибку producer; она не превращается в
вторичное `completion marker missing`. Повреждённый или неизвестный
терминальный маркер по-прежнему считается недействительным потоком.
Так как прямой relay может законно замедлиться на target, source dump при
поддержке client option получает только для своей сессии высокий
`net_write_timeout` и `net_read_timeout`; глобальная конфигурация MariaDB не
меняется. Если target mysql завершился раньше конца потока, MCD закрывает
его stdin, сначала ограниченно ждёт естественного завершения `mysql` и
собирает его реальный `rc/stderr`; kill применяется только если этот wait
истёк. Затем MCD дочитывает оставшийся
gzip-relay без передачи SQL в завершившийся consumer. Это сохраняет source
producer в живом backpressured протоколе до его собственного терминального
маркера и не даёт раннему закрытию target превратить первичную ошибку в
вторичный `mariadb-dump`/`mysqldump` `2013`. После drain MCD возвращает
первичную target-ошибку с её `rc/stderr`.
Если source, relay или target завершаются ошибкой после начала импорта, target
закрывает/убивает mysql с ограниченным ожиданием и удаляет только
подготовленную целевую базу и временного target DB user. Если первое удаление занято сессиями, MCD
ограниченно получает `PROCESSLIST`, завершает только сессии с этой целевой
БД (не текущую административную сессию) и повторяет DROP. Неудача обеих
попыток остаётся отдельной ошибкой cleanup с исходной причиной, результатом
повторного DROP и списком обнаруженных blocker-ов. Поэтому частичный импорт
не считается подготовленным target и не оставляет SQL-архив.
Большие таблицы, включая audit log, передаются полностью и не исключаются, не
обрезаются и не заменяются отдельным обходным сценарием.

TLS instance migration состоит из последовательных подтверждаемых стадий.
Source Let’s Encrypt bundle не передаётся и команды
`source-stream-letsencrypt` / `target-receive-letsencrypt` отсутствуют.

Перед финальным переносом source MCD выполняет `source-quiesce` с тем же
bare UID, instance code, root и domains. Он создаёт отдельный статический
Sales Snap maintenance-vhost с ответом 503, без PHP/FastCGI/upstream, проверяет
nginx, атомарно заменяет только активный symlink в `sites-enabled` и reload-ит
nginx. Исходный vhost-файл, root и DB не переименовываются, не удаляются и не
изменяются. После переключения MCD останавливает новые фоновые запуски и cron,
доводит background drain и уже принятые web/PHP-запросы до доказанного
quiescent state, и только затем разрешает финальные files+DB. До переключения
MCD сохраняет точное исходное значение активного symlink как неизменяемый
снимок. Каждый успешный `source-quiesce`, `source-restore` и `source-finalize`
receipt возвращает этот непустой снимок в
`preservation.original_symlink_target`; текущее maintenance-значение никогда
не подменяет его. Пустой, сломанный, устаревший или противоречащий original
vhost снимок отклоняется до изменения active vhost. Receipt также содержит
hash сохранённого original vhost и доказательства обоих drain. Пока миграция не
завершена, source показывает maintenance page, но остаётся полностью
восстановимым.

После files+DB `target-finalize` создаёт только HTTP-vhost, выполняет локальные
проверки и возвращает `phase: target_prepared`, `dns_cutover_ready: true`,
`tls_pending: true`, `migration_complete: false`. MCC переключает DNS и
вызывает `target-issue-certificate` на target с теми же UID/code, root и
domains. Target MCD сверяет ownership marker, выпускает новый сертификат
certbot-ом, проверяет срок и все SAN, затем локальные HTTPS/SNI и login page.
Успешный receipt имеет `phase: target_tls_verified`, `target_ready: true`,
`migration_complete: false` и `next_operation: source-finalize`.
Он всегда содержит `completed_at_utc` и список `instances` с фактически
проверенными UID, code, root, domains и тем же временем наблюдения; числовой
результат inventory rescan не считается instance evidence.

Последний шаг `source-finalize` выполняется на source только после успешной TLS
проверки target. Он оставляет maintenance symlink активным, записывает source
как `artifact` с тем же UID/code, возвращает прежнее host-wide состояние
планировщика/cron и выдаёт единственный финальный receipt:
`phase: complete`, `ok: true`, `migration_complete: true`,
`source_authoritative: false`, `recoverable_artifact: true`. Source root, DB и
original vhost остаются физически на месте; обычный MCD scheduler их больше не
считает live-инстансом.

При любой ошибке до финала MCC вызывает `source-restore`: если DNS уже был
переключён, сначала возвращает DNS на source, затем MCD атомарно восстанавливает
original symlink, проверяет и reload-ит nginx и возвращает прежнее состояние
cron/планировщика. Повторный `source-restore` использует тот же сохранённый
снимок и безопасен, даже если первый успешный запуск был отвергнут из-за
проверки receipt. Только после доказанного source restore допускается cleanup
target. Ошибка сертификата возвращает строгий JSON с
`phase: certificate_failed`, `rollback_required: true` и этим машинным rollback
contract. MCD не меняет DNS и не использует сертификат source на target.

Rollback target выполняется тем же `target-preflight` с явными wipe-флагами,
UID, code, domain и каноническим target root. MCD удаляет только этот root,
если transient migration marker или durable instance marker точно совпадает с
запросом. Повтор при уже отсутствующем root успешен без изменений; отсутствие
или несовпадение ownership evidence запрещает удаление. Другие каталоги,
инстансы и архивы операция не затрагивает.

CLI contract для оркестратора использует один и тот же набор identity/domain
параметров на всех стадиях:

```text
mcd-cli instance-migrate source-quiesce --root <SOURCE_ROOT> --domains-json <JSON> --instance-uid <UID> --instance-code <CODE> --json
mcd-cli instance-migrate target-finalize --target-root <TARGET_ROOT> --domains-json <JSON> --instance-uid <UID> --instance-code <CODE> ...
mcd-cli instance-migrate target-issue-certificate --target-root <TARGET_ROOT> --domains-json <JSON> --instance-uid <UID> --instance-code <CODE> --json
mcd-cli instance-migrate source-finalize --root <SOURCE_ROOT> --domains-json <JSON> --instance-uid <UID> --instance-code <CODE> --json
mcd-cli instance-migrate source-restore --root <SOURCE_ROOT> --domains-json <JSON> --instance-uid <UID> --instance-code <CODE> --json
```

UID всегда bare и не содержит `@host`; code не создаётся MCD. Несовпадение
любого из этих значений с локальным marker/state завершает соответствующую
стадию fail-closed.

Для legacy source, созданного до локального identity marker, допускается один
узкий adoption-путь: `source-quiesce` вызван с точным абсолютным source root,
первичный domain совпадает с локальным inventory, а существующие instance-state
и instance code (если они есть) не конфликтуют. Тогда MCD один раз записывает
в marker ровно переданные MCC bare UID/code и немедленно читает их обратно.
MCD не вычисляет новую identity и не заменяет существующий marker. Наличие
повреждённого marker или любое расхождение evidence остаётся fail-closed.
Source receipt всегда содержит `identity_adoption` с признаком
`materialized_from_mcc` и исходной inventory identity.

Все четыре orchestration-команды всегда печатают один JSON object; exit code 0
разрешён только для `ok: true`. Обязательные receipt-поля:

| Операция | Success | Failure |
| --- | --- | --- |
| `source-quiesce` | `schema`, `ok`, `phase`, `source_quiescent`, `source_authoritative`, `source_root`, `domains`, `instance_uid`, `instance_code`, `identity_adoption`, `maintenance_vhost_active`, `maintenance_vhost_static_503`, `task_drain`, `web_request_drain`, `preservation` | те же identity/state/evidence поля плюс `error`, `restore_errors`, `rollback_required` |
| `source-restore` | `schema`, `ok`, `phase`, `source_authoritative`, `source_quiescent`, `original_vhost_active`, `source_root`, `domains`, `instance_uid`, `instance_code`, `identity_adoption`, `preservation`, `runtime_restore` | те же поля плюс `error`, `rollback_required`, `retryable` |
| `source-finalize` | `schema`, `ok`, `phase`, `migration_complete`, `source_authoritative`, `source_quiescent`, `recoverable_artifact`, `maintenance_vhost_active`, `source_root`, `domains`, `instance_uid`, `instance_code`, `identity_adoption`, `artifact_state`, `preservation`, `runtime_restore` | те же поля плюс `error`, `rollback_required`, `retryable` |
| `target-issue-certificate` | `schema`, `ok`, `phase`, `migration_complete`, `target_root`, `domains`, `instance_uid`, `instance_code`, `identity`, `source_certificate_used`, `rollback_required`, `rollback_contract`, `target_ready`, `tls_pending`, `next_operation`, `certificate`, `verification`, `instances`, `completed_at_utc` | общие identity/rollback поля плюс `error_code`, `error`, `failed_at_utc` |

`preservation` обязательно доказывает существование и SHA-256 original vhost,
сохранённую исходную цель symlink в `original_symlink_target` и существование
source root. `task_drain` и
`web_request_drain` являются отдельными доказательствами quiescence; одно не
заменяет другое.

## Shared 1.6 / 1.7 hotfix invariants (2026-11-01)

An explicitly selected Dev policy stays Dev, including an empty-channel response;
no package is selected or downloaded through an Approved/latest fallback.
Nullable runtime settings clear to their declared optional type through apply,
TOML persistence, reload and runtime-wire projection. Empty remote local-MySQL
socket data preserves an existing working socket. Shared regression coverage is
`tests/test_shared_nullable_runtime.py` and `tests/test_dev_update_policy.py`.
The managed default deny vhost emits HTTP port 80 only, with no domain, TLS or
certificate dependency. Removal remains restricted to the instance-owned vhost;
neighbor vhosts and certificates remain protected. Dev uses the externally
verified baseline recipe; stable uses its minimal existing leaf generator fix.
A paired source/test fix does not authorize channel promotion or host rollout.

## Штатное удаление MCD

Удаление выполняет сам установленный MCD. Перед первой мутацией он проверяет
точные каталоги, wrapper и systemd-артефакты, а также читает crontab root и
www-data. Опасный широкий путь, symlink-корень, неизвестный файл верхнего уровня
или повреждённая MCD-marker-пара останавливают операцию без удаления.

Cron не откатывается целиком к старой копии. MCD восстанавливает только строки,
которые в текущем crontab непосредственно следуют за его собственным marker,
и оставляет на месте все новые и чужие строки. Если marker отсутствует, crontab
вообще не переписывается. Backup сохраняется до успешного завершения purge.

После точечной остановки/disable собственного systemd unit удаляются только
проверенные MCD unit, alias, drop-in, CLI wrapper, runtime и конфигурация.
Процессы Mautic, приложения, БД и чужие файлы не являются целью удаления.
Ошибка stop/disable, cron write/readback, daemon-reload или удаления является
terminal failure; она не превращается в PASS и не запускает последующий purge.

Для MCC команда `mcd-cli uninstall --machine-result --operation-id <id>` выдаёт
одну terminal-строку `MCD_UNINSTALL_RESULT=<json>` со статусом cron для каждого
пользователя, выполненными шагами, удалёнными/сохранёнными путями и digest
receipt. Повторный вызов после полного удаления возвращает `already_absent`.
Недоступный хост или уже отсутствующий executable определяется MCC до запуска и
завершается отдельным inventory-only forget без SSH/ACK; это не локальный PASS.

### Точное удаление отдельного артефакта инстанса

Исторические ошибки хоста и оставшийся после них мусор исправляются Operations
вручную. MCD не добавляет для них обходные пути: он выполняет только один
штатный алгоритм удаления, когда MCC передал точную цель.

Для такого запуска MCC передаёт абсолютный root, один домен, bare `instance_uid`
и пятисимвольный `instance_code`. MCD сверяет их с локальным identity-marker и
локальным inventory. Несовпадение root, домена, UID или кода, повреждённый
marker, отсутствие подтверждения или тот же UID на другом локальном root
останавливают операцию до первой мутации. Поэтому активный экземпляр на другом
хосте или случайный каталог с похожим именем не может стать целью.

Dry-run обязан показать root, домен, UID, code, базу и пользователя и является
проверяемым evidence для MCC/Operations. После подтверждения удаляются только
выбранный root, точная пара базы и пользователя, принадлежащий vhost и
сертификат, если он выпущен только для этого домена. DNS, Cloudflare, почта,
чужие vhost/сертификаты и другие инстансы этим алгоритмом не изменяются.

Для базы действуют только две пары: `baza_X` с `korisnik_X` и
`db_<code>` с `usr_<same-code>`. Если имя пользователя не является точным
соответствием имени базы, удаление базы запрещается до выполнения SQL.

### Единый профиль состояния инстанса

Профиль состояния имеет версию и одно из значений `active`, `artifact`,
`backup`, `quarantine`, `cluster`, `unknown`. MCC передаёт ожидаемый профиль
флагом `--instance-state` и является authoritative-источником. Локальный файл
`.mcd/state/instance-state.json` используется только как fallback/evidence,
когда MCC-профиль не передан. Если оба источника есть, несовпадение считается
конфликтом и останавливает destructive-операцию.

Для удаления точного артефакта профиль обязан быть `artifact`, а ownership
confirmation и exact identity должны быть подтверждены. `active`, `backup`,
`quarantine`, `unknown`, неизвестная версия или повреждённое состояние
останавливают удаление. `cluster` только распознаётся и блокирует удаление;
его бизнес-логика и frozen cluster-код MCD этим путём не изменяются. Неполный
cluster-профиль также останавливается до первой мутации.

Dry-run публикует `instance_state` с schema/version/profile/source/status/path,
чтобы MCC мог проверить, откуда взята state-evidence, до запуска execute.

State snapshot каждого active-инстанса содержит `instance_state` с теми же
`schema/version`, профилем, источником (`local` или `inventory`), статусом
(`confirmed`, `derived` или `invalid`), путём файла, root, UID/code, доменом,
`ownership_confirmed` и `cluster_id`. Локальный `artifact` является
подтверждённым и попадает в отдельный top-level `artifacts` с
`cleanup_operations: ["delete"]`; отсутствующий файл означает только
выведенный из inventory `active`, а повреждённый файл публикуется как
`unknown/invalid` и не маскируется.

Периодический и автономный state push формирует payload из полного
persisted inventory MCD, а не из active-only selector. Поэтому перед каждым
complete push daemon читает `list_all_instances()`: active-инстансы остаются
в `instances`, подтверждённые retired roots — только в `artifacts`, а
`instance_state.profile=artifact` никогда не попадает в планировщик,
runtime-карты или другие active-операции. Rescan может менять active view,
но не имеет права выкинуть сохранённую artifact-строку из следующего
payload. Если чтение полного inventory не удалось, push маркируется
неполным и не подменяет persisted artifact registry пустым списком.

Ручной `push_state_now` и daemon periodic push используют одну и ту же
границу полного inventory. Это исключает расхождение «ручная проверка
видит artifact — следующий daemon snapshot удаляет его на MCC». Повторные
циклы после rescan обязаны публиковать тот же root, UID и
`cleanup_operations: ["delete"]`, пока artifact state не удалён штатной
точной операцией.

### Независимый MCC state/signals worker

В обычном daemon-режиме публикация полного `/api/v1/agent/state` и
`/api/v1/agent/signals` выполняется отдельным worker-ом
`mcd-independent-state-push`. Основной scheduler может в это время выполнять
долгий planning, import, DB probe или другой root-local task; он не является
единственным источником heartbeat и не имеет права задерживать MCC state.

Worker читает текущий active inventory только для наблюдений, полный
persisted inventory — для payload, а затем отправляет state и monitor signals
с обычными timeout/retry правилами. Ошибка scheduler-ветки, backup-ветка с
`continue` или долгое выполнение Mautic-команды не отменяет следующий
independent push. `mcd-cli` single-cycle сохраняет синхронный путь для
проверок и ручных операций. `/api/v1/agent/update/check` является только
проверкой обновления и никогда не считается заменой state/signals heartbeat.

Перед удалением базы MCD читает все строки `mysql.user` для точного managed
username. Он принимает только строки с этим же username и корректным Host,
запоминает весь список `user@host`, удаляет каждую запись и повторяет чтение.
`db_user=true` в receipt означает только пустой финальный список. Ошибка,
malformed/unrelated строка или оставшийся host не превращаются в успешную
очистку и не дают расширить область удаления. Receipt также содержит исходный
и оставшийся список host-записей для точной операционной проверки.

Для legacy artifact, созданного до появления instance code, допускается ровно
один узкий вариант: локальный подтверждённый профиль `artifact` содержит
стабильный UID, primary domain и `ownership_confirmed=true`, а code отсутствует.
Exact Delete может взять UID и домен из этого persisted state; root остаётся
явным выбором операции. Любой coded artifact по-прежнему требует совпадающий
UID/code, а отсутствие или конфликт state блокирует удаление до первой мутации.

### Кеш размеров инстансов

Размер инстанса нужен для оценки пропорций и дискового состояния, а не для
поиска аномального роста. Поэтому state-push не пересчитывает его на каждом
heartbeat. Для каждого `instance_uid` MCD хранит последний результат в своём
локальном runtime-кеше и отправляет это значение в MCC вместе с обычным
`instance_sizes` payload.

Каждый конкретный инстанс измеряется не чаще заданного оператором интервала.
Настройка находится в `[runtime]` под именем
`instance_size_refresh_interval_sec`; значение по умолчанию — `86400` секунд
(24 часа), минимально разрешено `60` секунд. Время последней попытки также
сохраняется, поэтому ошибка `du` или DB-query не
превращается в повторный цикл на каждом heartbeat. Если предыдущий результат
есть, он остаётся доступен вместе с ошибкой последней попытки; если результата
ещё не было, публикуется явная ошибка и пустой размер.

Просроченные записи обрабатываются одной последовательной очередью: MCD
запускает `du` для одного инстанса, дожидается его завершения, записывает
результат в кеш и только затем переходит к следующему. Эксклюзивная блокировка
общая для потоков демона и отдельного CLI-процесса гарантирует, что одновременно
существует не более одного процесса `du`. Изменение UID, application root или
идентичности базы немедленно делает запись просроченной; обычные неизменившиеся
инстансы используют кеш до следующего суточного прогона.

Предельное время отдельного вызова `du` задаётся оператором в
`[runtime].instance_size_du_timeout_sec` (по умолчанию `45`, минимум `1`). Оно
одинаково применяется к измерению размера инстанса и его детализации; это
защитный предел одной операции и не меняет суточный интервал кеша.

Zabbix остаётся источником точного контроля аномального роста на уровне хоста.
MCD не пытается превращать приблизительную суточную оценку размера в
операционный watchdog.

## Независимый wall-clock dispatcher для периодических задач

Периодические задачи MCD имеют отдельный wall-clock dispatcher. Он не является
продолжением очереди сегментов или кампаний и не вычисляет следующий запуск от
момента завершения предыдущего. Для каждой пары `instance + task` сохраняются
`anchor_at`, `last_due`, `next_due`, счётчики dispatch/deferred/missed и последний
receipt в TaskStore.

При включении задача получает минутный wall-clock anchor: для интервала 60 секунд
это границы минут, а для часового интервала — те же границы с сохранением часа
включения. Далее `next_due` вычисляется только от anchor и интервала. Перезапуск
MCD не меняет anchor или `next_due`; две независимые задачи имеют независимые
графики, даже если одна из них выполняется долго.

Если в момент due предыдущий запуск этой же задачи ещё жив, либо admission не
имеет свободного execution slot, MCD не сдвигает расписание молча: сохраняется
deferred/missed receipt с причиной, а исходный due остаётся ожидающим. После
освобождения admission задача может быть запущена; после принятого запуска
следующий due перескакивает только на ближайший будущий шаг исходного anchor,
поэтому completion time не создаёт serial chaining.

Через этот общий путь идут scheduled plugin operations, message queue, обычные
scheduled jobs и monitored-email ticks. Сегментные, priority/super-priority и
campaign rings сохраняют свою отдельную семантику бюджетов и кольцевого порядка;
wall-clock dispatcher не уменьшает и не увеличивает их слоты. Пауза route или
занятый admission видны как отдельный deferred receipt, а не как перенос
расписания.

## Независимый monitored-email parser

Включённый для инстанса IMAP parser является отдельным периодическим сервисом,
а не элементом очереди сегментов, импортов или кампаний. В своём wall-clock tick
MCD рассматривает полный inventory инстансов независимо от того, как активный сохранённый
цикл сегментов исключит root из тяжёлого планирования.

Для каждого инстанса сохраняются его собственные настройки interval, batch,
типы писем, force-seen, delete-processed и whitelist. Запуск разрешается только
по cron-route и не повторяется внутри interval. Cursor и состояние папок
записываются в TaskStore после обработки; после рестарта parser продолжает с
сохранённого cursor. Непрерывный segment backlog, занятые campaign/import slots
и длительный обычный цикл не могут задерживать этот tick до своего terminal.

Apple unsubscribe feedback относится к существующему типу `unsubscribe`, если
письмо содержит точный заголовок `X-Apple-Unsubscribe: true` или адрес
`fbl+unsubscribe_<token>` в `To`/`Delivered-To`. Контакт определяется тем же
проверенным путём `Reply-To`/`From`, после чего применяется идемпотентный email
DNC. Пустой Subject и `Auto-Submitted` сами по себе ничего не классифицируют.
Настоящий feedback report или delivery-status остаётся соответственно
`feedback_loop` или `bounce`, даже если в нём присутствует Apple-признак.
Новая классификация не меняет parser state key: существующие cursor,
processed-UID, seen и delete-processed semantics сохраняются без перемотки.

Распознанное письмо удаляется при `delete-processed=true` только после
успешного сопоставления хотя бы с одним Mautic contact и применения DNC. Если
формат распознан, но contact не найден, письмо сохраняется как диагностическое
доказательство, помечается `Seen` и записывается в `processed_uids`; обычный
цикл не переигрывает его и не пытается удалить. Это одинаково для Apple и
classic unsubscribe. Ручная очистка mailbox и перемотка cursor в этот контракт
не входят.

Две независимые instance-настройки расширяют этот безопасный default и по
умолчанию выключены:

1. `auto_create_unknown_contacts` — для распознанного feedback-loop, bounce
   или unsubscribe с неизвестным email MCD под per-email DB lock создаёт один
   минимальный Mautic contact и идемпотентно добавляет DNC с reason события.
2. `process_existing_dnc_messages` — разрешает reconciliation сообщений,
   которые уже входят в `processed_uids`, но остаются в mailbox, а также новых
   сообщений, чей contact уже имеет email-DNC независимо от его reason. Cursor не
   перематывается, тип события повторно не публикуется, существующий contact и
   DNC не дублируются. Изменение этого правила обновляет policy receipt, поэтому
   ранее проверенные, но оставленные UID переоцениваются один раз без rewind.

`delete_processed` остаётся главным разрешением физического удаления: только
полностью сопоставленное/согласованное сообщение получает `\Deleted`, а
`expunge` выполняется после batch. При выключенном `delete_processed` результат
остаётся `Seen`. Reconciliation имеет отдельный policy fingerprint и список
проверенных UID: изменение любого из трёх policy-флагов открывает один новый
ограниченный проход, неизменная политика не повторяет бизнес-эффект.

Локальный inventory хранит стабильный UID без host-суффикса. Если MCC wire
ещё содержит историческую настройку `<uid>@<host>`, MCD принимает её только как
входной migration alias текущего хоста и materialize-ит под stable UID; это не
меняет локальную идентичность и не возвращает `@host` в интерфейс или ACK.

# Stable package and patch-resolution identity

Опубликованный MCD package и встроенный `mautic-patch-resolution-v1` являются
одним неизменяемым артефактом. В текущем v1-контракте
`minimum_agent_version` — точный package identity и обязан совпадать с
`mcd_agent.__version__`. Несовпадение закрывает plugin reload до мутаций и
исправляется только новым штатно опубликованным MCD package; контракт на
клиентском хосте вручную не редактируется. Исходный failed receipt сохраняется,
а recovery создаёт отдельный bounded operation receipt.
Prepared-target candidate metadata carries that same package version. A
check-only `exact_count` observation binds group, path, needle, expected count
and actual count before it can be accepted as fixed evidence.

## Runtime package integrity

MCD does not treat a wrapper version or an active systemd service as proof that
the published package is running. Before an update is accepted, the selected
runtime manifest is compared with the installed distribution metadata, the
`mcd-cli` wrapper, the interpreter named by systemd `ExecStart`, the imported
`mcd_agent` path and the SHA-256 of the critical daemon module. The managed
venv and imported module must be the exact candidate; an active, healthy
service that still imports a previous package is a failed result.

The wheel is first installed into a temporary directory using the exact venv
interpreter. Its version and critical-module hash are checked, then the
managed package entries are switched as one transaction. Files absent from the
previous package's `RECORD` are treated as operator-owned and carried forward;
only distribution-owned files may be retired. A failed post-switch check
restores the previous package entries. Runtime/source identity is included in
MCC update checks and state snapshots so the mismatch cannot be hidden by a
new wrapper string.

## Mautic release version evidence

Точная версия Mautic берётся из штатного `release_metadata`. Composer-версия с
суффиксом `-dev` описывает исходную ветку, а не точный application release, и
не конфликтует с `release_metadata` только при совпадении major во всех
доступных package inventories. Любая другая точная или нераспознанная версия
остаётся блокирующим конфликтом. Проверка только читает метаданные, ничего не
исправляет в приложении и отдаёт точную версию migration preflight.
## Durable state SQLite policy (1.6.165)

All MCD stores using the durable state database open through
`mcd_agent.state_db.connect_state_db`, which applies WAL mode, a 5-second busy
timeout, a bounded 15-second connection timeout, and a 1000-page automatic
checkpoint threshold. Stores may attempt a non-blocking `PASSIVE` checkpoint;
busy readers make it a no-op. WAL deletion and `TRUNCATE` recovery are not
part of the algorithm. Inventory discovery remains outside the write
transaction, and only transient SQLite lock/busy failures are retried with
bounded backoff. Running Mautic tasks are not interrupted.
## Runtime capability compatibility (1.6.166)

An empty or null legacy `segment_lazy_update_enabled` field from MCC is absent
data, not a requested false value and not a persistent rejection. MCD drops
only that legacy empty representation before remote apply and observation;
explicit `true`/`false` values remain typed and authoritative. This prevents a
stale MCC snapshot from producing a repeated invalid-runtime loop.

# Patch inventory state lane (1.6.174)

- `patch_inventory_catalog` is an ordinary desired-state runtime field. Its catalog revision/SHA and immutable package fingerprints select only signatures applicable to the instance's exact Mautic version and install type.
- File detection accepts the existing package-native `exact_count`, `path_state`, and `sha256` gates. Database detection accepts only bounded typed metadata/count predicates; arbitrary SQL and shell are rejected.
- A package is `installed` only when every fixed predicate matches and no vulnerable predicate matches. It is `missing` only for the inverse complete proof. Mixed evidence is `unknown`; scan failure preserves the durable last-known fact.
- MCD scans only on an initial/new package fingerprint, explicit catalog rescan revision, an operation that can mutate files/DB/version, an unresolved scan error, or the stable per-host daily reconciliation. Ordinary polling and UI reads only publish cached facts.
- Observations use the normal instance state push. Successful patch, upgrade, install, migration, restore, and plugin operations mark only affected instances dirty and request the existing fast state push; there is no patch-status command or second transport.

Explicit runtime-poll application refreshes both stable dedicated super-priority worker snapshots through the stable branch adapter before ACK/state push.

### Наблюдение за campaign_native_fallback

MCD регистрирует группу при запуске общей цепочки campaign update/trigger. После рестарта он находит владельца по ведущему flock, проверяя метку задачи, root, аргументы блокировки и идентичность процесса. Изменения этапа, CPU/IO дочерних процессов или счётчиков кампании продлевают наблюдение. Отсчёт начинается с первого наблюдения группы. Для завершения требуются удерживаемая блокировка, потеря родителя или блокировка ввода-вывода и повторное подтверждение отсутствия прогресса процессов и БД. Watchdog отправляет TERM, при необходимости KILL и проверяет освобождение группы.

### Доставка наблюдений о патчах

Каждый штатный state push включает сохранённые наблюдения инстансов. Первичная проверка, новая сигнатура, операция над выбранным инстансом и суточная сверка могут обновить эти наблюдения. Для контейнерного инстанса MCD проверяет файлы внутри зарегистрированного runtime от его пользователя.

MCC может передать до 256 запросов в `patch_inventory_catalog.targeted_rescans`. Каждый указывает канонический UID, ID патча, fingerprint и положительный `request_revision`, возрастающий для пары UID и патча. Идентификатор каталога пакетов сохраняется, а digest доставляемого runtime учитывает список запросов. Результат и ревизия запроса сохраняются в одной записи инстанса. При повторной доставке MCD отправляет результат через `instances[].patch_inventory.targeted_rescan_acks`. MCC снимает запрос после сохранения факта с совпадающими UID, ID, fingerprint и ревизией либо при получении терминальной ошибки или неприменимости.

Для `instance-migrate target-finalize --json` stdout содержит один итоговый JSON объект на одной строке. Вложенные progress и receipts компонентов идут в stderr, включая последующий state push. Поля результата и exit status сохраняют семантику текущей ветки. Потребитель объединённого журнала извлекает итоговый migration receipt и проверяет его схему, фазу и привязку к target.

Восстановление осиротевшего импорта выполняется после проверки отсутствия живого import worker. Для фонового status=2 используется действующий grace, для ручного status=6 — минимум два часа без обновлений БД. Если CSV доступен в пределах выбранного инстанса, строка переводится в delayed с сохранением файла, позиции и счётчиков. Отсутствующий CSV приводит к status=failed и date_ended с явной причиной в журнале. UPDATE сверяет исходные status, timestamps, properties, счётчики и путь, поэтому параллельный прогресс не перезаписывается.

Текущий root-local observer вызывает тот же guarded recovery импортов перед чтением pending и monitor. Поэтому восстановление осиротевшей записи выполняется и на активном цикле, который обходит старый проход планирования.

Завершение segment worker пробуждает refill уже принятой очереди и планирование следующего regular цикла. После terminal текущего цикла следующий план может стартовать в ту же минуту. Один и тот же terminal не вызывает повторное планирование на каждом пробуждении. Пустой результат или отказ планирования повторяется при обычном discovery tick. Активный цикл, блокировки, лимиты и правила кампаний сохраняют свои ограничения.

Root-local observer пересчитывает blockers активного цикла после успешной logical-проверки. Failure cooldown использует текущее окно TaskStore. Контекст хранит failure_blocked_ids, logical_blocked_ids и blockers_checked_at. Ошибка logical scan или смена поколения сохраняет прежний guard; очередь и claims сохраняются.

Суточный backup после назначенного времени остаётся допустимым при истечении interval и после закрытия предпочтительного окна. Занятые worker/lock/claim сохраняют pending_retry с reason и next_due через 60 секунд в backup_schedule_state; действующий claim сохраняется. Успешный receipt блокирует повтор того же дня после рестарта. Параметры StorageBox передаются обычному backup_run выбранным объектом config.


### Contact field metadata в обычном state push

Каждый `instances[]` передаёт `contact_field_metadata` по схеме
`mcd-contact-field-metadata-v1.json`. MCD читает только metadata contact-полей
из `lead_fields` и сведения о соответствующих колонках `leads`; значения
контактов, defaults и properties не передаются. SELECT ограничен 5001
строкой для обнаружения превышения лимита 5000; используется штатный DB
context с per-session statement timeout 5 секунд. Company-поля исключены.

Снимок привязан к UID/root/DB и сохраняется в существующем runtime_sync.
Обычная сборка state push обновляет его не чаще `mcc_push_interval_sec`;
ускоренный push и restart переиспользуют ещё свежий durable снимок. Новый
contact field появляется после ближайшего due ordinary poll, без открытия
UI, отдельного report job или другого транспорта. Одинаковая metadata не
считается изменённой только из-за generated_at.

Успех: status=ok, complete=true, last_known=false. Успешный пустой SELECT
является полным пустым списком. Ошибка/overflow: status=error, complete=false,
структурированная безопасная ошибка; последний успешный список сохраняется
с last_known=true и last_known_generated_at. Без успешного наблюдения список
пуст, но не authoritative. MCC хранит этот факт в InstanceCache; UI читает
только MCC cache. Сбор metadata не меняет поля/контакты и не запускает
очистку; destructive selector по-прежнему проверяет актуальные колонки.


### Focused instance maintenance

`maintenance on|off|status --instance-uid UID` использует один focused handler
для UI/API и migration. UID разрешается только по зарегистрированному inventory;
`--expected-root` и `--expected-domain` являются assertions, не selectors.
Пауза закрывает новые admissions выбранного root в обычных, priority/super,
SQL, plugin и service-cleanup lanes. Существующие task rows/очереди/cursors
не очищаются, мониторинг и работа уже запущенных процессов продолжаются.
Host pause/cron/global exclusive lock не включаются; host-wide flags при
instance UID отвергаются до изменения состояния.

Состояние атомарно хранится в MCD-owned namespace рядом с прежним pause flag,
а admission и переключение координируются коротким per-root flock. Повторные
on/off/status идемпотентны; corrupt state закрывает admission этого root.
Receipt `mcd-instance-maintenance-v1.json` сохраняет UID/root/domain, active,
paused, changed, affected classes и policy сохранения running/durable state.
`paused=true` не означает завершение уже запущенной работы. Migration должен
ждать `running_observation_complete=true` и `drained=true`; неизвестное
наблюдение не разрешает перенос и не запускает kill. Обычный state push
передаёт `instances[].instance_maintenance` из того же handler без отдельного
process/DB scan для UI. Existing artifact/live и active/inactive markers
этим handler не переопределяются.

### Clean migration: проверенные границы кандидата

`instance-migrate target-pull` сохранён только как совместимый синтаксис: CLI
возвращает rc=2, `error_code=migration_legacy_route_disabled`,
`mutation_started=false` до bootstrap выбранной операции. Библиотечная функция
также немедленно отклоняет старый маршрут; двойной transfer, host-wide pause и
legacy dump/import из него недостижимы.

`target-preflight` строго read-only. Старые wipe flags принимаются как
совместимые входы, но не удаляют/архивируют root и не удаляют БД. Занятые root/DB
дают `ok=false`, `cleanup=[]`, `mutation_started=false`. Очистка конкретного
неудачного артефакта остаётся отдельной операцией с точной ownership-привязкой.

UID/code и уже существующие active/artifact/unknown state markers сохраняются
при discovery, inventory/rescan и обычном state push. Artifact не становится
новой активной задачей и передаётся в существующей отдельной `artifacts` проекции.

В stable source-quiesce focused fence проверяется отдельно от HTTP/static-503
ledger; стадия не останавливает cron, не создаёт host pause и не убивает задачи.
Её restore/finalize сохраняет focused fence до явного orchestration off.

Это не подтверждение готовности всего migration path. MCD 1.6 сохраняет
нативную реализацию в коде; сценарии применимы только к MCD 1.7 и выше.
Последовательность и receipts одинаковы, execution boundary разный. Внешняя
composition и её exact closure нужны только для 1.7+. Disposable direction
matrix и immutable publication/readback остаются обязательными общими gates.


Target activation использует существующий `.mcd-instance-migration-target.json`:
`state=in_progress`, затем `phase=target_prepared` и после штатного Certbot/HTTPS
`phase=target_tls_verified`. Finalize/certificate не делают inventory rescan и
не удаляют staging marker. Фоновый discovery/rescan не регистрирует такой root.
Только явный финальный `instances rescan` проверяет совпадение UID/code/domain
с durable identity, коммитит inventory и затем удаляет тот же staging marker.
Ошибка commit или несовпадение identity сохраняет fence; соседние roots работают.
Новые state profiles/markers для этого не вводятся, argv Certbot не меняется.


### Привязка legacy identity и cleanup незавершённой попытки

`instances bind-identity` принимает выделенные MCC UID/code и existing operation ID,
проверяет exact root/domain/current legacy UID в локальном inventory и принимает
метаданные под тем же instance dispatch fence. UID/code не генерируются, root и
данные Mautic не меняются. Existing profile, focused maintenance, очереди и соседи
сохраняются. Конфликтующий identity marker/UID не перезаписывается. Повтор exact
binding идемпотентен; обычный state push сообщает фактически принятую identity.
Receipt: `mcd-instance-identity-adoption-v1`.

Receiver принимает operation ID/DB/user вместе с exact UID/code/root/domains и
атомарно привязывает их к существующему migration target marker. Перенесённый
source marker не заменяет claim текущей попытки. Сам receiver не объявляет БД
созданной: actual importer записывает подтверждённые CREATE-факты в тот же marker.

Cleanup разрешён только для доказанной незавершённой попытки receiving/importing,
до target_prepared/target_tls_verified/registration. Привязка operation/UID/code/
root/ordered domains/DB/user обязательна; действующие inventory/vhost/process и
чужая/shared DB блокируют мутацию. Предсуществующий/shared user сохраняется.
Один `mcd-instance-migration-target-cleanup-v1` receipt содержит before/after,
mutation_started, partial_cleanup и конкретные решения по root/DB/user. Повтор
успешной очистки требует совпадающий terminal receipt и rechecked absence.

MCD 1.6 выполняет `instance-migrate target-cleanup` нативным кодом. В MCD 1.7
эта OS/DB recipe принадлежит внешнему wrapper; ядро добавляет только generic
operation metadata. Скопированные identity/profile-файлы staged root не являются
доказательством active registration. Target-preflight остаётся read-only.


При job-bound file receive существующий перенесённый local instance-state
перепривязывается к target root только при совпадении UID/code/domain и валидном
state schema. Profile active/artifact, ownership_confirmed и cluster_id сохраняются;
при отсутствии state новый profile не создаётся. Чужой/повреждённый state даёт
конкретный отказ; существующий staging marker остаётся для проверки/cleanup.
Это generic identity metadata в обеих линиях, не OS recipe. До TLS + явного
финального rescan target по-прежнему не регистрируется. Ранее скопированный
source root в state ошибочно делал target unknown и исключал его из activation.
