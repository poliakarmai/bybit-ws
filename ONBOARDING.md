# Onboarding — от нуля до первой сделки

**Русский** · [English](ONBOARDING.en.md)

> Пошаговая инструкция. 15 минут — и bybit-ws торгует за тебя.

---

## Шаг 1: Bybit API-ключи (3 минуты)

1. Зайди в [Bybit API Management](https://www.bybit.com/app/user/api-management)
2. Нажми **Create New Key** → **System-generated API Key**
3. Настрой:
   - **API Key Type**: Unified Trading Account
   - **Permissions**: Read-Write + Trade (❗ обязательно)
   - **IP Whitelist**: добавь IP твоего VPS (`curl ifconfig.me`)
   - **No withdrawal permission** — безопасность
4. Сохрани **API Key** и **API Secret** (Secret показывается только один раз!)

> **Testnet сначала!** Создай отдельные ключи на [testnet.bybit.com](https://testnet.bybit.com) для тестов.

---

## Шаг 2: Сервер (3 минуты)

```bash
# Минимальные требования: Ubuntu 22.04+, 1GB RAM, 10GB диск
# Рекомендуем: VPS за $5/мес (Hetzner, DigitalOcean, Vultr)

# Установка
ssh root@your-server
apt update && apt install -y python3 python3-pip git curl sqlite3

# Клонирование
git clone https://github.com/poliakarmai/bybit-ws.git
cd bybit-ws
pip install -r requirements.txt

# Проверка
python3 test_smoke.py
# Ожидаем: PASS=52 FAIL=0
```

---

## Шаг 3: Настройка (4 минуты)

```bash
# Конфигурация
mkdir -p ~/.config/bybit-ws
cp config.example.yaml ~/.config/bybit-ws/config.yaml
nano ~/.config/bybit-ws/config.yaml
```

Важные параметры в `config.yaml`:

```yaml
api:
  base_url: "https://api-testnet.bybit.com"  # testnet сначала!

risk:
  max_daily_loss: 50         # дневной лимит убытка
  emergency_close_all: true  # закрыть всё при пробое

strategy:
  long:
    max_positions: 5         # умеренно для старта
  short:
    enabled: false           # начни только с LONG

position_sizing:
  long_risk_pct: 0.10        # 10% депозита в риске (доля: 0.10 = 10%)
```

```bash
# Секреты (chmod 600 — обязательно!)
# RPC-токен генерируется автоматически при первом запуске (state.db → kv_store) — задавать не нужно.
cat > ~/.config/bybit-ws/env << 'EOF'
BYBIT_API_KEY=your_testnet_key
BYBIT_API_SECRET=your_testnet_secret
EOF
chmod 600 ~/.config/bybit-ws/env
```

---

## Шаг 4: Проверка перед запуском (2 минуты)

```bash
# 1. Тесты
python3 test_smoke.py                    # должно быть 52/52 PASS

# 2. Paper trading (бэктест)
python3 -m bybit_ws.paper_trade SOLUSDT --days 30

# 3. Проверка конфига
python3 -c "from bybit_ws.config import Config; c = Config(); print('OK')"

# 4. Проверка ключей (testnet)
python3 -c "
from bybit_ws.api import bybit
r = bybit('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
print(r['result']['list'][0]['totalEquity'] if r['retCode']==0 else r)
"
# Должен показать баланс
```

---

## Шаг 5: Запуск (2 минуты)

```bash
# Установка как systemd-сервис
mkdir -p ~/.config/systemd/user
cp deploy/bybit-ws.service.release ~/.config/systemd/user/bybit-ws.service   # WorkingDirectory=~/bybit-ws-releases/current
systemctl --user daemon-reload
loginctl enable-linger $USER        # чтобы бот жил после выхода из SSH
systemctl --user enable --now bybit-ws

# Проверка
systemctl --user status bybit-ws    # active (running)
journalctl --user -u bybit-ws -f   # смотри логи
curl http://localhost:8766/health         # {"status":"alive"}
```

---

## Шаг 6: Мониторинг (1 минута)

```bash
# Все маршруты, кроме /health, требуют Bearer-токен (иначе 401)
TOKEN=$(sqlite3 ~/.local/share/bybit-ws/state.db \
  "SELECT value FROM kv_store WHERE key='rpc_auth_token'")

# Позиции
curl -H "Authorization: Bearer $TOKEN" http://localhost:8766/positions

# Баланс
curl -H "Authorization: Bearer $TOKEN" http://localhost:8766/balance

# Метрики
curl -H "Authorization: Bearer $TOKEN" http://localhost:8766/metrics
```

### Telegram-алерты

Добавь в `~/.config/bybit-ws/env`:
```bash
TG_BOT_TOKEN=123:abc
TG_CHAT_ID=123456789
```

Будешь получать уведомления:
- 🔵 Новый вход
- 🟢 TP сработал
- 🔴 SL сработал
- ⚠️ Памп детект
- 🛑 Circuit Breaker

---

## Шаг 7: Боевой запуск (переход с testnet)

Когда убедился что всё работает на testnet:

1. Создай **новые** API-ключи на [mainnet Bybit](https://www.bybit.com/app/user/api-management)
2. Пополни депозит (мин. $200 для комфортной торговли)
3. Поменяй в `config.yaml`:
   ```yaml
   api:
     base_url: "https://api.bybit.com"  # убрал -testnet
   ```
4. Обнови `~/.config/bybit-ws/env` с боевыми ключами
5. Перезапусти: `systemctl --user restart bybit-ws`

---

## Частые вопросы

### Сколько нужно денег для старта?
- Testnet: $0 (виртуальные)
- Mainnet LONG-only: $200-500
- Mainnet LONG+SHORT: $500-1000

### Какой VPS выбрать?
- Hetzner CX22 (~$4/мес) — достаточно
- Главное: стабильный пинг к Bybit API (<100ms)

### Что делать если позиции не открываются?
1. Проверь: `TOKEN=$(sqlite3 ~/.local/share/bybit-ws/state.db "SELECT value FROM kv_store WHERE key='rpc_auth_token'")` и затем `curl -H "Authorization: Bearer $TOKEN" localhost:8766/positions`
2. Проверь логи: `journalctl --user -u bybit-ws -n 50`
3. Убедись что баланс > $30
4. Проверь Circuit Breaker: `curl -H "Authorization: Bearer $TOKEN" localhost:8766/risk`

### Можно ли торговать вручную параллельно?
Да. Движок не мешает ручным сделкам. Но:
- Не выставляй противонаправленные ордера (движок может закрыть)
- SL/TP управляются движком — не трогай руками

### Как обновляться?
```bash
cd ~/bybit-ws
git pull
bash deploy.sh          # logic → smoke → publish релиза → рестарт → canary 8 → Check 9
bash scripts/releases.sh list   # релизы; откат — scripts/releases.sh rollback
```
Перед первым запуском на релизной схеме: юнит — `deploy/bybit-ws.service.release`
(`WorkingDirectory=%h/bybit-ws-releases/current`), см. `deploy/README-releases.md`.

---

## Следующие шаги

- [ ] Настрой Telegram-алерты
- [ ] Запусти `paper_trade` на 90 днях истории
- [ ] Оптимизируй параметры под свой риск-профиль
- [ ] Подключи @Gridbolbot для сигналов друзьям
- [ ] Настрой мониторинг (Prometheus + Grafana)

---

*Вопросы? [@Poliakarm](https://t.me/Poliakarm) в Telegram.*