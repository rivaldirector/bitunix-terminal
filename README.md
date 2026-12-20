# Bitunix Terminal

> **Памп-терминал (вкладка «Сквизы», бот карточек пампов, бэктесты): документация и инструкция для нейросети — [`pump-terminal/`](pump-terminal/README.md).**

Дашборд открытых фьючерсных позиций Bitunix: вход, марк-цена, PnL, ROE, стоп-лосс, тейк-профит, риск/цель, R:R, ликвидация, маржа, комиссии и фандинг. Обновление каждые 2–10 секунд.

Вкладка **«Сквизы»** (`/terminal/squeeze`): сканер резких шорт- и лонг-сквизов по всем USDT-фьючерсам Binance и сигналы внутри движения — падение OI, доля лонгистов в толпе, позиции китов (топ-трейдеров), taker buy/sell, фандинг, волны ликвидаций. Внизу вкладки — **«Карточки бота: что было дальше»**: каждая карточка pumpcard за 7 дней, ближние уровни R1/S1, что цена задела первым, макс. рост/провал после и цена сейчас (Bybit), плюс отчёт бэктеста `pumpcard_bt.py`. Звук и уведомления браузера. Данные публичные, ключи не нужны: браузер берёт их у Binance напрямую, а если регион закрыт — через встроенный прокси сервера (`/terminal/api/bn/…`, только чтение).

Один файл на Python без зависимостей (+ `squeeze.html` для вкладки сквизов). На сервере работает за nginx (или Caddy) с HTTPS и входом по паролю.

## Установка на сервер с nginx (основной вариант)

Терминал встаёт внутрь уже работающего сайта: `https://<домен>/terminal/`. Нужен только Python 3 (в Ubuntu есть) и deploy key `~/.ssh/bitunix_deploy` для доступа к репозиторию.

```bash
GIT_SSH_COMMAND="ssh -i ~/.ssh/bitunix_deploy -o IdentitiesOnly=yes" \
  git clone git@github.com:rivaldirector/bitunix-terminal.git /opt/bitunix-terminal
bash /opt/bitunix-terminal/deploy/install.sh lookup.markets
```

Установщик:
- создаёт `/etc/bitunix-terminal.env` со случайным паролем (покажет его в конце);
- запускает сервис `bitunix-terminal` (systemd, только на 127.0.0.1);
- добавляет `include` с `location /terminal/` в HTTPS-блок сайта, проверяет `nginx -t`, откатывается при ошибке (бэкап в `/root/nginx-backups`);
- включает автообновление: каждые 5 минут `git pull`, при изменениях перезапуск.

Ключи Bitunix: ввести в вебе или прописать в `/etc/bitunix-terminal.env`, затем `systemctl restart bitunix-terminal`.

Публичный режим (без пароля, только просмотр): `TERMINAL_PUBLIC=1` в `/etc/bitunix-terminal.env`. Ключи тогда задаются только на сервере, менять их через веб нельзя.

Логи: `journalctl -u bitunix-terminal -f`

## Взвод перед сквизом (вкладка «Сквизы», блок «Заряженные монеты»)

`sqzmodel.py` — индикаторы (киты, толпа, разрыв, фандинг, OI 24ч/4ч, удержание после пампа, боковик, RSI, taker) и фоновый сканер всех монет Binance (оборот ≥ $5M, проход ~10 мин; `SQZ_SCAN=0` выключает).
`sqz_bt.py` — бэктест связок 1–4 условий на ~29 днях (больше Binance не хранит) в обе стороны: лонг-взвод (шанс «+20% за 24ч») и шорт-взвод (перегрев, рост на падающем OI, прогоревшие шорты, разгрузка китов; шанс «−15% за 24ч») против обычного, проверка по половинам, отбор по нижней границе доверительного интервала. Лучшие наборы (лонг и шорт) пишутся в `/var/lib/pumpcard/sqz_model.json` и сразу используется сканером.
```bash
nohup python3 /opt/bitunix-terminal/sqz_bt.py > /var/lib/pumpcard/sqz_bt.txt 2>&1 &   # ~20 мин; потом отчёт во вкладке
```

## Бот карточек пампов (pumpcard)

`pumpcard.py` — раз в 30 с смотрит фьючерсы Bybit; памп ≥7% от минимума часа → карточка (часовой график 16 дней с уровнями, объём, MACD, RSI 1ч/5м, плечо, оборот, ОИ, фандинг) в Telegram. Код — копия `bot/pumpcard.py` из signal-system.

```bash
bash /opt/bitunix-terminal/deploy/pumpcard-install.sh <ТОКЕН_БОТА> chatid     # показать ID чатов бота
bash /opt/bitunix-terminal/deploy/pumpcard-install.sh <ТОКЕН_БОТА> <ID_ЧАТА>  # установить и отправить проверочную карточку
```
Настройки — `/etc/pumpcard.env` (PUMP_PCT, PUMP_WIN, PUMP_MIN_TURN, PUMP_BRAND, PUMP_FOOTER…), после правки `systemctl restart pumpcard`. Лог: `journalctl -u pumpcard -f`. Пауза: `touch /var/lib/pumpcard/off`.

## Отдельный сервер без nginx (Docker + Caddy)

```bash
curl -fsSL https://get.docker.com | sh
cp .env.example .env && nano .env   # DOMAIN, TERMINAL_PASSWORD, ключи
docker compose up -d --build
```

## Локально, без сервера

```bash
python3 bitunix_terminal.py          # http://127.0.0.1:8765
python3 bitunix_terminal.py --demo   # тестовые данные без ключей
```

## Безопасность

- API-ключ Bitunix создавай **только с правом чтения**, без торговли и вывода. Можно ещё привязать его к IP сервера.
- `.env` не попадает в git (`.gitignore`).
- Если терминал слушает не localhost, без `TERMINAL_PASSWORD` он не запустится.
- Наружу открыт только Caddy (HTTPS), сам терминал снаружи недоступен.
