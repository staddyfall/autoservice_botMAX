# 🔒 **Чек-лист безопасности для продакшена**

## ✅ **Обязательные меры безопасности**

### **1. Защита учетных данных**
- [ ] **Никогда не коммитьте секреты в Git**
  - Токен бота
  - Google service account ключи
  - API ключи OpenAI
  - Пароли и ID администраторов

- [ ] **Используйте переменные окружения**
  ```bash
  # На сервере:
  export BOT_TOKEN="реальный_токен_здесь"
  export ADMIN_CHAT_IDS="123456789,987654321"
  ```

- [ ] **Проверьте .gitignore**
  - `.env` файлы исключены
  - `service_account.json` исключен
  - База данных `*.db` исключена

### **2. Настройка прав доступа**
- [ ] **Создайте отдельного пользователя для бота**
  ```bash
  sudo useradd -m -s /bin/bash botuser
  sudo chown -R botuser:botuser /app
  ```

- [ ] **Ограничьте права файлов**
  ```bash
  chmod 644 .env service_account.json
  chmod 755 autoservice_bot.py
  chmod 600 data/autoservice_bot.db
  ```

### **3. Сетевая безопасность**
- [ ] **Настройте файрвол**
  ```bash
  sudo ufw allow 22/tcp   # SSH
  sudo ufw allow 80/tcp   # HTTP (если нужен webhook)
  sudo ufw allow 443/tcp  # HTTPS (если нужен webhook)
  sudo ufw enable
  ```

- [ ] **Отключите ненужные сервисы**
  ```bash
  sudo systemctl disable apache2 nginx
  sudo systemctl stop apache2 nginx
  ```

### **4. Мониторинг и логирование**
- [ ] **Настройте ротацию логов**
  ```bash
  # В /etc/logrotate.d/autoservice-bot
  /app/logs/*.log {
      daily
      rotate 30
      compress
      missingok
      notifempty
  }
  ```

- [ ] **Мониторинг подозрительной активности**
  ```bash
  # Проверка неудачных входов SSH
  grep "Failed password" /var/log/auth.log
  ```

## 🚨 **Критические уязвимости для проверки**

### **1. SQL Injection**
✅ **Защищено**: Используются параметризованные запросы
```python
cur.execute("SELECT * FROM bookings WHERE id=?", (booking_id,))
```

### **2. Input Validation**
✅ **Защищено**: Есть функция `sanitize_input()`
```python
def sanitize_input(text: str, max_length: int) -> str:
    return text.strip()[:max_length]
```

### **3. Access Control**
✅ **Защищено**: Проверка администраторов
```python
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_CHAT_IDS
```

### **4. Rate Limiting**
⚠️ **Требует внимания**: Добавьте ограничения на частоту запросов

## 🔧 **Дополнительные меры безопасности**

### **1. Резервное копирование**
```bash
#!/bin/bash
# Ежедневное резервное копирование
DATE=$(date +%Y%m%d_%H%M%S)
mkdir -p /backups
cp /app/data/autoservice_bot.db /backups/backup_$DATE.db
find /backups -name "backup_*.db" -mtime +7 -delete
```

### **2. Автоматические обновления безопасности**
```bash
# Ubuntu/Debian
sudo apt install unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades
```

### **3. Fail2Ban для защиты SSH**
```bash
sudo apt install fail2ban
sudo systemctl enable fail2ban
sudo systemctl start fail2ban
```

### **4. SSL/TLS для webhook (если используется)**
```bash
# Получите бесплатный SSL сертификат
sudo apt install certbot
sudo certbot certonly --standalone -d yourdomain.com
```

## 📊 **Регулярные проверки безопасности**

### **Еженедельно:**
- [ ] Проверка логов на подозрительную активность
- [ ] Обновление зависимостей Python
- [ ] Проверка свободного места на диске

### **Ежемесячно:**
- [ ] Обновление операционной системы
- [ ] Ротация ключей доступа (если возможно)
- [ ] Проверка резервных копий

### **Команды для проверки:**
```bash
# Проверка состояния системы
python health_check.py

# Проверка использования ресурсов
htop
df -h

# Проверка активных соединений
netstat -tulnp

# Проверка логов бота
tail -f logs/bot.log
```

## 🚨 **План действий при инциденте**

### **При компрометации токена бота:**
1. Немедленно отзовите старый токен через @BotFather
2. Создайте новый токен
3. Обновите переменную BOT_TOKEN на сервере
4. Перезапустите бота
5. Проверьте логи на подозрительную активность

### **При подозрении на взлом сервера:**
1. Отключите сетевые соединения
2. Сделайте снапшот диска
3. Проанализируйте логи
4. Восстановите из резервной копии
5. Обновите все пароли и ключи

### **Контакты для экстренных случаев:**
- Техподдержка хостинга: 
- Администратор системы: 
- Резервный канал связи: 

## ✅ **Финальная проверка перед запуском**

Выполните этот чек-лист перед размещением в продакшене:

```bash
# 1. Проверьте health check
python health_check.py

# 2. Проверьте права доступа
ls -la .env service_account.json data/

# 3. Проверьте переменные окружения
env | grep -E "(BOT_TOKEN|ADMIN_CHAT_IDS|GS_)"

# 4. Проверьте сетевую безопасность
sudo ufw status

# 5. Проверьте запущенные сервисы
sudo systemctl list-units --type=service --state=running

# 6. Тестовый запуск
python autoservice_bot.py
```

**Если все проверки пройдены успешно - ваш бот готов к безопасной работе в продакшене! 🔒✅**