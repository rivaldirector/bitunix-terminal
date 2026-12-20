# Эксплуатация: серверы, службы, команды, грабли

## Серверы (Timeweb Cloud, вход владельца через панель → «Консоль»)
| Сервер | IP | Что там |
|---|---|---|
| **Intelligent Prospero** (hostname `8480661-ar420546`) | 72.56.98.71 | Терминал `/opt/bitunix-terminal` (служба `bitunix-terminal`), бот карточек (служба `pumpcard`), данные `/var/lib/pumpcard/`. Сайт: https://lookup.markets/terminal/ (вкладка «Сквизы» — `/terminal/squeeze`) |
| **Nimble Vulpecula** | 147.45.242.72 | Система сигналов `signal-system` в `/opt/gridbot`: 🧊 sqwatch, 🏎 kotovwatch и др. (шлют в ту же Баракуду). Реальные ордера — **не трогать без явного «да» владельца** (см. `signal-system/CLAUDE.md`) |

У ассистента нет SSH-ключа; работал через консоль Timeweb в браузере владельца (Claude in Chrome) или давал владельцу команды.

## Обновление кода
Сервер Prospero сам делает `git pull` из `main` раз в 5 минут (`bitunix-terminal-update.timer`) и при изменениях
перезапускает `bitunix-terminal` и `pumpcard`. Значит **пуш в `main` = выкладка** через ≤ 5 мин. Вручную:
```bash
cd /opt/bitunix-terminal && GIT_SSH_COMMAND="ssh -i ~/.ssh/bitunix_deploy -o IdentitiesOnly=yes" git pull && systemctl restart bitunix-terminal pumpcard
```
`pumpcard.py` держать одинаковым с `signal-system/bot/pumpcard.py`.

## Бот карточек `pumpcard`
- Настройки: `/etc/pumpcard.env` — `PUMP_BOT_TOKEN`, `PUMP_CHAT_ID` (личный чат владельца с Баракудой), `PUMP_HOME=/var/lib/pumpcard`,
  по желанию `PUMP_PCT` (7), `PUMP_WIN` (60), `PUMP_MIN_TURN` (300000), `PUMP_COOLDOWN` (4), `PUMP_MAX` (6), `PUMP_BRAND`, `PUMP_FOOTER`.
- Установка/переустановка (новый токен): `bash /opt/bitunix-terminal/deploy/pumpcard-install.sh "<ТОКЕН>" "<CHAT_ID>"` — шлёт проверочную карточку SOL.
- Лог: `journalctl -u pumpcard -f` · пауза: `touch /var/lib/pumpcard/off` · снять: `rm /var/lib/pumpcard/off`
- Проверка без отправки: `PUMP_ENV_FILE=/etc/pumpcard.env python3 /opt/bitunix-terminal/pumpcard.py --card SOLUSDT`
- Журнал карточек: `/var/lib/pumpcard/signals.jsonl` (время, монета, цена «от/до», памп %, RSI, уровни).

## Бэктесты (запускать от root вручную)
```bash
cd /opt/bitunix-terminal
systemd-run --unit=sqzjob-<имя> --collect --property=Nice=10 /usr/bin/python3 -u /opt/bitunix-terminal/jobrun.py <имя> <скрипт> <отчёт> [аргументы]
# примеры:
#   … jobrun.py dump-2  dump_bt.py       dump_report.txt
#   … jobrun.py short-3 pump_short_bt.py short_report.txt --days 60 --fresh
#   … jobrun.py sqz-2   sqz_bt.py        sqz_report.txt
tail -f /var/lib/pumpcard/job_<имя>.txt          # прогресс
```
`jobrun.py` по окончании шлёт отчёт файлом в Telegram (бот и чат из `/etc/pumpcard.env`). Длительность: `sqz_bt`/`dump_bt` ~10–25 мин
(кэш свечей Binance `/var/lib/pumpcard/sqz_cache`, обновляется если старше 6 ч), `pump_short_bt` ~20–40 мин.
Итоги: `sqz_model.json` и `dump_model.json` в `/var/lib/pumpcard/` — их сам подхватывает сканер терминала.

## Грабли (важно)
- **Служба терминала в песочнице systemd** (`DynamicUser=yes`, `ProtectSystem=strict`): она только читает `/var/lib/pumpcard`,
  не может писать и запускать процессы. Поэтому авто-запуск бэктестов из `jobs.json` (`run_jobs` в `bitunix_terminal.py`) **не срабатывает** — запускать вручную (выше). Песочницу не ослаблять.
- **Binance**: браузер ходит напрямую; если регион закрыт — прокси сервера `/terminal/api/bn/…` (только `/fapi/v1/` и `/futures/data/`, кэш 3 с, ≤ 40 запросов/с). Исторические ряды китов/толпы/OI — только ~30 дней.
- **Лимиты Binance** `/futures/data`: 1000 запросов / 5 мин на IP. Сканер взвода встаёт на паузу, пока есть файл `/var/lib/pumpcard/sqz_bt.running` (его создают `sqz_bt.py`/`dump_bt.py` на время загрузки).
- **Фандинг** обязательно учитывать в любых шорт-расчётах (может быть −1…−4% за выплату, выплаты бывают каждый час).
- В карточке монеты Canvas не понимает CSS `light-dark()` — цвета берутся вычисленными через пробный элемент (`css()` в `squeeze.html`).
- **Токен Баракуды светился в чате** — рекомендовано перевыпустить в @BotFather; после этого обновить его и на VPS 147.45.242.72, если там тот же бот.

## Проверка, что всё живо
```bash
systemctl is-active bitunix-terminal pumpcard
journalctl -u pumpcard -n 5 --no-pager            # «чат есть», строки «… отправлено»
ls -la /var/lib/pumpcard/                          # signals.jsonl, *_model.json, *_report.txt
```
